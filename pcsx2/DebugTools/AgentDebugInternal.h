// SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
// SPDX-License-Identifier: GPL-3.0+
//
// agent-debug fork: shared internals of the AgentDebug engine.
// Not included by upstream code (that sees only AgentDebug.h).

#pragma once

#include "AgentDebug.h"
#include "AgentJson.h"

#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cstdio>
#include <deque>
#include <functional>
#include <memory>
#include <mutex>
#include <string>
#include <thread>
#include <unordered_map>
#include <vector>

namespace AgentDebug
{
	using JV = AgentJson::Value;
	using JW = AgentJson::Writer;

	// A command handler: request object in, one JSON reply out (no newline).
	// Handlers may fill *blob with raw bytes; the reply must then carry "blob":N.
	using Handler = std::string (*)(const JV& req, std::string* blob);

	std::string ReplyError(const std::string& msg);
	std::string ReplyOk(); // {"ok":true}

	// ---------------------------------------------------------------- timing
	inline double NowSeconds()
	{
		return std::chrono::duration<double>(std::chrono::steady_clock::now().time_since_epoch()).count();
	}
	inline u64 NowMicros()
	{
		return static_cast<u64>(std::chrono::duration_cast<std::chrono::microseconds>(
			std::chrono::steady_clock::now().time_since_epoch())
									.count());
	}
	u64 UnixMillis();

	// ---------------------------------------------------------------- config / safety (AgentCore.cpp)
	// The allowed write root (-agentdbg-root / PCSX2_AGENTDBG_ROOT). Empty = every
	// file-writing command is refused.
	const std::string& AllowedRoot();
	// Resolves path (absolute, or relative to the root) for writing. Fails unless it
	// lies under the root after normalisation (no "..", no symlink escape of the parent).
	// Creates missing parent directories when mkdirs is set.
	bool ResolveWritePath(const std::string& path, bool mkdirs, std::string* out, std::string* err);
	// Paths for reading (symbol files, state files) may be anywhere; this only
	// normalises a relative path against the root.
	std::string ResolveReadPath(const std::string& path);
	bool EnsureDirectory(const std::string& dir, std::string* err);
	inline constexpr u64 FREE_DISK_UNKNOWN = ~0ull;
	// The free-disk floor of a capture that names none (min_free_gb): low enough
	// that a short capture works on a nearly full disk; the estimate check in
	// capture_start is what keeps a long one from filling it.
	inline constexpr u64 DEFAULT_MIN_FREE = 2ull << 30;
	u64 FreeDiskBytes(const std::string& dir);

	// ---------------------------------------------------------------- CPU thread (AgentCore.cpp)
	// Runs fn on the CPU thread and waits. At once while the VM is parked; at the
	// next vsync pump while it runs.
	void RunOnCPU(const std::function<void()>& fn);
	// Waits until the CPU thread has parked in the paused loop (two blocking no-ops).
	void WaitParked();
	bool VMValid();
	bool VMPaused();
	// True while the CPU provider's Execute() is on the stack (guest code may be
	// mid-frame). Only meaningful on the CPU thread.
	bool InExecute();

	// Requests the CPU provider to return at the end of the current event test, so
	// pending safe-point work runs at the next Execute boundary. CPU thread.
	void RequestExecuteExit();

	// Work queued for the next clean point (Execute boundary, or immediately when
	// called on the CPU thread outside Execute). Runs on the CPU thread.
	void QueueSafePoint(std::function<void()> fn);
	void RunSafePointQueue();

	// ---------------------------------------------------------------- counters (CPU thread writes)
	extern std::atomic<u64> g_vsync; // agent vsync counter (+1 at every vsync start)
	extern std::atomic<u64> g_tick;  // hits of the tick probe
	extern std::atomic<u32> g_tickPC;
	extern std::atomic<int> g_tickCpu; // 0 EE, 1 IOP
	u64 EECycle();
	u64 IOPCycle();
	u32 EEPC();

	// Marks a write from outside the guest (memory, registers, PC, state load).
	// The frame store forces a keyframe at the next vsync.
	void NoteExternalMutation(const char* what);
	bool TakeExternalMutation(); // CPU thread: returns and clears the flag

