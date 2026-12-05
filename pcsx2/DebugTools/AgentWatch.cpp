// SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
// SPDX-License-Identifier: GPL-3.0+
//
// agent-debug fork: watch tables and logging memwatches.
//
// Watch tables sample declared memory spans inside the emulator (every vsync, or
// at every hit of a probe PC such as the tick), consistently and with no round
// trips, into fixed-stride rows that numpy can memory-map (FORMATS.md).
//
// Memwatches log every CPU access to a range without halting: writer PC, RA,
// address, size, old and new value, vsync/tick/cycle. They ride on the
// recompiler's memcheck call (registered as a BREAK memcheck so code is
// emitted); the hook records and returns before upstream's halt. EE only.

#include "AgentDebugInternal.h"

#include "Breakpoints.h"
#include "DebugInterface.h"
#include "Memory.h"
#include "R5900.h"
#include "R5900OpcodeTables.h"
#include "VU.h"
#include "VMManager.h"

#include <algorithm>
#include <array>
#include <cstring>
#include <deque>

namespace AgentDebug
{
	// AgentRun.cpp
	void Probe_AddTableRef(int cpu, u32 pc);
	void Probe_RemoveTableRef(int cpu, u32 pc);
	void Run_RecordExternalStop(const char* reason, u32 pc, int cpu, bool exact);

	// ============================================================ watch tables
	enum SpanSrc : u8
	{
		SS_EE,
		SS_IOP,
		SS_SPU2,
		SS_REGS_EE,
		SS_REGS_IOP,
	};

	struct Span
	{
		std::string name;
		SpanSrc src = SS_EE;
		u32 addr = 0;
		u32 len = 0;
		u32 rowOffset = 0;
	};

	struct Table
	{
		u32 id = 0;
		std::string name, path;
		int trigger = 0; // 0 vsync, 1 pc
		int cpu = 0;
		u32 pc = 0;
		u32 every = 1;
		u64 counter = 0;
		u64 rows = 0, maxRows = 0;
		u32 rowSize = 0;
		std::vector<Span> spans;
		bool needEERegs = false, needIOPRegs = false;
		int handle = 0;
		std::vector<u8> buf;
	};

	static constexpr u32 TABLE_HEADER = 256;
	static constexpr u32 ROW_HEADER = 24;

	static std::vector<Table> s_tables; // CPU thread
	static u32 s_nextTableId = 1;
	static u8 s_eeRegs[CPU_BLOCK_SIZE], s_iopRegs[CPU_BLOCK_SIZE];

	static void flushTable(Table& t)
	{
		if (!t.buf.empty() && t.handle)
		{
			AsyncWriter::Get().Write(t.handle, std::move(t.buf));
			t.buf.clear();
		}
	}

	static void sampleTable(Table& t)
	{
		if (t.maxRows && t.rows >= t.maxRows)
			return;
		if ((t.counter++ % t.every) != 0)
			return;
		if (t.needEERegs)
			FillEERegBlock(s_eeRegs);
		if (t.needIOPRegs)
			FillIOPRegBlock(s_iopRegs);
		const size_t base = t.buf.size();
		t.buf.resize(base + t.rowSize);
		u8* row = t.buf.data() + base;
		const u32 seq = static_cast<u32>(t.rows);
		const u32 v = static_cast<u32>(g_vsync.load(std::memory_order_relaxed));
		const u32 tk = static_cast<u32>(g_tick.load(std::memory_order_relaxed));
		const u32 flags = 0;
		const u64 cyc = cpuRegs.cycle;
		std::memcpy(row + 0, &seq, 4);
		std::memcpy(row + 4, &v, 4);
		std::memcpy(row + 8, &tk, 4);
		std::memcpy(row + 12, &flags, 4);
		std::memcpy(row + 16, &cyc, 8);
		for (const Span& s : t.spans)
		{
			u8* dst = row + s.rowOffset;
			switch (s.src)
			{
				case SS_EE: ReadGuest(Space::EE, s.addr, dst, s.len, nullptr); break;
				case SS_IOP: ReadGuest(Space::IOP, s.addr, dst, s.len, nullptr); break;
				case SS_SPU2: ReadGuest(Space::SPU2RAM, s.addr, dst, s.len, nullptr); break;
				case SS_REGS_EE: std::memcpy(dst, s_eeRegs + s.addr, s.len); break;
				case SS_REGS_IOP: std::memcpy(dst, s_iopRegs + s.addr, s.len); break;
			}
		}
		t.rows++;
		if (t.buf.size() >= (64u << 10))
			flushTable(t);
	}

