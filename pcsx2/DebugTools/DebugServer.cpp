// SPDX-FileCopyrightText: 2026 PS2Recomp Debug Bridge (hkmodd/PCSX2-MCP), 2026 PCSX2 agent-debug fork contributors
// SPDX-License-Identifier: GPL-3.0+
//
// agent-debug fork of PCSX2: the DebugServer (protocol v1).
// Protocol: newline-delimited JSON over TCP (127.0.0.1, port 21512 by default)
//
// Request:  {"cmd":"read_registers","cpu":"ee","category":0}\n
// Response: {"ok":true,"data":{...}}\n
//
// Provenance: ported from PCSX2-MCP commit fe9056c (pcsx2-plugin/DebugServer.cpp),
// which was written against PCSX2 v2.6.3. The original file header declared MIT
// for its authors' portions; PCSX2-MCP's LICENSE is GPL-3.0 and this file is
// compiled into PCSX2, so this version is distributed under GPL-3.0+.
//
// Port to the v2.9.x base (see agent/docs/PROTOCOL_V1.md for the contract):
//   - every v1 command keeps its reply bytes (keys, key order, number formats);
//   - list_memchecks "hits" reads MemCheck::totalHits (numHits is gone);
//   - set_memcheck action "log" (MEMCHECK_LOG is gone) becomes a BREAK check with
//     instrumentation + continue-on-hit, so it now really logs without halting;
//     "both" logs and halts;
//   - commands that need guest state reply {"ok":false,"error":"no VM"} while no VM
//     exists (v2.6.3 read stale or unmapped state there);
//   - every mutation (breakpoints, memchecks, their lists, pause, resume, step setup,
//     write_memory) runs on the CPU thread via onCpuThread(); on the client thread
//     they crashed the emulator on this base (memcheck list race, write-protected
//     code pages). pause returns only once the CPU thread has really stopped;
//   - new commands: "version", "capabilities" (the unknown-command reply and its
//     available_commands list stay exactly v1).
//
// Hooks (VMManager.cpp): StartFromEnvironment() in CPUThreadInitialize after
// ReloadPINE(), Stop() in CPUThreadShutdown, OnVSync() in VSyncOnCPUThread.

// ============================================================
// NOTE: This file uses a minimal inline JSON builder to avoid
// external dependencies. PCSX2 doesn't bundle nlohmann/json
// in all configurations.
// ============================================================

#ifdef _WIN32
// The build defines WIN32_LEAN_AND_MEAN on the command line already; without
// NOMINMAX the Windows headers' min/max macros break common/SmallString.h (MSVC).
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <winsock2.h>
#include <ws2tcpip.h>
#pragma comment(lib, "ws2_32.lib")
typedef SOCKET socket_t;
#define SOCKET_INVALID INVALID_SOCKET
#define CLOSE_SOCKET closesocket
#else
#include <sys/socket.h>
#include <netinet/in.h>
#include <arpa/inet.h>
#include <unistd.h>
typedef int socket_t;
#define SOCKET_INVALID (-1)
#define CLOSE_SOCKET close
#endif

#include "DebugServer.h"
#include "AgentDebug.h"
#include "DebugInterface.h"
#include "Breakpoints.h"
#include "MipsStackWalk.h"
#include "SIO/Pad/Pad.h"
#include "SIO/Pad/PadBase.h"
#include "SIO/Pad/PadDualshock2.h"
#include "BuildVersion.h"
#include "Host.h"
#include "Config.h"
#include "VMManager.h"
#include "R3000A.h"
#include "R5900.h"

#include <chrono>
#include <cstring>
#include <cstdio>
#include <string>
#include <vector>
#include <thread>
#include <atomic>
#include <mutex>
#include <condition_variable>
#include <sstream>
#include <type_traits>
#include <algorithm>
#include <cstdlib>
#include <functional>
#include <unordered_map>

// Forward declarations — these are PCSX2 globals
extern R5900DebugInterface r5900Debug;
extern R3000DebugInterface r3000Debug;

namespace DebugServer
{
	// ============================================================
	// Minimal JSON Builder
	// ============================================================
	class JsonBuilder
	{
	public:
		void startObject() { comma(); m_buf += '{'; m_needComma.push_back(false); }
		void endObject() { m_buf += '}'; m_needComma.pop_back(); if (!m_needComma.empty()) m_needComma.back() = true; }
		void startArray() { comma(); m_buf += '['; m_needComma.push_back(false); }
		void endArray() { m_buf += ']'; m_needComma.pop_back(); if (!m_needComma.empty()) m_needComma.back() = true; }

		void key(const char* k)
		{
			comma();
			m_buf += '"';
			escapeStr(k);
			m_buf += "\":";
			m_needComma.back() = false; // value follows
		}

		void valStr(const char* v) { comma(); m_buf += '"'; escapeStr(v); m_buf += '"'; m_needComma.back() = true; }
		void valStr(const std::string& v) { valStr(v.c_str()); }
		void valInt(int64_t v) { comma(); m_buf += std::to_string(v); m_needComma.back() = true; }
		void valUint(uint64_t v) { comma(); m_buf += std::to_string(v); m_needComma.back() = true; }
		void valBool(bool v) { comma(); m_buf += v ? "true" : "false"; m_needComma.back() = true; }
		void valNull() { comma(); m_buf += "null"; m_needComma.back() = true; }

		void valHex32(uint32_t v)
		{
			char buf[16];
			snprintf(buf, sizeof(buf), "0x%08x", v);
			comma();
			m_buf += '"';
			m_buf += buf;
			m_buf += '"';
			m_needComma.back() = true;
		}

		void valHex128(u128 v)
		{
			char buf[40];
			snprintf(buf, sizeof(buf), "%08x%08x%08x%08x",
				v._u32[3], v._u32[2], v._u32[1], v._u32[0]);
			comma();
			m_buf += '"';
			m_buf += buf;
			m_buf += '"';
			m_needComma.back() = true;
		}

		// Key-value shortcuts
		void kv(const char* k, const char* v) { key(k); valStr(v); }
		void kv(const char* k, const std::string& v) { key(k); valStr(v); }
		void kv(const char* k, int v) { key(k); valInt(static_cast<int64_t>(v)); }
		void kv(const char* k, unsigned int v) { key(k); valUint(static_cast<uint64_t>(v)); }
		void kv(const char* k, int64_t v) { key(k); valInt(v); }
		void kv(const char* k, uint64_t v) { key(k); valUint(v); }
		void kv(const char* k, bool v) { key(k); valBool(v); }

		std::string str() const { return m_buf; }
		void clear() { m_buf.clear(); m_needComma.clear(); }

	private:
		void comma()
		{
			if (!m_needComma.empty() && m_needComma.back())
				m_buf += ',';
		}
		void escapeStr(const char* s)
		{
			for (; *s; ++s)
			{
				switch (*s)
				{
					case '"': m_buf += "\\\""; break;
					case '\\': m_buf += "\\\\"; break;
					case '\n': m_buf += "\\n"; break;
					case '\r': m_buf += "\\r"; break;
					case '\t': m_buf += "\\t"; break;
					default: m_buf += *s; break;
				}
			}
		}

		std::string m_buf;
		std::vector<bool> m_needComma;
	};

	// ============================================================
	// Minimal JSON Parser (just enough for our commands)
	// ============================================================
	struct JsonValue
	{
		enum Type { NONE, STRING, NUMBER, BOOL, OBJECT };
		Type type = NONE;
		std::string strVal;
		int64_t numVal = 0;
		bool boolVal = false;
	};

	static std::unordered_map<std::string, JsonValue> parseJsonObject(const std::string& json)
	{
		std::unordered_map<std::string, JsonValue> result;
		size_t i = 0;
		// Skip to first '{'
		while (i < json.size() && json[i] != '{') i++;
		i++; // skip '{'

		while (i < json.size())
		{
			// Skip whitespace/commas
			while (i < json.size() && (json[i] == ' ' || json[i] == '\t' || json[i] == '\n' || json[i] == '\r' || json[i] == ','))
				i++;
			if (i >= json.size() || json[i] == '}') break;

			// Read key
			if (json[i] != '"') break;
			i++;
			std::string key;
			while (i < json.size() && json[i] != '"')
			{
				if (json[i] == '\\' && i + 1 < json.size()) { key += json[i + 1]; i += 2; }
				else { key += json[i]; i++; }
			}
			i++; // skip closing '"'

			// Skip colon
			while (i < json.size() && json[i] != ':') i++;
			i++;

			// Skip whitespace
			while (i < json.size() && (json[i] == ' ' || json[i] == '\t')) i++;

			JsonValue val;
			if (json[i] == '"')
			{
				// String value
				i++;
				std::string sv;
				while (i < json.size() && json[i] != '"')
				{
					if (json[i] == '\\' && i + 1 < json.size()) { sv += json[i + 1]; i += 2; }
					else { sv += json[i]; i++; }
				}
				i++; // skip closing '"'
				val.type = JsonValue::STRING;
				val.strVal = sv;
			}
			else if (json[i] == 't' || json[i] == 'f')
			{
				val.type = JsonValue::BOOL;
				val.boolVal = (json[i] == 't');
				while (i < json.size() && json[i] != ',' && json[i] != '}') i++;
			}
			else if (json[i] == '-' || (json[i] >= '0' && json[i] <= '9'))
			{
				std::string ns;
				bool isHex = false;
				if (json[i] == '0' && i + 1 < json.size() && (json[i + 1] == 'x' || json[i + 1] == 'X'))
				{
					isHex = true;
					i += 2;
				}
				while (i < json.size() && ((json[i] >= '0' && json[i] <= '9') ||
					   json[i] == '-' ||
					   (isHex && ((json[i] >= 'a' && json[i] <= 'f') || (json[i] >= 'A' && json[i] <= 'F')))))
				{
					ns += json[i]; i++;
				}
				val.type = JsonValue::NUMBER;
				if (isHex) val.numVal = (int64_t)strtoull(ns.c_str(), nullptr, 16);
				else val.numVal = strtoll(ns.c_str(), nullptr, 10);
			}
			else
			{
				// Skip unknown
				while (i < json.size() && json[i] != ',' && json[i] != '}') i++;
			}

			result[key] = val;
		}

		return result;
	}

