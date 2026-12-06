// SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
// SPDX-License-Identifier: GPL-3.0+
//
// agent-debug fork: input timeline, applied-input log, replay.
//
// A timeline is a step function of controller states uploaded once and applied by
// the CPU thread at every vsync start, at the same layer as v1 pad_set (raw
// pressure buttons + raw analogs on the DualShock 2), so open-loop replays cost no
// round trips. While a timeline (or a frame-store replay) owns the pad, v1
// pad_set/pad_press do nothing (their replies are unchanged).
// The input log records, every vsync, the pad state actually applied, whatever
// its source (host, v1, timeline, replay): 32-byte records for one port (the
// format since the first version) and, since 0.6.0, a second file with every
// pad slot (80-byte records behind a versioned header), so that a recording
// with more than one controller replays from its log (FORMATS.md).

#include "AgentDebugInternal.h"
#include "DebugServer.h"

#include "SIO/Pad/Pad.h"
#include "SIO/Pad/PadBase.h"
#include "SIO/Pad/PadDualshock2.h"
#include "SIO/Sio.h"
#include "SIO/SioTypes.h"
#include "Config.h"

#include <algorithm>
#include <cstring>

namespace AgentDebug
{
	// Store glue (AgentStore.cpp).
	void Store_AppendInput(const u8* rec32, const u8* recPorts);

	static constexpr u32 s_maskBitToInput[16] = {
		PadDualshock2::Inputs::PAD_SELECT, PadDualshock2::Inputs::PAD_L3, PadDualshock2::Inputs::PAD_R3,
		PadDualshock2::Inputs::PAD_START, PadDualshock2::Inputs::PAD_UP, PadDualshock2::Inputs::PAD_RIGHT,
		PadDualshock2::Inputs::PAD_DOWN, PadDualshock2::Inputs::PAD_LEFT, PadDualshock2::Inputs::PAD_L2,
		PadDualshock2::Inputs::PAD_R2, PadDualshock2::Inputs::PAD_L1, PadDualshock2::Inputs::PAD_R1,
		PadDualshock2::Inputs::PAD_TRIANGLE, PadDualshock2::Inputs::PAD_CIRCLE, PadDualshock2::Inputs::PAD_CROSS,
		PadDualshock2::Inputs::PAD_SQUARE,
	};

	struct PadState
	{
		u16 buttons = 0;
		u8 lx = 0x7f, ly = 0x7f, rx = 0x7f, ry = 0x7f;
	};

	enum Source : u8
	{
		SRC_HOST = 0,
		SRC_V1 = 1,
		SRC_TIMELINE = 2,
		SRC_REPLAY = 3,
	};

	struct TLEntry
	{
		u64 at;
		PadState st;
	};

	// One step function per pad slot (0.6.0: several slots at once; before, one).
	struct Track
	{
		int port = 0;                 // unified pad slot 0..7
		std::vector<TLEntry> entries; // sorted by at
		size_t cursor = 0;
	};

	struct Timeline
	{
		bool active = false;
		std::vector<Track> tracks; // tracks[0] is "the timeline's port" of the 32-byte record
		bool byTick = false;
		u64 baseVsync = 0, baseTick = 0;
		bool holdLast = true;
		u64 endAt = ~0ull;
		bool releasePending = false;
		u64 applied = 0;

		int port() const { return tracks.empty() ? 0 : tracks[0].port; }
		Track& track(int p)
		{
			for (Track& t : tracks)
			{
				if (t.port == p)
					return t;
			}
			tracks.emplace_back();
			tracks.back().port = p;
			return tracks.back();
		}
		size_t entryCount() const
		{
			size_t n = 0;
			for (const Track& t : tracks)
				n += t.entries.size();
			return n;
		}
		// The offset of the last entry of any track (false: no entries at all).
		bool lastAt(u64* out) const
		{
			bool any = false;
			for (const Track& t : tracks)
			{
				if (!t.entries.empty() && (!any || t.entries.back().at > *out))
				{
					*out = t.entries.back().at;
					any = true;
				}
			}
			return any;
		}
	};

	static std::mutex s_inMutex; // guards s_tl and the log handle (client threads edit, CPU thread applies)
	static Timeline s_tl;
	static std::atomic<bool> s_tlActive{false};
	static std::atomic<bool> s_replayActive{false};
	static int s_logHandle = 0;
	static int s_logPortsHandle = 0; // <log>.ports: every pad slot (0.6.0)
	static std::string s_logPath;
	static u64 s_logRecords = 0;
	static u8 s_lastSource = SRC_HOST;
	static u8 s_slotSource[PAD_SLOTS] = {}; // CPU thread: who set each slot at this vsync

	static void applyPad(int port, const PadState& st)
	{
		PadBase* pad = Pad::GetPad(static_cast<u8>(port & 7));
		if (!pad || pad->GetType() != Pad::ControllerType::DualShock2)
			return;
		for (int bit = 0; bit < 16; bit++)
		{
			const bool pressed = (st.buttons >> bit) & 1;
			pad->SetRawPressureButton(s_maskBitToInput[bit], std::make_tuple(pressed, pressed ? u8(0xFF) : u8(0)));
		}
		pad->SetRawAnalogs(std::make_tuple(st.lx, st.ly), std::make_tuple(st.rx, st.ry));
	}

	// ---- pad snapshot for save states (AgentDebug.h)
	// PadDualshock2's (private) bit for each of its inputs 0..17 in the button word.
	static constexpr u8 s_ds2ButtonBit[18] = {12, 13, 14, 15, 4, 5, 6, 7, 8, 11, 2, 0, 3, 1, 9, 10, 16, 17};

