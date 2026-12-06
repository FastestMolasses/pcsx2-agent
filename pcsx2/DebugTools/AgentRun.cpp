// SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
// SPDX-License-Identifier: GPL-3.0+
//
// agent-debug fork: deterministic run control.
//
//   probes      non-halting counters/loggers on EE or IOP PCs. They ride on the
//               recompiler's breakpoint check (a probe PC is compiled as its own
//               block, like a breakpoint), are looked up in a hash table, and are
//               armed/disarmed by invalidating only the affected blocks.
//   tick        one probe whose hit count stamps every record (the game's main
//               loop top, given by the client).
//   run         resume until N vsyncs, N hits of a PC, or N ticks, in one request.
//               Vsync stops land at the Execute boundary (end of the vsync's
//               event processing), probe stops at the probe PC's block start.
//   states      synchronous save/load to a path and in-memory checkpoints, taken
//               only at clean points (VM parked, or the Execute boundary).

#include "AgentDebugInternal.h"
#include "DebugServer.h"

#include "Breakpoints.h"
#include "DebugInterface.h"
#include "Host.h"
#include "Memory.h"
#include "R3000A.h"
#include "R5900.h"
#include "R5900OpcodeTables.h"
#include "SaveState.h"
#include "VMManager.h"
#include "MTVU.h"
#include "vtlb.h"

#include "common/Error.h"
#include "common/FileSystem.h"

#include <zip.h>

#include <algorithm>
#include <cstdlib>
#include <cstring>
#include <map>

// Fork additions in SaveState.cpp.
extern bool SaveState_ZipToDiskEx(std::unique_ptr<ArchiveEntryList> srclist, const char* filename, Error* error,
	int method, int level);
extern bool SaveState_ZipToMemory(std::unique_ptr<ArchiveEntryList> srclist, std::vector<u8>* out, Error* error,
	int method, int level);
extern bool SaveState_UnzipFromMemory(const std::vector<u8>& data, Error* error);

namespace AgentDebug
{
	// ============================================================ probes
	enum ProbeAction : u32
	{
		ACT_COUNT = 1,
		ACT_LOG = 2,
		ACT_STOP = 4,
	};

	struct ProbeSlot
	{
		u32 pc = 0;
		int cpu = 0;
		u64 hits = 0;
		u64 firstVsync = 0, lastVsync = 0, firstTick = 0;
		int countRefs = 0, logRefs = 0, stopRefs = 0;
		bool tick = false;
		bool runStop = false; // temporary stop probe of the current run
		int tableRefs = 0;
		u64 armCodeHash = 0;
	};

	struct ProbeReg
	{
		u32 id = 0;
		int cpu = 0;
		u32 pc = 0;
		u32 actions = 0;
		std::string label;
	};

	// CPU thread only.
	static std::unordered_map<u32, ProbeSlot> s_eeProbes, s_iopProbes;
	static std::map<u32, ProbeReg> s_probeRegs;
	static u32 s_nextProbeId = 1;
	static int s_calltraceHandle = 0;
	static std::string s_calltracePath;
	static u64 s_calltraceSeq = 0;

	static std::unordered_map<u32, ProbeSlot>& slots(int cpu) { return cpu == 1 ? s_iopProbes : s_eeProbes; }

	static void updateArmedFlags()
	{
		g_eeProbesArmed = !s_eeProbes.empty();
		g_iopProbesArmed = !s_iopProbes.empty();
	}

	// Two kinds of probe. Inline probes (count / log / table triggers) get a call
	// emitted in place, with registers flushed, and do not end the block: they
	// cannot move event tests, so they have no observer effect. Block probes
	// (stop, tick, run-until stops) are compiled like breakpoints (the PC starts its
	// own block) because a halt is exact only at a block start; at a PC that is
	// already a block start (a branch target such as a loop top) that changes
	// nothing either.
	enum SlotKind : int
	{
		KIND_NONE = 0,
		KIND_INLINE = 1,
		KIND_BLOCK = 2,
	};

	static int kindOf(const ProbeSlot& s)
	{
		if (s.stopRefs || s.tick || s.runStop)
			return KIND_BLOCK;
		if (s.countRefs || s.logRefs || s.tableRefs)
			return KIND_INLINE;
		return KIND_NONE;
	}

	static int kindAt(int cpu, u32 pc)
	{
		const auto& m = cpu == 1 ? s_iopProbes : s_eeProbes;
		auto it = m.find(pc);
		return it == m.end() ? KIND_NONE : kindOf(it->second);
	}

	bool IsEEProbePC(u32 pc) { return kindAt(0, pc) == KIND_BLOCK; }
	bool IsIOPProbePC(u32 pc) { return kindAt(1, pc) == KIND_BLOCK; }
	bool IsEEInlineProbePC(u32 pc) { return kindAt(0, pc) == KIND_INLINE; }

	bool KeepEEProbeBlockWhole(u32 pc)
	{
		return g_canonicalBlocks && g_wholeProbeBlocks && g_eeProbesArmed && kindAt(0, pc) == KIND_BLOCK &&
			   !CBreakPoints::IsAddressBreakPoint(BREAKPOINT_EE, pc);
	}

	bool IOPProbeStartsBlock(u32 pc, int bpFlags)
	{
		if (bpFlags == 0 || !g_canonicalBlocks || !g_wholeProbeBlocks)
			return false;
		return ((bpFlags & 1) && kindAt(1, pc) == KIND_BLOCK) || ((bpFlags & 2) && kindAt(1, pc + 4) == KIND_BLOCK);
	}

	static std::vector<u64> stopProbeKeys()
	{
		std::vector<u64> keys;
		for (int cpu = 0; cpu < 2; cpu++)
			for (const auto& [pc, slot] : slots(cpu))
				if (kindOf(slot) == KIND_BLOCK && !slot.runStop)
					keys.push_back((static_cast<u64>(cpu) << 32) | pc);
		std::sort(keys.begin(), keys.end());
		return keys;
	}

	// The temporary stop probe of a `run {until:{pc}}` is left out: it belongs to
	// one request, not to the recording.
	void Run_StopProbeSet(u32* count, u64* hash)
	{
		const std::vector<u64> keys = stopProbeKeys();
		*count = static_cast<u32>(keys.size());
		*hash = keys.empty() ? 0 : Hash64(keys.data(), keys.size() * sizeof(u64));
	}

	void Run_WriteStopProbes(JW& w)
	{
		w.beginArray();
		for (const u64 k : stopProbeKeys())
		{
			w.beginObject();
			w.kv("cpu", (k >> 32) ? "iop" : "ee");
			w.kvh32("pc", static_cast<u32>(k));
			w.endObject();
		}
		w.endArray();
	}
	bool IsIOPInlineProbePC(u32 pc) { return kindAt(1, pc) == KIND_INLINE; }

	bool Run_ProbeArmedAt(int cpu, u32 pc)
	{
		auto& m = slots(cpu);
		return m.find(pc) != m.end();
	}

	// Drops compiled code around pc so the next compile emits (or omits) the check.
	// The recompilers' clear functions work on physical RAM addresses (they ignore
	// anything above the highest compiled physical address, so a kseg0/kseg1 PC
	// such as 0x80000200 must be folded first); blocks are shared by every mirror.
	// ROM code is not tracked by the clear functions: reset the recompiler instead.
	static void invalidate(int cpu, u32 pc)
	{
		if (!VMValid())
			return;
		u32 a = pc - 4;
		if (a >= 0x80000000 && a < 0xC0000000)
			a &= 0x1FFFFFFF;
		else if ((a >> 28) == 2 || (a >> 28) == 3)
			a &= 0x0FFFFFFF;
		const bool ram = cpu == 1 ? (a < 0x00800000) : (a < Ps2MemSize::MainRam);
		if (cpu == 1)
		{
			if (psxCpu)
			{
				if (ram)
					psxCpu->Clear(a, 3);
				else
					psxCpu->Reset();
			}
		}
		else if (Cpu)
		{
			if (ram)
				Cpu->Clear(a, 3);
			else
				Cpu->Reset();
		}
	}

	static void invalidateAll(int cpu)
	{
		if (!VMValid())
			return;
		if (cpu == 1)
		{
			if (psxCpu)
				psxCpu->Reset();
		}
		else if (Cpu)
			Cpu->Reset();
	}

	static u64 codeHashAt(int cpu, u32 pc)
	{
		u8 buf[64];
		bool all = true;
		ReadGuest(cpu == 1 ? Space::IOP : Space::EE, pc, buf, sizeof(buf), &all);
		return Hash64(buf, sizeof(buf));
	}

	// Inline probes (count/log/table triggers) are emitted only for instructions
	// that are not branch delay slots (the recompilers compile a delay slot
	// together with its branch), so a counting probe on a delay-slot PC never
	// fires. True when the instruction before pc, as it is in memory now, is a
	// branch or jump (overlay code may change that later).
	bool Run_IsDelaySlotPC(int cpu, u32 pc)
	{
		u32 op = 0;
		bool all = true;
		ReadGuest(cpu == 1 ? Space::IOP : Space::EE, pc - 4, &op, 4, &all);
		if (!all)
			return false;
		const u32 opc = op >> 26;
		switch (opc)
		{
			case 0: // SPECIAL: JR, JALR
			{
				const u32 fn = op & 0x3f;
				return fn == 8 || fn == 9;
			}
			case 1: // REGIMM: BLTZ/BGEZ(/L), BLTZAL/BGEZAL(/L)
			{
				const u32 rt = (op >> 16) & 0x1f;
				return rt <= 3 || (rt >= 16 && rt <= 19);
			}
			case 2: case 3: case 4: case 5: case 6: case 7: // J, JAL, BEQ, BNE, BLEZ, BGTZ
				return true;
			case 20: case 21: case 22: case 23: // branch-likely forms (EE only)
				return cpu != 1;
			case 16: case 17: case 18: // COPz BCzF/BCzT(/L)
				return ((op >> 21) & 0x1f) == 8;
			default:
				return false;
		}
	}