	// ---------------------------------------------------------------- guest memory (AgentCore.cpp)
	enum class Space : u8
	{
		EE,      // EE physical/virtual: RAM, kseg mirrors, scratchpad, EE hw regs, GS priv, VU mem
		IOP,     // IOP: RAM, IOP hw regs
		SPU2RAM, // SPU2 sound RAM (2 MiB), byte offsets
		GSVRAM,  // GS local memory (4 MiB), byte offsets (GS thread copy)
	};
	bool ParseSpace(const std::string& s, Space* out);
	// Direct reads from the backing arrays (no MMIO handlers, no side effects).
	// Unmapped bytes read as 0 and clear *allMapped. Safe from any thread for RAM;
	// values are consistent only while the VM is parked or on the CPU thread.
	void ReadGuest(Space sp, u32 addr, void* dst, u32 len, bool* allMapped);
	// Pointer + length of a contiguous backing array that covers addr, or nullptr.
	u8* GuestPtr(Space sp, u32 addr, u32* availLen);

	// Fixed register blocks (layouts in agent/docs/FORMATS.md).
	static constexpr u32 CPU_BLOCK_SIZE = 4096;
	void FillEERegBlock(u8* out4096);
	void FillIOPRegBlock(u8* out4096);

	// ---------------------------------------------------------------- symbols (AgentSymbols.cpp)
	// Accepts numbers, "0x..", "name", "name+0x10". Returns false with *err.
	bool ResolveAddress(const JV* v, int cpu, u32* out, std::string* err);
	bool SymbolizeAddress(u32 addr, int cpu, std::string* name, u32* offset);

	// ---------------------------------------------------------------- probes / run control (AgentRun.cpp)
	struct StopInfo
	{
		u64 seq = 0;
		std::string reason; // "vsync", "pc", "tick", "probe", "memwatch", "pause", "breakpoint", "timeout"
		u32 pc = 0;
		int cpu = 0;
		u64 vsync = 0;
		u64 tick = 0;
		u64 eeCycle = 0;
		u64 iopCycle = 0;
		bool exact = true;
		double hostTime = 0;
	};
	void WriteStopInfo(JW& w, const StopInfo& s);
	void Run_OnVSync();         // vsync stop conditions (CPU thread)
	bool Run_PauseAtBoundary(); // CPU thread at the Execute boundary: true = pause now, skip Execute
	void Run_OnCPUShutdown();
	void Run_NoteHaltAt(u32 pc); // a breakpoint/probe halt landed on pc (skip-first bookkeeping)
	bool Run_ProbeArmedAt(int cpu, u32 pc);
	bool Run_PathMayRunThrough(int cpu, u32 pc); // 0.10.0: a stop probe there changes a block's shape while armed
	bool Run_IsDelaySlotPC(int cpu, u32 pc); // the instruction before pc is a branch/jump (inline probes never fire there)
	void Run_OnExecuteReturned();

	// ---------------------------------------------------------------- input (AgentInput.cpp)
	void Input_OnVSyncBeforePad(); // timeline / replay application
	void Input_OnVSyncAfterPad();  // input log
	bool Input_BlocksV1Pad();      // a timeline or replay owns the pad
	// The pad the game reads now on a port (CPU thread): libpad mask (1 = pressed) and sticks.
	void Input_ReadPad(int port, u16* buttons, u8* lx, u8* ly, u8* rx, u8* ry);
	// The every-slot input file (0.6.0; FORMATS.md): "<log>.ports" next to an
	// input log, "inputs_ports.bin" in a frame store.
	inline constexpr u32 PAD_SLOTS = 8;
	inline constexpr u32 PORTS_HEADER_BYTES = 64;
	inline constexpr u32 PORTS_RECORD_BYTES = 80;
	void Input_PortsFileHeader(u8* out64, u32 stopProbes, u64 stopProbesHash);
	void Input_ApplyPortsRecord(const u8* rec80);
	void Input_Shutdown();
	// A frame-store replay record that marks a memory-card re-seat (CPU thread, vsync start).
	void Input_ApplyCardRecord(const u8* rec32);

	// ---------------------------------------------------------------- frame store (AgentStore.cpp)
	void Store_OnVSync();
	void Store_OnSafePoint();
	void Store_Shutdown();
	void Store_StopThreads();
	bool Store_Active();
	u64 Store_CurrentFrame();
	// Region hashes as hash_regions computes them (XXH3 of the page hashes; root =
	// XXH3 of the region hashes in list order). r: an array of names, else the
	// default set. Store_HashNow runs on the CPU thread with the VM parked.
	struct RegionHashOut
	{
		const char* name; // static region name
		u64 hash;
	};
	bool Store_ParseRegionList(const JV* r, std::vector<std::string>* names, std::string* err);
	void Store_HashNow(const std::vector<std::string>& names, std::vector<RegionHashOut>* out, u64* root,
		std::vector<std::vector<u64>>* pages);

	// ---------------------------------------------------------------- watch tables / memwatch (AgentWatch.cpp)
	void Tables_OnVSync();
	void Tables_OnProbeHit(int cpu, u32 pc);
	void Tables_Shutdown();
	void Memwatch_Shutdown();