	static std::string getStr(const std::unordered_map<std::string, JsonValue>& m, const char* key, const char* def = "")
	{
		auto it = m.find(key);
		if (it != m.end() && it->second.type == JsonValue::STRING) return it->second.strVal;
		return def;
	}

	static int64_t getNum(const std::unordered_map<std::string, JsonValue>& m, const char* key, int64_t def = 0)
	{
		auto it = m.find(key);
		if (it != m.end() && it->second.type == JsonValue::NUMBER) return it->second.numVal;
		// Also try parsing string as hex
		if (it != m.end() && it->second.type == JsonValue::STRING)
		{
			const auto& s = it->second.strVal;
			if (s.size() > 2 && s[0] == '0' && (s[1] == 'x' || s[1] == 'X'))
				return (int64_t)strtoull(s.c_str() + 2, nullptr, 16);
			return strtoll(s.c_str(), nullptr, 10);
		}
		return def;
	}

	static bool getBool(const std::unordered_map<std::string, JsonValue>& m, const char* key, bool def = false)
	{
		auto it = m.find(key);
		if (it != m.end() && it->second.type == JsonValue::BOOL) return it->second.boolVal;
		return def;
	}

	// ============================================================
	// Get DebugInterface by CPU name
	// ============================================================
	static DebugInterface* getCpu(const std::string& name)
	{
		if (name == "iop" || name == "r3000" || name == "IOP")
			return &r3000Debug;
		return &r5900Debug; // default to EE
	}

	static BreakPointCpu getBpCpu(const std::string& name)
	{
		if (name == "iop" || name == "r3000" || name == "IOP")
			return BREAKPOINT_IOP;
		return BREAKPOINT_EE;
	}

	// ============================================================
	// Pad Input Injection (pad_set / pad_press)
	// ============================================================
	// The server thread only mutates this state under s_padMutex and flips
	// s_padInjectActive. The actual pad writes happen on the CPU/EE thread in
	// OnVSync(), at the same layer InputRecording uses (SetRawPressureButton /
	// SetRawAnalogs on Pad::GetPad(port)) — i.e. above SIO2, so the game reads
	// injected input from the next pad poll exactly like real input.
	//
	// Button mask uses the standard PS2 libpad bit order:
	//   0x0001 SELECT  0x0002 L3      0x0004 R3      0x0008 START
	//   0x0010 UP      0x0020 RIGHT   0x0040 DOWN    0x0080 LEFT
	//   0x0100 L2      0x0200 R2      0x0400 L1      0x0800 R1
	//   0x1000 TRIANGLE 0x2000 CIRCLE 0x4000 CROSS   0x8000 SQUARE

	struct PadInjectState
	{
		int port = 0; // unified slot (0 = port 1)

		// Base hold (pad_set): applied until cleared.
		bool holdActive = false;
		u32 holdButtons = 0;
		u8 holdLx = 0x7f, holdLy = 0x7f, holdRx = 0x7f, holdRy = 0x7f;

		// Timed press (pad_press): OR'd on top of the base hold for N frames.
		bool pressActive = false;
		u32 pressButtons = 0;
		bool pressHasAnalogs = false;
		u8 pressLx = 0x7f, pressLy = 0x7f, pressRx = 0x7f, pressRy = 0x7f;
		int pressFramesRemaining = 0;

		u64 framesApplied = 0; // diagnostic: total vsyncs this state was applied
	};

	static std::mutex s_padMutex;
	static PadInjectState s_pad;
	// True while OnVSync has work to do (any hold/press active, or a final
	// release frame still pending). Checked lock-free on the hot path.
	static std::atomic<bool> s_padInjectActive{false};

	// Fork (0.11.0): holds for further pad slots, set by the AgentDebug command
	// step_ticks {pads} (v1 pad_set / pad_press keep their one slot and their
	// replies). One per slot, applied at every vsync start like the v1 hold;
	// a cleared one gets one release frame. While the v1 injection is active on
	// a slot, it owns that slot. Guarded by s_padMutex.
	struct SlotHold
	{
		bool active = false;
		u32 buttons = 0;
		u8 lx = 0x7f, ly = 0x7f, rx = 0x7f, ry = 0x7f;
	};
	static SlotHold s_slotHold[8];
	// Bit n: slot n has a hold, or its release frame is still to be applied.
	static std::atomic<u32> s_slotHoldMask{0};

	// pad_set's change of the hold (s_padMutex held). Fork: shared with SetPadHold().
	static void setPadHoldLocked(bool clear, int port, u32 buttons, u8 lx, u8 ly, u8 rx, u8 ry)
	{
		if (clear)
		{
			s_pad.holdActive = false;
			s_pad.pressActive = false;
			// Leave s_padInjectActive set — OnVSync applies one final
			// release frame (all buttons up, sticks neutral) and then
			// deactivates, returning control to host input.
		}
		else
		{
			// Fork (0.11.0): the v1 hold takes its slot over from a step_ticks {pads} hold.
			s_slotHold[port & 7] = SlotHold();
			s_slotHoldMask.fetch_and(~(1u << (port & 7)), std::memory_order_release);
			s_pad.port = port;
			s_pad.holdActive = true;
			s_pad.holdButtons = buttons & 0xFFFF;
			s_pad.holdLx = lx;
			s_pad.holdLy = ly;
			s_pad.holdRx = rx;
			s_pad.holdRy = ry;
			s_pad.framesApplied = 0;
		}
		s_padInjectActive.store(true, std::memory_order_release);
	}

	void SetPadHold(bool clear, int port, u32 buttons, u8 lx, u8 ly, u8 rx, u8 ry)
	{
		std::lock_guard<std::mutex> lock(s_padMutex);
		setPadHoldLocked(clear, port, buttons, lx, ly, rx, ry);
	}

	PadHold GetPadHold()
	{
		std::lock_guard<std::mutex> lock(s_padMutex);
		PadHold h;
		h.active = s_padInjectActive.load(std::memory_order_acquire);
		h.holding = s_pad.holdActive;
		h.port = s_pad.port;
		h.buttons = s_pad.holdButtons;
		h.lx = s_pad.holdLx;
		h.ly = s_pad.holdLy;
		h.rx = s_pad.holdRx;
		h.ry = s_pad.holdRy;
		return h;
	}

	// Fork (0.11.0): a hold on one pad slot (step_ticks {pads}). The slot the v1
	// hold is on keeps being the v1 hold (so pad_set, `pad` and `pads` agree about
	// it); any other slot gets a hold of its own.
	void SetPadHoldSlot(int slot, bool clear, u32 buttons, u8 lx, u8 ly, u8 rx, u8 ry)
	{
		slot &= 7;
		std::lock_guard<std::mutex> lock(s_padMutex);
		if (s_pad.port == slot && (s_pad.holdActive || s_pad.pressActive))
		{
			setPadHoldLocked(clear, slot, buttons, lx, ly, rx, ry);
			return;
		}
		SlotHold& h = s_slotHold[slot];
		if (clear)
		{
			if (!h.active)
				return; // nothing held: no release frame either
			h = SlotHold(); // the mask bit stays: OnVSync applies one release frame
		}
		else
		{
			h.active = true;
			h.buttons = buttons & 0xFFFF;
			h.lx = lx;
			h.ly = ly;
			h.rx = rx;
			h.ry = ry;
		}
		s_slotHoldMask.fetch_or(1u << slot, std::memory_order_release);
	}