	// 0.10.0: whether code can fall into pc from the instruction before it. A stop
	// probe makes its PC a block start; where a block would otherwise run through
	// that PC, arming the probe changes that block's shape (DETERMINISM.md, "Whole
	// probe blocks"). A static test of the two instructions before pc: it says
	// "may" (data or unreachable code before pc looks the same as a fall-through).
	bool Run_PathMayRunThrough(int cpu, u32 pc)
	{
		if (!pc)
			return false;
		if (Run_IsDelaySlotPC(cpu, pc))
			return false; // a probe in a delay slot keeps upstream's shape: the branch starts the block
		if (cpu != 1 && (pc & 0xfff) == 0)
			return false; // the EE ends every block at a 4 KiB page boundary
		return !Run_IsDelaySlotPC(cpu, pc - 4); // the instruction before pc ends no block
	}

	static const char* const kRunsThroughNote = "a path may run through this PC (the instruction before it is not a branch's delay slot): while this stop probe is armed a block ends here on that path, which moves that block's cycle rounding (on the EE also an event test after more than 6 instructions). Halting is exact, and every run with the same stop probes armed is identical; against a run without the probe, cycles can differ. Prefer a PC that is only reached by branches (a loop top, a function entry)";

	// Every change to a probe slot goes through here: when its kind changes (none,
	// inline, block) the compiled code around the PC is dropped so the next
	// compile emits the right thing. batch = the caller resets the whole cache.
	template <typename F>
	static void mutateSlot(int cpu, u32 pc, bool batch, F&& fn)
	{
		auto& m = slots(cpu);
		auto it = m.find(pc);
		const int before = it == m.end() ? KIND_NONE : kindOf(it->second);
		if (it == m.end())
		{
			ProbeSlot ns;
			ns.pc = pc;
			ns.cpu = cpu;
			ns.armCodeHash = codeHashAt(cpu, pc);
			it = m.emplace(pc, ns).first;
		}
		fn(it->second);
		const int after = kindOf(it->second);
		if (after == KIND_NONE)
			m.erase(it);
		updateArmedFlags();
		if (before != after && !batch)
			invalidate(cpu, pc);
	}

	// Tables use probe triggers too (AgentWatch.cpp).
	void Probe_AddTableRef(int cpu, u32 pc)
	{
		mutateSlot(cpu, pc, false, [](ProbeSlot& s) { s.tableRefs++; });
	}
	void Probe_RemoveTableRef(int cpu, u32 pc)
	{
		mutateSlot(cpu, pc, false, [](ProbeSlot& s) { if (s.tableRefs > 0) s.tableRefs--; });
	}

	// ============================================================ run state
	struct RunState
	{
		u64 seq = 0;
		bool active = false;
		bool vsyncStop = false;
		s64 vsyncRemaining = 0;
		bool pcStop = false;
		int pcCpu = 0;
		u32 pc = 0;
		s64 pcRemaining = 0;
		bool tickStop = false;
		s64 ticksRemaining = 0;
		double startHost = 0;
		u64 startVsync = 0, startTick = 0, startEE = 0;
	};

	static RunState s_run;                 // CPU thread
	static bool s_pauseAtBoundary = false; // CPU thread
	static const char* s_pauseReason = "halt";
	static bool s_hasPendingStop = false;  // CPU thread
	static StopInfo s_pendingStop;         // CPU thread
	static u32 s_lastProbeHaltPC = 0;      // CPU thread: a probe halted this CPU at this PC
	static int s_lastProbeHaltCpu = 0;
	static bool s_lastProbeHaltValid = false;

	static std::mutex s_stopMutex;
	static std::condition_variable s_stopCv;
	static StopInfo s_lastStop;      // guarded by s_stopMutex
	static std::atomic<u64> s_runSeq{0};

	static void recordStop(const char* reason, u32 pc, int cpu, bool exact)
	{
		StopInfo st;
		st.seq = s_run.active ? s_run.seq : 0;
		st.reason = reason;
		st.pc = pc;
		st.cpu = cpu;
		st.vsync = g_vsync.load();
		st.tick = g_tick.load();
		st.eeCycle = cpuRegs.cycle;
		st.iopCycle = psxRegs.cycle;
		st.exact = exact;
		st.hostTime = NowSeconds();
		s_pendingStop = st;
		s_hasPendingStop = true;
		s_run.active = false;
		// A run's temporary stop probe is dropped in publishStop(), outside Execute.
	}

	static void publishStop()
	{
		if (!s_hasPendingStop)
			return;
		s_hasPendingStop = false;
		// A finished run's temporary stop probe goes away now (the CPU is outside Execute).
		if (s_run.pcStop)
		{
			s_run.pcStop = false;
			mutateSlot(s_run.pcCpu, s_run.pc, false, [](ProbeSlot& sl) { sl.runStop = false; });
		}
		{
			std::lock_guard<std::mutex> lock(s_stopMutex);
			s_lastStop = s_pendingStop;
		}
		s_stopCv.notify_all();
	}

	void WriteStopInfo(JW& w, const StopInfo& s)
	{
		w.key("stop");
		w.beginObject();
		w.kv("reason", s.reason);
		w.kv("cpu", s.cpu == 1 ? "iop" : "ee");
		w.kvh32("pc", s.pc);
		std::string name;
		u32 off = 0;
		if (SymbolizeAddress(s.pc, s.cpu, &name, &off))
		{
			w.kv("symbol", name);
			w.kv("symbol_offset", off);
		}
		w.kv("vsync", static_cast<unsigned long long>(s.vsync));
		w.kv("tick", static_cast<unsigned long long>(s.tick));
		w.kv("ee_cycle", static_cast<unsigned long long>(s.eeCycle));
		w.kv("iop_cycle", static_cast<unsigned long long>(s.iopCycle));
		w.kv("exact", s.exact);
		w.kv("run_seq", static_cast<unsigned long long>(s.seq));
		w.endObject();
	}

	// ============================================================ probe hit path (CPU thread, inside Execute)
	static void logCall(const ProbeSlot& p, int cpu, u32 probeId)
	{
		if (!s_calltraceHandle)
			return;
		u8 rec[64] = {};
		auto put32 = [&](int off, u32 v) { std::memcpy(rec + off, &v, 4); };
		put32(0, static_cast<u32>(s_calltraceSeq++));
		put32(4, static_cast<u32>(g_vsync.load(std::memory_order_relaxed)));
		put32(8, static_cast<u32>(g_tick.load(std::memory_order_relaxed)));
		put32(12, static_cast<u32>(cpu));
		const u64 cyc = cpu == 1 ? psxRegs.cycle : cpuRegs.cycle;
		std::memcpy(rec + 16, &cyc, 8);
		put32(24, p.pc);
		if (cpu == 1)
		{
			put32(28, psxRegs.GPR.n.ra);
			put32(32, psxRegs.GPR.n.sp);
			put32(36, psxRegs.GPR.n.a0);
			put32(40, psxRegs.GPR.n.a1);
			put32(44, psxRegs.GPR.n.a2);
			put32(48, psxRegs.GPR.n.a3);
			put32(52, psxRegs.GPR.n.v0);
		}
		else
		{
			put32(28, cpuRegs.GPR.n.ra.UL[0]);
			put32(32, cpuRegs.GPR.n.sp.UL[0]);
			put32(36, cpuRegs.GPR.n.a0.UL[0]);
			put32(40, cpuRegs.GPR.n.a1.UL[0]);
			put32(44, cpuRegs.GPR.n.a2.UL[0]);
			put32(48, cpuRegs.GPR.n.a3.UL[0]);
			put32(52, cpuRegs.GPR.n.v0.UL[0]);
		}
		put32(56, probeId);
		AsyncWriter::Get().Write(s_calltraceHandle, rec, sizeof(rec));
	}

	static int onHit(ProbeSlot& p, int cpu)
	{
		const u64 v = g_vsync.load(std::memory_order_relaxed);
		if (p.hits++ == 0)
		{
			p.firstVsync = v;
			p.firstTick = g_tick.load(std::memory_order_relaxed);
		}
		p.lastVsync = v;
		if (p.tick)
			g_tick.fetch_add(1, std::memory_order_relaxed);
		if (p.logRefs)
			logCall(p, cpu, 0);
		if (p.tableRefs)
			Tables_OnProbeHit(cpu, p.pc);

		const char* reason = nullptr;
		if (p.stopRefs)
			reason = "probe";
		if (s_run.active)
		{
			if (s_run.pcStop && s_run.pcCpu == cpu && s_run.pc == p.pc && --s_run.pcRemaining <= 0)
				reason = "pc";
			if (s_run.tickStop && p.tick && --s_run.ticksRemaining <= 0)
				reason = "tick";
		}
		if (reason)
		{
			recordStop(reason, p.pc, cpu, true);
			s_lastProbeHaltPC = p.pc;
			s_lastProbeHaltCpu = cpu;
			s_lastProbeHaltValid = true;
			return PROBE_HALT;
		}
		return PROBE_CONTINUE;
	}

	static bool isBranch(u32 pc)
	{
		u32 avail = 0;
		const u8* p = GuestPtr(Space::EE, pc, &avail);
		if (!p || avail < 4)
			return false;
		u32 op;
		std::memcpy(&op, p, 4);
		const R5900::OPCODE& opcode = R5900::GetInstruction(op);
		if ((opcode.flags == (IS_BRANCH | BRANCHTYPE_SYSCALL)) || (opcode.flags == (IS_BRANCH | BRANCHTYPE_ERET)))
			return false;
		return (opcode.flags & IS_BRANCH) != 0;
	}