	void Tables_OnVSync()
	{
		for (Table& t : s_tables)
		{
			if (t.trigger == 0)
				sampleTable(t);
			else
				flushTable(t);
		}
	}

	void Tables_OnProbeHit(int cpu, u32 pc)
	{
		for (Table& t : s_tables)
		{
			if (t.trigger == 1 && t.cpu == cpu && t.pc == pc)
				sampleTable(t);
		}
	}

	static void closeTable(Table& t)
	{
		flushTable(t);
		if (t.handle)
		{
			// Row count into the header (offset 48).
			const u64 rows = t.rows;
			AsyncWriter::Get().WriteAt(t.handle, 48, &rows, 8);
			AsyncWriter::Get().Close(t.handle);
			t.handle = 0;
		}
		if (t.trigger == 1)
			Probe_RemoveTableRef(t.cpu, t.pc);
	}

	void Tables_Shutdown()
	{
		for (Table& t : s_tables)
			closeTable(t);
		s_tables.clear();
	}

	static bool parseSrc(const std::string& s, SpanSrc* out)
	{
		if (s.empty() || s == "ee")
			*out = SS_EE;
		else if (s == "iop")
			*out = SS_IOP;
		else if (s == "spu2" || s == "spu2_ram")
			*out = SS_SPU2;
		else if (s == "regs_ee" || s == "regs.ee")
			*out = SS_REGS_EE;
		else if (s == "regs_iop" || s == "regs.iop")
			*out = SS_REGS_IOP;
		else
			return false;
		return true;
	}

	static const char* srcName(SpanSrc s)
	{
		switch (s)
		{
			case SS_EE: return "ee";
			case SS_IOP: return "iop";
			case SS_SPU2: return "spu2";
			case SS_REGS_EE: return "regs_ee";
			case SS_REGS_IOP: return "regs_iop";
		}
		return "?";
	}