	PadHold GetPadHoldSlot(int slot)
	{
		slot &= 7;
		std::lock_guard<std::mutex> lock(s_padMutex);
		PadHold h;
		h.port = slot;
		if (s_pad.port == slot && s_pad.holdActive)
		{
			h.active = s_padInjectActive.load(std::memory_order_acquire);
			h.holding = true;
			h.buttons = s_pad.holdButtons;
			h.lx = s_pad.holdLx;
			h.ly = s_pad.holdLy;
			h.rx = s_pad.holdRx;
			h.ry = s_pad.holdRy;
			return h;
		}
		const SlotHold& sh = s_slotHold[slot];
		h.active = (s_slotHoldMask.load(std::memory_order_acquire) >> slot) & 1;
		h.holding = sh.active;
		h.buttons = sh.buttons;
		h.lx = sh.lx;
		h.ly = sh.ly;
		h.rx = sh.rx;
		h.ry = sh.ry;
		return h;
	}

	u32 PadSlotHoldMask()
	{
		return s_slotHoldMask.load(std::memory_order_acquire);
	}

	// The v1 state, its active flag, then (0.11.0) the per-slot holds and their mask.
	static constexpr size_t PAD_SNAPSHOT_SIZE = sizeof(PadInjectState) + 1 + sizeof(SlotHold) * 8 + sizeof(u32);

	std::string SnapshotPadInject()
	{
		std::lock_guard<std::mutex> lock(s_padMutex);
		static_assert(std::is_trivially_copyable_v<PadInjectState>);
		static_assert(std::is_trivially_copyable_v<SlotHold>);
		std::string out(PAD_SNAPSHOT_SIZE, '\0');
		char* o = out.data();
		std::memcpy(o, &s_pad, sizeof(PadInjectState));
		o += sizeof(PadInjectState);
		*o++ = s_padInjectActive.load(std::memory_order_acquire) ? 1 : 0;
		std::memcpy(o, s_slotHold, sizeof(SlotHold) * 8);
		o += sizeof(SlotHold) * 8;
		const u32 mask = s_slotHoldMask.load(std::memory_order_acquire);
		std::memcpy(o, &mask, sizeof(mask));
		return out;
	}

	void RestorePadInject(const std::string& snap)
	{
		if (snap.size() != PAD_SNAPSHOT_SIZE)
			return;
		std::lock_guard<std::mutex> lock(s_padMutex);
		const char* i = snap.data();
		std::memcpy(&s_pad, i, sizeof(PadInjectState));
		i += sizeof(PadInjectState);
		s_padInjectActive.store(*i++ != 0, std::memory_order_release);
		std::memcpy(s_slotHold, i, sizeof(SlotHold) * 8);
		i += sizeof(SlotHold) * 8;
		u32 mask = 0;
		std::memcpy(&mask, i, sizeof(mask));
		s_slotHoldMask.store(mask, std::memory_order_release);
	}

	// Map libpad mask bit index (0..15) -> PadDualshock2 input index.
	static constexpr u32 s_maskBitToInput[16] = {
		PadDualshock2::Inputs::PAD_SELECT, // 0x0001
		PadDualshock2::Inputs::PAD_L3, // 0x0002
		PadDualshock2::Inputs::PAD_R3, // 0x0004
		PadDualshock2::Inputs::PAD_START, // 0x0008
		PadDualshock2::Inputs::PAD_UP, // 0x0010
		PadDualshock2::Inputs::PAD_RIGHT, // 0x0020
		PadDualshock2::Inputs::PAD_DOWN, // 0x0040
		PadDualshock2::Inputs::PAD_LEFT, // 0x0080
		PadDualshock2::Inputs::PAD_L2, // 0x0100
		PadDualshock2::Inputs::PAD_R2, // 0x0200
		PadDualshock2::Inputs::PAD_L1, // 0x0400
		PadDualshock2::Inputs::PAD_R1, // 0x0800
		PadDualshock2::Inputs::PAD_TRIANGLE, // 0x1000
		PadDualshock2::Inputs::PAD_CIRCLE, // 0x2000
		PadDualshock2::Inputs::PAD_CROSS, // 0x4000
		PadDualshock2::Inputs::PAD_SQUARE, // 0x8000
	};

	// CPU thread only. Writes a full controller state (all 16 digital buttons +
	// both sticks) so injected frames are deterministic regardless of host input.
	static void applyPadState(PadBase* pad, u32 mask, u8 lx, u8 ly, u8 rx, u8 ry)
	{
		for (int bit = 0; bit < 16; bit++)
		{
			const bool pressed = (mask >> bit) & 1;
			pad->SetRawPressureButton(s_maskBitToInput[bit], std::make_tuple(pressed, pressed ? u8(0xFF) : u8(0)));
		}
		pad->SetRawAnalogs(std::make_tuple(lx, ly), std::make_tuple(rx, ry));
	}

	// ============================================================
	// Polled Watchpoints (watch_change) — substitute for recompiler
	// breakpoints that don't fire on the arm64 recompiler.
	// ============================================================

	struct Watch
	{
		int id = 0;
		std::string cpuName = "ee";
		u32 address = 0;
		int size = 4; // 1 | 2 | 4
		int intervalMs = 5;
		std::string description;

		bool armed = false; // first read taken
		u64 lastValue = 0;
		std::chrono::steady_clock::time_point nextPoll;

		// Last detected change
		bool triggered = false;
		u64 oldValue = 0;
		u64 newValue = 0;
		u64 cycleAtChange = 0;
		u64 changeCount = 0;
	};

	static std::mutex s_watchMutex;
	static std::vector<Watch> s_watches;
	static int s_nextWatchId = 1;
	static std::atomic<bool> s_watchThreadRunning{false};
	static constexpr size_t MAX_WATCHES = 64;

	static u64 readWatchValue(DebugInterface* cpu, u32 addr, int size, bool* valid)
	{
		switch (size)
		{
			case 1: return cpu->Read8(addr, valid);
			case 2: return cpu->Read16(addr, valid);
			default: return cpu->Read32(addr, valid);
		}
	}

	static void watchThreadLoop();

	static void ensureWatchThread()
	{
		bool expected = false;
		if (s_watchThreadRunning.compare_exchange_strong(expected, true))
			std::thread(watchThreadLoop).detach();
	}

	// ============================================================
	// Fork additions: VM gating, version and capabilities
	// ============================================================

	// The v1 command list, exactly as v2.6.3 reports it in available_commands.
	static const char* const s_v1Commands[] = {
		"status", "read_registers", "write_register", "set_pc",
		"read_memory", "write_memory", "read_string",
		"disassemble", "evaluate",
		"set_breakpoint", "remove_breakpoint", "list_breakpoints",
		"set_memcheck", "remove_memcheck", "list_memchecks",
		"pause", "resume", "step", "step_over",
		"get_threads", "get_modules",
		"is_valid_address", "clear_breakpoints",
		"pad_set", "pad_press",
		"watch_change", "watch_list", "watch_clear"
	};

	// Commands added by this fork. They never change a v1 reply.
	static const char* const s_forkCommands[] = {
		"version", "capabilities"
	};

	static std::atomic<int> s_port{0};

	// Fork: run fn on the emulator's CPU thread and wait for it. The CPU thread
	// services this queue only between executions: at once while paused, at the
	// next vsync-start pump while running (no guest code runs during it). The
	// breakpoint/memcheck lists are read by the recompiled code and by the
	// interpreter on that thread, and CBreakPoints::Update() resets the
	// recompilers, so every mutation (and every list read) goes through here.
	// v2.6.3 ran them on the client thread; on this base that crashed the
	// emulator (remove_memcheck while dynarecMemcheck indexed the list).
	static void onCpuThread(const std::function<void()>& fn)
	{
		Host::RunOnCPUThread(fn, true);
	}

	static bool commandNeedsVM(const std::string& cmd)
	{
		static const char* const needsVM[] = {
			"read_registers", "write_register", "set_pc",
			"read_memory", "write_memory", "read_string",
			"disassemble", "evaluate",
			"pause", "resume", "step", "step_over",
			"get_threads", "get_modules", "get_backtrace",
		};
		for (const char* c : needsVM)
		{
			if (cmd == c)
				return true;
		}
		return false;
	}

	static const char* hostArch()
	{
#if defined(_M_X86)
		return "x86_64";
#elif defined(_M_ARM64)
		return "arm64";
#else
		return "unknown";
#endif
	}

	static const char* buildType()
	{
#if defined(PCSX2_DEBUG)
		return "Debug";
#elif defined(PCSX2_DEVBUILD)
		return "Devel";
#else
		return "Release";
#endif
	}

	// Which implementation runs each processor right now ("recompiler" or
	// "interpreter"). Reflects the live VM when one exists, else the settings.
	static const char* eeBackend()
	{
#if defined(_M_X86)
		if (VMManager::HasValidVM())
			return (Cpu == &recCpu) ? "recompiler" : "interpreter";
		return EmuConfig.Cpu.Recompiler.EnableEE ? "recompiler" : "interpreter";
#else
		return "interpreter";
#endif
	}