	// Block probes: called from the breakpoint check at the start of the probe's
	// block (inline probes at the same PC are counted by their own call).
	int OnEEBreakpointCheck(u32 pc)
	{
		int result = PROBE_NONE;
		auto it = s_eeProbes.find(pc);
		if (it != s_eeProbes.end() && kindOf(it->second) == KIND_BLOCK)
			result = onHit(it->second, 0);
		if (result != PROBE_HALT)
		{
			auto ds = s_eeProbes.find(pc + 4);
			if (ds != s_eeProbes.end() && kindOf(ds->second) == KIND_BLOCK && isBranch(pc))
			{
				const int r = onHit(ds->second, 0);
				result = (r == PROBE_HALT) ? PROBE_HALT : PROBE_CONTINUE;
			}
		}
		return result;
	}

	int OnIOPBreakpointCheck(u32 pc)
	{
		auto it = s_iopProbes.find(pc);
		if (it == s_iopProbes.end() || kindOf(it->second) != KIND_BLOCK)
			return PROBE_NONE;
		return onHit(it->second, 1);
	}

	// Inline probes: called from the middle of a block (registers flushed, PC set).
	// They never halt. The cycle counter here is the containing block's start.
	void OnEEInlineProbe()
	{
		auto it = s_eeProbes.find(cpuRegs.pc);
		if (it != s_eeProbes.end() && kindOf(it->second) == KIND_INLINE)
			onHit(it->second, 0);
	}

	void OnIOPInlineProbe()
	{
		auto it = s_iopProbes.find(psxRegs.pc);
		if (it != s_iopProbes.end() && kindOf(it->second) == KIND_INLINE)
			onHit(it->second, 1);
	}

	// ============================================================ vsync / boundary hooks
	void Run_OnVSync()
	{
		if (s_run.active && s_run.vsyncStop && --s_run.vsyncRemaining <= 0)
		{
			recordStop("vsync", cpuRegs.pc, 0, true);
			s_pauseAtBoundary = true;
			s_pauseReason = "vsync";
			RequestExecuteExit();
		}
	}

	bool Run_PauseAtBoundary()
	{
		if (!s_pauseAtBoundary)
			return false;
		s_pauseAtBoundary = false;
		if (!s_hasPendingStop)
			recordStop(s_pauseReason, cpuRegs.pc, 0, true);
		VMManager::SetPaused(true);
		publishStop();
		return true;
	}

	void Run_OnExecuteReturned()
	{
		if (s_pauseAtBoundary)
			return; // published at the boundary, after the pause
		if (s_hasPendingStop)
		{
			publishStop();
			return;
		}
		if (s_run.active && VMManager::HasValidVM() && VMManager::GetState() == VMState::Paused)
		{
			const bool bp = CBreakPoints::GetBreakpointTriggered();
			const bool iop = bp && CBreakPoints::GetBreakpointTriggeredCpu() == BREAKPOINT_IOP;
			recordStop(bp ? "breakpoint" : "pause", iop ? psxRegs.pc : cpuRegs.pc, iop ? 1 : 0, true);
			publishStop();
		}
	}

	void Run_NoteHaltAt(u32 pc)
	{
		s_lastProbeHaltPC = pc;
		s_lastProbeHaltCpu = 0;
		s_lastProbeHaltValid = true;
	}

	// Used by AgentWatch.cpp when a memwatch with stop:true fires.
	void Run_RecordExternalStop(const char* reason, u32 pc, int cpu, bool exact)
	{
		recordStop(reason, pc, cpu, exact);
	}

	void Run_OnCPUShutdown()
	{
		if (s_calltraceHandle)
		{
			AsyncWriter::Get().Close(s_calltraceHandle);
			s_calltraceHandle = 0;
		}
		s_eeProbes.clear();
		s_iopProbes.clear();
		s_probeRegs.clear();
		updateArmedFlags();
		s_run = {};
		{
			std::lock_guard<std::mutex> lock(s_stopMutex);
			s_lastStop.seq = ~0ull; // release any waiter
			s_lastStop.reason = "shutdown";
		}
		s_stopCv.notify_all();
	}

	// Resumes a paused VM. A probe that halted the EE at the current PC must not
	// fire again for the same execution (skip-first), but a VM paused at a vsync
	// whose next PC happens to be a probe PC must still count that hit.
	static void resumeFromPause()
	{
		if (!VMPaused())
			return;
		if (s_lastProbeHaltValid)
		{
			// A probe halted this CPU at this PC: do not count/halt the same execution again.
			if (s_lastProbeHaltCpu == 1 && s_lastProbeHaltPC == psxRegs.pc)
				CBreakPoints::SetSkipFirst(BREAKPOINT_IOP, psxRegs.pc);
			else if (s_lastProbeHaltCpu == 0 && s_lastProbeHaltPC == cpuRegs.pc)
				CBreakPoints::SetSkipFirst(BREAKPOINT_EE, cpuRegs.pc);
		}
		else if (CBreakPoints::GetBreakpointTriggered())
		{
			// An upstream (v1) breakpoint halted the VM: same rule, on its CPU.
			if (CBreakPoints::GetBreakpointTriggeredCpu() == BREAKPOINT_IOP)
				CBreakPoints::SetSkipFirst(BREAKPOINT_IOP, psxRegs.pc);
			else
				CBreakPoints::SetSkipFirst(BREAKPOINT_EE, cpuRegs.pc);
		}
		s_lastProbeHaltValid = false;
		CBreakPoints::SetBreakpointTriggered(false);
		VMManager::SetPaused(false);
	}

	// ============================================================ commands
	static int reqCpu(const JV& req)
	{
		const JV* c = req.get("cpu");
		return (c && c->isString() && (c->s == "iop" || c->s == "IOP" || c->s == "r3000")) ? 1 : 0;
	}

	static void writeRunResult(JW& w, const StopInfo& st, u64 startVsync, u64 startTick, double t0)
	{
		WriteStopInfo(w, st);
		const double el = NowSeconds() - t0;
		w.kvd("elapsed_s", el, 4);
		w.kv("vsyncs_run", static_cast<unsigned long long>(st.vsync >= startVsync ? st.vsync - startVsync : 0));
		w.kv("ticks_run", static_cast<unsigned long long>(st.tick >= startTick ? st.tick - startTick : 0));
		if (el > 0)
			w.kvd("vsyncs_per_s", static_cast<double>(st.vsync - startVsync) / el, 2);
	}

	static bool waitStop(u64 seq, double timeoutS, StopInfo* out)
	{
		// A client blocked in a long run is active: keep the lease alive.
		const double deadline = NowSeconds() + timeoutS;
		std::unique_lock<std::mutex> lock(s_stopMutex);
		for (;;)
		{
			if (s_lastStop.seq >= seq)
			{
				*out = s_lastStop;
				return true;
			}
			const double left = deadline - NowSeconds();
			if (left <= 0)
				return false;
			s_stopCv.wait_for(lock, std::chrono::duration<double>(std::min(left, 1.0)),
				[&]() { return s_lastStop.seq >= seq; });
			NoteClientActivity();
		}
	}

	// Pauses at the next Execute boundary (or reports the current state if parked).
	static StopInfo haltNow(const char* reason)
	{
		StopInfo st;
		u64 seq = 0;
		bool already = false;
		RunOnCPU([&]() {
			if (!VMValid())
				return;
			if (VMPaused() && !InExecute())
			{
				already = true;
				st.reason = "already_paused";
				st.pc = cpuRegs.pc;
				st.vsync = g_vsync.load();
				st.tick = g_tick.load();
				st.eeCycle = cpuRegs.cycle;
				st.iopCycle = psxRegs.cycle;
				st.exact = true;
				return;
			}
			if (!s_run.active)
			{
				s_run = {};
				s_run.seq = ++s_runSeq;
				s_run.active = true;
			}
			seq = s_run.seq;
			s_pauseAtBoundary = true;
			s_pauseReason = reason;
			RequestExecuteExit();
		});
		if (already || seq == 0)
			return st;
		if (!waitStop(seq, 30.0, &st))
		{
			st.reason = "halt_timeout";
			st.exact = false;
		}
		WaitParked();
		return st;
	}

	std::string Cmd_Halt(const JV&, std::string*)
	{
		if (!VMValid())
			return ReplyError("no VM");
		const double t0 = NowSeconds();
		StopInfo st = haltNow("halt");
		JW w;
		w.beginObject();
		w.kv("ok", true);
		WriteStopInfo(w, st);
		w.kvd("elapsed_s", NowSeconds() - t0, 4);
		w.endObject();
		return w.take();
	}

	// Parses run's `until` into r (vsyncs/frames, pc + hits, ticks).
	static bool parseUntil(const JV* until, const JV& req, RunState* rp, std::string* err)
	{
		RunState& r = *rp;
		if (!until || !until->isObject())
		{
			*err = "until: {vsyncs:N} | {frames:N} | {pc:X|\"name\", hits:N, cpu} | {ticks:N}";
			return false;
		}
		if (const JV* v = until->get("vsyncs") ? until->get("vsyncs") : until->get("frames"))
		{
			u64 n = 0;
			if (!v->toU64(&n) || n == 0)
			{
				*err = "vsyncs must be >= 1";
				return false;
			}
			r.vsyncStop = true;
			r.vsyncRemaining = static_cast<s64>(n);
		}
		if (const JV* v = until->get("pc"))
		{
			r.pcCpu = until->get("cpu") && until->get("cpu")->isString() && until->get("cpu")->s == "iop" ? 1 : reqCpu(req);
			std::string e;
			if (!ResolveAddress(v, r.pcCpu, &r.pc, &e))
			{
				*err = "until.pc: " + e;
				return false;
			}
			u64 hits = 1;
			if (const JV* h = until->get("hits"))
				h->toU64(&hits);
			if (hits == 0)
				hits = 1;
			r.pcStop = true;
			r.pcRemaining = static_cast<s64>(hits);
		}
		if (const JV* v = until->get("ticks"))
		{
			u64 n = 0;
			if (!v->toU64(&n) || n == 0)
			{
				*err = "ticks must be >= 1";
				return false;
			}
			if (g_tickPC.load() == 0)
			{
				*err = "no tick PC set (set_tick_pc first)";
				return false;
			}
			r.tickStop = true;
			r.ticksRemaining = static_cast<s64>(n);
		}
		if (!r.vsyncStop && !r.pcStop && !r.tickStop)
		{
			*err = "until needs vsyncs/frames, pc or ticks";
			return false;
		}
		return true;
	}