	std::string Cmd_TableAdd(const JV& req, std::string*)
	{
		Table t;
		std::string err;
		t.name = req.get("name") && req.get("name")->isString() ? req.get("name")->s : "";
		if (t.name.empty())
			return ReplyError("name: table name");
		const JV* p = req.get("path");
		if (!p || !p->isString())
			return ReplyError("path: the .tbl file (under the write root); the schema goes to <path>.json");
		if (!ResolveWritePath(p->s, true, &t.path, &err))
			return ReplyError(err);
		const JV* tr = req.get("trigger");
		if (!tr || (tr->isString() && tr->s == "vsync"))
			t.trigger = 0;
		else if (tr->isString() && tr->s == "tick")
		{
			if (!g_tickPC.load())
				return ReplyError("trigger tick needs set_tick_pc first");
			t.trigger = 1;
			t.pc = g_tickPC.load();
			t.cpu = g_tickCpu.load();
		}
		else if (tr->isObject() && tr->get("pc"))
		{
			t.trigger = 1;
			t.cpu = tr->get("cpu") && tr->get("cpu")->s == "iop" ? 1 : 0;
			if (!ResolveAddress(tr->get("pc"), t.cpu, &t.pc, &err))
				return ReplyError("trigger.pc: " + err);
		}
		else
			return ReplyError("trigger: \"vsync\" | \"tick\" | {pc, cpu?}");
		u64 v = 1;
		if (const JV* e = req.get("every"))
		{
			e->toU64(&v);
			t.every = static_cast<u32>(std::max<u64>(1, v));
		}
		if (const JV* m = req.get("max_rows"))
			m->toU64(&t.maxRows);
		const JV* spans = req.get("spans");
		if (!spans || !spans->isArray() || spans->a.empty())
			return ReplyError("spans: [{name, src (ee|iop|spu2|regs_ee|regs_iop), addr, len}]");
		u32 off = ROW_HEADER;
		for (const auto& sv : spans->a)
		{
			Span s;
			s.name = sv.get("name") && sv.get("name")->isString() ? sv.get("name")->s : ("span" + std::to_string(t.spans.size()));
			const std::string src = sv.get("src") && sv.get("src")->isString() ? sv.get("src")->s : (sv.get("space") ? sv.get("space")->s : "ee");
			if (!parseSrc(src, &s.src))
				return ReplyError("span " + s.name + ": unknown src " + src);
			const int cpu = (s.src == SS_IOP || s.src == SS_REGS_IOP) ? 1 : 0;
			if (!ResolveAddress(sv.get("addr"), cpu, &s.addr, &err))
				return ReplyError("span " + s.name + ".addr: " + err);
			u64 len = 0;
			if (!sv.get("len") || !sv.get("len")->toU64(&len) || len == 0 || len > 65536)
				return ReplyError("span " + s.name + ".len: 1..65536");
			s.len = static_cast<u32>(len);
			if ((s.src == SS_REGS_EE || s.src == SS_REGS_IOP) && s.addr + s.len > CPU_BLOCK_SIZE)
				return ReplyError("span " + s.name + ": register block offsets are 0..4095");
			t.needEERegs |= s.src == SS_REGS_EE;
			t.needIOPRegs |= s.src == SS_REGS_IOP;
			s.rowOffset = off;
			off += s.len;
			t.spans.push_back(std::move(s));
		}
		// Rows padded to 8 bytes.
		t.rowSize = (off + 7) & ~7u;
		if (t.rowSize > (1u << 20))
			return ReplyError("row too large (max 1 MiB)");
		t.handle = AsyncWriter::Get().Open(t.path, true, &err);
		if (!t.handle)
			return ReplyError(err);

		// Schema sidecar.
		JW sc;
		sc.beginObject();
		sc.kv("format", "pxtbl/1");
		sc.kv("name", t.name);
		sc.kv("header_size", TABLE_HEADER);
		sc.kv("row_size", t.rowSize);
		sc.kv("trigger", t.trigger == 0 ? "vsync" : "pc");
		if (t.trigger == 1)
		{
			sc.kvh32("trigger_pc", t.pc);
			sc.kv("trigger_cpu", t.cpu == 1 ? "iop" : "ee");
		}
		sc.kv("every", t.every);
		sc.key("row_header");
		sc.beginArray();
		const char* hn[] = {"seq", "vsync", "tick", "flags"};
		for (int i = 0; i < 4; i++)
		{
			sc.beginObject();
			sc.kv("name", hn[i]);
			sc.kv("type", "u32");
			sc.kv("offset", i * 4);
			sc.endObject();
		}
		sc.beginObject();
		sc.kv("name", "ee_cycle");
		sc.kv("type", "u64");
		sc.kv("offset", 16);
		sc.endObject();
		sc.endArray();
		sc.key("spans");
		sc.beginArray();
		for (const auto& s : t.spans)
		{
			sc.beginObject();
			sc.kv("name", s.name);
			sc.kv("src", srcName(s.src));
			sc.kvh32("addr", s.addr);
			sc.kv("len", s.len);
			sc.kv("offset", s.rowOffset);
			sc.endObject();
		}
		sc.endArray();
		sc.endObject();
		const std::string schema = sc.take();
		if (!WriteWholeFile(t.path + ".json", schema.data(), schema.size(), &err))
			return ReplyError(err);

		std::vector<u8> hdr(TABLE_HEADER, 0);
		std::memcpy(hdr.data(), "PXTBL001", 8);
		const u32 ver = 1, nsp = static_cast<u32>(t.spans.size()), slen = static_cast<u32>(schema.size()),
				  trig = static_cast<u32>(t.trigger);
		std::memcpy(hdr.data() + 8, &ver, 4);
		std::memcpy(hdr.data() + 12, &t.rowSize, 4);
		std::memcpy(hdr.data() + 16, &nsp, 4);
		std::memcpy(hdr.data() + 20, &slen, 4);
		std::memcpy(hdr.data() + 24, &trig, 4);
		std::memcpy(hdr.data() + 28, &t.every, 4);
		const u64 created = UnixMillis();
		std::memcpy(hdr.data() + 32, &created, 8);
		std::memcpy(hdr.data() + 40, &t.pc, 4);
		const u32 cpu = static_cast<u32>(t.cpu);
		std::memcpy(hdr.data() + 44, &cpu, 4);
		// 48: u64 row count, written when the table is closed.
		AsyncWriter::Get().Write(t.handle, std::move(hdr));

		u32 id = 0;
		bool dup = false;
		bool delaySlot = false;
		const std::string path = t.path;
		const u32 rowSize = t.rowSize;
		const int handle = t.handle;
		RunOnCPU([&]() {
			for (const auto& x : s_tables)
				dup |= x.name == t.name;
			if (dup || s_tables.size() >= 32)
				return;
			t.id = s_nextTableId++;
			id = t.id;
			if (t.trigger == 1)
			{
				delaySlot = Run_IsDelaySlotPC(t.cpu, t.pc);
				Probe_AddTableRef(t.cpu, t.pc);
			}
			s_tables.push_back(std::move(t));
		});
		if (dup || id == 0)
		{
			AsyncWriter::Get().Close(handle);
			return ReplyError(dup ? "a table with this name exists" : "too many tables (32)");
		}
		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.kv("id", id);
		w.kv("path", path);
		w.kv("schema", path + ".json");
		w.kv("row_size", rowSize);
		w.kv("header_size", TABLE_HEADER);
		if (delaySlot)
			w.kv("warning", "the trigger PC is a branch delay slot: inline probes are not emitted there, so this table gets no probe rows; use the branch PC");
		w.endObject();
		return w.take();
	}