	static const char* iopBackend()
	{
#if defined(_M_X86)
		if (VMManager::HasValidVM())
			return (psxCpu == &psxRec) ? "recompiler" : "interpreter";
		return EmuConfig.Cpu.Recompiler.EnableIOP ? "recompiler" : "interpreter";
#else
		return "interpreter";
#endif
	}

	static const char* vuBackend(bool vu1)
	{
#if defined(_M_X86)
		const bool rec = vu1 ? EmuConfig.Cpu.Recompiler.EnableVU1 : EmuConfig.Cpu.Recompiler.EnableVU0;
		return rec ? "recompiler" : "interpreter";
#else
		(void)vu1;
		return "interpreter";
#endif
	}

	// Breakpoints and memchecks fire in the x86 recompilers (which compile the
	// checks in), but the interpreters only check them in Debug/Devel builds
	// (execI in Interpreter.cpp / R3000AInterpreter.cpp is #if PCSX2_DEVBUILD).
	static bool breakpointsEffective(const char* backend)
	{
#if defined(PCSX2_DEVBUILD) || defined(PCSX2_DEBUG)
		(void)backend;
		return true;
#else
		return std::strcmp(backend, "recompiler") == 0;
#endif
	}

	static void writeVersionFields(JsonBuilder& j)
	{
		j.kv("server", SERVER_NAME);
		j.kv("server_version", SERVER_VERSION);
		j.kv("protocol", PROTOCOL_VERSION);
		j.kv("pcsx2_tag", BuildVersion::GitTag);
		j.kv("pcsx2_rev", BuildVersion::GitRev);
		j.kv("pcsx2_hash", BuildVersion::GitHash);
		j.kv("pcsx2_date", BuildVersion::GitDate);
		j.kv("arch", hostArch());
		j.kv("build_type", buildType());
	}

	static void writeVersion(JsonBuilder& j)
	{
		j.startObject();
		j.kv("ok", true);
		writeVersionFields(j);
		j.endObject();
	}

	static void writeCapabilities(JsonBuilder& j)
	{
		const char* ee = eeBackend();
		const char* iop = iopBackend();

		j.startObject();
		j.kv("ok", true);
		writeVersionFields(j);
		j.kv("port", s_port.load());
		j.kv("vm", VMManager::HasValidVM());

		size_t nAgent = 0;
		const char* const* agent = AgentDebug::AgentCommandNames(&nAgent);

		j.key("commands"); j.startArray();
		for (const char* c : s_v1Commands) j.valStr(c);
		j.valStr("get_backtrace"); // v1, but missing from the v1 available_commands list
		for (const char* c : s_forkCommands) j.valStr(c);
		for (size_t i = 0; i < nAgent; i++) j.valStr(agent[i]);
		j.endArray();

		j.key("v1_commands"); j.startArray();
		for (const char* c : s_v1Commands) j.valStr(c);
		j.valStr("get_backtrace");
		j.endArray();

		j.key("fork_commands"); j.startArray();
		for (const char* c : s_forkCommands) j.valStr(c);
		for (size_t i = 0; i < nAgent; i++) j.valStr(agent[i]);
		j.endArray();

		j.key("cpu"); j.startObject();
		j.kv("ee", ee);
		j.kv("iop", iop);
		j.kv("vu0", vuBackend(false));
		j.kv("vu1", vuBackend(true));
		j.kv("mtvu", (bool)THREAD_VU1);
		j.endObject();

		j.key("features"); j.startObject();
		j.kv("ee_breakpoints", breakpointsEffective(ee));
		j.kv("iop_breakpoints", breakpointsEffective(iop));
		j.kv("memcheck_log", true); // set_memcheck action "log" counts + logs without halting
		j.kv("pad_inject", true);
		j.kv("watch_change", true);
		j.kv("cycles_bits", 32); // status.cycles = low 32 bits of the EE cycle counter
		j.kv("protocol_v2", true); // AgentDebug commands (run, capture_*, state_*, ...): see agent/docs/API.md
		j.kv("probes", breakpointsEffective(ee));
		j.kv("frame_store", true);
		j.kv("audio_tap", true);
		j.endObject();

		j.key("pine"); j.startObject();
		j.kv("enabled", (bool)EmuConfig.EnablePINE);
		j.kv("slot", EmuConfig.PINESlot);
		j.endObject();

		j.endObject();
	}

	// ============================================================
	// Command Handlers
	// ============================================================