	// CPU thread, VM parked: installs r as the active run and resumes (Cmd_Run, Cmd_StepTicks).
	static u64 startRunOnCPU(RunState r, double t0, u64* startVsync, u64* startTick)
	{
		r.seq = ++s_runSeq;
		r.active = true;
		r.startHost = t0;
		r.startVsync = *startVsync = g_vsync.load();
		r.startTick = *startTick = g_tick.load();
		r.startEE = cpuRegs.cycle;
		if (s_run.pcStop && s_run.active)
		{
			// A previous run's temporary probe.
			s_run.pcStop = false;
			mutateSlot(s_run.pcCpu, s_run.pc, false, [](ProbeSlot& sl) { sl.runStop = false; });
		}
		s_run = r;
		if (r.pcStop)
			mutateSlot(r.pcCpu, r.pc, false, [](ProbeSlot& sl) { sl.runStop = true; });
		resumeFromPause();
		return r.seq;
	}

	std::string Cmd_Run(const JV& req, std::string*)
	{
		if (!VMValid())
			return ReplyError("no VM");
		RunState r;
		std::string err;
		if (!parseUntil(req.get("until"), req, &r, &err))
			return ReplyError(err);
		double timeout = 120.0;
		if (const JV* t = req.get("timeout_s"))
			t->toDouble(&timeout);
		const bool async = req.get("async") && req.get("async")->b;
		const bool haltOnTimeout = !req.get("halt_on_timeout") || req.get("halt_on_timeout")->b;

		u64 seq = 0, startVsync = 0, startTick = 0;
		const double t0 = NowSeconds();
		RunOnCPU([&]() {
			if (!VMValid())
				return;
			seq = startRunOnCPU(r, t0, &startVsync, &startTick);
		});
		if (seq == 0)
			return ReplyError("no VM");

		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.kv("run_seq", static_cast<unsigned long long>(seq));
		if (async)
		{
			w.kv("async", true);
			w.endObject();
			return w.take();
		}
		StopInfo st;
		if (!waitStop(seq, timeout, &st))
		{
			if (haltOnTimeout)
			{
				st = haltNow("timeout");
				st.reason = "timeout";
			}
			else
			{
				st.reason = "timeout_running";
				st.vsync = g_vsync.load();
				st.tick = g_tick.load();
			}
		}
		writeRunResult(w, st, startVsync, startTick, t0);
		w.endObject();
		return w.take();
	}

	void Run_Sequence(u64* lastStarted, u64* lastStopped)
	{
		*lastStarted = s_runSeq.load();
		std::lock_guard<std::mutex> lock(s_stopMutex);
		*lastStopped = s_lastStop.seq;
	}

	std::string Cmd_RunWait(const JV& req, std::string*)
	{
		u64 seq = 0;
		if (const JV* s = req.get("run_seq"))
			s->toU64(&seq);
		double timeout = 60.0;
		if (const JV* t = req.get("timeout_s"))
			t->toDouble(&timeout);
		const double t0 = NowSeconds();
		StopInfo st;
		JW w;
		w.beginObject();
		if (!waitStop(seq, timeout, &st))
		{
			w.kv("ok", true);
			w.kv("stopped", false);
			w.endObject();
			return w.take();
		}
		w.kv("ok", true);
		w.kv("stopped", true);
		WriteStopInfo(w, st);
		w.kvd("waited_s", NowSeconds() - t0, 4);
		w.endObject();
		return w.take();
	}

	// ============================================================ step_ticks (0.3.0)
	// One closed-loop step in one request on the caller's connection: refuse
	// unless the VM is parked; set the v1 pad hold exactly as pad_set would (it
	// reaches the controller at the next vsync start, inside the step, the same
	// point a pad_set sent while paused reaches it); run with run's stop
	// semantics; then, still parked, read memory / hash regions / read the pad.
	static std::string base64Encode(const u8* d, size_t n)
	{
		static const char* tbl = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
		std::string out;
		out.reserve((n + 2) / 3 * 4);
		size_t i = 0;
		for (; i + 2 < n; i += 3)
		{
			const u32 v = (u32(d[i]) << 16) | (u32(d[i + 1]) << 8) | d[i + 2];
			out += tbl[(v >> 18) & 63];
			out += tbl[(v >> 12) & 63];
			out += tbl[(v >> 6) & 63];
			out += tbl[v & 63];
		}
		if (i < n)
		{
			u32 v = u32(d[i]) << 16;
			if (i + 1 < n)
				v |= u32(d[i + 1]) << 8;
			out += tbl[(v >> 18) & 63];
			out += tbl[(v >> 12) & 63];
			out += (i + 1 < n) ? tbl[(v >> 6) & 63] : '=';
			out += '=';
		}
		return out;
	}

	struct StepRead
	{
		Space sp = Space::EE;
		u32 addr = 0;
		u32 len = 0;
	};

	static bool parseStepRead(const JV& v, StepRead* out, std::string* err)
	{
		const JV* a = nullptr;
		const JV* l = nullptr;
		std::string space = "ee";
		if (v.isArray())
		{
			if (v.a.size() < 2 || v.a.size() > 3)
			{
				*err = "reads: each entry is [addr, len] or [addr, len, space] or {addr, len, space}";
				return false;
			}
			a = &v.a[0];
			l = &v.a[1];
			if (v.a.size() == 3)
				space = v.a[2].s;
		}
		else if (v.isObject())
		{
			a = v.get("addr");
			l = v.get("len");
			if (const JV* sp = v.get("space"))
				space = sp->s;
		}
		if (!a || !l)
		{
			*err = "reads: each entry is [addr, len] or [addr, len, space] or {addr, len, space}";
			return false;
		}
		if (!ParseSpace(space, &out->sp) || out->sp == Space::GSVRAM)
		{
			*err = "reads: space must be ee, iop or spu2 (got '" + space + "')";
			return false;
		}
		std::string e;
		if (!ResolveAddress(a, out->sp == Space::IOP ? 1 : 0, &out->addr, &e))
		{
			*err = "reads: addr: " + e;
			return false;
		}
		u64 n = 0;
		if (!l->toU64(&n) || n == 0 || n > (1u << 20))
		{
			*err = "reads: len must be 1..1048576";
			return false;
		}
		out->len = static_cast<u32>(n);
		return true;
	}