	std::string Cmd_TableRemove(const JV& req, std::string*)
	{
		const std::string name = req.get("name") && req.get("name")->isString() ? req.get("name")->s : "";
		const bool all = req.get("all") && req.get("all")->b;
		u64 rows = 0;
		size_t removed = 0;
		RunOnCPU([&]() {
			for (auto it = s_tables.begin(); it != s_tables.end();)
			{
				if (all || it->name == name)
				{
					rows += it->rows;
					closeTable(*it);
					it = s_tables.erase(it);
					removed++;
				}
				else
					++it;
			}
		});
		AsyncWriter::Get().Drain();
		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.kv("removed", static_cast<unsigned long long>(removed));
		w.kv("rows", static_cast<unsigned long long>(rows));
		w.endObject();
		return w.take();
	}

	std::string Cmd_TableList(const JV&, std::string*)
	{
		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.key("tables");
		w.beginArray();
		RunOnCPU([&]() {
			for (const auto& t : s_tables)
			{
				w.beginObject();
				w.kv("id", t.id);
				w.kv("name", t.name);
				w.kv("path", t.path);
				w.kv("trigger", t.trigger == 0 ? "vsync" : "pc");
				if (t.trigger == 1)
					w.kvh32("pc", t.pc);
				w.kv("every", t.every);
				w.kv("rows", static_cast<unsigned long long>(t.rows));
				w.kv("row_size", t.rowSize);
				w.endObject();
			}
		});
		w.endArray();
		w.endObject();
		return w.take();
	}

	// ============================================================ memwatch
	struct MemWatch
	{
		u32 id = 0;
		u32 start = 0, end = 0;
		bool reads = false, writes = true;
		bool stop = false;
		bool onchange = false;
		std::string description;
		u64 hits = 0, logged = 0;
	};

