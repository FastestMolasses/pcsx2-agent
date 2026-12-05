// SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
// SPDX-License-Identifier: GPL-3.0+
//
// agent-debug fork: the AgentDebug engine (DebugServer protocol v2).
//
// This header is the whole surface the upstream emulator code sees. Every hook is
// one call (usually behind a cheap flag test) at a point listed in
// agent/docs/IMPLEMENTATION.md. Nothing here knows about any particular
// game: addresses, tick PCs and symbol files come from the client.
//
// Threads: unless noted, hooks run on the emulator's CPU thread (EE + IOP + SPU2 +
// DMA all run there), so the engine's CPU-side state needs no locks.

#pragma once

#include "common/Pcsx2Types.h"

#include <atomic>
#include <cstddef>
#include <string>

namespace AgentDebug
{
	// ---- fast-path flags (read on the CPU thread at compile or run time) ----
	extern bool g_eeProbesArmed;   // any EE probe registered (recompiler emits checks at probe PCs)
	extern bool g_iopProbesArmed;  // any IOP probe registered
	extern bool g_eeMemwatchArmed; // any EE memwatch registered
	extern bool g_audioTapActive;  // spu2Output() forwards samples
	// GS thread: skip presenting frames to the host window (display {present:false},
	// -agentdbg-nopresent). Rendering and emulation are unaffected.
	extern std::atomic<bool> g_skipPresent;
	// Canonical block shape (fork 0.4.0, default on). Upstream ends a new EE/IOP
	// block early when the next PC already has compiled code, so a block's extent
	// (and with it the per-block cycle rounding, the event-test points and the
	// idle-loop fast-forward) depended on what had been compiled before: a cache
	// clear (state load, checkpoint, jit_reset) moved game timing by cycles, and
	// later by whole game ticks. With this on, a block's extent depends only on its
	// start PC, the code and the armed probes, so execution no longer depends on the
	// code cache's history. PCSX2_AGENTDBG_UPSTREAM_BLOCKS=1 restores upstream (for
	// A/B measurement only). Read at compile time on the CPU thread.
	extern bool g_canonicalBlocks;
	// Whole probe blocks (fork 0.8.0, default on; only with canonical blocks).
	// Upstream compiles a breakpoint PC as a block of its own (one instruction, two
	// for a branch), and until 0.7.x an agent stop probe (the tick PC, a `stop`
	// probe, a run-until target) was compiled the same way: arming one split the
	// block that starts there in two, which moved that block's cycle rounding and
	// added an event-test point, so a run with the tick armed was not
	// cycle-identical to the same run without it. With this on, the EE block that
	// starts at an agent stop probe keeps its extent: only the check is emitted in
	// front of it. A stop probe at a PC that every path reaches by a branch or
	// jump (a loop top, a function entry) then has no observer effect at all. A
	// block that would run through the probe's PC still ends there (a halt is
	// exact only at a block start). PCSX2_AGENTDBG_SPLIT_PROBE_BLOCKS=1, or
	// `jit_reset {probe_blocks:"split"}` at run time, selects the 0.4.0-0.7.x
	// shape, which recordings made by those versions with a stop probe armed need
	// in order to replay exactly. On the IOP, upstream emits a breakpoint's check
	// in place and never ends a block for it, so a halt in the middle of a block
	// dropped the cycles of the block's earlier instructions (measured on one
	// game: a run that halted there left the path of the run that did not). With
	// this on, an agent stop probe on the IOP starts a block as on the EE: every
	// halt is exact, and what arming can change is the same rule on both CPUs.
	// CPU thread.
	extern bool g_wholeProbeBlocks;

	// ---- recompiler hooks ----
	// Compile-time query from isBreakpointNeeded()/psxIsBreakpointNeeded(): is this
	// PC an agent probe? Only called while the matching *ProbesArmed flag is set.
	bool IsEEProbePC(u32 pc);
	bool IsIOPProbePC(u32 pc);
	// Compile-time query from recRecompile() for a block's start PC that needs a
	// breakpoint check and nothing else: true when that check is an agent stop
	// probe's alone (no upstream breakpoint there) and whole probe blocks are on.
	bool KeepEEProbeBlockWhole(u32 pc);
	// Compile-time query from iopRecRecompile()'s block scan, with
	// psxIsBreakpointNeeded(pc)'s flags: true when an agent stop probe at pc (or
	// in the delay slot of the branch at pc) must start a block of its own.
	bool IOPProbeStartsBlock(u32 pc, int bpFlags);
	// Compile-time query from recompileNextInstruction()/psxRecompileNextInstruction():
	// is this PC an inline probe (a call emitted in place, no block split)?
	bool IsEEInlineProbePC(u32 pc);
	bool IsIOPInlineProbePC(u32 pc);
	// Called by that emitted code (registers flushed, PC written). Never halts.
	void OnEEInlineProbe();
	void OnIOPInlineProbe();