	std::string Cmd_StepTicks(const JV& req, std::string*)
	{
		if (!VMValid())
			return ReplyError("no VM");
		std::string err;

		// ---- what to run: ticks N (default 1), or a full run-style `until`
		RunState r;
		if (const JV* until = req.get("until"))
		{
			if (!parseUntil(until, req, &r, &err))
				return ReplyError(err);
		}
		else
		{
			u64 n = 1;
			if (const JV* t = req.get("ticks"); t && !(t->toU64(&n) && n >= 1))
				return ReplyError("ticks must be >= 1");
			if (g_tickPC.load() == 0)
				return ReplyError("no tick PC set (set_tick_pc first)");
			r.tickStop = true;
			r.ticksRemaining = static_cast<s64>(n);
		}

		// ---- pad: absent/null = leave the hold as it is; {clear:true} = pad_set {clear:true}
		bool padSet = false, padClear = false;
		int padPort = 0;
		u32 padButtons = 0;
		u8 padLx = 0x7f, padLy = 0x7f, padRx = 0x7f, padRy = 0x7f;
		if (const JV* p = req.get("pad"); p && !p->isNull())
		{
			if (!p->isObject())
				return ReplyError("pad: {buttons, lx, ly, rx, ry, port} or {clear:true}");
			padSet = true;
			padClear = p->get("clear") && p->get("clear")->b;
			auto num = [&](const char* k, u64 def, u64 max, u64* out) -> bool {
				*out = def;
				if (const JV* v = p->get(k))
				{
					if (!v->toU64(out) || *out > max)
					{
						err = std::string("pad.") + k + " out of range";
						return false;
					}
				}
				return true;
			};
			u64 b, lx, ly, rx, ry, port;
			if (!num("buttons", 0, 0xFFFF, &b) || !num("lx", 0x7f, 0xFF, &lx) || !num("ly", 0x7f, 0xFF, &ly) ||
				!num("rx", 0x7f, 0xFF, &rx) || !num("ry", 0x7f, 0xFF, &ry) || !num("port", 0, 7, &port))
				return ReplyError(err);
			padButtons = static_cast<u32>(b);
			padLx = static_cast<u8>(lx);
			padLy = static_cast<u8>(ly);
			padRx = static_cast<u8>(rx);
			padRy = static_cast<u8>(ry);
			padPort = static_cast<int>(port);
		}

		// ---- pads (0.11.0): holds on several pad slots at once, {"0": {buttons, lx, ly, rx, ry}, "1": {clear:true}}
		// (the same per-slot states an input timeline's `ports` and the input log's every-slot file carry).
		// Slots that are not named keep their hold.
		struct SlotPad
		{
			int slot = 0;
			bool clear = false;
			u32 buttons = 0;
			u8 lx = 0x7f, ly = 0x7f, rx = 0x7f, ry = 0x7f;
		};
		std::vector<SlotPad> slotPads;
		if (const JV* ps = req.get("pads"); ps && !ps->isNull())
		{
			static const char* const shape = "pads: {\"<slot 0..7>\": {buttons, lx, ly, rx, ry} or {clear:true}, ...}";
			if (padSet)
				return ReplyError("give pad (one slot, the v1 hold) or pads (several slots), not both");
			if (!ps->isObject() || ps->o.empty())
				return ReplyError(shape);
			for (const auto& kv : ps->o)
			{
				char* end = nullptr;
				const unsigned long slot = std::strtoul(kv.first.c_str(), &end, 10);
				if (kv.first.empty() || !end || *end != '\0' || slot > 7 || !kv.second.isObject())
					return ReplyError(shape);
				SlotPad sp;
				sp.slot = static_cast<int>(slot);
				sp.clear = kv.second.get("clear") && kv.second.get("clear")->b;
				const char* keys[5] = {"buttons", "lx", "ly", "rx", "ry"};
				u64 vals[5] = {0, 0x7f, 0x7f, 0x7f, 0x7f};
				for (int i = 0; i < 5; i++)
				{
					if (const JV* v = kv.second.get(keys[i]))
					{
						if (!v->toU64(&vals[i]) || vals[i] > (i == 0 ? 0xFFFFu : 0xFFu))
							return ReplyError("pads." + kv.first + "." + keys[i] + " out of range");
					}
				}
				sp.buttons = static_cast<u32>(vals[0]);
				sp.lx = static_cast<u8>(vals[1]);
				sp.ly = static_cast<u8>(vals[2]);
				sp.rx = static_cast<u8>(vals[3]);
				sp.ry = static_cast<u8>(vals[4]);
				slotPads.push_back(sp);
			}
		}

		// ---- reads at the stop
		std::vector<StepRead> reads;
		u64 readTotal = 0;
		if (const JV* rd = req.get("reads"); rd && !rd->isNull())
		{
			if (!rd->isArray())
				return ReplyError("reads: [[addr, len], ...]");
			for (const auto& v : rd->a)
			{
				StepRead sr;
				if (!parseStepRead(v, &sr, &err))
					return ReplyError(err);
				readTotal += sr.len;
				reads.push_back(sr);
			}
			if (readTotal > (1u << 20))
				return ReplyError("reads: at most 1 MiB in all (use mem_read as:\"blob\" for more)");
		}
		bool b64 = false;
		if (const JV* f = req.get("read_format"))
		{
			if (f->s == "base64")
				b64 = true;
			else if (f->s != "hex")
				return ReplyError("read_format: hex (default) or base64");
		}

		// ---- region hashes at the stop
		bool doHash = false;
		std::vector<std::string> hashNames;
		if (const JV* h = req.get("hash"); h && !h->isNull() && !(h->isBool() && !h->b))
		{
			if (!h->isArray() && !h->isBool())
				return ReplyError("hash: true (the default regions) or [region names]");
			if (!Store_ParseRegionList(h->isArray() ? h : nullptr, &hashNames, &err))
				return ReplyError("hash: " + err);
			doHash = true;
		}

		double timeout = 120.0;
		if (const JV* t = req.get("timeout_s"))
			t->toDouble(&timeout);
		const bool haltOnTimeout = !req.get("halt_on_timeout") || req.get("halt_on_timeout")->b;

		// ---- one CPU-thread transaction: check parked, set the pad, start the run
		u64 seq = 0, startVsync = 0, startTick = 0;
		std::string refuse;
		const double t0 = NowSeconds();
		RunOnCPU([&]() {
			if (!VMValid())
			{
				refuse = "no VM";
				return;
			}
			if (!VMPaused() || InExecute())
			{
				refuse = "the VM is running: step_ticks needs a paused VM (halt first)";
				return;
			}
			if (s_run.active)
			{
				refuse = "a run is still active (run_wait or halt first)";
				return;
			}
			if ((padSet || !slotPads.empty()) && Input_BlocksV1Pad())
			{
				refuse = "an input timeline or frame-store replay owns the pad (input_timeline {mode:\"clear\"} first)";
				return;
			}
			if (padSet)
				DebugServer::SetPadHold(padClear, padPort, padButtons, padLx, padLy, padRx, padRy);
			for (const SlotPad& sp : slotPads)
				DebugServer::SetPadHoldSlot(sp.slot, sp.clear, sp.buttons, sp.lx, sp.ly, sp.rx, sp.ry);
			seq = startRunOnCPU(r, t0, &startVsync, &startTick);
		});
		if (!refuse.empty())
			return ReplyError(refuse);
		if (seq == 0)
			return ReplyError("no VM");

		StopInfo st;
		if (!waitStop(seq, timeout, &st))
		{
			if (haltOnTimeout)
			{
				st = haltNow("timeout");
				st.reason = "timeout";
			}
			else
			{
				st.reason = "timeout_running";
				st.vsync = g_vsync.load();
				st.tick = g_tick.load();
			}
		}

		// ---- at the stop, on the CPU thread (the VM is parked unless timeout_running)
		bool paused = false;
		std::vector<std::vector<u8>> data(reads.size());
		std::vector<bool> mapped(reads.size(), true);
		std::vector<RegionHashOut> hashes;
		u64 root = 0;
		u16 nowButtons = 0;
		u8 nowLx = 0x7f, nowLy = 0x7f, nowRx = 0x7f, nowRy = 0x7f;
		const DebugServer::PadHold hold = DebugServer::GetPadHold();
		// 0.11.0: every slot that has a hold (the v1 one or one of its own), when pads was given
		// or such a hold exists; with the controller as it stands at the stop.
		struct SlotNow
		{
			DebugServer::PadHold hold;
			u16 buttons = 0;
			u8 lx = 0x7f, ly = 0x7f, rx = 0x7f, ry = 0x7f;
		};
		std::vector<SlotNow> slotNow;
		if (!slotPads.empty() || DebugServer::PadSlotHoldMask() != 0)
		{
			for (int slot = 0; slot < 8; slot++)
			{
				SlotNow sn;
				sn.hold = DebugServer::GetPadHoldSlot(slot);
				const bool named = std::any_of(slotPads.begin(), slotPads.end(), [&](const SlotPad& sp) { return sp.slot == slot; });
				if (sn.hold.holding || named)
					slotNow.push_back(sn);
			}
		}
		RunOnCPU([&]() {
			if (!VMValid())
				return;
			paused = VMPaused() && !InExecute();
			if (!paused)
				return;
			for (SlotNow& sn : slotNow)
				Input_ReadPad(sn.hold.port, &sn.buttons, &sn.lx, &sn.ly, &sn.rx, &sn.ry);
			for (size_t i = 0; i < reads.size(); i++)
			{
				data[i].resize(reads[i].len);
				bool all = true;
				ReadGuest(reads[i].sp, reads[i].addr, data[i].data(), reads[i].len, &all);
				mapped[i] = all;
			}
			if (doHash)
				Store_HashNow(hashNames, &hashes, &root, nullptr);
			Input_ReadPad(hold.port, &nowButtons, &nowLx, &nowLy, &nowRx, &nowRy);
		});

		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.kv("run_seq", static_cast<unsigned long long>(seq));
		writeRunResult(w, st, startVsync, startTick, t0);
		w.kv("paused", paused);
		w.key("pad");
		w.beginObject();
		w.kv("holding", hold.holding);
		w.kv("port", hold.port);
		if (hold.holding)
		{
			w.kvh32("buttons", hold.buttons);
			w.kv("lx", static_cast<int>(hold.lx));
			w.kv("ly", static_cast<int>(hold.ly));
			w.kv("rx", static_cast<int>(hold.rx));
			w.kv("ry", static_cast<int>(hold.ry));
		}
		w.kv("owned_by_timeline", Input_BlocksV1Pad());
		if (paused)
		{
			w.key("now");
			w.beginObject();
			w.kvh32("buttons", nowButtons);
			w.kv("lx", static_cast<int>(nowLx));
			w.kv("ly", static_cast<int>(nowLy));
			w.kv("rx", static_cast<int>(nowRx));
			w.kv("ry", static_cast<int>(nowRy));
			w.endObject();
		}
		w.endObject();
		if (!slotNow.empty())
		{
			w.key("pads");
			w.beginArray();
			for (const SlotNow& sn : slotNow)
			{
				w.beginObject();
				w.kv("port", sn.hold.port);
				w.kv("holding", sn.hold.holding);
				if (sn.hold.holding)
				{
					w.kvh32("buttons", sn.hold.buttons);
					w.kv("lx", static_cast<int>(sn.hold.lx));
					w.kv("ly", static_cast<int>(sn.hold.ly));
					w.kv("rx", static_cast<int>(sn.hold.rx));
					w.kv("ry", static_cast<int>(sn.hold.ry));
				}
				if (paused)
				{
					w.key("now");
					w.beginObject();
					w.kvh32("buttons", sn.buttons);
					w.kv("lx", static_cast<int>(sn.lx));
					w.kv("ly", static_cast<int>(sn.ly));
					w.kv("rx", static_cast<int>(sn.rx));
					w.kv("ry", static_cast<int>(sn.ry));
					w.endObject();
				}
				w.endObject();
			}
			w.endArray();
		}
		if (paused && !reads.empty())
		{
			w.kv("read_format", b64 ? "base64" : "hex");
			w.key("reads");
			w.beginArray();
			for (size_t i = 0; i < reads.size(); i++)
				w.str(b64 ? base64Encode(data[i].data(), data[i].size()) : HexEncode(data[i].data(), data[i].size()));
			w.endArray();
			bool allMapped = true;
			for (bool m : mapped)
				allMapped = allMapped && m;
			w.kv("reads_all_mapped", allMapped);
		}
		if (paused && doHash)
		{
			w.key("hashes");
			w.beginObject();
			for (const auto& h : hashes)
				w.kvh64(h.name, h.hash);
			w.endObject();
			w.kvh64("root_hash", root);
		}
		w.endObject();
		return w.take();
	}