	// ---------------------------------------------------------------- taps (AgentTaps.cpp)
	void Audio_OnVSync();
	void Audio_Shutdown();

	// One displayed CRTC circuit read from GS local memory (linear RGBA8888).
	struct FieldImage
	{
		u64 frame = 0, vsync = 0, tick = 0;
		u32 circuit = 0; // 1 or 2
		u32 w = 0, h = 0, psm = 0;
		u64 regs[8] = {}; // PMODE, SMODE1, SMODE2, DISPFB1, DISPLAY1, DISPFB2, DISPLAY2, BGCOLOR
		std::vector<u32> rgba;
	};
	// Queues an in-order GS-thread read of the displayed circuit(s), as the EE
	// registers stand now; sink runs on the GS thread. CPU thread only.
	void GS_CaptureDisplayAsync(u64 frame, std::function<void(std::vector<FieldImage>&&)> sink);
	bool GS_ReadVRAM(std::vector<u8>* out, std::string* err);

	// ---------------------------------------------------------------- async file writer (AgentCore.cpp)
	// One background thread performs every file write of the engine, so the CPU
	// thread never blocks on disk I/O. Producers block only when more than the
	// queue capacity is pending (the wait is counted).
	class AsyncWriter
	{
	public:
		static AsyncWriter& Get();
		~AsyncWriter() { Shutdown(); }
		// Returns a handle > 0, or 0 with *err.
		int Open(const std::string& path, bool truncate, std::string* err);
		void Write(int h, const void* data, size_t n);
		void Write(int h, std::vector<u8>&& data);
		void WriteAt(int h, u64 offset, const void* data, size_t n); // then back to the end
		void Flush(int h);
		void Close(int h);
		// Blocks until every queued operation has completed.
		void Drain();
		u64 BlockedMicros() const { return m_blockedUs.load(); }
		u64 BytesWritten() const { return m_bytes.load(); }
		u64 PendingBytes();
		std::string LastError();
		void Shutdown();

	private:
		AsyncWriter() = default;
		struct Op
		{
			enum Kind : u8 { WRITE, WRITE_AT, FLUSH, CLOSE, BARRIER } kind;
			int h;
			u64 off;
			std::vector<u8> data;
		};
		void threadMain();
		void push(Op&& op);

		std::mutex m_mutex;
		std::condition_variable m_cv;      // writer waits for ops
		std::condition_variable m_spaceCv; // producers wait for space / barrier
		std::deque<Op> m_queue;
		u64 m_pending = 0;
		u64 m_barrierSeq = 0, m_barrierDone = 0;
		std::unordered_map<int, std::FILE*> m_files;
		int m_nextHandle = 1;
		std::thread m_thread;
		bool m_running = false;
		std::atomic<u64> m_blockedUs{0};
		std::atomic<u64> m_bytes{0};
		std::string m_lastError;
		static constexpr u64 CAPACITY = 384ull << 20;
	};

	// ---------------------------------------------------------------- small helpers
	std::string HexEncode(const void* data, size_t n);
	bool HexDecode(const std::string& hex, std::vector<u8>* out);
	u64 Hash64(const void* data, size_t n); // XXH3-64
	u32 Crc32(const void* data, size_t n);
	bool WriteWholeFile(const std::string& path, const void* data, size_t n, std::string* err);
	bool ReadWholeFile(const std::string& path, std::vector<u8>* out, std::string* err);

	// ---------------------------------------------------------------- configuration provenance (AgentConfig.cpp, 0.10.0)
	// The emulation-affecting configuration in force (after the game database
	// and per-game settings), as flat keys with one XXH3 fingerprint. CPU thread
	// (or a parked VM).
	u64 Config_Fingerprint();
	bool Config_ConformsToReference();
	void Config_Write(JW& w); // the object {fingerprint, keys{}, reference{}}
	size_t Config_WriteDiff(const JV* recorded, JW& w); // config_fingerprint, config_differing[], config_warning
	std::string Config_GameJson(); // {serial, crc, external_writes}
	std::string Config_SidecarJson(const char* kind); // the `<path>.json` next to a state file or an input log
	u64 ExternalWriteCount(); // agent writes to the machine since the process started (mem_write, state loads, ...)
	std::string Cmd_Config(const JV& req, std::string* blob);