	static std::string handleCommand(const std::string& jsonLine, std::string* blob)
	{
		auto params = parseJsonObject(jsonLine);
		std::string cmd = getStr(params, "cmd");
		AgentDebug::NoteClientActivity();

		// Fork: AgentDebug (protocol v2) commands use a full JSON parser (nested
		// arrays/objects, bare hex numbers). v1 commands below are unchanged.
		if (AgentDebug::IsAgentCommand(cmd))
			return AgentDebug::HandleCommand(cmd, jsonLine, blob);
		std::string cpuName = getStr(params, "cpu", "ee");
		DebugInterface* cpu = getCpu(cpuName);

		JsonBuilder j;

		// Fork: commands that read or change guest state need a VM. v2.6.3 read
		// stale or unmapped state here; the reply below is new and only appears
		// while no VM exists (status, breakpoints, pad and watch commands work
		// without one, as before).
		if (commandNeedsVM(cmd) && !VMManager::HasValidVM())
		{
			j.startObject();
			j.kv("ok", false);
			j.kv("error", "no VM");
			j.endObject();
			return j.str();
		}

		// ----- VERSION (fork addition) -----
		if (cmd == "version")
		{
			writeVersion(j);
		}
		// ----- CAPABILITIES (fork addition) -----
		else if (cmd == "capabilities")
		{
			writeCapabilities(j);
		}
		// ----- STATUS -----
		else if (cmd == "status")
		{
			j.startObject();
			j.kv("ok", true);
			j.key("data"); j.startObject();
			j.kv("alive", cpu->isAlive());
			j.kv("paused", cpu->isCpuPaused());
			j.key("pc"); j.valHex32(cpu->getPC());
			j.kv("cycles", (int64_t)cpu->getCycles());
			j.endObject();
			j.endObject();
		}
		// ----- READ REGISTERS (ALL) -----
		else if (cmd == "read_registers")
		{
			int cat = (int)getNum(params, "category", -1);
			j.startObject();
			j.kv("ok", true);
			j.key("data"); j.startObject();

			int catStart = (cat >= 0) ? cat : 0;
			int catEnd = (cat >= 0) ? cat + 1 : cpu->getRegisterCategoryCount();

			for (int c = catStart; c < catEnd; c++)
			{
				j.key(cpu->getRegisterCategoryName(c));
				j.startObject();
				j.kv("size", cpu->getRegisterSize(c));
				j.kv("count", cpu->getRegisterCount(c));
				j.key("regs"); j.startArray();
				for (int r = 0; r < cpu->getRegisterCount(c); r++)
				{
					j.startObject();
					j.kv("name", cpu->getRegisterName(c, r));
					j.key("value"); j.valHex128(cpu->getRegister(c, r));
					j.kv("display", cpu->getRegisterString(c, r));
					j.endObject();
				}
				j.endArray();
				j.endObject();
			}

			j.key("pc"); j.valHex32(cpu->getPC());
			j.key("hi"); j.valHex128(cpu->getHI());
			j.key("lo"); j.valHex128(cpu->getLO());
			j.endObject();
			j.endObject();
		}
		// ----- WRITE REGISTER -----
		else if (cmd == "write_register")
		{
			int cat = (int)getNum(params, "category", 0);
			int num = (int)getNum(params, "index", 0);
			// Value can be a hex string or number
			std::string valStr = getStr(params, "value", "0");
			u128 newVal = {};
			// Parse hex string (up to 128-bit)
			if (valStr.size() > 2 && valStr[0] == '0' && (valStr[1] == 'x' || valStr[1] == 'X'))
				valStr = valStr.substr(2);
			// Pad to 32 hex chars (128 bits)
			while (valStr.size() < 32) valStr = "0" + valStr;
			for (int i = 0; i < 4; i++)
			{
				std::string part = valStr.substr(24 - i * 8, 8);
				newVal._u32[i] = (uint32_t)strtoul(part.c_str(), nullptr, 16);
			}
			cpu->setRegister(cat, num, newVal);
			AgentDebug::NoteExternalMutation("write_register");

			j.startObject();
			j.kv("ok", true);
			j.endObject();
		}
		// ----- SET PC -----
		else if (cmd == "set_pc")
		{
			u32 pc = (u32)getNum(params, "value", 0);
			cpu->setPc(pc);
			AgentDebug::NoteExternalMutation("set_pc");
			j.startObject();
			j.kv("ok", true);
			j.key("pc"); j.valHex32(pc);
			j.endObject();
		}
		// ----- READ MEMORY -----
		else if (cmd == "read_memory")
		{
			u32 addr = (u32)getNum(params, "address", 0);
			int len = (int)getNum(params, "length", 256);
			if (len > 65536) len = 65536;

			j.startObject();
			j.kv("ok", true);
			j.key("address"); j.valHex32(addr);
			j.kv("length", (int64_t)len);

			// Hex string output
			j.key("hex");
			std::string hexStr;
			hexStr.reserve(len * 2);
			for (int i = 0; i < len; i++)
			{
				bool valid = true;
				u32 byte = cpu->Read8(addr + i, &valid);
				if (!valid) byte = 0;
				char hb[4];
				snprintf(hb, sizeof(hb), "%02x", byte & 0xFF);
				hexStr += hb;
			}
			j.valStr(hexStr);
			j.endObject();
		}
		// ----- WRITE MEMORY -----
		else if (cmd == "write_memory")
		{
			u32 addr = (u32)getNum(params, "address", 0);
			std::string hexData = getStr(params, "data", "");
			std::vector<u8> bytes;
			bytes.reserve(hexData.size() / 2);
			for (size_t i = 0; i + 1 < hexData.size(); i += 2)
				bytes.push_back((u8)strtoul(hexData.substr(i, 2).c_str(), nullptr, 16));

			// Fork: guest RAM pages that hold recompiled code are write-protected so the
			// recompiler notices self-modifying code. The fault that unprotects them is
			// only handled on emulator threads; a write from this client thread crashed
			// the emulator (SIGBUS in vtlb_memSafeWriteBytes). So the writes run on the
			// CPU thread, like the Qt memory view's: at once while paused, at the next
			// vsync while running. Reply bytes are unchanged (v1 counts every byte).
			Host::RunOnCPUThread([cpu, addr, bytes = std::move(bytes)]() {
				if (!VMManager::HasValidVM())
					return;
				for (size_t i = 0; i < bytes.size(); i++)
					cpu->Write8(addr + static_cast<u32>(i), bytes[i]);
			}, true);
			AgentDebug::NoteExternalMutation("write_memory");
			const int written = static_cast<int>(hexData.size() / 2);
			j.startObject();
			j.kv("ok", true);
			j.kv("written", (int64_t)written);
			j.endObject();
		}
		// ----- DISASSEMBLE -----
		else if (cmd == "disassemble")
		{
			u32 addr = (u32)getNum(params, "address", 0);
			int count = (int)getNum(params, "count", 20);
			bool simplify = getBool(params, "simplify", true);
			if (count > 500) count = 500;

			j.startObject();
			j.kv("ok", true);
			j.key("instructions"); j.startArray();
			for (int i = 0; i < count; i++)
			{
				u32 pc = addr + i * 4;
				if (!cpu->isValidAddress(pc)) break;

				bool valid = true;
				u32 opcode = cpu->Read32(pc, &valid);

				j.startObject();
				j.key("address"); j.valHex32(pc);
				j.key("opcode"); j.valHex32(opcode);
				j.kv("disasm", cpu->disasm(pc, simplify));
				j.endObject();
			}
			j.endArray();
			j.endObject();
		}
		// ----- EVALUATE EXPRESSION -----
		else if (cmd == "evaluate")
		{
			std::string expr = getStr(params, "expression", "0");
			u64 result = 0;
			std::string error;
			bool ok = cpu->evaluateExpression(expr.c_str(), result, error);

			j.startObject();
			j.kv("ok", ok);
			if (ok)
			{
				j.key("result"); j.valUint(result);
				char hexBuf[20];
				snprintf(hexBuf, sizeof(hexBuf), "0x%llx", (unsigned long long)result);
				j.kv("hex", hexBuf);
			}
			else
			{
				j.kv("error", error);
			}
			j.endObject();
		}
		// ----- SET BREAKPOINT -----
		else if (cmd == "set_breakpoint")
		{
			u32 addr = (u32)getNum(params, "address", 0);
			bool temp = getBool(params, "temporary", false);
			bool enabled = getBool(params, "enabled", true);
			std::string condExpr = getStr(params, "condition", "");
			std::string desc = getStr(params, "description", "");
			auto bpCpu = getBpCpu(cpuName);

			onCpuThread([&]() {
				CBreakPoints::AddBreakPoint(bpCpu, addr, temp, enabled);

				if (!desc.empty())
					CBreakPoints::ChangeBreakPointDescription(bpCpu, addr, desc);

				if (!condExpr.empty())
				{
					BreakPointCond cond;
					cond.debug = cpu;
					cond.expressionString = condExpr;
					std::string error;
					if (cpu->initExpression(condExpr.c_str(), cond.expression, error))
					{
						CBreakPoints::ChangeBreakPointAddCond(bpCpu, addr, cond);
					}
				}
			});

			j.startObject();
			j.kv("ok", true);
			j.key("address"); j.valHex32(addr);
			j.endObject();
		}
		// ----- REMOVE BREAKPOINT -----
		else if (cmd == "remove_breakpoint")
		{
			u32 addr = (u32)getNum(params, "address", 0);
			const auto bpCpu = getBpCpu(cpuName);
			onCpuThread([&]() { CBreakPoints::RemoveBreakPoint(bpCpu, addr); });
			j.startObject();
			j.kv("ok", true);
			j.endObject();
		}
		// ----- SET MEMCHECK (WATCHPOINT) -----
		else if (cmd == "set_memcheck")
		{
			u32 start = (u32)getNum(params, "address", 0);
			u32 end = (u32)getNum(params, "end", start + 4);
			std::string typeStr = getStr(params, "type", "write");
			std::string actionStr = getStr(params, "action", "break");
			std::string desc = getStr(params, "description", "");
			std::string condExpr = getStr(params, "condition", "");

			MemCheckCondition cond = MEMCHECK_WRITE;
			if (typeStr == "read") cond = MEMCHECK_READ;
			else if (typeStr == "readwrite" || typeStr == "access") cond = MEMCHECK_READWRITE;
			else if (typeStr == "onchange") cond = (MemCheckCondition)(MEMCHECK_WRITE | MEMCHECK_WRITE_ONCHANGE);

			// v2.6.3 had MEMCHECK_LOG, which the x86 recompiler never called (it only
			// emits a call for checks with the BREAK bit), so "log" did nothing there.
			// Upstream replaced it with instrumentation ("log when hit") plus
			// continue-on-hit; "log" now counts and logs every hit without halting.
			MemCheckResult result = MEMCHECK_BREAK;
			bool logHits = false;
			bool continueOnHit = false;
			if (actionStr == "log") { logHits = true; continueOnHit = true; }
			else if (actionStr == "both") { result = MEMCHECK_BOTH; logHits = true; }

			auto bpCpu = getBpCpu(cpuName);
			onCpuThread([&]() {
				CBreakPoints::AddMemCheck(bpCpu, start, end, cond, result);
				if (logHits)
					CBreakPoints::ChangeMemCheckInstrumentation(bpCpu, start, end, true, std::string(), continueOnHit);

				if (!desc.empty())
					CBreakPoints::ChangeMemCheckDescription(bpCpu, start, end, desc);

				if (!condExpr.empty())
				{
					BreakPointCond bpCond;
					bpCond.debug = cpu;
					bpCond.expressionString = condExpr;
					std::string error;
					if (cpu->initExpression(condExpr.c_str(), bpCond.expression, error))
						CBreakPoints::ChangeMemCheckAddCond(bpCpu, start, end, bpCond);
				}
			});

			j.startObject();
			j.kv("ok", true);
			j.key("start"); j.valHex32(start);
			j.key("end"); j.valHex32(end);
			j.endObject();
		}
		// ----- REMOVE MEMCHECK -----
		else if (cmd == "remove_memcheck")
		{
			u32 start = (u32)getNum(params, "address", 0);
			u32 end = (u32)getNum(params, "end", start + 4);
			const auto bpCpu = getBpCpu(cpuName);
			onCpuThread([&]() { CBreakPoints::RemoveMemCheck(bpCpu, start, end); });
			j.startObject();
			j.kv("ok", true);
			j.endObject();
		}
		// ----- LIST BREAKPOINTS -----
		else if (cmd == "list_breakpoints")
		{
			const auto bpCpu = getBpCpu(cpuName);
			std::vector<BreakPoint> bps;
			onCpuThread([&]() { bps = CBreakPoints::GetBreakpoints(bpCpu, true); });
			j.startObject();
			j.kv("ok", true);
			j.key("breakpoints"); j.startArray();
			for (const auto& bp : bps)
			{
				j.startObject();
				j.key("address"); j.valHex32(bp.addr);
				j.kv("enabled", bp.enabled);
				j.kv("temporary", bp.temporary);
				j.kv("stepping", bp.stepping);
				j.kv("has_condition", bp.hasCond);
				if (bp.hasCond)
					j.kv("condition", bp.cond.expressionString);
				if (!bp.description.empty())
					j.kv("description", bp.description);
				j.endObject();
			}
			j.endArray();
			j.endObject();
		}
		// ----- LIST MEMCHECKS -----
		else if (cmd == "list_memchecks")
		{
			const auto bpCpu = getBpCpu(cpuName);
			std::vector<MemCheck> mcs;
			onCpuThread([&]() { mcs = CBreakPoints::GetMemChecks(bpCpu); });
			j.startObject();
			j.kv("ok", true);
			j.key("memchecks"); j.startArray();
			for (const auto& mc : mcs)
			{
				j.startObject();
				j.key("start"); j.valHex32(mc.start);
				j.key("end"); j.valHex32(mc.end);
				j.kv("hits", (int64_t)mc.totalHits); // v2.6.3 numHits; monotonic
				j.key("last_pc"); j.valHex32(mc.lastPC);
				j.key("last_addr"); j.valHex32(mc.lastAddr);
				if (!mc.description.empty())
					j.kv("description", mc.description);
				j.endObject();
			}
			j.endArray();
			j.endObject();
		}
		// ----- PAUSE -----
		else if (cmd == "pause")
		{
			// Fork: the pause is requested on the CPU thread (serviced by the
			// vsync-start pump, after which VSyncStart exits execution) and a second
			// no-op is serviced only once the thread has parked in the paused loop.
			// So the pause has landed when this returns and the reported pc is the
			// halted pc. (On this base VMManager::SetState(Paused) called from a
			// client thread flipped status.paused at once while guest code still
			// ran to the next vsync.)
			onCpuThread([cpu]() { cpu->pauseCpu(); });
			onCpuThread([]() {});
			j.startObject();
			j.kv("ok", true);
			j.key("pc"); j.valHex32(cpu->getPC());
			j.endObject();
		}
		// ----- RESUME -----
		else if (cmd == "resume")
		{
			// Skip current BP if we're sitting on one (matches PCSX2 GUI behavior)
			const auto bpCpu = getBpCpu(cpuName);
			onCpuThread([&]() {
				CBreakPoints::SetSkipFirst(bpCpu, cpu->getPC());
				cpu->resumeCpu();
			});
			j.startObject();
			j.kv("ok", true);
			j.endObject();
		}
		// ----- STEP -----
		else if (cmd == "step")
		{
			u32 pc = cpu->getPC();

			// Skip current BP if we're sitting on one (matches PCSX2 GUI behavior)
			const auto bpCpu = getBpCpu(cpuName);
			u32 nextPc = pc + 4;
			onCpuThread([&]() {
				CBreakPoints::SetSkipFirst(bpCpu, pc);
				CBreakPoints::AddBreakPoint(bpCpu, nextPc, true, true, true);
				cpu->resumeCpu();
			});

			// Wait for it to hit (with timeout)
			int timeout = 5000; // ms
			while (!cpu->isCpuPaused() && timeout > 0)
			{
				std::this_thread::sleep_for(std::chrono::milliseconds(1));
				timeout--;
			}

			u32 newPc = cpu->getPC();
			bool inBios = (newPc < 0x00100000) || (newPc >= 0x80000000 && newPc < 0x80100000);

			j.startObject();
			j.kv("ok", true);
			j.key("old_pc"); j.valHex32(pc);
			j.key("new_pc"); j.valHex32(newPc);
			j.kv("disasm", cpu->disasm(newPc, true));
			j.kv("in_bios", inBios);

			bool valid = true;
			u32 opcode = cpu->Read32(newPc, &valid);
			j.key("opcode"); j.valHex32(opcode);
			j.endObject();
		}
		// ----- STEP OVER -----
		else if (cmd == "step_over")
		{
			u32 pc = cpu->getPC();

			const auto bpCpu = getBpCpu(cpuName);

			bool valid = true;
			u32 opcode = cpu->Read32(pc, &valid);
			u32 op = (opcode >> 26) & 63;

			u32 bpAddr = pc + 8; // default: skip instruction + delay slot
			if (op == 3 || // JAL
				(op == 0 && (opcode & 63) == 9)) // JALR
			{
				bpAddr = pc + 8;
			}
			else
			{
				bpAddr = pc + 4;
			}

			onCpuThread([&]() {
				// Skip current BP if we're sitting on one (matches PCSX2 GUI behavior)
				CBreakPoints::SetSkipFirst(bpCpu, pc);
				CBreakPoints::AddBreakPoint(bpCpu, bpAddr, true, true, true);
				cpu->resumeCpu();
			});

			int timeout = 10000;
			while (!cpu->isCpuPaused() && timeout > 0)
			{
				std::this_thread::sleep_for(std::chrono::milliseconds(1));
				timeout--;
			}

			u32 newPc = cpu->getPC();
			bool inBios = (newPc < 0x00100000) || (newPc >= 0x80000000 && newPc < 0x80100000);

			j.startObject();
			j.kv("ok", true);
			j.key("old_pc"); j.valHex32(pc);
			j.key("new_pc"); j.valHex32(newPc);
			j.kv("disasm", cpu->disasm(newPc, true));
			j.kv("in_bios", inBios);
			j.endObject();
		}
		// ----- GET THREADS -----
		else if (cmd == "get_threads")
		{
			auto threads = cpu->GetThreadList();
			j.startObject();
			j.kv("ok", true);
			j.key("threads"); j.startArray();
			for (const auto& t : threads)
			{
				j.startObject();
				j.kv("id", (int64_t)t->TID());
				j.key("pc"); j.valHex32(t->PC());
				j.kv("status", (int64_t)(int)t->Status());
				j.kv("wait_type", (int64_t)(int)t->Wait());
				j.endObject();
			}
			j.endArray();
			j.endObject();
		}
		// ----- GET MODULES (IOP only) -----
		else if (cmd == "get_modules")
		{
			auto mods = cpu->GetModuleList();
			j.startObject();
			j.kv("ok", true);
			j.key("modules"); j.startArray();
			for (const auto& m : mods)
			{
				j.startObject();
				j.kv("name", m.name);
				j.kv("version", (int64_t)m.version);
				j.endObject();
			}
			j.endArray();
			j.endObject();
		}
		// ----- GET BACKTRACE -----
		else if (cmd == "get_backtrace")
		{
			int maxFrames = (int)getNum(params, "max_frames", 32);
			if (maxFrames > 128) maxFrames = 128;

			u32 pc = cpu->getPC();
			u32 ra = cpu->getRegister(0, 31); // $ra
			u32 sp = cpu->getRegister(0, 29); // $sp

			// Find the running thread to get entry point and stack top
			u32 threadEntry = 0;
			auto threads = cpu->GetThreadList();
			for (const auto& t : threads)
			{
				if (t->Status() == ThreadStatus::THS_RUN)
				{
					threadEntry = t->EntryPoint();
					break;
				}
			}

			auto frames = MipsStackWalk::Walk(cpu, pc, ra, sp, threadEntry);

			j.startObject();
			j.kv("ok", true);
			j.kv("frame_count", (int64_t)(std::min)((int)frames.size(), maxFrames));
			j.key("frames"); j.startArray();
			int count = 0;
			for (const auto& f : frames)
			{
				if (count >= maxFrames) break;
				j.startObject();
				j.key("entry"); j.valHex32(f.entry);
				j.key("pc"); j.valHex32(f.pc);
				j.key("sp"); j.valHex32(f.sp);
				j.kv("stack_size", (int64_t)f.stackSize);
				j.kv("disasm", cpu->disasm(f.pc, true));
				j.endObject();
				count++;
			}
			j.endArray();
			j.endObject();
		}
		// ----- IS VALID ADDRESS -----
		else if (cmd == "is_valid_address")
		{
			u32 addr = (u32)getNum(params, "address", 0);
			j.startObject();
			j.kv("ok", true);
			j.kv("valid", cpu->isValidAddress(addr));
			j.endObject();
		}
		// ----- READ STRING -----
		else if (cmd == "read_string")
		{
			u32 addr = (u32)getNum(params, "address", 0);
			int maxLen = (int)getNum(params, "max_length", 256);
			if (maxLen > 4096) maxLen = 4096;

			std::string str;
			for (int i = 0; i < maxLen; i++)
			{
				bool valid = true;
				u32 byte = cpu->Read8(addr + i, &valid);
				if (!valid || byte == 0) break;
				str += (char)byte;
			}

			j.startObject();
			j.kv("ok", true);
			j.kv("string", str);
			j.kv("length", (int64_t)str.size());
			j.endObject();
		}
		// ----- CLEAR ALL BREAKPOINTS -----
		else if (cmd == "clear_breakpoints")
		{
			onCpuThread([]() {
				CBreakPoints::ClearAllBreakPoints();
				CBreakPoints::ClearAllMemChecks();
			});
			j.startObject();
			j.kv("ok", true);
			j.endObject();
		}
		// ----- PAD SET (hold until cleared) -----
		else if (cmd == "pad_set")
		{
			const bool clear = getBool(params, "clear", false);
			const int port = (int)getNum(params, "port", 0);

			std::lock_guard<std::mutex> lock(s_padMutex);
			setPadHoldLocked(clear, port, (u32)getNum(params, "buttons", 0),
				(u8)getNum(params, "lx", 0x7f), (u8)getNum(params, "ly", 0x7f),
				(u8)getNum(params, "rx", 0x7f), (u8)getNum(params, "ry", 0x7f));

			j.startObject();
			j.kv("ok", true);
			j.kv("holding", !clear);
			if (!clear)
			{
				j.key("buttons"); j.valHex32(s_pad.holdButtons);
				j.kv("lx", (int64_t)s_pad.holdLx);
				j.kv("ly", (int64_t)s_pad.holdLy);
				j.kv("rx", (int64_t)s_pad.holdRx);
				j.kv("ry", (int64_t)s_pad.holdRy);
			}
			j.kv("note", "applied on next vsync; VM must be running");
			j.endObject();
		}
		// ----- PAD PRESS (hold N frames, then release) -----
		else if (cmd == "pad_press")
		{
			const u32 buttons = (u32)getNum(params, "buttons", 0) & 0xFFFF;
			int frames = (int)getNum(params, "frames", 12);
			if (frames < 1) frames = 1;
			if (frames > 3600) frames = 3600;
			const int port = (int)getNum(params, "port", 0);

			{
				std::lock_guard<std::mutex> lock(s_padMutex);
				s_pad.port = port;
				s_pad.pressActive = true;
				s_pad.pressButtons = buttons;
				s_pad.pressFramesRemaining = frames;
				s_pad.pressHasAnalogs =
					params.count("lx") || params.count("ly") || params.count("rx") || params.count("ry");
				s_pad.pressLx = (u8)getNum(params, "lx", 0x7f);
				s_pad.pressLy = (u8)getNum(params, "ly", 0x7f);
				s_pad.pressRx = (u8)getNum(params, "rx", 0x7f);
				s_pad.pressRy = (u8)getNum(params, "ry", 0x7f);
				s_padInjectActive.store(true, std::memory_order_release);
			}

			j.startObject();
			j.kv("ok", true);
			j.key("buttons"); j.valHex32(buttons);
			j.kv("frames", (int64_t)frames);
			j.kv("note", "press is applied over the next N vsyncs, then released; VM must be running");
			j.endObject();
		}
		// ----- WATCH CHANGE (server-side polled watchpoint) -----
		else if (cmd == "watch_change")
		{
			u32 addr = (u32)getNum(params, "address", 0);
			int size = (int)getNum(params, "size", 4);
			if (size != 1 && size != 2 && size != 4) size = 4;
			int intervalMs = (int)getNum(params, "interval_ms", 5);
			if (intervalMs < 1) intervalMs = 1;
			if (intervalMs > 1000) intervalMs = 1000;
			std::string desc = getStr(params, "description", "");

			bool added = false;
			int id = 0;
			{
				std::lock_guard<std::mutex> lock(s_watchMutex);
				if (s_watches.size() < MAX_WATCHES)
				{
					Watch w;
					w.id = s_nextWatchId++;
					w.cpuName = cpuName;
					w.address = addr;
					w.size = size;
					w.intervalMs = intervalMs;
					w.description = desc;
					w.nextPoll = std::chrono::steady_clock::now();
					s_watches.push_back(std::move(w));
					id = s_watches.back().id;
					added = true;
				}
			}

			if (added)
				ensureWatchThread();

			j.startObject();
			j.kv("ok", added);
			if (added)
			{
				j.kv("id", (int64_t)id);
				j.key("address"); j.valHex32(addr);
				j.kv("size", (int64_t)size);
				j.kv("interval_ms", (int64_t)intervalMs);
				j.kv("note", "VM auto-pauses when the value changes; poll watch_list for old/new/cycle");
			}
			else
			{
				j.kv("error", "Too many watches (max 64)");
			}
			j.endObject();
		}
		// ----- WATCH LIST -----
		else if (cmd == "watch_list")
		{
			std::lock_guard<std::mutex> lock(s_watchMutex);
			j.startObject();
			j.kv("ok", true);
			j.key("watches"); j.startArray();
			for (const auto& w : s_watches)
			{
				j.startObject();
				j.kv("id", (int64_t)w.id);
				j.kv("cpu", w.cpuName);
				j.key("address"); j.valHex32(w.address);
				j.kv("size", (int64_t)w.size);
				j.kv("interval_ms", (int64_t)w.intervalMs);
				j.kv("armed", w.armed);
				if (w.armed)
				{
					j.key("value"); j.valHex32((u32)w.lastValue);
				}
				j.kv("triggered", w.triggered);
				j.kv("change_count", w.changeCount);
				if (w.triggered)
				{
					j.key("old_value"); j.valHex32((u32)w.oldValue);
					j.key("new_value"); j.valHex32((u32)w.newValue);
					j.kv("cycle", w.cycleAtChange);
				}
				if (!w.description.empty())
					j.kv("description", w.description);
				j.endObject();
			}
			j.endArray();
			j.endObject();
		}
		// ----- WATCH CLEAR -----
		else if (cmd == "watch_clear")
		{
			const int id = (int)getNum(params, "id", -1);
			size_t removed = 0;
			{
				std::lock_guard<std::mutex> lock(s_watchMutex);
				if (id < 0)
				{
					removed = s_watches.size();
					s_watches.clear();
				}
				else
				{
					const size_t before = s_watches.size();
					s_watches.erase(
						std::remove_if(s_watches.begin(), s_watches.end(),
							[id](const Watch& w) { return w.id == id; }),
						s_watches.end());
					removed = before - s_watches.size();
				}
			}
			j.startObject();
			j.kv("ok", true);
			j.kv("removed", (int64_t)removed);
			j.endObject();
		}
		// ----- UNKNOWN COMMAND -----
		else
		{
			j.startObject();
			j.kv("ok", false);
			j.kv("error", "Unknown command: " + cmd);
			// Exactly the v1 list (byte-compatible); fork commands are listed by
			// "capabilities" instead.
			j.key("available_commands"); j.startArray();
			for (const char* c : s_v1Commands) j.valStr(c);
			j.endArray();
			j.endObject();
		}

		return j.str();
	}