	std::string Cmd_SetTickPC(const JV& req, std::string*)
	{
		const int cpu = reqCpu(req);
		u32 pc = 0;
		std::string err;
		const JV* p = req.get("pc");
		if (p && !(p->isNumber() && p->u == 0) && !ResolveAddress(p, cpu, &pc, &err))
			return ReplyError("pc: " + err);
		const bool reset = !req.get("reset") || req.get("reset")->b;
		RunOnCPU([&]() {
			const u32 old = g_tickPC.load();
			const int oldCpu = g_tickCpu.load();
			if (old)
				mutateSlot(oldCpu, old, false, [](ProbeSlot& sl) { sl.tick = false; });
			g_tickPC.store(pc);
			g_tickCpu.store(cpu);
			if (pc)
				mutateSlot(cpu, pc, false, [](ProbeSlot& sl) { sl.tick = true; });
			if (reset)
				g_tick.store(0);
		});
		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.kvh32("tick_pc", pc);
		w.kv("cpu", cpu == 1 ? "iop" : "ee");
		w.kv("tick", static_cast<unsigned long long>(g_tick.load()));
		// 0.10.0: the one case in which arming the tick PC is not timing-neutral.
		bool through = false;
		if (pc)
			RunOnCPU([&]() { through = Run_PathMayRunThrough(cpu, pc); });
		w.kv("path_may_run_through", through);
		if (through)
			w.kv("timing_note", kRunsThroughNote);
		w.endObject();
		return w.take();
	}

	std::string Cmd_ProbeAdd(const JV& req, std::string*)
	{
		const int cpu = reqCpu(req);
		std::vector<u32> pcs;
		std::string err;
		auto addOne = [&](const JV* v) -> bool {
			u32 a = 0;
			if (!ResolveAddress(v, cpu, &a, &err))
				return false;
			pcs.push_back(a);
			return true;
		};
		if (const JV* p = req.get("pc"))
		{
			if (!addOne(p))
				return ReplyError("pc: " + err);
		}
		for (const char* key : {"pcs", "names"})
		{
			if (const JV* arr = req.get(key))
			{
				if (!arr->isArray())
					return ReplyError(std::string(key) + ": array");
				for (const auto& v : arr->a)
				{
					if (!addOne(&v))
						return ReplyError(std::string(key) + ": " + err);
				}
			}
		}
		if (pcs.empty())
			return ReplyError("give pc, pcs:[...] or names:[...]");
		if (pcs.size() > 65536)
			return ReplyError("at most 65536 probes per call");
		std::string action = req.get("action") && req.get("action")->isString() ? req.get("action")->s : "count";
		u32 actions = 0;
		if (action == "count")
			actions = ACT_COUNT;
		else if (action == "log")
			actions = ACT_COUNT | ACT_LOG;
		else if (action == "stop")
			actions = ACT_COUNT | ACT_STOP;
		else
			return ReplyError("action: count | log | stop");
		std::string tracePath;
		if (actions & ACT_LOG)
		{
			const JV* p = req.get("path");
			if (!s_calltraceHandle)
			{
				if (!p || !p->isString())
					return ReplyError("action log needs path (the call-trace file, 64-byte records)");
				if (!ResolveWritePath(p->s, true, &tracePath, &err))
					return ReplyError(err);
			}
		}
		const std::string label = req.get("label") && req.get("label")->isString() ? req.get("label")->s : "";

		std::vector<u32> ids;
		std::vector<u32> delaySlots;
		std::vector<u32> throughPcs; // 0.10.0: stop probes at PCs a path may run through
		size_t armed = 0;
		double tArm = 0;
		RunOnCPU([&]() {
			const double t0 = NowSeconds();
			if (!(actions & ACT_STOP))
			{
				for (u32 pc : pcs)
				{
					if (Run_IsDelaySlotPC(cpu, pc))
						delaySlots.push_back(pc);
				}
			}
			else
			{
				for (u32 pc : pcs)
					if (Run_PathMayRunThrough(cpu, pc))
						throughPcs.push_back(pc);
			}
			if (!tracePath.empty() && !s_calltraceHandle)
			{
				std::string e;
				s_calltraceHandle = AsyncWriter::Get().Open(tracePath, true, &e);
				s_calltracePath = tracePath;
				s_calltraceSeq = 0;
			}
			const bool batch = pcs.size() > 64;
			for (u32 pc : pcs)
			{
				const bool existed = Run_ProbeArmedAt(cpu, pc);
				mutateSlot(cpu, pc, batch, [&](ProbeSlot& s) {
					if (actions & ACT_COUNT)
						s.countRefs++;
					if (actions & ACT_LOG)
						s.logRefs++;
					if (actions & ACT_STOP)
						s.stopRefs++;
				});
				if (!existed)
					armed++;
				ProbeReg reg;
				reg.id = s_nextProbeId++;
				reg.cpu = cpu;
				reg.pc = pc;
				reg.actions = actions;
				reg.label = label;
				s_probeRegs[reg.id] = reg;
				ids.push_back(reg.id);
			}
			if (batch)
				invalidateAll(cpu);
			tArm = NowSeconds() - t0;
		});
		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.key("ids");
		w.beginArray();
		for (u32 id : ids)
			w.u64v(id);
		w.endArray();
		w.kv("newly_armed", static_cast<unsigned long long>(armed));
		w.kvd("arm_ms", tArm * 1000.0, 3);
		if (!s_calltracePath.empty())
			w.kv("calltrace", s_calltracePath);
		if (!delaySlots.empty())
		{
			// Armed anyway (the code there may change), but as things stand these
			// count/log probes will never fire: see API.md "Probes".
			w.key("delay_slot_pcs");
			w.beginArray();
			for (size_t i = 0; i < delaySlots.size() && i < 256; i++)
				w.hex32(delaySlots[i]);
			w.endArray();
			w.kv("delay_slot_count", static_cast<unsigned long long>(delaySlots.size()));
			w.kv("warning", "count/log probes on a branch delay slot never fire (inline probes are not emitted in delay slots); probe the branch instead, or use action stop");
		}
		if (!throughPcs.empty())
		{
			w.key("run_through_pcs");
			w.beginArray();
			for (size_t i = 0; i < throughPcs.size() && i < 256; i++)
				w.hex32(throughPcs[i]);
			w.endArray();
			w.kv("run_through_count", static_cast<unsigned long long>(throughPcs.size()));
			w.kv("timing_note", kRunsThroughNote);
		}
		w.endObject();
		return w.take();
	}

	std::string Cmd_ProbeRemove(const JV& req, std::string*)
	{
		std::vector<u32> ids;
		bool all = false;
		if (const JV* i = req.get("id"))
		{
			u64 v = 0;
			i->toU64(&v);
			ids.push_back(static_cast<u32>(v));
		}
		if (const JV* arr = req.get("ids"))
		{
			for (const auto& v : arr->a)
			{
				u64 x = 0;
				v.toU64(&x);
				ids.push_back(static_cast<u32>(x));
			}
		}
		if (const JV* a = req.get("all"))
			all = a->b;
		size_t removed = 0;
		RunOnCPU([&]() {
			std::vector<u32> todo = ids;
			if (all)
			{
				todo.clear();
				for (auto& kv : s_probeRegs)
					todo.push_back(kv.first);
			}
			const bool batch = todo.size() > 64;
			for (u32 id : todo)
			{
				auto it = s_probeRegs.find(id);
				if (it == s_probeRegs.end())
					continue;
				const ProbeReg reg = it->second;
				s_probeRegs.erase(it);
				if (Run_ProbeArmedAt(reg.cpu, reg.pc))
				{
					mutateSlot(reg.cpu, reg.pc, batch, [&](ProbeSlot& sl) {
						if (reg.actions & ACT_COUNT)
							sl.countRefs--;
						if (reg.actions & ACT_LOG)
							sl.logRefs--;
						if (reg.actions & ACT_STOP)
							sl.stopRefs--;
					});
				}
				removed++;
			}
			if (batch)
			{
				invalidateAll(0);
				invalidateAll(1);
			}
			bool anyLog = false;
			for (auto& kv : s_probeRegs)
				anyLog |= (kv.second.actions & ACT_LOG) != 0;
			if (!anyLog && s_calltraceHandle)
			{
				AsyncWriter::Get().Close(s_calltraceHandle);
				s_calltraceHandle = 0;
				s_calltracePath.clear();
			}
		});
		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.kv("removed", static_cast<unsigned long long>(removed));
		w.endObject();
		return w.take();
	}

	std::string Cmd_ProbeList(const JV& req, std::string* blob)
	{
		const bool hitOnly = req.get("hit_only") && req.get("hit_only")->b;
		const bool withSymbols = !req.get("symbols") || req.get("symbols")->b;
		std::string path;
		std::string err;
		if (const JV* p = req.get("path"))
		{
			if (!ResolveWritePath(p->s, true, &path, &err))
				return ReplyError(err);
		}
		struct Row
		{
			ProbeReg reg;
			ProbeSlot slot;
			u64 codeNow;
		};
		std::vector<Row> rows;
		RunOnCPU([&]() {
			for (auto& kv : s_probeRegs)
			{
				const auto& m = slots(kv.second.cpu);
				auto it = m.find(kv.second.pc);
				if (it == m.end())
					continue;
				if (hitOnly && it->second.hits == 0)
					continue;
				rows.push_back({kv.second, it->second, codeHashAt(kv.second.cpu, kv.second.pc)});
			}
		});
		(void)blob;
		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.kv("count", static_cast<unsigned long long>(rows.size()));
		w.kvh32("tick_pc", g_tickPC.load());
		w.kv("tick", static_cast<unsigned long long>(g_tick.load()));
		JW body;
		body.beginArray();
		for (const auto& r : rows)
		{
			body.beginObject();
			body.kv("id", r.reg.id);
			body.kv("cpu", r.reg.cpu == 1 ? "iop" : "ee");
			body.kvh32("pc", r.reg.pc);
			if (withSymbols)
			{
				std::string name;
				u32 off = 0;
				if (SymbolizeAddress(r.reg.pc, r.reg.cpu, &name, &off))
				{
					body.kv("symbol", name);
					if (off)
						body.kv("symbol_offset", off);
				}
			}
			body.kv("action", (r.reg.actions & ACT_STOP) ? "stop" : (r.reg.actions & ACT_LOG) ? "log" : "count");
			body.kv("kind", kindOf(r.slot) == KIND_BLOCK ? "block" : "inline");
			if (!r.reg.label.empty())
				body.kv("label", r.reg.label);
			body.kv("hits", static_cast<unsigned long long>(r.slot.hits));
			if (r.slot.hits)
			{
				body.kv("first_vsync", static_cast<unsigned long long>(r.slot.firstVsync));
				body.kv("first_tick", static_cast<unsigned long long>(r.slot.firstTick));
				body.kv("last_vsync", static_cast<unsigned long long>(r.slot.lastVsync));
			}
			body.kv("code_changed", r.slot.armCodeHash != r.codeNow);
			body.endObject();
		}
		body.endArray();
		if (!path.empty())
		{
			const std::string& t = body.text();
			if (!WriteWholeFile(path, t.data(), t.size(), &err))
				return ReplyError(err);
			w.kv("path", path);
		}
		else
		{
			w.key("probes");
			w.raw(body.text());
		}
		w.endObject();
		return w.take();
	}