	static constexpr size_t MEMWATCH_MAX = 16;
	static constexpr size_t RING_MAX = 65536;
	static constexpr size_t MW_REC = 96;

	static std::vector<MemWatch> s_mw;          // CPU thread
	static std::vector<int> s_mcIndexToWatch;   // EE memcheck index -> s_mw index (-1 = not ours)
	static size_t s_mcTotalAtBuild = ~size_t(0);
	static u32 s_nextMwId = 1;
	static int s_mwHandle = 0;
	static std::string s_mwPath;
	static std::mutex s_ringMutex;
	static std::deque<std::array<u8, MW_REC>> s_ring;
	static u64 s_mwSeq = 0;

	static void rebuildMap()
	{
		const auto checks = CBreakPoints::GetMemChecks(BREAKPOINT_EE);
		s_mcIndexToWatch.assign(checks.size(), -1);
		for (size_t i = 0; i < checks.size(); i++)
		{
			for (size_t k = 0; k < s_mw.size(); k++)
			{
				if (checks[i].start == s_mw[k].start && checks[i].end == s_mw[k].end)
					s_mcIndexToWatch[i] = static_cast<int>(k);
			}
		}
		s_mcTotalAtBuild = CBreakPoints::GetNumMemchecks();
	}

	static u32 memSize(u32 flags)
	{
		switch (flags & MEMTYPE_MASK)
		{
			case MEMTYPE_BYTE: return 1;
			case MEMTYPE_HALF: return 2;
			case MEMTYPE_WORD: return 4;
			case MEMTYPE_DWORD: return 8;
			case MEMTYPE_QWORD: return 16;
		}
		return 4;
	}