	// ============================================================
	// TCP Server
	// ============================================================
	static std::atomic<bool> s_running{false};

	// ============================================================
	// Watch poller thread — reads watched addresses from the server
	// side and auto-pauses the VM when a value changes.
	// ============================================================
	static void watchThreadLoop()
	{
		while (s_running.load())
		{
			std::this_thread::sleep_for(std::chrono::milliseconds(1));

			const auto now = std::chrono::steady_clock::now();
			std::lock_guard<std::mutex> lock(s_watchMutex);
			for (auto& w : s_watches)
			{
				if (now < w.nextPoll)
					continue;
				w.nextPoll = now + std::chrono::milliseconds(w.intervalMs);

				DebugInterface* cpu = getCpu(w.cpuName);
				if (!cpu->isAlive())
					continue;

				bool valid = true;
				const u64 value = readWatchValue(cpu, w.address, w.size, &valid);
				if (!valid)
					continue;

				if (!w.armed)
				{
					w.armed = true;
					w.lastValue = value;
					continue;
				}

				if (value != w.lastValue)
				{
					w.triggered = true;
					w.oldValue = w.lastValue;
					w.newValue = value;
					w.cycleAtChange = cpu->getCycles();
					w.changeCount++;
					w.lastValue = value;

					if (!cpu->isCpuPaused())
					{
						Host::RunOnCPUThread([cpu]() { cpu->pauseCpu(); });
						fprintf(stderr,
							"[DebugServer] watch #%d: 0x%08x changed 0x%llx -> 0x%llx (cycle %llu), VM paused\n",
							w.id, w.address,
							(unsigned long long)w.oldValue, (unsigned long long)w.newValue,
							(unsigned long long)w.cycleAtChange);
					}
				}
			}
		}

		s_watchThreadRunning.store(false);
	}