	void SnapshotPadInputs(u8* out)
	{
		std::memset(out, 0, PAD_SNAPSHOT_BYTES);
		for (u32 slot = 0; slot < 8; slot++)
		{
			u8* r = out + slot * 32;
			PadBase* pad = Pad::GetPad(static_cast<u8>(slot));
			if (!pad || pad->GetType() != Pad::ControllerType::DualShock2)
				continue;
			r[0] = 1; // a DualShock 2
			r[1] = 18;
			const u32 buttons = pad->GetButtons();
			std::memcpy(r + 4, &buttons, 4);
			for (u32 i = 0; i < 18; i++)
				r[8 + i] = pad->GetRawInput(i);
			std::tie(r[26], r[27]) = pad->GetRawLeftAnalog();
			std::tie(r[28], r[29]) = pad->GetRawRightAnalog();
		}
	}

	void RestorePadInputs(const u8* in)
	{
		for (u32 slot = 0; slot < 8; slot++)
		{
			const u8* r = in + slot * 32;
			if (r[0] != 1 || r[1] != 18)
				continue;
			PadBase* pad = Pad::GetPad(static_cast<u8>(slot));
			if (!pad || pad->GetType() != Pad::ControllerType::DualShock2)
				continue;
			u32 buttons = 0;
			std::memcpy(&buttons, r + 4, 4);
			for (u32 i = 0; i < 18; i++)
			{
				const bool pressed = ((buttons >> s_ds2ButtonBit[i]) & 1) == 0; // active low
				pad->SetRawPressureButton(i, std::make_tuple(pressed, r[8 + i]));
			}
			pad->SetRawAnalogs(std::make_tuple(r[26], r[27]), std::make_tuple(r[28], r[29]));
		}
	}

	bool Input_BlocksV1Pad()
	{
		return s_tlActive.load(std::memory_order_relaxed) || s_replayActive.load(std::memory_order_relaxed);
	}

	bool V1PadBlocked() { return Input_BlocksV1Pad(); }

	void Input_SetReplay(bool on) { s_replayActive.store(on); }

	void Input_ApplyRecord(const u8* rec32)
	{
		PadState st;
		std::memcpy(&st.buttons, rec32 + 8, 2);
		st.lx = rec32[10];
		st.ly = rec32[11];
		st.rx = rec32[12];
		st.ry = rec32[13];
		applyPad(rec32[14], st);
		s_lastSource = SRC_REPLAY;
		std::memset(s_slotSource, SRC_HOST, sizeof(s_slotSource));
		s_slotSource[rec32[14] & 7] = SRC_REPLAY;
	}

	// A record of the every-slot file (0.6.0): sets each slot that held a pad
	// when it was recorded. Slots without one are left alone.
	void Input_ApplyPortsRecord(const u8* rec)
	{
		for (u32 slot = 0; slot < PAD_SLOTS; slot++)
		{
			const u8* e = rec + 16 + slot * 8;
			if (!(e[7] & 0x01))
				continue;
			PadState st;
			std::memcpy(&st.buttons, e, 2);
			st.lx = e[2];
			st.ly = e[3];
			st.rx = e[4];
			st.ry = e[5];
			applyPad(static_cast<int>(slot), st);
			s_slotSource[slot] = SRC_REPLAY;
		}
		s_lastSource = SRC_REPLAY;
	}

	// 0.8.0 fills part of the header's reserved bytes (zero in files written
	// before) with what the run's timing depends on besides the start state and the
	// input: the timing model, the engine version, the tick PC and the set of armed
	// stop probes (FORMATS.md). The probe set comes from the CPU thread.
	void Input_PortsFileHeader(u8* out, u32 stopProbes, u64 stopProbesHash)
	{
		std::memset(out, 0, PORTS_HEADER_BYTES);
		std::memcpy(out, "PXPADS01", 8);
		const u32 fields[4] = {1 /* version */, PORTS_HEADER_BYTES, PORTS_RECORD_BYTES, PAD_SLOTS};
		std::memcpy(out + 8, fields, sizeof(fields));
		unsigned maj = 0, min = 0, pat = 0;
		std::sscanf(DebugServer::SERVER_VERSION, "%u.%u.%u", &maj, &min, &pat);
		const u32 timing[6] = {static_cast<u32>(TimingModel()), (maj << 16) | ((min & 0xff) << 8) | (pat & 0xff),
			g_tickPC.load(), static_cast<u32>(g_tickCpu.load() == 1 ? 1 : 0), stopProbes, 0};
		std::memcpy(out + 24, timing, sizeof(timing));
		std::memcpy(out + 48, &stopProbesHash, sizeof(stopProbesHash));
	}

	static void Card_OnVSync();