	std::string Cmd_ProbeReset(const JV&, std::string*)
	{
		RunOnCPU([]() {
			for (auto* m : {&s_eeProbes, &s_iopProbes})
			{
				for (auto& kv : *m)
				{
					kv.second.hits = 0;
					kv.second.firstVsync = kv.second.lastVsync = kv.second.firstTick = 0;
				}
			}
		});
		return ReplyOk();
	}

	// Drops all compiled code (EE, IOP or both) at the next clean point, exactly
	// like a state load does. Agents use it after patching code, and to make a live
	// session's code cache match a freshly loaded state's.
	std::string Cmd_JitReset(const JV& req, std::string*)
	{
		if (!VMValid())
			return ReplyError("no VM");
		const std::string which = req.get("cpu") && req.get("cpu")->isString() ? req.get("cpu")->s : "all";
		// 0.8.0: `probe_blocks` "whole" | "split" also selects how the EE block at
		// an agent stop probe is compiled from here on (AgentDebug.h,
		// g_wholeProbeBlocks). Both caches are dropped with it, whatever `cpu` says.
		int want = -1;
		if (const JV* pb = req.get("probe_blocks"))
		{
			if (pb->isString() && pb->s == "whole")
				want = 1;
			else if (pb->isString() && pb->s == "split")
				want = 0;
			else
				return ReplyError("probe_blocks: \"whole\" or \"split\"");
			if (want == 1 && !g_canonicalBlocks)
				return ReplyError("probe_blocks \"whole\" needs canonical blocks (this instance runs upstream blocks)");
		}
		std::string err;
		bool changed = false;
		RunOnCPU([&]() {
			if (want >= 0 && (want == 1) != g_wholeProbeBlocks)
			{
				g_wholeProbeBlocks = (want == 1);
				changed = true;
				invalidateAll(0);
				invalidateAll(1);
			}
			if (which == "ee" || which == "all")
				invalidateAll(0);
			if (which == "iop" || which == "all")
				invalidateAll(1);
		});
		if (!err.empty())
			return ReplyError(err);
		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.kv("probe_blocks", ProbeBlocksName());
		w.kv("timing_model", TimingModel());
		w.kv("changed", changed);
		w.endObject();
		return w.take();
	}

	// ============================================================ states
	// Runs fn at a clean point: now if the VM is parked, else at the next Execute
	// boundary. Waits for completion.
	static bool atCleanPoint(const std::function<void()>& fn, double timeoutS, std::string* err)
	{
		auto done = std::make_shared<std::atomic<bool>>(false);
		auto m = std::make_shared<std::mutex>();
		auto cv = std::make_shared<std::condition_variable>();
		auto work = [fn, done, m, cv]() {
			fn();
			{
				std::lock_guard<std::mutex> lock(*m);
				done->store(true);
			}
			cv->notify_all();
		};
		bool queued = false;
		RunOnCPU([&]() {
			if (!InExecute())
			{
				work();
				return;
			}
			QueueSafePoint(work);
			queued = true;
		});
		if (!queued)
			return true;
		std::unique_lock<std::mutex> lock(*m);
		if (!cv->wait_for(lock, std::chrono::duration<double>(timeoutS), [&]() { return done->load(); }))
		{
			*err = "timed out waiting for a clean point (is the VM running?)";
			return false;
		}
		return true;
	}

	static bool parseCompression(const JV& req, int* method, int* level, std::string* err)
	{
		std::string c = req.get("compression") && req.get("compression")->isString() ? req.get("compression")->s : "zstd1";
		if (c == "zstd1") { *method = 1; *level = 1; }
		else if (c == "zstd3") { *method = 1; *level = 3; }
		else if (c == "zstd") { *method = 1; *level = 3; }
		else if (c == "deflate") { *method = 2; *level = 5; }
		else if (c == "store") { *method = 0; *level = 0; }
		else
		{
			*err = "compression: zstd1 | zstd3 | deflate | store";
			return false;
		}
		return true;
	}

	struct StateMeta
	{
		u64 vsync = 0, tick = 0, ee = 0, iop = 0;
		u32 pc = 0;
	};

	static void captureMeta(StateMeta* m)
	{
		m->vsync = g_vsync.load();
		m->tick = g_tick.load();
		m->ee = cpuRegs.cycle;
		m->iop = psxRegs.cycle;
		m->pc = cpuRegs.pc;
	}

	static void writeMeta(JW& w, const StateMeta& m)
	{
		w.kvh32("pc", m.pc);
		w.kv("vsync", static_cast<unsigned long long>(m.vsync));
		w.kv("tick", static_cast<unsigned long long>(m.tick));
		w.kv("ee_cycle", static_cast<unsigned long long>(m.ee));
		w.kv("iop_cycle", static_cast<unsigned long long>(m.iop));
	}

	// After a save, puts the saving session's compiled code in the condition a
	// load of that state produces (block tracking reset, every CPU cache cleared).
	// Measured: event tests only happen at block ends, so the recompilers' block
	// structure is timing-relevant; without this a loaded state drifts from the
	// session that saved it within a few frames (IOP timer samples off by 1..10
	// cycles in the BIOS). With it, live and loaded continuations are
	// byte-identical (agent/docs/IMPLEMENTATION.md, "Exact save states").
	void State_Canonicalize()
	{
		if (THREAD_VU1)
			vu1Thread.WaitVU();
		mmap_ResetBlockTracking();
		VMManager::Internal::ClearCPUExecutionCaches();
	}

	// Shared by the frame store (keyframes).
	bool State_Download(std::unique_ptr<ArchiveEntryList>* out, std::string* err)
	{
		Error e;
		*out = SaveState_DownloadState(&e);
		if (!*out)
		{
			*err = e.GetDescription();
			return false;
		}
		return true;
	}

	bool State_ZipToFile(std::unique_ptr<ArchiveEntryList> list, const std::string& path, int method, int level, std::string* err)
	{
		Error e;
		if (!SaveState_ZipToDiskEx(std::move(list), path.c_str(), &e, method, level))
		{
			*err = e.GetDescription();
			return false;
		}
		return true;
	}

	// Reads the save version from a .p2s without loading it.
	static bool readStateVersion(const std::string& path, u32* version, std::string* err)
	{
		int zerr = 0;
		zip_t* zf = zip_open(path.c_str(), ZIP_RDONLY, &zerr);
		if (!zf)
		{
			*err = "cannot open state file " + path;
			return false;
		}
		zip_file_t* f = zip_fopen(zf, "PCSX2 Savestate Version.id", 0);
		bool ok = false;
		if (f)
		{
			ok = zip_fread(f, version, 4) == 4;
			zip_fclose(f);
		}
		zip_close(zf);
		if (!ok)
			*err = "not a PCSX2 save state (no version entry): " + path;
		return ok;
	}

	bool State_LoadFile(const std::string& path, std::string* err)
	{
		u32 ver = 0;
		if (!readStateVersion(path, &ver, err))
			return false;
		if ((ver >> 16) != (g_SaveVersion >> 16) || ver > g_SaveVersion)
		{
			char b[160];
			std::snprintf(b, sizeof(b), "save state version 0x%08x is not loadable by this build (0x%08x); "
										"a state loads only in the PCSX2 version that saved it",
				ver, g_SaveVersion);
			*err = b;
			return false;
		}
		Error e;
		if (!VMManager::LoadState(path.c_str(), &e))
		{
			*err = e.GetDescription();
			return false;
		}
		return true;
	}

	std::string Cmd_StateSave(const JV& req, std::string*)
	{
		if (!VMValid())
			return ReplyError("no VM");
		std::string path, err;
		const JV* p = req.get("path");
		if (!p || !p->isString())
			return ReplyError("path: where to write the .p2s (under the write root)");
		if (!ResolveWritePath(p->s, true, &path, &err))
			return ReplyError(err);
		int method = 1, level = 1;
		if (!parseCompression(req, &method, &level, &err))
			return ReplyError(err);
		std::unique_ptr<ArchiveEntryList> list;
		StateMeta meta;
		double tDown = 0;
		std::string werr;
		const bool exact = !req.get("exact") || req.get("exact")->b;
		if (!atCleanPoint([&]() {
				const double t0 = NowSeconds();
				captureMeta(&meta);
				if (State_Download(&list, &werr) && exact)
					State_Canonicalize();
				tDown = NowSeconds() - t0;
			},
				60.0, &err))
			return ReplyError(err);
		if (!list)
			return ReplyError("download failed: " + werr);
		const double t1 = NowSeconds();
		const std::string tmp = path + ".tmp";
		if (!State_ZipToFile(std::move(list), tmp, method, level, &err))
			return ReplyError(err);
		if (!FileSystem::RenamePath(tmp.c_str(), path.c_str()))
			return ReplyError("cannot rename " + tmp);
		const double tZip = NowSeconds() - t1;
		// 0.10.0: `<path>.json` says what the state was saved under (configuration
		// keys and fingerprint, the game, the build). state_load compares it.
		std::string side;
		RunOnCPU([&]() { side = Config_SidecarJson("state"); });
		std::string serr;
		const bool sidecar = WriteWholeFile(path + ".json", side.data(), side.size(), &serr);
		FILESYSTEM_STAT_DATA sd;
		const s64 size = FileSystem::StatFile(path.c_str(), &sd) ? sd.Size : 0;
		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.kv("path", path);
		w.kv("bytes", static_cast<long long>(size));
		writeMeta(w, meta);
		w.kvd("download_ms", tDown * 1000.0, 2);
		w.kvd("zip_ms", tZip * 1000.0, 2);
		w.kvh32("save_version", g_SaveVersion);
		if (sidecar)
			w.kv("provenance", path + ".json");
		w.endObject();
		return w.take();
	}