	// ============================================================
	// Per-frame pad injection — runs on the CPU/EE thread, called
	// from VMManager::Internal::VSyncOnCPUThread().
	// ============================================================
	bool IsPadInjectActive()
	{
		return s_padInjectActive.load(std::memory_order_acquire);
	}

	static void applyV1Pad();
	static void applySlotHolds();

	void OnVSync()
	{
		// Fork: the AgentDebug engine first (frame store, tables, audio marks, input
		// timeline, vsync stops), then the v1 pad injection (unless a timeline or a
		// frame-store replay owns the pad), then the applied-input log.
		AgentDebug::OnVSyncStart();
		if (!AgentDebug::V1PadBlocked())
		{
			applyV1Pad();
			if (s_slotHoldMask.load(std::memory_order_acquire))
				applySlotHolds();
		}
		AgentDebug::OnVSyncAfterPad();
	}

	// Fork (0.11.0): the per-slot holds of step_ticks {pads}; CPU thread.
	static void applySlotHolds()
	{
		std::lock_guard<std::mutex> lock(s_padMutex);
		const bool v1 = s_padInjectActive.load(std::memory_order_acquire);
		u32 mask = s_slotHoldMask.load(std::memory_order_acquire);
		for (int slot = 0; slot < 8; slot++)
		{
			if (!((mask >> slot) & 1))
				continue;
			if (v1 && (s_pad.port & 7) == slot)
				continue; // the v1 injection owns this slot while it is active
			PadBase* pad = Pad::GetPad(static_cast<u8>(slot));
			if (!pad || pad->GetType() != Pad::ControllerType::DualShock2)
				continue; // not a DS2 (or not ready yet): keep the state pending
			const SlotHold& h = s_slotHold[slot];
			if (h.active)
				applyPadState(pad, h.buttons, h.lx, h.ly, h.rx, h.ry);
			else
			{
				// The release frame: everything up, sticks neutral, then host input again.
				applyPadState(pad, 0, 0x7f, 0x7f, 0x7f, 0x7f);
				mask &= ~(1u << slot);
			}
		}
		s_slotHoldMask.store(mask, std::memory_order_release);
	}