	// ---------------------------------------------------------------- handlers
	// AgentCore.cpp
	std::string Cmd_Hello(const JV& req, std::string* blob);
	std::string Cmd_Heartbeat(const JV& req, std::string* blob);
	std::string Cmd_Shutdown(const JV& req, std::string* blob);
	std::string Cmd_State(const JV& req, std::string* blob);
	std::string Cmd_Regions(const JV& req, std::string* blob);
	std::string Cmd_MemRead(const JV& req, std::string* blob);
	std::string Cmd_MemWrite(const JV& req, std::string* blob);
	std::string Cmd_MemSearch(const JV& req, std::string* blob);
	std::string Cmd_MemHash(const JV& req, std::string* blob);
	std::string Cmd_HelpV2(const JV& req, std::string* blob);
	std::string Cmd_Display(const JV& req, std::string* blob);
	// AgentSymbols.cpp
	std::string Cmd_SymbolsLoad(const JV& req, std::string* blob);
	std::string Cmd_SymbolsUnload(const JV& req, std::string* blob);
	std::string Cmd_SymbolsList(const JV& req, std::string* blob);
	std::string Cmd_Resolve(const JV& req, std::string* blob);
	// AgentRun.cpp
	std::string Cmd_Run(const JV& req, std::string* blob);
	std::string Cmd_RunWait(const JV& req, std::string* blob);
	// The sequence number of the last run that was started, and of the last
	// stop that was recorded: a run is in progress while the first is larger.
	void Run_Sequence(u64* lastStarted, u64* lastStopped);
	std::string Cmd_Halt(const JV& req, std::string* blob);
	std::string Cmd_SetTickPC(const JV& req, std::string* blob);
	std::string Cmd_ProbeAdd(const JV& req, std::string* blob);
	std::string Cmd_ProbeRemove(const JV& req, std::string* blob);
	std::string Cmd_ProbeList(const JV& req, std::string* blob);
	std::string Cmd_ProbeReset(const JV& req, std::string* blob);
	// The timing model of this instance (1 upstream blocks, 2 canonical + split
	// probe blocks, 3 canonical + whole probe blocks) and "whole" / "split".
	int TimingModel();
	const char* ProbeBlocksName();
	// The armed stop probes (block probes: stop, tick, run-until), for recording
	// metadata: their number and an XXH3 of the sorted (cpu, pc) list. CPU thread.
	void Run_StopProbeSet(u32* count, u64* hash);
	void Run_WriteStopProbes(JW& w);
	std::string Cmd_JitReset(const JV& req, std::string* blob);
	std::string Cmd_StepTicks(const JV& req, std::string* blob);
	std::string Cmd_StateSave(const JV& req, std::string* blob);
	std::string Cmd_StateLoad(const JV& req, std::string* blob);
	std::string Cmd_CheckpointSave(const JV& req, std::string* blob);
	std::string Cmd_CheckpointRestore(const JV& req, std::string* blob);
	std::string Cmd_CheckpointList(const JV& req, std::string* blob);
	std::string Cmd_CheckpointDrop(const JV& req, std::string* blob);
	// AgentInput.cpp
	std::string Cmd_InputTimeline(const JV& req, std::string* blob);
	std::string Cmd_InputLog(const JV& req, std::string* blob);
	std::string Cmd_InputStatus(const JV& req, std::string* blob);
	std::string Cmd_CardReseat(const JV& req, std::string* blob);
	std::string Cmd_CardStatus(const JV& req, std::string* blob);
	// AgentStore.cpp
	std::string Cmd_CaptureStart(const JV& req, std::string* blob);
	std::string Cmd_CaptureStop(const JV& req, std::string* blob);
	std::string Cmd_CaptureStatus(const JV& req, std::string* blob);
	std::string Cmd_RestoreFrame(const JV& req, std::string* blob);
	std::string Cmd_HashRegions(const JV& req, std::string* blob);
	// AgentWatch.cpp
	std::string Cmd_TableAdd(const JV& req, std::string* blob);
	std::string Cmd_TableRemove(const JV& req, std::string* blob);
	std::string Cmd_TableList(const JV& req, std::string* blob);
	std::string Cmd_MemwatchAdd(const JV& req, std::string* blob);
	std::string Cmd_MemwatchRemove(const JV& req, std::string* blob);
	std::string Cmd_MemwatchList(const JV& req, std::string* blob);
	std::string Cmd_MemwatchLog(const JV& req, std::string* blob);
	// AgentTaps.cpp
	std::string Cmd_AudioTap(const JV& req, std::string* blob);
	std::string Cmd_GSField(const JV& req, std::string* blob);
	std::string Cmd_GSVram(const JV& req, std::string* blob);
	std::string Cmd_GSDump(const JV& req, std::string* blob);
	std::string Cmd_Activity(const JV& req, std::string* blob); // 0.11.0
	// 0.11.0: nullptr with the software renderer, else why a GS read is approximate and not neutral.
	const char* GS_ReadWarning();
} // namespace AgentDebug