	void Input_OnVSyncBeforePad()
	{
		Card_OnVSync(); // memory-card re-seats due at this vsync (0.5.0)
		if (s_replayActive.load(std::memory_order_relaxed))
			return; // the store applied the recorded input
		std::memset(s_slotSource, SRC_HOST, sizeof(s_slotSource));
		if (!s_tlActive.load(std::memory_order_relaxed))
		{
			s_lastSource = SRC_HOST;
			return;
		}
		std::lock_guard<std::mutex> lock(s_inMutex);
		Timeline& t = s_tl;
		if (!t.active)
			return;
		const auto releaseAll = [&]() {
			for (const Track& tr : t.tracks)
			{
				applyPad(tr.port, PadState{});
				s_slotSource[tr.port & 7] = SRC_TIMELINE;
			}
			t.active = false;
			s_tlActive.store(false);
			s_lastSource = SRC_TIMELINE;
		};
		if (t.releasePending)
		{
			t.releasePending = false;
			releaseAll();
			return;
		}
		const u64 now = t.byTick ? g_tick.load() : g_vsync.load();
		const u64 base = t.byTick ? t.baseTick : t.baseVsync + 1;
		const u64 rel = now >= base ? now - base : 0;
		if (now < base && !t.byTick)
			return;
		if (rel >= t.endAt)
		{
			// One neutral release frame, then control returns to the host.
			releaseAll();
			return;
		}
		for (Track& tr : t.tracks)
		{
			while (tr.cursor + 1 < tr.entries.size() && tr.entries[tr.cursor + 1].at <= rel)
				tr.cursor++;
			if (tr.entries.empty() || tr.entries[tr.cursor].at > rel)
				applyPad(tr.port, PadState{});
			else
				applyPad(tr.port, tr.entries[tr.cursor].st);
			s_slotSource[tr.port & 7] = SRC_TIMELINE;
		}
		// Without hold_last the timeline ends one vsync after its last entry (of
		// any track) took effect.
		u64 last = 0;
		if (!t.holdLast && t.endAt == ~0ull && t.lastAt(&last) && rel >= last)
			t.endAt = last + 1;
		t.applied++;
		s_lastSource = SRC_TIMELINE;
	}

	static void readPad(int port, u8* rec32)
	{
		PadBase* pad = Pad::GetPad(static_cast<u8>(port & 7));
		u16 mask = 0;
		u8 lx = 0x7f, ly = 0x7f, rx = 0x7f, ry = 0x7f;
		if (pad && pad->GetType() == Pad::ControllerType::DualShock2)
		{
			for (int bit = 0; bit < 16; bit++)
			{
				if (pad->GetRawInput(s_maskBitToInput[bit]) > 0)
					mask |= static_cast<u16>(1u << bit);
			}
			std::tie(lx, ly) = pad->GetRawLeftAnalog();
			std::tie(rx, ry) = pad->GetRawRightAnalog();
		}
		std::memcpy(rec32 + 8, &mask, 2);
		rec32[10] = lx;
		rec32[11] = ly;
		rec32[12] = rx;
		rec32[13] = ry;
		rec32[14] = static_cast<u8>(port);
	}

	void Input_ReadPad(int port, u16* buttons, u8* lx, u8* ly, u8* rx, u8* ry)
	{
		u8 rec[32] = {};
		readPad(port, rec);
		std::memcpy(buttons, rec + 8, 2);
		*lx = rec[10];
		*ly = rec[11];
		*rx = rec[12];
		*ry = rec[13];
	}

	static void Card_FillRecord(u8* rec32);

	void Input_OnVSyncAfterPad()
	{
		const bool store = Store_Active();
		if (!store && !s_logHandle)
			return;
		u8 rec[32] = {};
		const u32 v = static_cast<u32>(g_vsync.load());
		const u32 t = static_cast<u32>(g_tick.load());
		std::memcpy(rec + 0, &v, 4);
		std::memcpy(rec + 4, &t, 4);
		int port = 0;
		{
			std::lock_guard<std::mutex> lock(s_inMutex);
			if (s_tl.active)
				port = s_tl.port();
		}
		readPad(port, rec);
		// The v1 hold (pad_set, pad_press, step_ticks {pad}) and, since 0.11.0, the
		// per-slot holds of step_ticks {pads}: both are source "v1".
		const bool v1Hold = DebugServer::IsPadInjectActive();
		const u32 slotHolds = DebugServer::PadSlotHoldMask();
		const bool v1Active = v1Hold || slotHolds != 0;
		u8 src = s_lastSource;
		if (src == SRC_HOST && v1Active)
			src = SRC_V1;
		rec[15] = src;
		Card_FillRecord(rec);
		const u32 frame = store ? static_cast<u32>(Store_CurrentFrame()) : 0xFFFFFFFFu;
		std::memcpy(rec + 28, &frame, 4);

		// Every pad slot (0.6.0): u32 vsync, tick, frame; u8 slots that hold a
		// pad (bit = slot), u8 the 32-byte record's port, u16 0; then per slot
		// u16 buttons, u8 lx, ly, rx, ry, u8 source, u8 flags (bit 0 = a pad).
		u8 ports[PORTS_RECORD_BYTES] = {};
		std::memcpy(ports + 0, &v, 4);
		std::memcpy(ports + 4, &t, 4);
		std::memcpy(ports + 8, &frame, 4);
		ports[13] = static_cast<u8>(port);
		const int v1Port = v1Hold ? (DebugServer::GetPadHold().port & 7) : -1;
		for (u32 slot = 0; slot < PAD_SLOTS; slot++)
		{
			u8* e = ports + 16 + slot * 8;
			const PadBase* pad = Pad::GetPad(static_cast<u8>(slot));
			if (!pad || pad->GetType() != Pad::ControllerType::DualShock2)
			{
				e[2] = e[3] = e[4] = e[5] = 0x7f;
				continue;
			}
			u8 one[32] = {};
			readPad(static_cast<int>(slot), one);
			std::memcpy(e, one + 8, 6); // buttons, lx, ly, rx, ry
			u8 ssrc = s_slotSource[slot];
			if (ssrc == SRC_HOST && (static_cast<int>(slot) == v1Port || ((slotHolds >> slot) & 1)))
				ssrc = SRC_V1;
			e[6] = ssrc;
			e[7] = 0x01;
			ports[12] |= static_cast<u8>(1u << slot);
		}

		if (store)
			Store_AppendInput(rec, ports);
		if (s_logHandle)
		{
			AsyncWriter::Get().Write(s_logHandle, rec, sizeof(rec));
			if (s_logPortsHandle)
				AsyncWriter::Get().Write(s_logPortsHandle, ports, sizeof(ports));
			s_logRecords++;
		}
	}