	bool OnEEMemcheck(size_t index, bool* halt)
	{
		*halt = false;
		if (CBreakPoints::GetNumMemchecks() != s_mcTotalAtBuild)
			rebuildMap();
		if (index >= s_mcIndexToWatch.size() || s_mcIndexToWatch[index] < 0)
			return false;
		MemWatch& w = s_mw[static_cast<size_t>(s_mcIndexToWatch[index])];

		const u32 pc = cpuRegs.pc;
		u32 avail = 0;
		bool delay = false;
		u32 accessPc = pc;
		u32 op = 0;
		const u8* p = GuestPtr(Space::EE, pc, &avail);
		if (p && avail >= 4)
			std::memcpy(&op, p, 4);
		{
			const R5900::OPCODE& o = R5900::GetInstruction(op);
			if ((o.flags & IS_BRANCH) && !(o.flags == (IS_BRANCH | BRANCHTYPE_SYSCALL)) && !(o.flags == (IS_BRANCH | BRANCHTYPE_ERET)))
			{
				delay = true;
				accessPc = pc + 4;
				const u8* q = GuestPtr(Space::EE, accessPc, &avail);
				op = 0;
				if (q && avail >= 4)
					std::memcpy(&op, q, 4);
			}
		}
		const R5900::OPCODE& opc = R5900::GetInstruction(op);
		if (!(opc.flags & IS_MEMORY))
			return true; // ours, but not decodable as a memory access: never upstream's break path
		const bool store = (opc.flags & IS_STORE) != 0;
		if ((store && !w.writes) || (!store && !w.reads))
			return true; // a range we watch, but not this access kind: continue
		const u32 size = memSize(opc.flags);
		const u32 rs = (op >> 21) & 31, rt = (op >> 16) & 31;
		u32 addr = cpuRegs.GPR.r[rs].UL[0] + static_cast<u32>(static_cast<s32>(static_cast<s16>(op & 0xFFFF)));
		if (size == 16)
			addr &= ~15u;
		// The emitted code called us for this memcheck because the access overlaps
		// its range, compared on standardised addresses (the kernel reaches its RAM
		// through kseg0/kseg1 mirrors: a watch on 0x00001160 also sees an access
		// to 0x80001160). Until 0.7.x a second test here compared the raw address,
		// took such an access for "not ours" and handed it to upstream's
		// breakpoint path: the run stopped with reason "breakpoint" and nothing was
		// logged. The same standardised compare is kept as a guard only.
		{
			const u32 a0 = standardizeBreakpointAddress(addr);
			if (!(a0 < standardizeBreakpointAddress(w.end) && standardizeBreakpointAddress(w.start) < a0 + size))
				return true; // ours, but this access does not touch the range: continue
		}

		u8 oldv[16] = {}, newv[16] = {};
		bool hasOld = false, hasNew = false;
		const u32 aligned = addr & ~(size - 1);
		const u8* mem = GuestPtr(Space::EE, aligned, &avail);
		if (mem && avail >= size)
		{
			std::memcpy(oldv, mem, size);
			hasOld = true;
		}
		const u32 major = op >> 26;
		const bool partial = major == 0x2A || major == 0x2E || major == 0x2C || major == 0x2D || major == 0x22 ||
							 major == 0x26 || major == 0x1A || major == 0x1B;
		if (store)
		{
			if (major == 0x39) // SWC1
				std::memcpy(newv, &fpuRegs.fpr[rt], 4);
			else if (major == 0x3E) // SQC2
				std::memcpy(newv, &vuRegs[0].VF[rt], 16);
			else
				std::memcpy(newv, &cpuRegs.GPR.r[rt], 16);
			if (size < 16)
				std::memset(newv + size, 0, 16 - size);
			hasNew = true;
		}
		w.hits++;
		if (w.onchange && store && hasOld && std::memcmp(oldv, newv, size) == 0 && !partial)
			return true;

		std::array<u8, MW_REC> rec{};
		auto put32 = [&](size_t o, u32 x) { std::memcpy(rec.data() + o, &x, 4); };
		put32(0, static_cast<u32>(s_mwSeq++));
		put32(4, static_cast<u32>(g_vsync.load(std::memory_order_relaxed)));
		put32(8, static_cast<u32>(g_tick.load(std::memory_order_relaxed)));
		const u16 wid = static_cast<u16>(w.id);
		std::memcpy(rec.data() + 12, &wid, 2);
		rec[14] = static_cast<u8>(size);
		rec[15] = static_cast<u8>((store ? 1 : 0) | (hasOld ? 2 : 0) | (hasNew ? 4 : 0) | (partial ? 8 : 0) | (delay ? 16 : 0));
		const u64 cyc = cpuRegs.cycle;
		std::memcpy(rec.data() + 16, &cyc, 8);
		put32(24, accessPc);
		put32(28, cpuRegs.GPR.n.ra.UL[0]);
		put32(32, addr);
		put32(36, cpuRegs.GPR.n.sp.UL[0]);
		std::memcpy(rec.data() + 40, oldv, 16);
		std::memcpy(rec.data() + 56, newv, 16);
		put32(72, Store_Active() ? static_cast<u32>(Store_CurrentFrame()) : 0xFFFFFFFFu);
		w.logged++;
		if (s_mwHandle)
			AsyncWriter::Get().Write(s_mwHandle, rec.data(), rec.size());
		{
			std::lock_guard<std::mutex> lock(s_ringMutex);
			s_ring.push_back(rec);
			if (s_ring.size() > RING_MAX)
				s_ring.pop_front();
		}
		if (w.stop)
		{
			*halt = true;
			Run_RecordExternalStop("memwatch", accessPc, 0, true);
		}
		return true;
	}

	void Memwatch_Shutdown()
	{
		if (s_mwHandle)
		{
			AsyncWriter::Get().Close(s_mwHandle);
			s_mwHandle = 0;
		}
		s_mw.clear();
		s_mcIndexToWatch.clear();
		g_eeMemwatchArmed = false;
	}