	enum ProbeResult : int
	{
		PROBE_NONE = 0,     // not an agent probe here: fall through to upstream breakpoints
		PROBE_CONTINUE = 1, // handled; fall through to upstream breakpoints (which see no hit)
		PROBE_HALT = 2,     // halt now (caller pauses the VM and exits the recompiler)
	};

	// Runtime check from dynarecCheckBreakpoint()/psxDynarecCheckBreakpoint(),
	// after the skip-first test. Registers are flushed to cpuRegs/psxRegs.
	int OnEEBreakpointCheck(u32 pc);
	int OnIOPBreakpointCheck(u32 pc);

	// Runtime check from dynarecMemcheck(index). Returns true when the access hit an
	// agent memwatch that does not halt: the caller returns without halting.
	// Sets *halt when the watch asks to stop.
	bool OnEEMemcheck(size_t index, bool* halt);

	// ---- SPU2 ----
	// One stereo output sample (48 kHz on the IOP clock), clamped to s16, before
	// the host-side DC filter. CPU thread.
	void OnSPU2Output(s32 left, s32 right);

	// ---- VM lifecycle (VMManager.cpp) ----
	void OnCPUThreadInitialize();
	void OnCPUThreadShutdown();
	// Start of every vsync (VMManager::Internal::VSyncOnCPUThread), before pad
	// injection: frame captures, tables, input timeline, vsync stops.
	void OnVSyncStart();
	// Top of VMManager::Execute(), before the CPU provider runs: the clean point
	// where save states may be taken or loaded while the VM is "running".
	// Returns true when the VM must not execute now (it was paused here).
	bool OnExecuteBoundary();
	// Bottom of VMManager::Execute(), after the CPU provider returned.
	void OnExecuteReturned();
	// Start of VMManager::Shutdown(): stop captures and flush files.
	void OnVMShutdown();

	// ---- command line (pcsx2-qt QtHost.cpp) ----
	// -agentdbg-port N, -agentdbg-root DIR, -agentdbg-lease SECONDS. Called before the
	// CPU thread starts; environment variables PCSX2_MCP_PORT / PCSX2_AGENTDBG_ROOT /
	// PCSX2_AGENTDBG_LEASE are the fallback.
	void SetCommandLinePort(int port);
	void SetCommandLineRoot(const std::string& dir);
	void SetCommandLineLease(int seconds);
	void SetCommandLineNoPresent(bool on);
	int GetConfiguredPort(int fallback);

	// ---- DebugServer glue ----
	// True when cmd is an AgentDebug (v2) command. Dispatch runs on the client
	// thread; heavy work hops to the CPU thread internally.
	bool IsAgentCommand(const std::string& cmd);
	// Handles one request line. The reply is a single JSON line (no newline);
	// *blob receives raw bytes to send after the line when the reply carries "blob":N.
	std::string HandleCommand(const std::string& cmd, const std::string& line, std::string* blob);
	// Appended to the "capabilities" reply (fork commands list).
	const char* const* AgentCommandNames(size_t* count);
	// Every request (v1 or v2) refreshes the lease.
	void NoteClientActivity();
	// The current agent vsync counter (since the CPU thread started).
	u64 GetVSyncCount();
	// A write from outside the guest (v1 write_memory, write_register, set_pc...):
	// an active frame store forces a keyframe at the next vsync.
	void NoteExternalMutation(const char* what);
	// v1 pad injection must stay off while an input timeline or a replay owns the pad.
	bool V1PadBlocked();
	// Called by DebugServer::OnVSync() after the v1 pad injection (input log).
	void OnVSyncAfterPad();

	// ---- save states (SaveState.cpp, the AgentDebugExact.bin entry) ----
	// The controller input the pads currently hold (buttons, pressures, sticks of
	// every DualShock 2 slot) is not part of an upstream save state: a load keeps
	// whatever the pads held before it. States saved by this fork carry it, and an
	// exact load puts it back, so the game reads the same pad as the session that
	// saved the state until the next vsync's pad commands apply. CPU thread.
	constexpr size_t PAD_SNAPSHOT_BYTES = 256; // 8 slots x 32 bytes (FORMATS.md)
	void SnapshotPadInputs(u8* out);
	void RestorePadInputs(const u8* in);
	// The memory cards' seat (fork 0.5.0): each card's terminator byte and
	// AutoEject countdown (8 slots x 4 bytes: term, valid, u16 ticks). Upstream
	// states carry neither, so a load resets them (terminator READY, no eject) and a
	// "changed card" the IOP has not yet seen is lost. States saved by this fork
	// carry them (AgentDebugExact.bin version 3); an exact load puts them back,
	// unless the load's own card check (Sio2::DoState) started an eject. CPU thread.
	constexpr size_t CARD_SEAT_BYTES = 32;
	void SnapshotCardSeats(u8* out);
	void RestoreCardSeats(const u8* in);
} // namespace AgentDebug