	static void applyV1Pad()
	{
		if (!s_padInjectActive.load(std::memory_order_acquire))
			return;

		std::lock_guard<std::mutex> lock(s_padMutex);

		PadBase* pad = Pad::GetPad((u8)(s_pad.port & 0x7));
		if (!pad || pad->GetType() != Pad::ControllerType::DualShock2)
			return; // not a DS2 (or not ready yet) — keep state pending

		if (s_pad.holdActive || s_pad.pressActive)
		{
			u32 buttons = s_pad.holdActive ? s_pad.holdButtons : 0;
			u8 lx = s_pad.holdActive ? s_pad.holdLx : u8(0x7f);
			u8 ly = s_pad.holdActive ? s_pad.holdLy : u8(0x7f);
			u8 rx = s_pad.holdActive ? s_pad.holdRx : u8(0x7f);
			u8 ry = s_pad.holdActive ? s_pad.holdRy : u8(0x7f);

			if (s_pad.pressActive)
			{
				buttons |= s_pad.pressButtons;
				if (s_pad.pressHasAnalogs)
				{
					lx = s_pad.pressLx;
					ly = s_pad.pressLy;
					rx = s_pad.pressRx;
					ry = s_pad.pressRy;
				}
			}

			applyPadState(pad, buttons, lx, ly, rx, ry);
			s_pad.framesApplied++;

			if (s_pad.pressActive && --s_pad.pressFramesRemaining <= 0)
				s_pad.pressActive = false;
			// If the press just ended and there is no base hold, we stay
			// active one more frame to emit the release below.
		}
		else
		{
			// Final release frame: everything up, sticks neutral, then give
			// control back to host input sources.
			applyPadState(pad, 0, 0x7f, 0x7f, 0x7f, 0x7f);
			s_padInjectActive.store(false, std::memory_order_release);
		}
	}

	static std::thread s_serverThread;
	static socket_t s_listenSocket = SOCKET_INVALID;

	// send() may write less than asked (large replies, blobs).  A client that
	// gave up (its timeout ran out and it closed the connection) must cost
	// nothing but a failed send: without MSG_NOSIGNAL / SO_NOSIGPIPE the second
	// send to its closed socket raises SIGPIPE, which ends the emulator.
	static bool sendAll(socket_t sock, const char* data, size_t len)
	{
#ifdef MSG_NOSIGNAL
		const int flags = MSG_NOSIGNAL;
#else
		const int flags = 0;
#endif
		while (len > 0)
		{
			const int n = send(sock, data, static_cast<int>(std::min<size_t>(len, 1u << 20)), flags);
			if (n <= 0)
				return false;
			data += n;
			len -= static_cast<size_t>(n);
		}
		return true;
	}

	static void clientHandler(socket_t clientSock)
	{
#ifdef SO_NOSIGPIPE
		{
			const int one = 1;
			setsockopt(clientSock, SOL_SOCKET, SO_NOSIGPIPE, (const char*)&one, sizeof(one));
		}
#endif
		std::string buffer;
		char recvBuf[4096];

		while (s_running.load())
		{
			int bytes = recv(clientSock, recvBuf, sizeof(recvBuf) - 1, 0);
			if (bytes <= 0) break;

			recvBuf[bytes] = '\0';
			buffer += recvBuf;

			// Process complete lines
			size_t newlinePos;
			while ((newlinePos = buffer.find('\n')) != std::string::npos)
			{
				std::string line = buffer.substr(0, newlinePos);
				buffer = buffer.substr(newlinePos + 1);

				// Trim
				while (!line.empty() && (line.back() == '\r' || line.back() == '\n'))
					line.pop_back();

				if (line.empty()) continue;

				std::string blob;
				std::string response = handleCommand(line, &blob);
				response += "\n";

				sendAll(clientSock, response.data(), response.size());
				// Fork (v2): a reply carrying "blob":N is followed by exactly N raw bytes.
				if (!blob.empty())
					sendAll(clientSock, blob.data(), blob.size());
			}
		}

		CLOSE_SOCKET(clientSock);
	}

	static void serverLoop(int port)
	{
#ifdef _WIN32
		WSADATA wsaData;
		WSAStartup(MAKEWORD(2, 2), &wsaData);
#endif

		s_listenSocket = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
		if (s_listenSocket == SOCKET_INVALID)
		{
			fprintf(stderr, "[DebugServer] Failed to create socket\n");
			return;
		}

		int opt = 1;
		setsockopt(s_listenSocket, SOL_SOCKET, SO_REUSEADDR, (const char*)&opt, sizeof(opt));

		struct sockaddr_in addr = {};
		addr.sin_family = AF_INET;
		addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK); // localhost only
		addr.sin_port = htons((u_short)port);

		if (bind(s_listenSocket, (struct sockaddr*)&addr, sizeof(addr)) != 0)
		{
			fprintf(stderr, "[DebugServer] Failed to bind on port %d\n", port);
			CLOSE_SOCKET(s_listenSocket);
			s_listenSocket = SOCKET_INVALID;
			return;
		}

		if (listen(s_listenSocket, 2) != 0)
		{
			fprintf(stderr, "[DebugServer] Failed to listen\n");
			CLOSE_SOCKET(s_listenSocket);
			s_listenSocket = SOCKET_INVALID;
			return;
		}

		fprintf(stderr, "[DebugServer] Listening on 127.0.0.1:%d\n", port);

		while (s_running.load())
		{
			// Use select with timeout to allow clean shutdown
			fd_set readSet;
			FD_ZERO(&readSet);
			FD_SET(s_listenSocket, &readSet);

			struct timeval tv;
			tv.tv_sec = 1;
			tv.tv_usec = 0;

			int selectResult = select((int)s_listenSocket + 1, &readSet, nullptr, nullptr, &tv);
			if (selectResult <= 0) continue;

			socket_t clientSock = accept(s_listenSocket, nullptr, nullptr);
			if (clientSock == SOCKET_INVALID) continue;

			fprintf(stderr, "[DebugServer] Client connected\n");

			// Handle client in a new thread
			std::thread(clientHandler, clientSock).detach();
		}

		CLOSE_SOCKET(s_listenSocket);
		s_listenSocket = SOCKET_INVALID;

#ifdef _WIN32
		WSACleanup();
#endif
	}

	void Start(int port)
	{
		if (s_running.load()) return;
		s_running.store(true);
		s_port.store(port);
		s_serverThread = std::thread(serverLoop, port);
		s_serverThread.detach();
	}

	void StartFromEnvironment()
	{
		// PCSX2_NO_MCP=1 disables the server entirely (A/B speed tests). Part of the v1 contract.
		if (std::getenv("PCSX2_NO_MCP"))
		{
			fprintf(stderr, "[DebugServer] disabled by PCSX2_NO_MCP\n");
			return;
		}

		// -agentdbg-port N, else PCSX2_MCP_PORT, else 21512.
		Start(AgentDebug::GetConfiguredPort(DEFAULT_PORT));
	}

	int GetPort()
	{
		return s_running.load() ? s_port.load() : 0;
	}

	void Stop()
	{
		s_running.store(false); // also stops the watch poller thread
		s_port.store(0);
		if (s_listenSocket != SOCKET_INVALID)
		{
			CLOSE_SOCKET(s_listenSocket);
			s_listenSocket = SOCKET_INVALID;
		}

		// Drop any pending pad injection so we don't touch pads during shutdown.
		{
			std::lock_guard<std::mutex> lock(s_padMutex);
			s_pad = PadInjectState();
			for (SlotHold& h : s_slotHold)
				h = SlotHold();
		}
		s_padInjectActive.store(false);
		s_slotHoldMask.store(0);

		{
			std::lock_guard<std::mutex> lock(s_watchMutex);
			s_watches.clear();
		}
	}

	bool IsRunning()
	{
		return s_running.load();
	}

	void OnBreakpointHit()
	{
		// Future: notify connected clients of breakpoint events
	}

} // namespace DebugServer