	std::string Cmd_MemwatchAdd(const JV& req, std::string*)
	{
		const JV* c = req.get("cpu");
		if (c && c->isString() && c->s != "ee")
			return ReplyError("memwatch supports cpu ee only in this build");
		MemWatch w;
		std::string err;
		if (!ResolveAddress(req.get("start") ? req.get("start") : req.get("address"), 0, &w.start, &err))
			return ReplyError("start: " + err);
		u64 len = 0;
		if (const JV* e = req.get("end"))
		{
			if (!ResolveAddress(e, 0, &w.end, &err))
				return ReplyError("end: " + err);
		}
		else if (const JV* l = req.get("len"))
		{
			l->toU64(&len);
			w.end = w.start + static_cast<u32>(len);
		}
		else
			w.end = w.start + 4;
		if (w.end <= w.start)
			return ReplyError("need end > start (end is exclusive)");
		const std::string access = req.get("access") && req.get("access")->isString() ? req.get("access")->s : "w";
		w.writes = access.find('w') != std::string::npos;
		w.reads = access.find('r') != std::string::npos;
		if (!w.writes && !w.reads)
			return ReplyError("access: w | r | rw");
		w.stop = req.get("stop") && req.get("stop")->b;
		w.onchange = req.get("onchange") && req.get("onchange")->b;
		w.description = req.get("description") && req.get("description")->isString() ? req.get("description")->s : "";
		std::string path;
		if (const JV* p = req.get("path"))
		{
			if (!ResolveWritePath(p->s, true, &path, &err))
				return ReplyError(err);
		}
		u32 id = 0;
		bool full = false;
		RunOnCPU([&]() {
			if (s_mw.size() >= MEMWATCH_MAX)
			{
				full = true;
				return;
			}
			if (!path.empty() && !s_mwHandle)
			{
				std::string e;
				s_mwHandle = AsyncWriter::Get().Open(path, true, &e);
				s_mwPath = path;
			}
			w.id = s_nextMwId++;
			id = w.id;
			s_mw.push_back(w);
			const MemCheckCondition cond = static_cast<MemCheckCondition>((w.reads ? MEMCHECK_READ : 0) | (w.writes ? MEMCHECK_WRITE : 0));
			CBreakPoints::AddMemCheck(BREAKPOINT_EE, w.start, w.end, cond, MEMCHECK_BREAK);
			CBreakPoints::ChangeMemCheckDescription(BREAKPOINT_EE, w.start, w.end, "agent memwatch " + std::to_string(w.id));
			g_eeMemwatchArmed = true;
			rebuildMap();
		});
		if (full)
			return ReplyError("at most 16 memwatches (each costs a compare pair per memory access)");
		JW o;
		o.beginObject();
		o.kv("ok", true);
		o.kv("id", id);
		o.kvh32("start", w.start);
		o.kvh32("end", w.end);
		o.kv("access", (w.reads && w.writes) ? "rw" : w.reads ? "r" : "w");
		o.kv("stop", w.stop);
		if (!s_mwPath.empty())
			o.kv("path", s_mwPath);
		o.kv("note", "while any memwatch is armed every memory instruction is compiled as its own block: expect a slowdown");
		o.endObject();
		return o.take();
	}

	std::string Cmd_MemwatchRemove(const JV& req, std::string*)
	{
		u64 id = 0;
		const bool all = req.get("all") && req.get("all")->b;
		if (const JV* i = req.get("id"))
			i->toU64(&id);
		size_t removed = 0;
		RunOnCPU([&]() {
			for (auto it = s_mw.begin(); it != s_mw.end();)
			{
				if (all || it->id == id)
				{
					CBreakPoints::RemoveMemCheck(BREAKPOINT_EE, it->start, it->end);
					it = s_mw.erase(it);
					removed++;
				}
				else
					++it;
			}
			g_eeMemwatchArmed = !s_mw.empty();
			rebuildMap();
			if (s_mw.empty() && s_mwHandle)
			{
				AsyncWriter::Get().Close(s_mwHandle);
				s_mwHandle = 0;
				s_mwPath.clear();
			}
		});
		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.kv("removed", static_cast<unsigned long long>(removed));
		w.endObject();
		return w.take();
	}