	static void Card_Shutdown();

	void Input_Shutdown()
	{
		Card_Shutdown();
		std::lock_guard<std::mutex> lock(s_inMutex);
		s_tl = Timeline();
		s_tlActive.store(false);
		s_replayActive.store(false);
		if (s_logHandle)
		{
			AsyncWriter::Get().Close(s_logHandle);
			s_logHandle = 0;
		}
		if (s_logPortsHandle)
		{
			AsyncWriter::Get().Close(s_logPortsHandle);
			s_logPortsHandle = 0;
		}
	}

	static bool parseEntry(const JV& e, TLEntry* out, std::string* err)
	{
		if (e.isArray())
		{
			if (e.a.size() < 2)
			{
				*err = "entry [offset, buttons, lx?, ly?, rx?, ry?]";
				return false;
			}
			u64 v = 0;
			e.a[0].toU64(&out->at);
			e.a[1].toU64(&v);
			out->st.buttons = static_cast<u16>(v);
			u8* sticks[4] = {&out->st.lx, &out->st.ly, &out->st.rx, &out->st.ry};
			for (size_t i = 0; i < 4; i++)
			{
				if (e.a.size() > 2 + i)
				{
					e.a[2 + i].toU64(&v);
					*sticks[i] = static_cast<u8>(v);
				}
			}
			return true;
		}
		if (e.isObject())
		{
			const JV* at = e.get("at") ? e.get("at") : e.get("offset");
			if (!at)
			{
				*err = "entry object needs at";
				return false;
			}
			at->toU64(&out->at);
			u64 v = 0;
			if (const JV* b = e.get("buttons"))
			{
				b->toU64(&v);
				out->st.buttons = static_cast<u16>(v);
			}
			const char* keys[4] = {"lx", "ly", "rx", "ry"};
			u8* sticks[4] = {&out->st.lx, &out->st.ly, &out->st.rx, &out->st.ry};
			for (int i = 0; i < 4; i++)
			{
				if (const JV* s = e.get(keys[i]))
				{
					s->toU64(&v);
					*sticks[i] = static_cast<u8>(v);
				}
			}
			return true;
		}
		*err = "entries: arrays [offset, buttons, lx, ly, rx, ry] or objects {at, buttons, lx, ...}";
		return false;
	}