	std::string Cmd_StateLoad(const JV& req, std::string*)
	{
		if (!VMValid())
			return ReplyError("no VM (boot first; -statefile loads at boot)");
		const JV* p = req.get("path");
		if (!p || !p->isString())
			return ReplyError("path: .p2s to load");
		const std::string path = ResolveReadPath(p->s);
		std::string err, lerr;
		bool ok = false;
		StateMeta meta;
		double t = 0;
		u64 setTick = ~0ull;
		if (const JV* tk = req.get("tick"))
			tk->toU64(&setTick);
		bool elfBooted = true;
		if (!atCleanPoint([&]() {
				elfBooted = VMManager::Internal::HasBootedELF() || VMManager::GetDiscSerial().empty();
				const double t0 = NowSeconds();
				ok = State_LoadFile(path, &lerr);
				t = NowSeconds() - t0;
				if (ok && setTick != ~0ull)
					g_tick.store(setTick);
				s_lastProbeHaltValid = false;
				captureMeta(&meta);
			},
				60.0, &err))
			return ReplyError(err);
		if (!ok)
			return ReplyError(lerr);
		NoteExternalMutation("state_load");
		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.kv("path", path);
		writeMeta(w, meta);
		// Measured pitfall: a game state loaded into a VM that never ran the disc's
		// ELF (an instance halted in the BIOS) replays differently from the session
		// that saved it. Boot with -statefile, or let the game start, then load.
		if (!elfBooted)
			w.kv("warning", "this VM has not booted the game's ELF (halted in the BIOS?): replays may differ "
							"from the saving session; launch with the state as -statefile instead");
		w.kv("paused", VMPaused());
		{
			// 0.10.0: a state saved by 0.10.0 or later has `<path>.json` next to it.
			std::vector<u8> sj;
			JV j;
			std::string e;
			const bool have = ReadWholeFile(path + ".json", &sj, &e) && AgentJson::Parse(std::string(sj.begin(), sj.end()), &j, &e);
			RunOnCPU([&]() { Config_WriteDiff(have ? j.get("config") : nullptr, w); });
		}
		w.kvd("load_ms", t * 1000.0, 2);
		w.endObject();
		return w.take();
	}

	// ---- in-memory checkpoints
	struct Checkpoint
	{
		std::vector<u8> zip; // uncompressed (stored) save-state zip
		StateMeta meta;
		std::string padInject; // the v1 pad hold/press in force at the save (0.4.0)
		double created = 0;
	};
	static std::mutex s_cpMutex;
	static std::map<std::string, Checkpoint> s_checkpoints;
	static constexpr size_t MAX_CHECKPOINTS = 16;

	std::string Cmd_CheckpointSave(const JV& req, std::string*)
	{
		if (!VMValid())
			return ReplyError("no VM");
		const std::string name = req.get("name") && req.get("name")->isString() ? req.get("name")->s : "default";
		{
			std::lock_guard<std::mutex> lock(s_cpMutex);
			if (s_checkpoints.size() >= MAX_CHECKPOINTS && !s_checkpoints.count(name))
				return ReplyError("too many checkpoints (16); drop some first");
		}
		std::unique_ptr<ArchiveEntryList> list;
		StateMeta meta;
		std::string err, derr, padInject;
		double tDown = 0;
		const bool exact = !req.get("exact") || req.get("exact")->b;
		if (!atCleanPoint([&]() {
				const double t0 = NowSeconds();
				captureMeta(&meta);
				// The debug server's own pad hold is session state that decides the
				// pad at the next vsync, so it belongs to the checkpoint (0.4.0).
				padInject = DebugServer::SnapshotPadInject();
				if (State_Download(&list, &derr) && exact)
					State_Canonicalize();
				tDown = NowSeconds() - t0;
			},
				60.0, &err))
			return ReplyError(err);
		if (!list)
			return ReplyError("download failed: " + derr);
		const double t1 = NowSeconds();
		Checkpoint cp;
		Error e;
		if (!SaveState_ZipToMemory(std::move(list), &cp.zip, &e, 0, 0))
			return ReplyError("zip failed: " + e.GetDescription());
		cp.meta = meta;
		cp.padInject = std::move(padInject);
		cp.created = NowSeconds();
		const size_t bytes = cp.zip.size();
		{
			std::lock_guard<std::mutex> lock(s_cpMutex);
			s_checkpoints[name] = std::move(cp);
		}
		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.kv("name", name);
		w.kv("bytes", static_cast<unsigned long long>(bytes));
		writeMeta(w, meta);
		w.kvd("stall_ms", tDown * 1000.0, 2);
		w.kvd("pack_ms", (NowSeconds() - t1) * 1000.0, 2);
		w.endObject();
		return w.take();
	}

	std::string Cmd_CheckpointRestore(const JV& req, std::string*)
	{
		if (!VMValid())
			return ReplyError("no VM");
		const std::string name = req.get("name") && req.get("name")->isString() ? req.get("name")->s : "default";
		std::shared_ptr<std::vector<u8>> data;
		StateMeta meta;
		std::string padInject;
		{
			std::lock_guard<std::mutex> lock(s_cpMutex);
			auto it = s_checkpoints.find(name);
			if (it == s_checkpoints.end())
				return ReplyError("no checkpoint named " + name);
			data = std::make_shared<std::vector<u8>>(it->second.zip);
			meta = it->second.meta;
			padInject = it->second.padInject;
		}
		std::string err, lerr;
		bool ok = false;
		double t = 0;
		if (!atCleanPoint([&]() {
				const double t0 = NowSeconds();
				Error e;
				ok = SaveState_UnzipFromMemory(*data, &e);
				if (!ok)
					lerr = e.GetDescription();
				else
				{
					g_tick.store(meta.tick);
					DebugServer::RestorePadInject(padInject);
				}
				s_lastProbeHaltValid = false;
				t = NowSeconds() - t0;
			},
				60.0, &err))
			return ReplyError(err);
		if (!ok)
			return ReplyError("restore failed: " + lerr);
		NoteExternalMutation("checkpoint_restore");
		const DebugServer::PadHold hold = DebugServer::GetPadHold();
		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.kv("name", name);
		writeMeta(w, meta);
		w.key("pad_hold");
		w.beginObject();
		w.kv("holding", hold.holding);
		w.kv("port", hold.port);
		if (hold.holding)
		{
			w.kvh32("buttons", hold.buttons);
			w.kv("lx", static_cast<int>(hold.lx));
			w.kv("ly", static_cast<int>(hold.ly));
			w.kv("rx", static_cast<int>(hold.rx));
			w.kv("ry", static_cast<int>(hold.ry));
		}
		w.endObject();
		w.kvd("restore_ms", t * 1000.0, 2);
		w.endObject();
		return w.take();
	}

	std::string Cmd_CheckpointList(const JV&, std::string*)
	{
		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.key("checkpoints");
		w.beginArray();
		std::lock_guard<std::mutex> lock(s_cpMutex);
		for (const auto& kv : s_checkpoints)
		{
			w.beginObject();
			w.kv("name", kv.first);
			w.kv("bytes", static_cast<unsigned long long>(kv.second.zip.size()));
			writeMeta(w, kv.second.meta);
			w.endObject();
		}
		w.endArray();
		w.endObject();
		return w.take();
	}

	std::string Cmd_CheckpointDrop(const JV& req, std::string*)
	{
		size_t n = 0;
		std::lock_guard<std::mutex> lock(s_cpMutex);
		if (const JV* nm = req.get("name"))
			n = s_checkpoints.erase(nm->s);
		else
		{
			n = s_checkpoints.size();
			s_checkpoints.clear();
		}
		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.kv("dropped", static_cast<unsigned long long>(n));
		w.endObject();
		return w.take();
	}

	// Frame-store replay support: arm a vsync stop for restore_frame without a client run.
	u64 Run_StartVSyncRun(u64 vsyncs)
	{
		// CPU thread.
		RunState r;
		r.seq = ++s_runSeq;
		r.active = true;
		r.vsyncStop = true;
		r.vsyncRemaining = static_cast<s64>(vsyncs);
		r.startHost = NowSeconds();
		r.startVsync = g_vsync.load();
		r.startTick = g_tick.load();
		s_run = r;
		resumeFromPause();
		return r.seq;
	}

	bool Run_WaitStop(u64 seq, double timeoutS, StopInfo* out)
	{
		return waitStop(seq, timeoutS, out);
	}

	StopInfo Run_Halt(const char* reason)
	{
		return haltNow(reason);
	}

	// After a state load the skip-first bookkeeping of an earlier halt is stale.
	void Run_ForgetHalt()
	{
		s_lastProbeHaltValid = false;
		CBreakPoints::SetBreakpointTriggered(false);
	}
} // namespace AgentDebug