	std::string Cmd_MemwatchList(const JV&, std::string*)
	{
		JW o;
		o.beginObject();
		o.kv("ok", true);
		o.key("memwatches");
		o.beginArray();
		RunOnCPU([&]() {
			for (const auto& w : s_mw)
			{
				o.beginObject();
				o.kv("id", w.id);
				o.kvh32("start", w.start);
				o.kvh32("end", w.end);
				o.kv("access", (w.reads && w.writes) ? "rw" : w.reads ? "r" : "w");
				o.kv("stop", w.stop);
				o.kv("hits", static_cast<unsigned long long>(w.hits));
				o.kv("logged", static_cast<unsigned long long>(w.logged));
				if (!w.description.empty())
					o.kv("description", w.description);
				o.endObject();
			}
		});
		o.endArray();
		o.endObject();
		return o.take();
	}

	std::string Cmd_MemwatchLog(const JV& req, std::string*)
	{
		u64 since = 0, max = 200;
		if (const JV* s = req.get("since"))
			s->toU64(&since);
		if (const JV* m = req.get("max"))
			m->toU64(&max);
		max = std::min<u64>(max, 5000);
		std::vector<std::array<u8, MW_REC>> recs;
		u64 nextSeq = 0;
		{
			std::lock_guard<std::mutex> lock(s_ringMutex);
			for (const auto& r : s_ring)
			{
				u32 seq;
				std::memcpy(&seq, r.data(), 4);
				if (seq >= since && recs.size() < max)
					recs.push_back(r);
				nextSeq = static_cast<u64>(seq) + 1;
			}
		}
		const bool syms = !req.get("symbols") || req.get("symbols")->b;
		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.kv("count", static_cast<unsigned long long>(recs.size()));
		w.kv("total_logged", static_cast<unsigned long long>(nextSeq));
		w.key("records");
		w.beginArray();
		u64 lastSeq = since;
		for (const auto& r : recs)
		{
			u32 seq, vs, tk, pc, ra, addr, frame;
			u16 wid;
			u64 cyc;
			std::memcpy(&seq, r.data() + 0, 4);
			std::memcpy(&vs, r.data() + 4, 4);
			std::memcpy(&tk, r.data() + 8, 4);
			std::memcpy(&wid, r.data() + 12, 2);
			std::memcpy(&cyc, r.data() + 16, 8);
			std::memcpy(&pc, r.data() + 24, 4);
			std::memcpy(&ra, r.data() + 28, 4);
			std::memcpy(&addr, r.data() + 32, 4);
			std::memcpy(&frame, r.data() + 72, 4);
			const u8 size = r[14], flags = r[15];
			w.beginObject();
			w.kv("seq", seq);
			w.kv("watch", static_cast<unsigned>(wid));
			w.kv("vsync", vs);
			w.kv("tick", tk);
			w.kv("ee_cycle", static_cast<unsigned long long>(cyc));
			w.kv("kind", (flags & 1) ? "write" : "read");
			w.kvh32("pc", pc);
			w.kvh32("ra", ra);
			if (syms)
			{
				std::string name;
				u32 off = 0;
				if (SymbolizeAddress(pc, 0, &name, &off))
					w.kv("pc_symbol", name + "+0x" + [&]() { char b[16]; std::snprintf(b, sizeof(b), "%x", off); return std::string(b); }());
			}
			w.kvh32("addr", addr);
			w.kv("size", static_cast<unsigned>(size));
			if (flags & 2)
				w.kv("old", HexEncode(r.data() + 40, size));
			if (flags & 4)
				w.kv("new", HexEncode(r.data() + 56, size));
			if (flags & 8)
				w.kv("partial", true);
			if (flags & 16)
				w.kv("delay_slot", true);
			if (frame != 0xFFFFFFFFu)
				w.kv("frame", frame);
			w.endObject();
			lastSeq = seq + 1;
		}
		w.endArray();
		w.kv("next_since", static_cast<unsigned long long>(lastSeq));
		w.endObject();
		return w.take();
	}
} // namespace AgentDebug