	std::string Cmd_InputTimeline(const JV& req, std::string*)
	{
		const std::string mode = req.get("mode") && req.get("mode")->isString() ? req.get("mode")->s : "replace";
		if (mode == "clear")
		{
			{
				std::lock_guard<std::mutex> lock(s_inMutex);
				if (s_tl.active)
					s_tl.releasePending = true; // one neutral frame, then host input
			}
			return "{\"ok\":true,\"cleared\":true}";
		}
		if (mode != "replace" && mode != "append")
			return ReplyError("mode: replace | append | clear");
		// One track per pad slot: {entries, port} (one slot, as before 0.6.0) or
		// {ports: {"0": [entries], "1": [entries]}} / {ports: [{port, entries}]}
		// (several slots at once, on one base).
		std::vector<Track> tracks;
		std::string err;
		const auto parseTrack = [&](const JV& es, u64 port) -> bool {
			if (!es.isArray())
			{
				err = "entries: array";
				return false;
			}
			if (port >= PAD_SLOTS)
			{
				err = "port: a pad slot 0..7 (0 and 1 are the console's two ports; 2..4 and 5..7 are their "
					  "multitap slots B..D)";
				return false;
			}
			for (const Track& have : tracks)
			{
				if (have.port == static_cast<int>(port))
				{
					err = "ports: each pad slot once";
					return false;
				}
			}
			Track tr;
			tr.port = static_cast<int>(port);
			tr.entries.reserve(es.a.size());
			for (const auto& e : es.a)
			{
				TLEntry t;
				if (!parseEntry(e, &t, &err))
					return false;
				tr.entries.push_back(t);
			}
			std::stable_sort(tr.entries.begin(), tr.entries.end(), [](const TLEntry& a, const TLEntry& b) { return a.at < b.at; });
			tracks.push_back(std::move(tr));
			return true;
		};
		const bool portGiven = req.get("port") != nullptr;
		u64 port = 0;
		if (const JV* p = req.get("port"))
			p->toU64(&port);
		if (const JV* ps = req.get("ports"))
		{
			if (req.get("entries"))
				return ReplyError("give entries (+ port) or ports, not both");
			if (ps->isObject())
			{
				for (const auto& kv : ps->o)
				{
					char* end = nullptr;
					const unsigned long slot = std::strtoul(kv.first.c_str(), &end, 10);
					if (kv.first.empty() || !end || *end != '\0')
						return ReplyError("ports: an object keyed by pad slot, {\"0\": [entries], \"1\": [entries]}");
					if (!parseTrack(kv.second, slot))
						return ReplyError(err);
				}
			}
			else if (ps->isArray())
			{
				for (const auto& item : ps->a)
				{
					const JV* es = item.isObject() ? item.get("entries") : nullptr;
					const JV* pp = item.isObject() ? item.get("port") : nullptr;
					u64 slot = 0;
					if (!es || !pp || !pp->toU64(&slot))
						return ReplyError("ports: [{port, entries}, ...]");
					if (!parseTrack(*es, slot))
						return ReplyError(err);
				}
			}
			else
				return ReplyError("ports: {\"0\": [entries], ...} or [{port, entries}, ...]");
			if (tracks.empty())
				return ReplyError("ports: at least one pad slot");
		}
		else
		{
			static const JV s_noEntries = []() { JV v; v.type = JV::Array; return v; }(); // no entries: a neutral pad
			const JV* es = req.get("entries");
			if (!parseTrack(es ? *es : s_noEntries, port))
				return ReplyError(err);
		}
		const std::string index = req.get("index") && req.get("index")->isString() ? req.get("index")->s : "vsync";
		if (index != "vsync" && index != "tick")
			return ReplyError("index: vsync | tick");
		if (index == "tick" && g_tickPC.load() == 0)
			return ReplyError("index tick needs a tick PC (set_tick_pc)");
		const bool holdLast = !req.get("hold_last") || req.get("hold_last")->b;
		u64 endAt = ~0ull;
		if (const JV* e = req.get("end"))
			e->toU64(&endAt);
		size_t total = 0;
		std::vector<int> slots;
		u64 baseVsync = 0, baseTick = 0;
		{
			std::lock_guard<std::mutex> lock(s_inMutex);
			const bool fresh = mode == "replace" || !s_tl.active;
			if (fresh)
			{
				s_tl = Timeline();
				s_tl.byTick = index == "tick";
				s_tl.baseVsync = g_vsync.load();
				s_tl.baseTick = g_tick.load();
				if (const JV* b = req.get("base"))
				{
					u64 bv = 0;
					if (b->isNumber() && b->toU64(&bv))
					{
						if (s_tl.byTick)
							s_tl.baseTick = bv;
						else
							s_tl.baseVsync = bv;
					}
				}
			}
			for (Track& in : tracks)
			{
				// append without a port keeps going on the timeline's first slot,
				// as it did when a timeline had one slot only.
				const int slot = (!fresh && !portGiven && !req.get("ports")) ? s_tl.port() : in.port;
				Track& tr = s_tl.track(slot);
				for (const TLEntry& e : in.entries)
					tr.entries.push_back(e);
				std::stable_sort(tr.entries.begin(), tr.entries.end(), [](const TLEntry& a, const TLEntry& b) { return a.at < b.at; });
			}
			s_tl.holdLast = holdLast;
			s_tl.endAt = endAt;
			s_tl.active = true;
			s_tl.releasePending = false;
			total = s_tl.entryCount();
			for (const Track& tr : s_tl.tracks)
				slots.push_back(tr.port);
			baseVsync = s_tl.baseVsync;
			baseTick = s_tl.baseTick;
			s_tlActive.store(true);
		}
		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.kv("entries", static_cast<unsigned long long>(total));
		w.kv("index", index);
		w.kv("base_vsync", static_cast<unsigned long long>(baseVsync));
		w.kv("base_tick", static_cast<unsigned long long>(baseTick));
		w.key("ports");
		w.beginArray();
		for (const int slot : slots)
			w.i64(slot);
		w.endArray();
		w.kv("note", "offset 0 applies at the next vsync (index vsync) or the current tick (index tick); "
					 "v1 pad_set/pad_press are ignored while the timeline is active");
		w.endObject();
		return w.take();
	}

	static std::string p_ports(const std::string& logPath) { return logPath + ".ports"; }

	std::string Cmd_InputLog(const JV& req, std::string*)
	{
		const bool on = !req.get("on") || req.get("on")->b;
		std::string path, err;
		if (on)
		{
			const JV* p = req.get("path");
			if (!p || !p->isString())
				return ReplyError("path: where to write the input log (32-byte records)");
			if (!ResolveWritePath(p->s, true, &path, &err))
				return ReplyError(err);
		}
		// 0.6.0: every pad slot goes to a second file next to the log, "<path>.ports"
		// (a 64-byte header, then one 80-byte record per vsync). The log itself keeps
		// its format, so tools written for one port read it as before.
		std::string portsPath;
		if (on && !ResolveWritePath(p_ports(req.get("path")->s), true, &portsPath, &err))
			return ReplyError(err);
		u64 records = 0;
		// The CPU thread reads the handles without the lock; swap them there.
		RunOnCPU([&]() {
			records = s_logRecords;
			if (s_logHandle)
				AsyncWriter::Get().Close(s_logHandle);
			if (s_logPortsHandle)
				AsyncWriter::Get().Close(s_logPortsHandle);
			s_logHandle = 0;
			s_logPortsHandle = 0;
			s_logRecords = 0;
			if (on)
			{
				std::string e;
				s_logHandle = AsyncWriter::Get().Open(path, true, &e);
				s_logPath = path;
				if (!s_logHandle)
				{
					err = e;
					return;
				}
				s_logPortsHandle = AsyncWriter::Get().Open(portsPath, true, &e);
				if (!s_logPortsHandle)
				{
					AsyncWriter::Get().Close(s_logHandle);
					s_logHandle = 0;
					err = e;
					return;
				}
				u8 head[PORTS_HEADER_BYTES];
				u32 nprobes = 0;
				u64 probesHash = 0;
				Run_StopProbeSet(&nprobes, &probesHash);
				Input_PortsFileHeader(head, nprobes, probesHash);
				AsyncWriter::Get().Write(s_logPortsHandle, head, sizeof(head));
			}
		});
		if (!err.empty())
			return ReplyError(err);
		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.kv("on", on);
		if (on)
		{
			w.kv("path", path);
			w.kv("ports_path", portsPath);
			{
				// 0.10.0: `<path>.json`: the configuration, game and build the log is recorded under.
				std::string side, serr;
				RunOnCPU([&]() { side = Config_SidecarJson("input_log"); });
				if (WriteWholeFile(path + ".json", side.data(), side.size(), &serr))
					w.kv("provenance", path + ".json");
			}
			w.kv("format", 2); // 1 = the 32-byte log alone; 2 = with the every-slot file
		}
		else
			w.kv("records", static_cast<unsigned long long>(records));
		w.endObject();
		return w.take();
	}

	std::string Cmd_InputStatus(const JV& req, std::string*)
	{
		// The pad as the game would read it now (raw buttons + sticks of one port),
		// read on the CPU thread before taking s_inMutex (the CPU thread takes it at
		// vsync start).
		int port = -1;
		if (const JV* p = req.get("port"))
		{
			u64 v = 0;
			if (p->toU64(&v))
				port = static_cast<int>(v & 7);
		}
		u8 pad[32] = {};
		u8 slotPad[PAD_SLOTS][32] = {};
		bool slotPresent[PAD_SLOTS] = {};
		bool padRead = false;
		if (VMValid())
		{
			RunOnCPU([&]() {
				int pp = port;
				if (pp < 0)
				{
					std::lock_guard<std::mutex> lock(s_inMutex);
					pp = s_tl.active ? s_tl.port() : 0;
				}
				readPad(pp, pad);
				for (u32 slot = 0; slot < PAD_SLOTS; slot++)
				{
					const PadBase* pb = Pad::GetPad(static_cast<u8>(slot));
					slotPresent[slot] = pb && pb->GetType() == Pad::ControllerType::DualShock2;
					if (slotPresent[slot])
						readPad(static_cast<int>(slot), slotPad[slot]);
				}
				padRead = true;
			});
		}
		std::lock_guard<std::mutex> lock(s_inMutex);
		JW w;
		w.beginObject();
		w.kv("ok", true);
		if (padRead)
		{
			u16 mask = 0;
			std::memcpy(&mask, pad + 8, 2);
			w.key("pad");
			w.beginObject();
			w.kv("port", static_cast<int>(pad[14]));
			w.kvh32("buttons", mask);
			w.kv("lx", static_cast<int>(pad[10]));
			w.kv("ly", static_cast<int>(pad[11]));
			w.kv("rx", static_cast<int>(pad[12]));
			w.kv("ry", static_cast<int>(pad[13]));
			w.endObject();
			// 0.6.0: every pad slot that holds a controller.
			w.key("pads");
			w.beginArray();
			for (u32 slot = 0; slot < PAD_SLOTS; slot++)
			{
				if (!slotPresent[slot])
					continue;
				u16 m = 0;
				std::memcpy(&m, slotPad[slot] + 8, 2);
				w.beginObject();
				w.kv("port", static_cast<int>(slot));
				w.kvh32("buttons", m);
				w.kv("lx", static_cast<int>(slotPad[slot][10]));
				w.kv("ly", static_cast<int>(slotPad[slot][11]));
				w.kv("rx", static_cast<int>(slotPad[slot][12]));
				w.kv("ry", static_cast<int>(slotPad[slot][13]));
				w.endObject();
			}
			w.endArray();
		}
		w.kv("timeline_active", s_tl.active);
		w.kv("replay_active", s_replayActive.load());
		if (s_tl.active)
		{
			w.kv("index", s_tl.byTick ? "tick" : "vsync");
			w.kv("entries", static_cast<unsigned long long>(s_tl.entryCount()));
			w.kv("cursor", static_cast<unsigned long long>(s_tl.tracks.empty() ? 0 : s_tl.tracks[0].cursor));
			w.kv("applied", static_cast<unsigned long long>(s_tl.applied));
			w.key("ports");
			w.beginArray();
			for (const Track& tr : s_tl.tracks)
				w.i64(tr.port);
			w.endArray();
		}
		w.kv("log_on", s_logHandle != 0);
		if (s_logHandle)
		{
			w.kv("log_path", s_logPath);
			w.kv("log_ports_path", p_ports(s_logPath));
			w.kv("log_records", static_cast<unsigned long long>(s_logRecords));
		}
		w.endObject();
		return w.take();
	}
	// ======================================================== memory-card re-seat (0.5.0)
	//
	// card_reseat pulls a memory card and puts it back, the way upstream's "force
	// eject" does when a state load finds another card (AutoEject: the slot answers
	// as an empty port, then the card returns with its terminator at NOT_READY, so
	// MCMAN's next check re-authenticates it and reports a changed card). The fork
	// schedules it at an exact vsync start (absolute g_vsync), on the CPU thread,
	// before that vsync's AutoEject countdown: the card is out for exactly `frames`
	// vsyncs, [at, at + frames), and answers again from vsync at + frames.
	// The input log (and a capture's inputs) mark the vsync it began (FORMATS.md:
	// record byte 16 bit 0, port 17, slot 18, frames 20..21), and record byte 19
	// carries every card that is out in the frame after that vsync. A frame-store
	// replay repeats a marked re-seat; an input-log replay schedules one
	// card_reseat {at_vsync} per marked record before it runs.

	struct CardEvent
	{
		u64 vsync = 0;
		u8 port = 0, slot = 0;
		u16 frames = 0;
		bool replayed = false; // from a frame-store replay record
		bool missed = false;   // its vsync passed without it (a state/frame restore moved time)
	};

	static std::mutex s_cardMutex; // s_cardPending / s_cardApplied (client threads schedule, CPU thread applies)
	static std::vector<CardEvent> s_cardPending;
	static std::vector<CardEvent> s_cardApplied; // the last 64 applied (or missed) events
	// CPU thread only: the re-seat that began at the current vsync (for its log record).
	static CardEvent s_cardNow;
	static u64 s_cardNowVsync = ~0ull;

	static void cardRecordApplied(const CardEvent& e)
	{
		s_cardApplied.push_back(e);
		if (s_cardApplied.size() > 64)
			s_cardApplied.erase(s_cardApplied.begin());
	}

	static void Card_OnVSync()
	{
		const u64 now = g_vsync.load();
		std::vector<CardEvent> due;
		{
			std::lock_guard<std::mutex> lock(s_cardMutex);
			if (s_cardPending.empty())
				return;
			for (auto it = s_cardPending.begin(); it != s_cardPending.end();)
			{
				if (it->vsync <= now)
				{
					due.push_back(*it);
					it = s_cardPending.erase(it);
				}
				else
					++it;
			}
			for (CardEvent& e : due)
			{
				if (e.vsync < now)
				{
					e.missed = true;
					cardRecordApplied(e);
					continue;
				}
				_mcd& m = mcds[e.port][e.slot];
				m.autoEjectTicks = static_cast<size_t>(e.frames) + 1; // this vsync's countdown follows
				m.term = Terminator::NOT_READY;
				s_cardNow = e;
				s_cardNowVsync = now;
				cardRecordApplied(e);
			}
		}
	}

	static void Card_FillRecord(u8* rec32)
	{
		if (s_cardNowVsync == g_vsync.load())
		{
			rec32[16] |= 0x01;
			rec32[17] = s_cardNow.port;
			rec32[18] = s_cardNow.slot;
			std::memcpy(rec32 + 20, &s_cardNow.frames, 2);
		}
		u8 out = 0;
		for (u32 port = 0; port < 2; port++)
		{
			for (u32 slot = 0; slot < 4; slot++)
			{
				// AutoEject's countdown for this vsync runs after the log: the card is
				// out in the coming frame while more than one tick is left.
				if (mcds[port][slot].autoEjectTicks > 1)
					out |= static_cast<u8>(1u << (port * 4 + slot));
			}
		}
		rec32[19] = out;
	}

	void Input_ApplyCardRecord(const u8* rec32)
	{
		// Frame-store replay (CPU thread, at the vsync start before Card_OnVSync).
		if (!(rec32[16] & 0x01) || rec32[17] > 1 || rec32[18] > 3)
			return;
		CardEvent e;
		e.vsync = g_vsync.load();
		e.port = rec32[17];
		e.slot = rec32[18];
		std::memcpy(&e.frames, rec32 + 20, 2);
		e.replayed = true;
		if (e.frames == 0)
			return;
		std::lock_guard<std::mutex> lock(s_cardMutex);
		s_cardPending.push_back(e);
	}

	static void Card_Shutdown()
	{
		std::lock_guard<std::mutex> lock(s_cardMutex);
		s_cardPending.clear();
		s_cardApplied.clear();
		s_cardNowVsync = ~0ull;
	}

	void SnapshotCardSeats(u8* out)
	{
		std::memset(out, 0, CARD_SEAT_BYTES);
		for (u32 port = 0; port < 2; port++)
		{
			for (u32 slot = 0; slot < 4; slot++)
			{
				u8* r = out + (port * 4 + slot) * 4;
				const _mcd& m = mcds[port][slot];
				r[0] = m.term;
				r[1] = 1; // valid
				const u16 ticks = static_cast<u16>(std::min<size_t>(m.autoEjectTicks, 0xFFFF));
				std::memcpy(r + 2, &ticks, 2);
			}
		}
	}

	void RestoreCardSeats(const u8* in)
	{
		for (u32 port = 0; port < 2; port++)
		{
			for (u32 slot = 0; slot < 4; slot++)
			{
				const u8* r = in + (port * 4 + slot) * 4;
				if (r[1] != 1)
					continue;
				u16 ticks = 0;
				std::memcpy(&ticks, r + 2, 2);
				_mcd& m = mcds[port][slot];
				if (m.autoEjectTicks > 0)
				{
					// The load itself found another card (Sio2::DoState's check): that
					// eject stands, at least as long as the saved one.
					m.autoEjectTicks = std::max<size_t>(m.autoEjectTicks, ticks);
					continue;
				}
				m.term = r[0];
				m.autoEjectTicks = ticks;
			}
		}
	}

	static void writeCardEvent(JW& w, const CardEvent& e)
	{
		w.beginObject();
		w.kv("port", static_cast<int>(e.port));
		w.kv("slot", static_cast<int>(e.slot));
		w.kv("at_vsync", static_cast<unsigned long long>(e.vsync));
		w.kv("frames", static_cast<int>(e.frames));
		w.kv("reinsert_vsync", static_cast<unsigned long long>(e.vsync + e.frames));
		if (e.replayed)
			w.kv("replayed", true);
		if (e.missed)
			w.kv("missed", true);
		w.endObject();
	}

	static void writeCardLists(JW& w)
	{
		std::lock_guard<std::mutex> lock(s_cardMutex);
		w.key("pending");
		w.beginArray();
		for (const CardEvent& e : s_cardPending)
			writeCardEvent(w, e);
		w.endArray();
		w.key("applied");
		w.beginArray();
		for (const CardEvent& e : s_cardApplied)
			writeCardEvent(w, e);
		w.endArray();
	}

	static bool reqU64(const JV& req, const char* k, u64* out)
	{
		const JV* v = req.get(k);
		return v && v->toU64(out);
	}

	std::string Cmd_CardReseat(const JV& req, std::string*)
	{
		if (!VMValid())
			return ReplyError("no VM");
		u64 port = 0, slot = 0, frames = 60, at = 0, after = 1;
		reqU64(req, "port", &port);
		reqU64(req, "slot", &slot);
		reqU64(req, "frames", &frames);
		if (port > 1 || slot > 3)
			return ReplyError("port 0..1 (0 = the console's slot 1), slot 0..3 (0 unless a multitap)");
		const bool cancel = req.get("cancel") && req.get("cancel")->b;
		if (cancel)
		{
			size_t n = 0;
			{
				std::lock_guard<std::mutex> lock(s_cardMutex);
				const size_t before = s_cardPending.size();
				s_cardPending.erase(std::remove_if(s_cardPending.begin(), s_cardPending.end(),
										[&](const CardEvent& e) { return e.port == port && e.slot == slot; }),
					s_cardPending.end());
				n = before - s_cardPending.size();
			}
			JW w;
			w.beginObject();
			w.kv("ok", true);
			w.kv("cancelled", static_cast<unsigned long long>(n));
			writeCardLists(w);
			w.endObject();
			return w.take();
		}
		if (frames < 1 || frames > 3600)
			return ReplyError("frames: 1..3600 vsyncs out (default 60, upstream's force eject)");
		u64 now = 0;
		bool present = false, enabled = false;
		RunOnCPU([&]() {
			now = g_vsync.load();
			present = FileMcd_IsPresent(static_cast<uint>(port), static_cast<uint>(slot)) != 0;
			enabled = EmuConfig.Mcd[sioConvertPortAndSlotToPad(static_cast<u32>(port), static_cast<u32>(slot))].Enabled;
		});
		if (!enabled || !present)
			return ReplyError("no card in port " + std::to_string(port) + " slot " + std::to_string(slot));
		if (reqU64(req, "at_vsync", &at))
		{
			if (at <= now)
				return ReplyError("at_vsync " + std::to_string(at) + " is not after the current vsync " +
								  std::to_string(now) + " (it applies at a vsync start)");
		}
		else
		{
			reqU64(req, "after_vsyncs", &after);
			if (after < 1)
				return ReplyError("after_vsyncs: 1 or more (1 = the next vsync start)");
			at = now + after;
		}
		CardEvent e;
		e.vsync = at;
		e.port = static_cast<u8>(port);
		e.slot = static_cast<u8>(slot);
		e.frames = static_cast<u16>(frames);
		{
			std::lock_guard<std::mutex> lock(s_cardMutex);
			for (const CardEvent& p : s_cardPending)
			{
				if (p.port == e.port && p.slot == e.slot && p.vsync <= e.vsync + e.frames && e.vsync <= p.vsync + p.frames)
					return ReplyError("overlaps the re-seat already scheduled at vsync " + std::to_string(p.vsync));
			}
			s_cardPending.push_back(e);
			std::sort(s_cardPending.begin(), s_cardPending.end(),
				[](const CardEvent& a, const CardEvent& b) { return a.vsync < b.vsync; });
		}
		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.kv("now_vsync", static_cast<unsigned long long>(now));
		w.key("scheduled");
		writeCardEvent(w, e);
		writeCardLists(w);
		w.endObject();
		return w.take();
	}

	std::string Cmd_CardStatus(const JV&, std::string*)
	{
		if (!VMValid())
			return ReplyError("no VM");
		struct Slot
		{
			u32 port, slot;
			bool enabled, present;
			u8 term;
			size_t ticks;
			u64 crc;
		};
		std::vector<Slot> slots;
		u64 now = 0;
		RunOnCPU([&]() {
			now = g_vsync.load();
			for (u32 port = 0; port < 2; port++)
			{
				for (u32 slot = 0; slot < 4; slot++)
				{
					Slot s;
					s.port = port;
					s.slot = slot;
					s.enabled = EmuConfig.Mcd[sioConvertPortAndSlotToPad(port, slot)].Enabled;
					s.present = FileMcd_IsPresent(port, slot) != 0;
					s.term = mcds[port][slot].term;
					s.ticks = mcds[port][slot].autoEjectTicks;
					s.crc = s.present ? FileMcd_GetCRC(port, slot) : 0;
					if (slot == 0 || s.enabled || s.present)
						slots.push_back(s);
				}
			}
		});
		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.kv("vsync", static_cast<unsigned long long>(now));
		w.key("cards");
		w.beginArray();
		for (const Slot& s : slots)
		{
			w.beginObject();
			w.kv("port", static_cast<int>(s.port));
			w.kv("slot", static_cast<int>(s.slot));
			w.kv("enabled", s.enabled);
			w.kv("present", s.present);
			w.kv("out", s.ticks > 0);
			w.kv("eject_ticks", static_cast<unsigned long long>(s.ticks));
			w.kvh32("terminator", s.term);
			w.kv("terminator_name", s.term == Terminator::READY ? "READY" : (s.term == Terminator::NOT_READY ? "NOT_READY" : "set by MCMAN"));
			w.kvh64("crc", s.crc);
			w.endObject();
		}
		w.endArray();
		writeCardLists(w);
		w.endObject();
		return w.take();
	}
} // namespace AgentDebug
