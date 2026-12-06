// SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
// SPDX-License-Identifier: GPL-3.0+
//
// agent-debug fork: the frame store (pxfs/1).
//
// At every vsync start the CPU thread hashes every 4 KiB page of the selected
// regions (XXH3-64, on a small thread pool), copies only the pages whose hash
// changed into a job, and goes back to emulating. A compressor thread XORs each
// dirty page with its previous version (a private shadow copy) and compresses the
// batch with zstd; the async writer appends the payload to the region's chunk
// file and then the fixed-size index records. Every keyframe_every frames all
// pages are stored raw (a self-contained keyframe), and every state_every frames
// a real save state is taken at the next clean point, which restore_frame loads
// before replaying the recorded inputs forward, verifying every frame's hashes.
// Byte layouts: agent/docs/FORMATS.md (fork) / agent/docs/FORMATS.md.

#include "AgentDebugInternal.h"
#include "DebugServer.h"

#include "BuildVersion.h"
#include "Config.h"
#include "IopMem.h"
#include "Memory.h"
#include "MemoryTypes.h"
#include "MTVU.h"
#include "MTGS.h"
#include "R3000A.h"
#include "R5900.h"
#include "SaveState.h"
#include "GS.h"
#include "SPU2/defs.h"
#include "VMManager.h"
#include "VU.h"
#include "VUmicro.h"

#include "common/FileSystem.h"
#include "common/Path.h"

#include <zstd.h>

#include <algorithm>
#include <cstring>
#include <map>

namespace AgentDebug
{
	// From AgentRun.cpp.
	bool State_Download(std::unique_ptr<ArchiveEntryList>* out, std::string* err);
	bool State_ZipToFile(std::unique_ptr<ArchiveEntryList> list, const std::string& path, int method, int level, std::string* err);
	bool State_LoadFile(const std::string& path, std::string* err);
	void State_Canonicalize();
	u64 Run_StartVSyncRun(u64 vsyncs);
	bool Run_WaitStop(u64 seq, double timeoutS, StopInfo* out);
	StopInfo Run_Halt(const char* reason);
	void Run_ForgetHalt();
	// From AgentInput.cpp.
	void Input_SetReplay(bool on);
	void Input_ApplyRecord(const u8* rec32);

	static constexpr u32 PAGE = 4096;
	static constexpr u64 CHUNK_LIMIT = 256ull << 20;

	enum RegionKind : u8
	{
		RK_PTR,
		RK_CPU_EE,
		RK_CPU_IOP,
	};

	struct RegionDef
	{
		const char* name;
		u32 id;
		u32 size;
		u32 base;
		RegionKind kind;
		bool vu1;    // needs the VU1 thread idle (MTVU)
		bool deflt;  // in the default set
	};

	static const RegionDef s_defs[] = {
		{"ee_ram", 0, 32u << 20, 0x00000000, RK_PTR, false, true},
		{"ee_scratch", 1, 16u << 10, 0x70000000, RK_PTR, false, true},
		{"ee_hw", 2, 64u << 10, 0x10000000, RK_PTR, false, true},
		{"gs_priv", 3, 8u << 10, 0x12000000, RK_PTR, false, true},
		{"vu0_code", 4, 4u << 10, 0x11000000, RK_PTR, false, true},
		{"vu0_data", 5, 4u << 10, 0x11004000, RK_PTR, false, true},
		{"vu1_code", 6, 16u << 10, 0x11008000, RK_PTR, true, false},
		{"vu1_data", 7, 16u << 10, 0x1100C000, RK_PTR, true, false},
		{"iop_ram", 8, 2u << 20, 0x00000000, RK_PTR, false, true},
		{"iop_hw", 9, 64u << 10, 0x1F800000, RK_PTR, false, true},
		{"spu2_regs", 10, 64u << 10, 0x1F900000, RK_PTR, false, true},
		{"spu2_ram", 11, 2u << 20, 0x00000000, RK_PTR, false, true},
		{"cpu_ee", 12, CPU_BLOCK_SIZE, 0x00000000, RK_CPU_EE, false, true},
		{"cpu_iop", 13, CPU_BLOCK_SIZE, 0x00000000, RK_CPU_IOP, false, true},
	};

	static const RegionDef* findDef(const std::string& name)
	{
		for (const auto& d : s_defs)
		{
			if (name == d.name)
				return &d;
		}
		return nullptr;
	}

	static const u8* regionSource(const RegionDef& d)
	{
		switch (d.id)
		{
			case 0: return eeMem->Main;
			case 1: return eeMem->Scratch;
			case 2: return eeHw;
			case 3: return g_RealGSMem;
			case 4: return vuRegs[0].Micro;
			case 5: return vuRegs[0].Mem;
			case 6: return vuRegs[1].Micro;
			case 7: return vuRegs[1].Mem;
			case 8: return iopMem->Main;
			case 9: return iopHw;
			case 10: return reinterpret_cast<const u8*>(spu2regs);
			case 11: return reinterpret_cast<const u8*>(_spu2mem);
			default: return nullptr;
		}
	}

	// ============================================================ hash pool
	class HashPool
	{
	public:
		// Joinable threads in a static object abort the process at exit
		// (std::terminate): always stop them first.
		~HashPool() { stop(); }

		void start(int n)
		{
			stop();
			m_stop = false;
			for (int i = 0; i < n; i++)
				m_threads.emplace_back([this]() { worker(); });
		}
		void stop()
		{
			{
				std::lock_guard<std::mutex> lock(m_mutex);
				m_stop = true;
				m_gen++;
			}
			m_cv.notify_all();
			for (auto& t : m_threads)
				t.join();
			m_threads.clear();
		}
		size_t threads() const { return m_threads.size(); }
		// Runs fn(i) for i in [0, count) on the workers and the caller.
		void run(size_t count, const std::function<void(size_t)>& fn)
		{
			if (m_threads.empty() || count < 4)
			{
				for (size_t i = 0; i < count; i++)
					fn(i);
				return;
			}
			{
				std::lock_guard<std::mutex> lock(m_mutex);
				m_fn = &fn;
				m_count = count;
				m_next.store(0);
				m_busy = static_cast<int>(m_threads.size());
				m_gen++;
			}
			m_cv.notify_all();
			drain();
			std::unique_lock<std::mutex> lock(m_mutex);
			m_doneCv.wait(lock, [&]() { return m_busy == 0; });
			m_fn = nullptr;
		}

	private:
		void drain()
		{
			const auto* fn = m_fn;
			for (;;)
			{
				const size_t i = m_next.fetch_add(1);
				if (i >= m_count)
					break;
				(*fn)(i);
			}
		}
		void worker()
		{
			u64 seen = 0;
			for (;;)
			{
				{
					std::unique_lock<std::mutex> lock(m_mutex);
					m_cv.wait(lock, [&]() { return m_gen != seen; });
					seen = m_gen;
					if (m_stop)
						return;
					if (!m_fn)
						continue;
				}
				drain();
				{
					std::lock_guard<std::mutex> lock(m_mutex);
					m_busy--;
				}
				m_doneCv.notify_all();
			}
		}
		std::vector<std::thread> m_threads;
		std::mutex m_mutex;
		std::condition_variable m_cv, m_doneCv;
		const std::function<void(size_t)>* m_fn = nullptr;
		std::atomic<size_t> m_next{0};
		size_t m_count = 0;
		int m_busy = 0;
		u64 m_gen = 0;
		bool m_stop = false;
	};

	// ============================================================ capture state
	struct RegionState
	{
		const RegionDef* def = nullptr;
		u32 npages = 0;
		std::vector<u64> prevHash, curHash;
		std::unique_ptr<u8[]> synth;  // CPU register blocks (EE thread)
		std::unique_ptr<u8[]> shadow; // previous contents (compressor thread)
		bool haveShadow = false;
		std::string dir;
		int dataHandle = 0, indexHandle = 0; // compressor thread
		u32 chunk = 0;
		u64 chunkOff = 0;
		u64 bytes = 0;
		u64 lastKeyframe = 0;
	};

	struct RegionJob
	{
		u32 region = 0;
		bool key = false;
		std::vector<u32> pages;
		std::vector<u64> hashes;
		std::vector<u8> data; // page contents (pages.size() * PAGE), empty when hash-only
		u64 regionHash = 0;
	};

	struct FrameJob
	{
		u64 frame = 0;
		u32 vsync = 0, tick = 0, flags = 0;
		u64 ee = 0, iop = 0, root = 0;
		u32 kfFrame = 0, stallUs = 0, waitUs = 0, dirty = 0;
		std::vector<RegionJob> regions;
		u64 staged = 0;
	};

	enum FrameFlags : u32
	{
		FF_KEYFRAME = 1u << 0,
		FF_STATE = 1u << 1,
		FF_FIELD = 1u << 2,
		FF_EXTERNAL_WRITE = 1u << 3,
		FF_FORCED_KEY = 1u << 4,
		FF_HASH_ONLY = 1u << 6,
		FF_MID_FRAME_HALT = 1u << 7,
	};

	struct StateJob
	{
		u64 frame = 0;
		std::unique_ptr<ArchiveEntryList> list;
		std::string json; // safe-point metadata
	};

	struct Capture
	{
		bool active = false;   // CPU thread: capturing frames
		bool stopping = false;
		std::string dir;
		std::vector<RegionState> regions;
		u32 keyEvery = 60, stateEvery = 60;
		bool contents = true;
		bool xorCodec = true;
		int zlevel = 1;
		bool fields = false;
		u64 maxFrames = 0, maxBytes = 8ull << 30, minFree = DEFAULT_MIN_FREE;
		u64 frame = 0;        // next frame index (CPU thread)
		u64 lastKey = 0;
		bool forceKey = false;
		bool pendingState = false;
		u64 pendingStateFrame = 0;
		bool needVU1 = false;
		u64 startVsync = 0, startUnixMs = 0;
		// 0.8.0: what the run's timing depends on besides the state and the input,
		// as it was when the capture started (run.json).
		int timingModel = 0;
		std::string probeBlocks;
		std::string stopProbesJson = "[]";
		std::string configJson = "null", gameJson = "null"; // 0.10.0
		u32 stopProbes = 0;
		u64 stopProbesHash = 0;
		double startHost = 0;
		std::string stopReason;
		std::atomic<bool> capHit{false};
		std::string capReason;

		// files (compressor thread except where noted)
		int indexHandle = 0, inputsHandle = 0, inputsPortsHandle = 0, fieldIndexHandle = 0, fieldDataHandle = 0;
		u32 fieldChunk = 0;
		u64 fieldOff = 0;

		// queues
		std::mutex qMutex;
		std::condition_variable qCv, qSpaceCv;
		std::deque<FrameJob> frames;
		std::deque<std::vector<FieldImage>> fieldsQ;
		u64 queued = 0;
		bool quit = false;
		std::thread compressor;

		std::mutex sMutex;
		std::condition_variable sCv;
		std::deque<StateJob> states;
		bool sQuit = false;
		std::thread zipper;

		// stats (atomics: read by capture_status on a client thread)
		std::atomic<u64> framesWritten{0}, bytes{0}, fieldsWritten{0}, statesWritten{0}, dirtyTotal{0};
		std::atomic<u64> stallSum{0}, stallMax{0}, waitSum{0};
		std::vector<u32> stallSamples; // CPU thread
		std::atomic<u64> keyframes{0};
		std::string lastError;
		std::mutex errMutex;
		std::vector<std::pair<u64, std::string>> stateFiles; // guarded by sMutex
	};

	// s_cap is assigned and moved only on the CPU thread (which may read it without a
	// lock); s_capPtrMutex makes those pointer changes visible to client threads
	// (capture_status). s_capLifecycle only serialises client start/stop commands
	// and is never needed by the CPU thread (no lock-order cycle with RunOnCPU).
	static std::unique_ptr<Capture> s_cap;
	static std::mutex s_capPtrMutex;
	static std::mutex s_capLifecycle;
	static HashPool s_pool;
	static u64 s_lastFrame = 0;

	bool Store_Active() { return s_cap && s_cap->active; }
	u64 Store_CurrentFrame() { return s_lastFrame; }

	static void setError(Capture& c, const std::string& e)
	{
		std::lock_guard<std::mutex> lock(c.errMutex);
		if (c.lastError.empty())
			c.lastError = e;
	}

	// ============================================================ replay (restore_frame)
	struct Replay
	{
		bool active = false;
		u64 frame = 0, target = 0;
		bool verify = true;
		std::vector<const RegionDef*> regions;
		std::vector<u32> npages;
		std::map<u64, std::vector<u8>> inputs;          // frame -> 32-byte record
		std::map<u64, std::vector<u8>> inputsPorts;     // frame -> every-slot record (stores made by 0.6.0+)
		std::map<u64, std::pair<u64, std::vector<u64>>> want; // frame -> (root, region hashes)
		std::map<u64, std::pair<u64, u64>> wantCycles;        // 0.10.0: frame -> (ee_cycle, iop_cycle) as recorded
		u64 firstCycleMismatch = ~0ull;
		u64 cycleWant[2] = {0, 0}, cycleGot[2] = {0, 0};
		u64 firstMismatch = ~0ull;
		std::vector<std::string> mismatchRegions;
		u64 verified = 0;
	};
	static Replay s_replay; // CPU thread while active

	// ============================================================ hashing helpers
	struct HashChunk
	{
		u32 region;
		u32 first;
		u32 count;
	};

	static void hashRegions(std::vector<RegionState>& regs, std::vector<const u8*>& srcs)
	{
		std::vector<HashChunk> chunks;
		chunks.reserve(256);
		for (u32 r = 0; r < regs.size(); r++)
		{
			for (u32 p = 0; p < regs[r].npages; p += 64)
				chunks.push_back({r, p, std::min<u32>(64, regs[r].npages - p)});
		}
		s_pool.run(chunks.size(), [&](size_t i) {
			const HashChunk& c = chunks[i];
			RegionState& rs = regs[c.region];
			const u8* src = srcs[c.region];
			for (u32 p = c.first; p < c.first + c.count; p++)
			{
				const u32 off = p * PAGE;
				const u32 len = std::min<u32>(PAGE, rs.def->size - off);
				rs.curHash[p] = Hash64(src + off, len);
			}
		});
	}

	static std::vector<const u8*> regionSources(std::vector<RegionState>& regs)
	{
		std::vector<const u8*> srcs(regs.size());
		for (size_t r = 0; r < regs.size(); r++)
		{
			RegionState& rs = regs[r];
			if (rs.def->kind == RK_CPU_EE)
			{
				FillEERegBlock(rs.synth.get());
				srcs[r] = rs.synth.get();
			}
			else if (rs.def->kind == RK_CPU_IOP)
			{
				FillIOPRegBlock(rs.synth.get());
				srcs[r] = rs.synth.get();
			}
			else
				srcs[r] = regionSource(*rs.def);
		}
		return srcs;
	}

	static u64 rootHashOf(const std::vector<u64>& regionHashes)
	{
		return Hash64(regionHashes.data(), regionHashes.size() * sizeof(u64));
	}

	// ============================================================ compressor thread
	static void put32(std::vector<u8>& v, size_t off, u32 x) { std::memcpy(v.data() + off, &x, 4); }
	static void put64(std::vector<u8>& v, size_t off, u64 x) { std::memcpy(v.data() + off, &x, 8); }

	static std::string chunkName(u32 chunk)
	{
		char b[32];
		std::snprintf(b, sizeof(b), "%06u.dat", chunk);
		return b;
	}

	static bool openRegionChunk(Capture& c, RegionState& rs)
	{
		std::string err;
		if (rs.dataHandle)
			AsyncWriter::Get().Close(rs.dataHandle);
		rs.dataHandle = AsyncWriter::Get().Open(rs.dir + "/" + chunkName(rs.chunk), true, &err);
		if (!rs.dataHandle)
		{
			setError(c, err);
			return false;
		}
		rs.chunkOff = 0;
		return true;
	}

	static void writeFrame(Capture& c, FrameJob& job, ZSTD_CCtx* cctx, std::vector<u8>& scratch)
	{
		u64 frameBytes = 0;
		for (RegionJob& rj : job.regions)
		{
			RegionState& rs = c.regions[rj.region];
			const u32 n = static_cast<u32>(rj.pages.size());
			std::vector<u8> rec(32, 0);
			put32(rec, 0, static_cast<u32>(job.frame));
			u16 codec = 0, flags = 0;
			if (rj.key)
				flags |= 1;
			if (n == 0 && !rj.key)
			{
				flags |= 2; // unchanged: no payload
				std::memcpy(rec.data() + 4, &codec, 2);
				std::memcpy(rec.data() + 6, &flags, 2);
				put32(rec, 8, rs.chunk);
				put32(rec, 12, 0);
				put64(rec, 16, 0);
				put64(rec, 24, rj.regionHash);
				AsyncWriter::Get().Write(rs.indexHandle, std::move(rec));
				continue;
			}

			// Section: header (32) + page indices (delta only) + hashes + compressed data.
			const bool storeIdx = !rj.key;
			const size_t hdr = 32 + (storeIdx ? n * 4 : 0) + n * 8;
			std::vector<u8> sec;
			size_t compLen = 0;
			if (c.contents && !rj.data.empty())
			{
				const size_t raw = rj.data.size();
				if (!rj.key && c.xorCodec && rs.haveShadow)
				{
					// XOR each dirty page with its previous version, then refresh the shadow.
					for (u32 i = 0; i < n; i++)
					{
						u8* page = rj.data.data() + static_cast<size_t>(i) * PAGE;
						u8* sh = rs.shadow.get() + static_cast<size_t>(rj.pages[i]) * PAGE;
						const u32 off = rj.pages[i] * PAGE;
						const u32 len = std::min<u32>(PAGE, rs.def->size - off);
						for (u32 b = 0; b < len; b += 8)
						{
							u64 a, s;
							std::memcpy(&a, page + b, 8);
							std::memcpy(&s, sh + b, 8);
							std::memcpy(sh + b, &a, 8); // new contents
							a ^= s;
							std::memcpy(page + b, &a, 8);
						}
					}
					codec = 2;
				}
				else
				{
					// Raw pages (keyframes, or codec raw): also refresh the shadow.
					for (u32 i = 0; i < n; i++)
					{
						const u32 off = rj.pages[i] * PAGE;
						const u32 len = std::min<u32>(PAGE, rs.def->size - off);
						std::memcpy(rs.shadow.get() + static_cast<size_t>(rj.pages[i]) * PAGE,
							rj.data.data() + static_cast<size_t>(i) * PAGE, len);
					}
					if (rj.key)
						rs.haveShadow = true;
					codec = 1;
				}
				const size_t bound = ZSTD_compressBound(raw);
				if (scratch.size() < bound)
					scratch.resize(bound);
				compLen = ZSTD_compressCCtx(cctx, scratch.data(), bound, rj.data.data(), raw, c.zlevel);
				if (ZSTD_isError(compLen))
				{
					setError(c, std::string("zstd: ") + ZSTD_getErrorName(compLen));
					compLen = 0;
				}
				sec.resize(hdr + compLen);
				std::memcpy(sec.data() + hdr, scratch.data(), compLen);
				put32(sec, 12, static_cast<u32>(raw));
			}
			else
			{
				sec.resize(hdr);
				put32(sec, 12, 0);
			}
			std::memcpy(sec.data(), "PXSC", 4);
			put32(sec, 4, static_cast<u32>(job.frame));
			put32(sec, 8, n);
			put32(sec, 16, static_cast<u32>(compLen));
			put32(sec, 20, rs.def->id);
			put32(sec, 24, (rj.key ? 1u : 0u) | (static_cast<u32>(codec) << 8));
			put32(sec, 28, 0);
			size_t o = 32;
			if (storeIdx)
			{
				std::memcpy(sec.data() + o, rj.pages.data(), n * 4);
				o += n * 4;
			}
			std::memcpy(sec.data() + o, rj.hashes.data(), n * 8);

			if (rs.chunkOff + sec.size() > CHUNK_LIMIT && rs.chunkOff > 0)
			{
				rs.chunk++;
				openRegionChunk(c, rs);
			}
			const u64 off = rs.chunkOff;
			const u32 len = static_cast<u32>(sec.size());
			rs.chunkOff += len;
			rs.bytes += len;
			frameBytes += len;
			AsyncWriter::Get().Write(rs.dataHandle, std::move(sec));

			std::memcpy(rec.data() + 4, &codec, 2);
			std::memcpy(rec.data() + 6, &flags, 2);
			put32(rec, 8, rs.chunk);
			put32(rec, 12, len);
			put64(rec, 16, off);
			put64(rec, 24, rj.regionHash);
			AsyncWriter::Get().Write(rs.indexHandle, std::move(rec));
		}

		std::vector<u8> g(64, 0);
		put32(g, 0, static_cast<u32>(job.frame));
		put32(g, 4, job.vsync);
		put32(g, 8, job.tick);
		put32(g, 12, job.flags);
		put64(g, 16, job.ee);
		put64(g, 24, job.iop);
		put64(g, 32, job.root);
		put32(g, 40, job.kfFrame);
		put32(g, 44, job.stallUs);
		put32(g, 48, job.waitUs);
		put32(g, 52, job.dirty);
		put32(g, 56, static_cast<u32>(std::min<u64>(frameBytes, 0xFFFFFFFFu)));
		put32(g, 60, Crc32(g.data(), 60));
		AsyncWriter::Get().Write(c.indexHandle, std::move(g));

		c.bytes.fetch_add(frameBytes + 64 + 32 * job.regions.size());
		c.framesWritten.fetch_add(1);
		if (c.maxBytes && c.bytes.load() > c.maxBytes && !c.capHit.load())
		{
			c.capReason = "max_bytes";
			c.capHit.store(true);
		}
		if ((job.frame % 60) == 0 && c.minFree && !c.capHit.load() && FreeDiskBytes(c.dir) < c.minFree)
		{
			c.capReason = "min_free_disk";
			c.capHit.store(true);
		}
	}

	static void writeFields(Capture& c, std::vector<FieldImage>& imgs, ZSTD_CCtx* cctx, std::vector<u8>& scratch)
	{
		for (FieldImage& f : imgs)
		{
			const size_t raw = f.rgba.size() * 4;
			const size_t bound = ZSTD_compressBound(raw);
			if (scratch.size() < bound)
				scratch.resize(bound);
			size_t comp = raw ? ZSTD_compressCCtx(cctx, scratch.data(), bound, f.rgba.data(), raw, c.zlevel) : 0;
			if (ZSTD_isError(comp))
				comp = 0;
			if (c.fieldOff + comp > CHUNK_LIMIT && c.fieldOff > 0)
			{
				AsyncWriter::Get().Close(c.fieldDataHandle);
				c.fieldChunk++;
				std::string err;
				c.fieldDataHandle = AsyncWriter::Get().Open(c.dir + "/fields/" + chunkName(c.fieldChunk), true, &err);
				c.fieldOff = 0;
			}
			const u64 off = c.fieldOff;
			std::vector<u8> payload(scratch.data(), scratch.data() + comp);
			AsyncWriter::Get().Write(c.fieldDataHandle, std::move(payload));
			c.fieldOff += comp;
			std::vector<u8> rec(128, 0);
			put32(rec, 0, static_cast<u32>(f.frame));
			put32(rec, 4, static_cast<u32>(f.vsync));
			put32(rec, 8, static_cast<u32>(f.tick));
			put32(rec, 12, f.circuit);
			const u16 w = static_cast<u16>(f.w), h = static_cast<u16>(f.h), psm = static_cast<u16>(f.psm),
					  circ = static_cast<u16>(f.circuit);
			std::memcpy(rec.data() + 16, &w, 2);
			std::memcpy(rec.data() + 18, &h, 2);
			std::memcpy(rec.data() + 20, &psm, 2);
			std::memcpy(rec.data() + 22, &circ, 2);
			for (int i = 0; i < 8; i++)
				put64(rec, 24 + i * 8, f.regs[i]);
			put32(rec, 88, c.fieldChunk);
			put32(rec, 92, static_cast<u32>(comp));
			put64(rec, 96, off);
			put64(rec, 104, raw ? Hash64(f.rgba.data(), raw) : 0);
			put32(rec, 112, static_cast<u32>(raw));
			AsyncWriter::Get().Write(c.fieldIndexHandle, std::move(rec));
			c.bytes.fetch_add(comp + 128);
			c.fieldsWritten.fetch_add(1);
		}
	}

	static void compressorMain(Capture* cp)
	{
		Capture& c = *cp;
		ZSTD_CCtx* cctx = ZSTD_createCCtx();
		std::vector<u8> scratch;
		for (;;)
		{
			FrameJob job;
			std::vector<FieldImage> fields;
			bool haveJob = false, haveFields = false;
			{
				std::unique_lock<std::mutex> lock(c.qMutex);
				c.qCv.wait(lock, [&]() { return c.quit || !c.frames.empty() || !c.fieldsQ.empty(); });
				if (!c.fieldsQ.empty())
				{
					fields = std::move(c.fieldsQ.front());
					c.fieldsQ.pop_front();
					haveFields = true;
				}
				else if (!c.frames.empty())
				{
					job = std::move(c.frames.front());
					c.frames.pop_front();
					haveJob = true;
				}
				else if (c.quit)
					break;
			}
			if (haveJob)
			{
				writeFrame(c, job, cctx, scratch);
				std::lock_guard<std::mutex> lock(c.qMutex);
				c.queued -= job.staged;
				c.qSpaceCv.notify_all();
			}
			if (haveFields)
				writeFields(c, fields, cctx, scratch);
		}
		ZSTD_freeCCtx(cctx);
	}

	static void zipperMain(Capture* cp)
	{
		Capture& c = *cp;
		for (;;)
		{
			StateJob job;
			{
				std::unique_lock<std::mutex> lock(c.sMutex);
				c.sCv.wait(lock, [&]() { return c.sQuit || !c.states.empty(); });
				if (c.states.empty())
					break;
				job = std::move(c.states.front());
				c.states.pop_front();
			}
			char name[64];
			std::snprintf(name, sizeof(name), "kf_%08llu", static_cast<unsigned long long>(job.frame));
			const std::string base = c.dir + "/states/" + name;
			std::string err;
			if (State_ZipToFile(std::move(job.list), base + ".p2s.tmp", 1, 1, &err) &&
				FileSystem::RenamePath((base + ".p2s.tmp").c_str(), (base + ".p2s").c_str()))
			{
				WriteWholeFile(base + ".json", job.json.data(), job.json.size(), &err);
				c.statesWritten.fetch_add(1);
				std::lock_guard<std::mutex> lock(c.sMutex);
				c.stateFiles.emplace_back(job.frame, base + ".p2s");
			}
			else
				setError(c, "keyframe state " + base + ": " + err);
			{
				std::lock_guard<std::mutex> lock(c.sMutex);
				c.sCv.notify_all();
			}
		}
	}

	// ============================================================ CPU thread: capture
	static void captureFrame(Capture& c)
	{
		const u64 t0 = NowMicros();
		const u64 f = c.frame;
		const bool ext = TakeExternalMutation();
		const bool key = (f == 0) || (c.keyEvery && (f - c.lastKey) >= c.keyEvery) || c.forceKey || ext;
		if (c.needVU1 && THREAD_VU1)
			vu1Thread.WaitVU();

		std::vector<const u8*> srcs = regionSources(c.regions);
		hashRegions(c.regions, srcs);

		FrameJob job;
		job.frame = f;
		job.vsync = static_cast<u32>(g_vsync.load());
		job.tick = static_cast<u32>(g_tick.load());
		job.ee = cpuRegs.cycle;
		job.iop = psxRegs.cycle;
		job.flags = (key ? FF_KEYFRAME : 0) | (ext ? (FF_EXTERNAL_WRITE | FF_FORCED_KEY) : 0) | (c.contents ? 0 : FF_HASH_ONLY);
		if (key)
			c.lastKey = f;
		job.kfFrame = static_cast<u32>(c.lastKey);
		std::vector<u64> regionHashes(c.regions.size());
		u32 dirty = 0;
		job.regions.resize(c.regions.size());
		for (u32 r = 0; r < c.regions.size(); r++)
		{
			RegionState& rs = c.regions[r];
			RegionJob& rj = job.regions[r];
			rj.region = r;
			rj.key = key;
			if (key)
			{
				rj.pages.resize(rs.npages);
				for (u32 p = 0; p < rs.npages; p++)
					rj.pages[p] = p;
			}
			else
			{
				for (u32 p = 0; p < rs.npages; p++)
				{
					if (rs.curHash[p] != rs.prevHash[p])
						rj.pages.push_back(p);
				}
			}
			dirty += key ? 0 : static_cast<u32>(rj.pages.size());
			rj.hashes.resize(rj.pages.size());
			for (size_t i = 0; i < rj.pages.size(); i++)
				rj.hashes[i] = rs.curHash[rj.pages[i]];
			if (c.contents && !rj.pages.empty())
			{
				rj.data.resize(rj.pages.size() * static_cast<size_t>(PAGE));
				const u8* src = srcs[r];
				for (size_t i = 0; i < rj.pages.size(); i++)
				{
					const u32 off = rj.pages[i] * PAGE;
					const u32 len = std::min<u32>(PAGE, rs.def->size - off);
					std::memcpy(rj.data.data() + i * PAGE, src + off, len);
					if (len < PAGE)
						std::memset(rj.data.data() + i * PAGE + len, 0, PAGE - len);
				}
				job.staged += rj.data.size();
			}
			rj.regionHash = Hash64(rs.curHash.data(), rs.npages * sizeof(u64));
			regionHashes[r] = rj.regionHash;
			std::swap(rs.prevHash, rs.curHash);
		}
		job.root = rootHashOf(regionHashes);
		job.dirty = dirty;
		c.dirtyTotal.fetch_add(dirty);
		if (key)
			c.keyframes.fetch_add(1);
		c.forceKey = false;

		// State keyframe: taken at the next clean point (the Execute boundary).
		if (c.stateEvery && ((f % c.stateEvery) == 0 || ext))
		{
			c.pendingState = true;
			c.pendingStateFrame = f;
			job.flags |= FF_STATE;
			RequestExecuteExit();
		}


		if (c.fields)
		{
			job.flags |= FF_FIELD;
			Capture* cp = &c;
			GS_CaptureDisplayAsync(f, [cp](std::vector<FieldImage>&& imgs) {
				std::lock_guard<std::mutex> lock(cp->qMutex);
				cp->fieldsQ.push_back(std::move(imgs));
				cp->qCv.notify_one();
			});
		}

		const u64 t1 = NowMicros();
		u64 waitUs = 0;
		{
			std::unique_lock<std::mutex> lock(c.qMutex);
			static constexpr u64 QUEUE_CAP = 1024ull << 20;
			if (c.queued + job.staged > QUEUE_CAP && c.queued > 0)
			{
				const u64 w0 = NowMicros();
				c.qSpaceCv.wait(lock, [&]() { return c.queued + job.staged <= QUEUE_CAP || c.queued == 0; });
				waitUs = NowMicros() - w0;
			}
			job.stallUs = static_cast<u32>(std::min<u64>(t1 - t0, 0xFFFFFFFFu));
			job.waitUs = static_cast<u32>(std::min<u64>(waitUs, 0xFFFFFFFFu));
			c.queued += job.staged;
			c.frames.push_back(std::move(job));
			c.qCv.notify_one();
		}
		const u64 stall = t1 - t0;
		c.stallSum.fetch_add(stall);
		if (stall > c.stallMax.load())
			c.stallMax.store(stall);
		c.waitSum.fetch_add(waitUs);
		if (c.stallSamples.size() < 1000000)
			c.stallSamples.push_back(static_cast<u32>(std::min<u64>(stall, 0xFFFFFFFFu)));
		s_lastFrame = f;
		c.frame++;
		if (c.maxFrames && c.frame >= c.maxFrames && c.stopReason.empty())
			c.stopReason = "max_frames";
		if (c.capHit.load() && c.stopReason.empty())
			c.stopReason = c.capReason;
		if (!c.stopReason.empty())
			c.active = false; // finalised by capture_stop / capture_status
	}

	static void replayFrame()
	{
		Replay& r = s_replay;
		r.frame++;
		auto in = r.inputs.find(r.frame);
		if (in != r.inputs.end())
		{
			// Every recorded pad slot when the store has them (0.6.0), else the one
			// port of the 32-byte record, as stores made before that replay.
			auto all = r.inputsPorts.find(r.frame);
			Input_ApplyRecord(in->second.data());
			if (all != r.inputsPorts.end())
				Input_ApplyPortsRecord(all->second.data());
			Input_ApplyCardRecord(in->second.data()); // a recorded memory-card re-seat (0.5.0)
		}
		if (r.verify)
		{
			auto want = r.want.find(r.frame);
			if (want != r.want.end())
			{
				std::vector<RegionState> regs(r.regions.size());
				for (size_t i = 0; i < regs.size(); i++)
				{
					regs[i].def = r.regions[i];
					regs[i].npages = r.npages[i];
					regs[i].curHash.resize(r.npages[i]);
					if (r.regions[i]->kind != RK_PTR)
						regs[i].synth = std::make_unique<u8[]>(CPU_BLOCK_SIZE);
				}
				std::vector<const u8*> srcs = regionSources(regs);
				hashRegions(regs, srcs);
				std::vector<u64> rh(regs.size());
				for (size_t i = 0; i < regs.size(); i++)
					rh[i] = Hash64(regs[i].curHash.data(), regs[i].npages * sizeof(u64));
				const u64 root = rootHashOf(rh);
				r.verified++;
				// 0.10.0: the cycle counters are not inside any hashed region; a replay
				// that reaches the recorded memory at another emulated instant is not
				// the recorded run.
				if (auto wc = r.wantCycles.find(r.frame); wc != r.wantCycles.end() && r.firstCycleMismatch == ~0ull &&
					(wc->second.first != EECycle() || wc->second.second != IOPCycle()))
				{
					r.firstCycleMismatch = r.frame;
					r.cycleWant[0] = wc->second.first;
					r.cycleWant[1] = wc->second.second;
					r.cycleGot[0] = EECycle();
					r.cycleGot[1] = IOPCycle();
				}
				if (root != want->second.first && r.firstMismatch == ~0ull)
				{
					r.firstMismatch = r.frame;
					for (size_t i = 0; i < rh.size() && i < want->second.second.size(); i++)
					{
						if (rh[i] != want->second.second[i])
							r.mismatchRegions.push_back(r.regions[i]->name);
					}
				}
			}
		}
		if (r.frame >= r.target)
			r.active = false; // the pad stays owned by the replay until restore_frame returns
	}

	void Store_OnVSync()
	{
		if (s_replay.active)
		{
			replayFrame();
			return;
		}
		if (s_cap && s_cap->active)
			captureFrame(*s_cap);
	}

	static std::string safePointJson(Capture& c, u64 frame)
	{
		// Hashes at the clean point where the state is taken (restore_frame verifies
		// a restore to exactly this frame against them).
		std::vector<RegionState> regs(c.regions.size());
		for (size_t i = 0; i < regs.size(); i++)
		{
			regs[i].def = c.regions[i].def;
			regs[i].npages = c.regions[i].npages;
			regs[i].curHash.resize(regs[i].npages);
			if (regs[i].def->kind != RK_PTR)
				regs[i].synth = std::make_unique<u8[]>(CPU_BLOCK_SIZE);
		}
		std::vector<const u8*> srcs = regionSources(regs);
		hashRegions(regs, srcs);
		std::vector<u64> rh(regs.size());
		JW w;
		w.beginObject();
		w.kv("frame", static_cast<unsigned long long>(frame));
		w.kv("vsync", static_cast<unsigned long long>(g_vsync.load()));
		w.kv("tick", static_cast<unsigned long long>(g_tick.load()));
		w.kvh32("pc", cpuRegs.pc);
		w.kv("ee_cycle", static_cast<unsigned long long>(cpuRegs.cycle));
		w.kv("iop_cycle", static_cast<unsigned long long>(psxRegs.cycle));
		w.key("region_hashes");
		w.beginObject();
		for (size_t i = 0; i < regs.size(); i++)
		{
			rh[i] = Hash64(regs[i].curHash.data(), regs[i].npages * sizeof(u64));
			w.kvh64(regs[i].def->name, rh[i]);
		}
		w.endObject();
		w.kvh64("root_hash", rootHashOf(rh));
		w.kvh32("save_version", g_SaveVersion);
		w.endObject();
		return w.take();
	}

	void Store_OnSafePoint()
	{
		if (!s_cap || !s_cap->pendingState)
			return;
		Capture& c = *s_cap;
		c.pendingState = false;
		StateJob job;
		job.frame = c.pendingStateFrame;
		std::string err;
		if (!State_Download(&job.list, &err))
		{
			setError(c, "keyframe state download: " + err);
			return;
		}
		job.json = safePointJson(c, job.frame);
		// The live session continues exactly as a load of this state will.
		State_Canonicalize();
		std::unique_lock<std::mutex> lock(c.sMutex);
		// At most 3 states waiting to be zipped (64 MiB each): wait (counted) otherwise.
		if (c.states.size() >= 3)
		{
			const u64 w0 = NowMicros();
			c.sCv.wait(lock, [&]() { return c.states.size() < 3; });
			c.waitSum.fetch_add(NowMicros() - w0);
		}
		c.states.push_back(std::move(job));
		c.sCv.notify_all();
	}

	// ============================================================ files
	static std::string manifestJson(Capture& c, bool final)
	{
		JW w;
		w.beginObject();
		w.kv("format", "pxfs/1");
		w.kv("page_size", PAGE);
		w.key("emulator");
		w.beginObject();
		w.kv("tag", BuildVersion::GitTag);
		w.kv("hash", BuildVersion::GitHash);
		w.kv("renderer", static_cast<int>(EmuConfig.GS.Renderer));
		w.kv("mtvu", static_cast<bool>(THREAD_VU1));
		w.kvh32("save_version", g_SaveVersion);
		w.kv("server_version", DebugServer::SERVER_VERSION); // 0.6.0: the engine that wrote the store
		w.kv("canonical_blocks", g_canonicalBlocks); // 0.8.0: the block shapes the run was timed with
		w.kv("probe_blocks", c.probeBlocks);
		w.kv("timing_model", c.timingModel);
		w.endObject();
		// 0.8.0: the stop probes (tick PC, stop probes) armed when the capture
		// started. A stop probe at a PC that some path runs through changes block
		// shapes, so a replay arms the same set.
		w.key("stop_probes");
		w.raw(c.stopProbesJson);
		// 0.10.0: the emulation-affecting configuration the capture started under
		// (keys, fingerprint, deviations from the reference configuration), the
		// game, and how many agent writes the machine had taken by then.
		w.key("config");
		w.raw(c.configJson);
		w.key("game");
		w.raw(c.gameJson);
		// 0.6.0: the input files. inputs.bin keeps its 32-byte records (one port);
		// inputs_ports.bin holds every pad slot behind its own header.
		w.key("inputs");
		w.beginObject();
		w.kv("format", 2);
		w.kv("file", "inputs.bin");
		w.kv("record_bytes", 32);
		w.kv("ports_file", c.inputsPortsHandle ? "inputs_ports.bin" : "");
		w.kv("ports_record_bytes", static_cast<unsigned>(PORTS_RECORD_BYTES));
		w.endObject();
		w.kv("trigger", "vsync");
		w.kv("keyframe_every", c.keyEvery);
		w.kv("state_every", c.stateEvery);
		w.kv("contents", c.contents);
		w.kv("codec", c.contents ? (c.xorCodec ? "xor+zstd" : "zstd") : "hash-only");
		w.kv("zstd_level", c.zlevel);
		w.kv("fields", c.fields);
		w.kv("start_vsync", static_cast<unsigned long long>(c.startVsync));
		w.kv("start_unix_ms", static_cast<unsigned long long>(c.startUnixMs));
		w.kvh32("tick_pc", g_tickPC.load());
		w.key("regions");
		w.beginArray();
		for (const auto& rs : c.regions)
		{
			w.beginObject();
			w.kv("id", rs.def->id);
			w.kv("name", rs.def->name);
			w.kv("size", rs.def->size);
			w.kvh32("base", rs.def->base);
			w.kv("pages", rs.npages);
			w.endObject();
		}
		w.endArray();
		w.key("caps");
		w.beginObject();
		w.kv("max_frames", static_cast<unsigned long long>(c.maxFrames));
		w.kv("max_bytes", static_cast<unsigned long long>(c.maxBytes));
		w.kv("min_free_bytes", static_cast<unsigned long long>(c.minFree));
		w.endObject();
		w.kv("final", final);
		if (final)
		{
			w.kv("frames", static_cast<unsigned long long>(c.framesWritten.load()));
			w.kv("stop_reason", c.stopReason);
			w.kv("bytes", static_cast<unsigned long long>(c.bytes.load()));
			w.kv("keyframes", static_cast<unsigned long long>(c.keyframes.load()));
			w.kv("states", static_cast<unsigned long long>(c.statesWritten.load()));
			w.kv("fields_written", static_cast<unsigned long long>(c.fieldsWritten.load()));
			std::vector<u32> s = c.stallSamples;
			std::sort(s.begin(), s.end());
			auto pct = [&](double p) -> double { return s.empty() ? 0.0 : s[std::min<size_t>(s.size() - 1, static_cast<size_t>(p * s.size()))] / 1000.0; };
			w.key("stall_ms");
			w.beginObject();
			w.kvd("p50", pct(0.50), 3);
			w.kvd("p90", pct(0.90), 3);
			w.kvd("p99", pct(0.99), 3);
			w.kvd("max", c.stallMax.load() / 1000.0, 3);
			w.kvd("mean", s.empty() ? 0.0 : (c.stallSum.load() / 1000.0) / s.size(), 3);
			w.endObject();
			w.kvd("queue_wait_ms_total", c.waitSum.load() / 1000.0, 3);
			w.kv("dropped", 0);
			w.kv("error", c.lastError);
			w.key("states_list");
			w.beginArray();
			{
				std::lock_guard<std::mutex> lock(c.sMutex);
				for (const auto& sf : c.stateFiles)
				{
					w.beginObject();
					w.kv("frame", static_cast<unsigned long long>(sf.first));
					w.kv("path", sf.second);
					w.endObject();
				}
			}
			w.endArray();
		}
		w.endObject();
		return w.take();
	}

	static bool openFiles(Capture& c, std::string* err)
	{
		AsyncWriter& aw = AsyncWriter::Get();
		if (!EnsureDirectory(c.dir + "/regions", err) || !EnsureDirectory(c.dir + "/states", err))
			return false;
		c.indexHandle = aw.Open(c.dir + "/index.bin", true, err);
		if (!c.indexHandle)
			return false;
		std::vector<u8> h(64, 0);
		std::memcpy(h.data(), "PXFSIDX1", 8);
		put32(h, 8, 1);
		put32(h, 12, 64);
		put32(h, 16, 64);
		put32(h, 20, static_cast<u32>(c.regions.size()));
		put32(h, 24, PAGE);
		put32(h, 28, c.keyEvery);
		put32(h, 32, c.stateEvery);
		put32(h, 36, (c.contents ? 1u : 0u) | (c.xorCodec ? 2u : 0u) | (c.fields ? 4u : 0u));
		put64(h, 40, c.startUnixMs);
		put32(h, 48, g_tickPC.load());
		aw.Write(c.indexHandle, std::move(h));
		for (RegionState& rs : c.regions)
		{
			rs.dir = c.dir + "/regions/" + rs.def->name;
			if (!EnsureDirectory(rs.dir, err))
				return false;
			rs.indexHandle = aw.Open(rs.dir + "/index.bin", true, err);
			if (!rs.indexHandle)
				return false;
			std::vector<u8> rh(32, 0);
			std::memcpy(rh.data(), "PXRGIDX1", 8);
			put32(rh, 8, rs.def->id);
			put32(rh, 12, rs.def->size);
			put32(rh, 16, rs.def->base);
			put32(rh, 20, rs.npages);
			put32(rh, 24, 32);
			aw.Write(rs.indexHandle, std::move(rh));
			if (!openRegionChunk(c, rs))
			{
				*err = "cannot open region chunk in " + rs.dir;
				return false;
			}
		}
		std::string e2;
		c.inputsHandle = aw.Open(c.dir + "/inputs.bin", true, &e2);
		c.inputsPortsHandle = aw.Open(c.dir + "/inputs_ports.bin", true, &e2);
		if (c.inputsPortsHandle)
		{
			std::vector<u8> ph(PORTS_HEADER_BYTES, 0);
			Input_PortsFileHeader(ph.data(), c.stopProbes, c.stopProbesHash);
			aw.Write(c.inputsPortsHandle, std::move(ph));
		}
		if (c.fields)
		{
			if (!EnsureDirectory(c.dir + "/fields", err))
				return false;
			c.fieldIndexHandle = aw.Open(c.dir + "/fields/index.bin", true, err);
			c.fieldDataHandle = aw.Open(c.dir + "/fields/" + chunkName(0), true, err);
			if (!c.fieldIndexHandle || !c.fieldDataHandle)
				return false;
			std::vector<u8> fh(64, 0);
			std::memcpy(fh.data(), "PXFLDIX1", 8);
			put32(fh, 8, 1);
			put32(fh, 12, 128);
			aw.Write(c.fieldIndexHandle, std::move(fh));
		}
		const std::string m = manifestJson(c, false);
		return WriteWholeFile(c.dir + "/run.json", m.data(), m.size(), err);
	}

	void Store_AppendInput(const u8* rec32, const u8* recPorts)
	{
		if (s_cap && s_cap->active && s_cap->inputsHandle)
			AsyncWriter::Get().Write(s_cap->inputsHandle, rec32, 32);
		if (s_cap && s_cap->active && s_cap->inputsPortsHandle)
			AsyncWriter::Get().Write(s_cap->inputsPortsHandle, recPorts, PORTS_RECORD_BYTES);
	}

	// Stops capturing (CPU thread part done by caller), drains threads, closes files.
	static std::string finishCapture(std::unique_ptr<Capture> cap)
	{
		Capture& c = *cap;
		{
			std::lock_guard<std::mutex> lock(c.qMutex);
			c.quit = true;
			c.qCv.notify_all();
		}
		if (c.compressor.joinable())
			c.compressor.join();
		{
			std::lock_guard<std::mutex> lock(c.sMutex);
			c.sQuit = true;
			c.sCv.notify_all();
		}
		if (c.zipper.joinable())
			c.zipper.join();
		AsyncWriter& aw = AsyncWriter::Get();
		for (RegionState& rs : c.regions)
		{
			aw.Close(rs.dataHandle);
			aw.Close(rs.indexHandle);
		}
		aw.Close(c.indexHandle);
		aw.Close(c.inputsHandle);
		if (c.inputsPortsHandle)
			aw.Close(c.inputsPortsHandle);
		if (c.fieldIndexHandle)
			aw.Close(c.fieldIndexHandle);
		if (c.fieldDataHandle)
			aw.Close(c.fieldDataHandle);
		aw.Drain();
		if (c.stopReason.empty())
			c.stopReason = "stopped";
		const std::string w = aw.LastError();
		if (!w.empty())
			setError(c, w);
		const std::string m = manifestJson(c, true);
		std::string err;
		WriteWholeFile(c.dir + "/run.json", m.data(), m.size(), &err);
		return m;
	}

	// CPU thread shutdown: join the hash workers (they would otherwise still be
	// joinable when the static pool is destroyed at process exit).
	void Store_StopThreads()
	{
		s_pool.stop();
	}

	void Store_Shutdown()
	{
		// CPU thread (VMManager::Shutdown / CPU thread shutdown).
		std::unique_ptr<Capture> cap;
		{
			std::lock_guard<std::mutex> lock(s_capPtrMutex);
			if (!s_cap)
				return;
			s_cap->active = false;
			if (s_cap->stopReason.empty())
				s_cap->stopReason = "vm_shutdown";
			cap = std::move(s_cap);
		}
		if (cap->fields)
			MTGS::WaitGS(false); // pending field reads reference the capture
		finishCapture(std::move(cap));
	}

	// ============================================================ disk budget (0.7.0)
	// What a capture is expected to write, from planning figures: about six
	// times what static screens measured for the per-frame part, and the
	// measured sizes for keyframes and states (agent/docs/PERFORMANCE.md).
	// Scenes differ, so the check below adds a margin of one half on top.
	struct CaptureEstimate
	{
		u64 perFrame = 0; // delta records (+ one compressed field)
		u64 keyframe = 0; // every region in full, compressed
		u64 state = 0;    // one save state
		u64 average = 0;  // per frame, keyframes and states spread over their intervals
		u64 total = 0;    // for max_frames frames; 0 when the capture is unbounded
		u64 need = 0;     // total with its margin, capped by what max_bytes allows
	};

	static CaptureEstimate estimateCapture(const Capture& c, u64 regionBytes)
	{
		CaptureEstimate e;
		e.perFrame = c.contents ? 32 * 1024 : 2 * 1024;
		if (c.fields)
			e.perFrame += 48 * 1024;
		e.keyframe = c.contents ? regionBytes / 10 : (regionBytes / PAGE) * 8;
		e.state = c.stateEvery ? (8ull << 20) : 0;
		const u64 keyEvery = std::max<u32>(1, c.keyEvery);
		e.average = e.perFrame + e.keyframe / keyEvery + (c.stateEvery ? e.state / c.stateEvery : 0);
		if (c.maxFrames)
		{
			const u64 keys = (c.maxFrames + keyEvery - 1) / keyEvery;
			const u64 states = c.stateEvery ? (c.maxFrames + c.stateEvery - 1) / c.stateEvery : 0;
			e.total = c.maxFrames * e.perFrame + keys * e.keyframe + states * e.state;
			e.need = e.total + e.total / 2;
			if (c.maxBytes) // max_bytes bounds the frame data; states are written beside it
				e.need = std::min(e.need, c.maxBytes + states * e.state + states * e.state / 2);
		}
		return e;
	}

	static void writeDiskBudget(JW& w, const Capture& c, const CaptureEstimate& e, u64 freeNow)
	{
		w.key("disk");
		w.beginObject();
		const bool known = freeNow != FREE_DISK_UNKNOWN;
		w.kv("free_known", known);
		if (known)
			w.kv("free_bytes", static_cast<unsigned long long>(freeNow));
		w.kv("floor_bytes", static_cast<unsigned long long>(c.minFree));
		w.kv("bytes_per_frame_estimate", static_cast<unsigned long long>(e.average));
		w.kv("estimate_bytes", static_cast<unsigned long long>(e.total));
		w.kv("need_bytes", static_cast<unsigned long long>(e.need));
		if (known)
			w.kv("room_frames", static_cast<unsigned long long>(
				freeNow > c.minFree ? (freeNow - c.minFree) / std::max<u64>(1, e.average + e.average / 2) : 0));
		w.kv("bounded", c.maxFrames != 0);
		w.endObject();
	}

	// ============================================================ commands
	std::string Cmd_CaptureStart(const JV& req, std::string*)
	{
		if (!VMValid())
			return ReplyError("no VM");
		const bool dryRun = req.get("dry_run") && req.get("dry_run")->b;
		std::lock_guard<std::mutex> life(s_capLifecycle);
		if (s_cap && !dryRun)
			return ReplyError("a capture is already active (capture_stop first)");
		const JV* d = req.get("dir");
		if (!d || !d->isString())
			return ReplyError("dir: the store directory (under the write root; must not exist)");
		std::string dir, err;
		if (!ResolveWritePath(d->s, true, &dir, &err))
			return ReplyError(err);
		if (FileSystem::DirectoryExists(dir.c_str()))
		{
			FileSystem::FindResultsArray res;
			FileSystem::FindFiles(dir.c_str(), "*", FILESYSTEM_FIND_FILES | FILESYSTEM_FIND_FOLDERS, &res);
			if (!res.empty())
				return ReplyError("dir exists and is not empty: " + dir);
		}

		auto cap = std::make_unique<Capture>();
		Capture& c = *cap;
		c.dir = dir;
		std::vector<const RegionDef*> defs;
		if (const JV* r = req.get("regions"))
		{
			if (r->isString() && (r->s == "default" || r->s == "all"))
			{
				for (const auto& def : s_defs)
				{
					if (r->s == "all" || def.deflt)
						defs.push_back(&def);
				}
			}
			else if (r->isArray())
			{
				for (const auto& v : r->a)
				{
					const RegionDef* def = findDef(v.s);
					if (!def)
						return ReplyError("unknown region " + v.s);
					defs.push_back(def);
				}
			}
			else
				return ReplyError("regions: \"default\" | \"all\" | [names]");
		}
		else
		{
			for (const auto& def : s_defs)
			{
				if (def.deflt)
					defs.push_back(&def);
			}
		}
		std::sort(defs.begin(), defs.end(), [](const RegionDef* a, const RegionDef* b) { return a->id < b->id; });
		defs.erase(std::unique(defs.begin(), defs.end()), defs.end());
		for (const RegionDef* def : defs)
		{
			RegionState rs;
			rs.def = def;
			rs.npages = (def->size + PAGE - 1) / PAGE;
			rs.prevHash.assign(rs.npages, 0);
			rs.curHash.assign(rs.npages, 0);
			if (def->kind != RK_PTR)
				rs.synth = std::make_unique<u8[]>(CPU_BLOCK_SIZE);
			c.needVU1 |= def->vu1;
			c.regions.push_back(std::move(rs));
		}
		u64 v = 0;
		if (const JV* k = req.get("keyframe_every"))
		{
			k->toU64(&v);
			c.keyEvery = static_cast<u32>(std::max<u64>(1, v));
		}
		c.stateEvery = c.keyEvery;
		if (const JV* k = req.get("state_every"))
		{
			k->toU64(&v);
			c.stateEvery = static_cast<u32>(v);
		}
		c.contents = !req.get("contents") || req.get("contents")->b;
		if (const JV* cd = req.get("codec"))
			c.xorCodec = cd->s != "raw";
		if (const JV* z = req.get("zstd_level"))
		{
			z->toU64(&v);
			c.zlevel = static_cast<int>(std::clamp<u64>(v, 1, 19));
		}
		if (const JV* f = req.get("fields"))
			c.fields = f->isBool() ? f->b : (f->isString() && f->s != "off");
		if (const JV* m = req.get("max_frames") ? req.get("max_frames") : req.get("frames"))
			m->toU64(&c.maxFrames);
		if (const JV* m = req.get("max_bytes"))
			m->toU64(&c.maxBytes);
		if (const JV* m = req.get("min_free_gb"))
		{
			double gb = static_cast<double>(DEFAULT_MIN_FREE) / (1ull << 30);
			m->toDouble(&gb);
			c.minFree = static_cast<u64>(std::clamp(gb, 0.0, 1048576.0) * (1ull << 30));
		}
		// The disk budget.  Two rules, both before anything is written: free space
		// must be above the floor (min_free_gb; the capture also stops when free
		// space falls under it), and a capture that names its length (max_frames)
		// must fit above the floor with its margin.  A capture without max_frames
		// runs until max_bytes or the floor stops it.
		u64 regionBytes = 0;
		for (const auto& rs : c.regions)
			regionBytes += rs.def->size;
		const CaptureEstimate est = estimateCapture(c, regionBytes);
		const u64 freeNow = FreeDiskBytes(dir);
		std::string refusal;
		if (freeNow != FREE_DISK_UNKNOWN)
		{
			const double gib = static_cast<double>(1ull << 30);
			char msg[640];
			if (c.minFree && freeNow < c.minFree)
			{
				std::snprintf(msg, sizeof(msg),
					"not enough free disk space: %.1f GiB free on the volume of the write root, and the capture's "
					"floor (min_free_gb) is %.1f GiB. Free space, or pass a lower min_free_gb (it also stops the "
					"capture when free space falls under it; max_bytes and max_frames bound its size)",
					freeNow / gib, c.minFree / gib);
				refusal = msg;
			}
			else if (c.maxFrames && freeNow < c.minFree + est.need)
			{
				const u64 fit = (freeNow - c.minFree) / std::max<u64>(1, est.average + est.average / 2);
				std::snprintf(msg, sizeof(msg),
					"not enough free disk space for this capture: %.2f GiB free on the volume of the write root; "
					"%llu frames are estimated at %.2f GiB (about %llu KiB per frame with keyframe_every %u and "
					"state_every %u), and with a margin of one half and the %.1f GiB floor (min_free_gb) that needs "
					"%.2f GiB. About %llu frames fit. Lower max_frames, raise keyframe_every and state_every, turn "
					"fields or contents off, free space, or leave max_frames out to capture until the floor stops it",
					freeNow / gib, static_cast<unsigned long long>(c.maxFrames), est.total / gib,
					static_cast<unsigned long long>(est.average / 1024), c.keyEvery, c.stateEvery, c.minFree / gib,
					(c.minFree + est.need) / gib, static_cast<unsigned long long>(fit));
				refusal = msg;
			}
		}
		if (dryRun)
		{
			JW w;
			w.beginObject();
			w.kv("ok", true);
			w.kv("dry_run", true);
			w.kv("would_start", refusal.empty() && !s_cap);
			if (!refusal.empty())
				w.kv("refusal", refusal);
			else if (s_cap)
				w.kv("refusal", "a capture is already active (capture_stop first)");
			writeDiskBudget(w, c, est, freeNow);
			w.endObject();
			return w.take();
		}
		if (!refusal.empty())
			return ReplyError(refusal);
		if (!EnsureDirectory(dir, &err))
			return ReplyError(err);
		u64 threads = 4;
		if (const JV* t = req.get("hash_threads"))
			t->toU64(&threads);
		threads = std::clamp<u64>(threads, 0, 8);
		for (RegionState& rs : c.regions)
		{
			if (c.contents)
			{
				rs.shadow = std::make_unique<u8[]>(static_cast<size_t>(rs.npages) * PAGE);
				std::memset(rs.shadow.get(), 0, static_cast<size_t>(rs.npages) * PAGE);
			}
		}
		c.startUnixMs = UnixMillis();
		c.timingModel = TimingModel();
		c.probeBlocks = ProbeBlocksName();
		RunOnCPU([&]() {
			JW pw;
			Run_WriteStopProbes(pw);
			c.stopProbesJson = pw.take();
			Run_StopProbeSet(&c.stopProbes, &c.stopProbesHash);
			JW cw;
			Config_Write(cw);
			c.configJson = cw.take();
			c.gameJson = Config_GameJson();
		});
		c.startHost = NowSeconds();
		if (!openFiles(c, &err))
			return ReplyError(err);
		if (s_pool.threads() != threads)
			s_pool.start(static_cast<int>(threads));
		c.compressor = std::thread(compressorMain, &c);
		c.zipper = std::thread(zipperMain, &c);

		RunOnCPU([&]() {
			c.startVsync = g_vsync.load();
			c.frame = 0;
			TakeExternalMutation();
			c.active = true;
			std::lock_guard<std::mutex> lock(s_capPtrMutex);
			s_cap = std::move(cap);
		});
		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.kv("dir", dir);
		w.kv("regions", static_cast<unsigned long long>(c.regions.size()));
		u64 bytes = 0;
		for (const auto& rs : c.regions)
			bytes += rs.def->size;
		w.kv("bytes_hashed_per_frame", static_cast<unsigned long long>(bytes));
		w.kv("keyframe_every", c.keyEvery);
		w.kv("state_every", c.stateEvery);
		w.kv("contents", c.contents);
		w.kv("fields", c.fields);
		if (c.fields)
		{
			if (const char* note = GS_ReadWarning()) // 0.11.0: every frame's field is a GS read
				w.kv("renderer_warning", note);
		}
		w.kv("hash_threads", static_cast<unsigned long long>(threads));
		writeDiskBudget(w, c, est, freeNow);
		w.kv("note", "frame 0 is the next vsync; the VM must run for frames to be captured");
		w.endObject();
		return w.take();
	}

	static void writeStatus(JW& w, Capture& c)
	{
		w.kv("dir", c.dir);
		w.kv("active", c.active);
		w.kv("frames", static_cast<unsigned long long>(c.frame));
		w.kv("frames_written", static_cast<unsigned long long>(c.framesWritten.load()));
		w.kv("bytes", static_cast<unsigned long long>(c.bytes.load()));
		const u64 fw = std::max<u64>(1, c.framesWritten.load());
		w.kv("bytes_per_frame", static_cast<unsigned long long>(c.bytes.load() / fw));
		w.kv("keyframes", static_cast<unsigned long long>(c.keyframes.load()));
		w.kv("states", static_cast<unsigned long long>(c.statesWritten.load()));
		w.kv("fields", static_cast<unsigned long long>(c.fieldsWritten.load()));
		w.kv("dirty_pages_per_frame", static_cast<unsigned long long>(c.dirtyTotal.load() / fw));
		w.kvd("stall_ms_mean", (c.stallSum.load() / 1000.0) / std::max<u64>(1, c.frame), 3);
		w.kvd("stall_ms_max", c.stallMax.load() / 1000.0, 3);
		w.kvd("queue_wait_ms_total", c.waitSum.load() / 1000.0, 3);
		w.kv("stop_reason", c.stopReason);
		std::lock_guard<std::mutex> lock(c.errMutex);
		w.kv("error", c.lastError);
	}

	std::string Cmd_CaptureStatus(const JV&, std::string*)
	{
		std::lock_guard<std::mutex> life(s_capPtrMutex);
		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.kv("capturing", s_cap != nullptr);
		if (s_cap)
		{
			writeStatus(w, *s_cap);
			if (!s_cap->active)
				w.kv("note", "capture finished (stop_reason); call capture_stop to finalise run.json");
		}
		w.endObject();
		return w.take();
	}

	std::string Cmd_CaptureStop(const JV&, std::string*)
	{
		std::unique_ptr<Capture> cap;
		{
			std::lock_guard<std::mutex> life(s_capLifecycle);
			if (!s_cap)
				return ReplyError("no capture active");
			RunOnCPU([&]() {
				if (!s_cap)
					return;
				// A state keyframe still pending at a clean point is taken now if possible.
				if (s_cap->pendingState && !InExecute())
					Store_OnSafePoint();
				s_cap->active = false;
				if (s_cap->stopReason.empty())
					s_cap->stopReason = "capture_stop";
				if (s_cap->fields)
					MTGS::WaitGS(false); // pending GS-thread field reads reference the capture
				std::lock_guard<std::mutex> lock(s_capPtrMutex);
				cap = std::move(s_cap);
			});
		}
		if (!cap)
			return ReplyError("no capture active");
		const double t0 = NowSeconds();
		std::string manifest = finishCapture(std::move(cap));
		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.kvd("finish_s", NowSeconds() - t0, 3);
		w.key("manifest");
		w.raw(manifest);
		w.endObject();
		return w.take();
	}

	bool Store_ParseRegionList(const JV* r, std::vector<std::string>* names, std::string* err)
	{
		names->clear();
		if (r && r->isArray())
		{
			for (const auto& v : r->a)
			{
				if (!findDef(v.s))
				{
					*err = "unknown region " + v.s;
					return false;
				}
				names->push_back(v.s);
			}
		}
		else
		{
			for (const auto& def : s_defs)
			{
				if (def.deflt)
					names->push_back(def.name);
			}
		}
		return true;
	}

	void Store_HashNow(const std::vector<std::string>& names, std::vector<RegionHashOut>* out, u64* root,
		std::vector<std::vector<u64>>* pages)
	{
		std::vector<RegionState> regs(names.size());
		for (size_t i = 0; i < names.size(); i++)
		{
			const RegionDef* def = findDef(names[i]);
			regs[i].def = def;
			regs[i].npages = (def->size + PAGE - 1) / PAGE;
			regs[i].curHash.resize(regs[i].npages);
			if (def->kind != RK_PTR)
				regs[i].synth = std::make_unique<u8[]>(CPU_BLOCK_SIZE);
		}
		std::vector<const u8*> srcs = regionSources(regs);
		hashRegions(regs, srcs);
		std::vector<u64> rh(regs.size());
		out->clear();
		if (pages)
			pages->clear();
		for (size_t i = 0; i < regs.size(); i++)
		{
			rh[i] = Hash64(regs[i].curHash.data(), regs[i].npages * sizeof(u64));
			out->push_back({regs[i].def->name, rh[i]});
			if (pages)
				pages->push_back(std::move(regs[i].curHash));
		}
		*root = rootHashOf(rh);
	}

	std::string Cmd_HashRegions(const JV& req, std::string*)
	{
		if (!VMValid())
			return ReplyError("no VM");
		std::vector<std::string> names;
		std::string err;
		if (!Store_ParseRegionList(req.get("regions"), &names, &err))
			return ReplyError(err);
		const bool pages = req.get("pages") && req.get("pages")->b;
		std::vector<RegionHashOut> hashes;
		std::vector<std::vector<u64>> pageHashes;
		u64 root = 0;
		u64 vs = 0, tk = 0, ee = 0;
		RunOnCPU([&]() {
			Store_HashNow(names, &hashes, &root, pages ? &pageHashes : nullptr);
			vs = g_vsync.load();
			tk = g_tick.load();
			ee = cpuRegs.cycle;
		});
		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.kv("vsync", static_cast<unsigned long long>(vs));
		w.kv("tick", static_cast<unsigned long long>(tk));
		w.kv("ee_cycle", static_cast<unsigned long long>(ee));
		w.key("regions");
		w.beginObject();
		for (size_t i = 0; i < hashes.size(); i++)
		{
			if (pages)
			{
				w.key(hashes[i].name);
				w.beginObject();
				w.kvh64("hash", hashes[i].hash);
				w.key("pages");
				w.beginArray();
				for (u64 h : pageHashes[i])
					w.hex64(h);
				w.endArray();
				w.endObject();
			}
			else
				w.kvh64(hashes[i].name, hashes[i].hash);
		}
		w.endObject();
		w.kvh64("root_hash", root);
		w.endObject();
		return w.take();
	}

	// ---- restore_frame
	static bool readFile(const std::string& path, std::vector<u8>* out)
	{
		std::string e;
		return ReadWholeFile(path, out, &e);
	}

	std::string Cmd_RestoreFrame(const JV& req, std::string*)
	{
		if (!VMValid())
			return ReplyError("no VM");
		{
			std::lock_guard<std::mutex> lock(s_capPtrMutex);
			if (s_cap)
				return ReplyError("stop the active capture before restoring a frame");
		}
		const JV* d = req.get("dir");
		if (!d || !d->isString())
			return ReplyError("dir: a frame store directory");
		const std::string dir = ResolveReadPath(d->s);
		u64 frame = 0;
		if (!req.get("frame") || !req.get("frame")->toU64(&frame))
			return ReplyError("frame: the frame index to restore");
		const bool verify = !req.get("verify") || req.get("verify")->b;
		double timeout = 300.0;
		if (const JV* t = req.get("timeout_s"))
			t->toDouble(&timeout);

		// Index.
		std::vector<u8> idx;
		if (!readFile(dir + "/index.bin", &idx) || idx.size() < 64 || std::memcmp(idx.data(), "PXFSIDX1", 8) != 0)
			return ReplyError("not a frame store (index.bin): " + dir);
		const u64 nframes = (idx.size() - 64) / 64;
		if (frame >= nframes)
			return ReplyError("frame " + std::to_string(frame) + " is beyond the store (" + std::to_string(nframes) + " frames)");

		// Keyframe states.
		FileSystem::FindResultsArray res;
		FileSystem::FindFiles((dir + "/states").c_str(), "kf_*.p2s", FILESYSTEM_FIND_FILES, &res);
		u64 kf = ~0ull;
		std::string kfPath;
		for (const auto& r : res)
		{
			const std::string name(Path::GetFileName(r.FileName));
			const u64 f = std::strtoull(name.c_str() + 3, nullptr, 10);
			if (f <= frame && (kf == ~0ull || f > kf))
			{
				kf = f;
				kfPath = dir + "/states/" + name;
			}
		}
		if (kf == ~0ull)
			return ReplyError("no keyframe state at or before frame " + std::to_string(frame));

		// Region list and the stored hashes for frames kf+1 .. frame.
		Replay rp;
		rp.verify = verify;
		std::vector<std::vector<u8>> regIdx;
		FileSystem::FindResultsArray rdirs;
		FileSystem::FindFiles((dir + "/regions").c_str(), "*", FILESYSTEM_FIND_FOLDERS, &rdirs);
		std::vector<std::pair<u32, const RegionDef*>> found;
		for (const auto& r : rdirs)
		{
			const RegionDef* def = findDef(std::string(Path::GetFileName(r.FileName)));
			if (def)
				found.emplace_back(def->id, def);
		}
		std::sort(found.begin(), found.end());
		for (const auto& f : found)
		{
			std::vector<u8> ri;
			if (!readFile(dir + "/regions/" + f.second->name + "/index.bin", &ri) || ri.size() < 32)
				return ReplyError(std::string("missing region index for ") + f.second->name);
			rp.regions.push_back(f.second);
			u32 np = 0;
			std::memcpy(&np, ri.data() + 20, 4);
			rp.npages.push_back(np);
			regIdx.push_back(std::move(ri));
		}
		for (u64 f = kf + 1; f <= frame; f++)
		{
			u64 root = 0;
			std::memcpy(&root, idx.data() + 64 + f * 64 + 32, 8);
			std::vector<u64> rh(rp.regions.size());
			for (size_t i = 0; i < rp.regions.size(); i++)
			{
				const size_t off = 32 + f * 32 + 24;
				if (off + 8 <= regIdx[i].size())
					std::memcpy(&rh[i], regIdx[i].data() + off, 8);
			}
			rp.want[f] = {root, rh};
			u64 eec = 0, iopc = 0;
			std::memcpy(&eec, idx.data() + 64 + f * 64 + 16, 8);
			std::memcpy(&iopc, idx.data() + 64 + f * 64 + 24, 8);
			rp.wantCycles[f] = {eec, iopc};
		}
		// Recorded inputs: frame kf's is the pad the keyframe state was taken with
		// (applied at that vsync, before the state's clean point); kf+1..frame are
		// replayed at their vsyncs.
		std::vector<u8> inputs;
		std::vector<u8> kfInput;
		readFile(dir + "/inputs.bin", &inputs);
		for (size_t o = 0; o + 32 <= inputs.size(); o += 32)
		{
			u32 f = 0;
			std::memcpy(&f, inputs.data() + o + 28, 4);
			if (f > kf && f <= frame)
				rp.inputs[f] = std::vector<u8>(inputs.begin() + o, inputs.begin() + o + 32);
			else if (f == kf)
				kfInput.assign(inputs.begin() + o, inputs.begin() + o + 32);
		}
		// Stores made by 0.6.0+ also hold every pad slot per frame (inputs_ports.bin:
		// a 64-byte header naming its record size, then one record per frame, the
		// frame number at offset 8). A store without the file, or with a header
		// this build does not know, replays from the 32-byte records alone.
		std::vector<u8> allPorts;
		std::vector<u8> kfPorts;
		readFile(dir + "/inputs_ports.bin", &allPorts);
		if (allPorts.size() >= PORTS_HEADER_BYTES && std::memcmp(allPorts.data(), "PXPADS01", 8) == 0)
		{
			u32 hv[4] = {};
			std::memcpy(hv, allPorts.data() + 8, sizeof(hv));
			const size_t head = hv[1], recSize = hv[2];
			if (hv[0] == 1 && head >= PORTS_HEADER_BYTES && recSize >= PORTS_RECORD_BYTES && hv[3] == PAD_SLOTS)
			{
				for (size_t o = head; o + recSize <= allPorts.size(); o += recSize)
				{
					u32 f = 0;
					std::memcpy(&f, allPorts.data() + o + 8, 4);
					if (f > kf && f <= frame)
						rp.inputsPorts[f] = std::vector<u8>(allPorts.begin() + o, allPorts.begin() + o + PORTS_RECORD_BYTES);
					else if (f == kf)
						kfPorts.assign(allPorts.begin() + o, allPorts.begin() + o + PORTS_RECORD_BYTES);
				}
			}
		}
		const bool havePorts = !rp.inputsPorts.empty() || !kfPorts.empty();
		std::vector<u8> kfJson;
		readFile(dir + "/states/kf_" + [&]() { char b[16]; std::snprintf(b, sizeof(b), "%08llu", static_cast<unsigned long long>(kf)); return std::string(b); }() + ".json", &kfJson);
		u64 kfTick = 0;
		{
			JV j;
			std::string e;
			if (!kfJson.empty() && AgentJson::Parse(std::string(kfJson.begin(), kfJson.end()), &j, &e))
			{
				if (const JV* t = j.get("tick"))
					t->toU64(&kfTick);
			}
		}

		// 0.8.0: the timing model the store was recorded under (run.json; a store
		// made before 0.8.0 does not say: canonical blocks with split probe blocks,
		// model 2, unless this instance runs upstream blocks), and its stop probes.
		int storeModel = g_canonicalBlocks ? 2 : 1;
		bool storeHasProbes = false;
		std::string storeProbes;
		std::string configCheck = "null";
		{
			std::vector<u8> mj;
			JV j;
			std::string e;
			if (readFile(dir + "/run.json", &mj) && AgentJson::Parse(std::string(mj.begin(), mj.end()), &j, &e))
			{
				// 0.10.0: the configuration the store was recorded under against this instance's.
				RunOnCPU([&]() {
					JW dw;
					dw.beginObject();
					Config_WriteDiff(j.get("config"), dw);
					dw.endObject();
					configCheck = dw.take();
				});
				const JV* em = j.get("emulator");
				u64 m = 0;
				if (em && em->get("timing_model") && em->get("timing_model")->toU64(&m) && m >= 1 && m <= 3)
					storeModel = static_cast<int>(m);
				if (const JV* sp = j.get("stop_probes"); sp && sp->isArray())
				{
					storeHasProbes = true;
					JW pw;
					pw.beginArray();
					for (const JV& it : sp->a)
					{
						u64 pc = 0;
						if (!it.get("pc") || !it.get("pc")->toU64(&pc))
							continue;
						pw.beginObject();
						pw.kv("cpu", (it.get("cpu") && it.get("cpu")->isString() && it.get("cpu")->s == "iop") ? "iop" : "ee");
						pw.kvh32("pc", static_cast<u32>(pc));
						pw.endObject();
					}
					pw.endArray();
					storeProbes = pw.take();
				}
			}
		}
		bool probeBlocksChanged = false;
		std::string timingWarning, nowProbes;

		const double t0 = NowSeconds();
		// Park the VM, load the keyframe state, then replay forward with verification.
		Run_Halt("restore_frame");
		std::string lerr;
		bool loaded = false;
		u64 seq = 0;
		std::string kfVerify;
		RunOnCPU([&]() {
			// Replay under the store's probe block shape (the load below drops the
			// compiled code); the two block models cannot be switched at run time.
			if (g_canonicalBlocks && storeModel >= 2 && storeModel != TimingModel())
			{
				g_wholeProbeBlocks = (storeModel == 3);
				probeBlocksChanged = true;
			}
			else if (storeModel != TimingModel())
				timingWarning = g_canonicalBlocks ? "the store was recorded with upstream blocks; this instance times differently" :
													 "the store was recorded with canonical blocks; this instance runs upstream blocks and times differently";
			{
				JW pw;
				Run_WriteStopProbes(pw);
				nowProbes = pw.take();
			}
			loaded = State_LoadFile(kfPath, &lerr);
			if (!loaded)
				return;
			Run_ForgetHalt();
			g_tick.store(kfTick);
			// The pad is not part of an upstream save state: without this the game
			// would read, until vsync kf+1, whatever the pad held before this call
			// (states saved by this fork also carry it; the recorded input is the
			// same value and covers keyframes saved before that).
			if (!kfInput.empty())
				Input_ApplyRecord(kfInput.data());
			if (!kfPorts.empty())
				Input_ApplyPortsRecord(kfPorts.data());
			if (frame == kf)
			{
				if (verify && !kfJson.empty())
				{
					// Recompute the clean-point hashes and compare with the keyframe's.
					std::vector<RegionState> regs(rp.regions.size());
					for (size_t i = 0; i < regs.size(); i++)
					{
						regs[i].def = rp.regions[i];
						regs[i].npages = rp.npages[i];
						regs[i].curHash.resize(rp.npages[i]);
						if (rp.regions[i]->kind != RK_PTR)
							regs[i].synth = std::make_unique<u8[]>(CPU_BLOCK_SIZE);
					}
					std::vector<const u8*> srcs = regionSources(regs);
					hashRegions(regs, srcs);
					std::vector<u64> rh(regs.size());
					for (size_t i = 0; i < regs.size(); i++)
						rh[i] = Hash64(regs[i].curHash.data(), regs[i].npages * sizeof(u64));
					char b[32];
					std::snprintf(b, sizeof(b), "0x%016llx", static_cast<unsigned long long>(rootHashOf(rh)));
					kfVerify = b;
				}
				return;
			}
			s_replay = std::move(rp);
			s_replay.active = true;
			s_replay.frame = kf;
			s_replay.target = frame;
			Input_SetReplay(true);
			seq = Run_StartVSyncRun(frame - kf);
		});
		if (!loaded)
			return ReplyError("keyframe load failed: " + lerr);
		NoteExternalMutation("restore_frame");

		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.kv("frame", static_cast<unsigned long long>(frame));
		w.kv("keyframe", static_cast<unsigned long long>(kf));
		w.kv("keyframe_state", kfPath);
		w.kv("keyframe_input_applied", !kfInput.empty()); // the pad was set to frame keyframe's recorded input
		w.kv("inputs_all_ports", havePorts); // the store records every pad slot (0.6.0+); false: one port, as recorded
		// 0.8.0: the store's timing model, and whether this call switched the
		// instance's probe block shape to it (it stays switched).
		w.kv("store_timing_model", storeModel);
		w.kv("probe_blocks", ProbeBlocksName());
		w.kv("probe_blocks_changed", probeBlocksChanged);
		if (storeHasProbes && storeProbes != nowProbes)
		{
			w.key("store_stop_probes");
			w.raw(storeProbes);
			w.key("armed_stop_probes");
			w.raw(nowProbes);
			if (timingWarning.empty())
				timingWarning = "the armed stop probes differ from the ones the store was recorded with; "
								"timing can differ where a path runs through such a PC";
		}
		if (!timingWarning.empty())
			w.kv("timing_warning", timingWarning);
		w.key("config_check"); // 0.10.0: config_fingerprint, config_recorded, config_differing[], config_warning
		w.raw(configCheck);
		if (frame == kf)
		{
			bool ver = false;
			if (!kfVerify.empty())
			{
				JV j;
				std::string e;
				if (AgentJson::Parse(std::string(kfJson.begin(), kfJson.end()), &j, &e) && j.get("root_hash"))
					ver = j.get("root_hash")->s == kfVerify;
			}
			w.kv("replayed_frames", 0);
			w.kv("verified", verify ? ver : false);
			w.kv("note", "restored to the keyframe's clean point (verified against its state hashes)");
		}
		else
		{
			StopInfo st;
			if (!Run_WaitStop(seq, timeout, &st))
			{
				Run_Halt("restore_timeout");
				RunOnCPU([&]() { s_replay.active = false; Input_SetReplay(false); });
				return ReplyError("replay timed out");
			}
			WaitParked();
			Replay done;
			RunOnCPU([&]() { done = std::move(s_replay); s_replay = Replay(); Input_SetReplay(false); });
			w.kv("replayed_frames", static_cast<unsigned long long>(frame - kf));
			w.kv("frames_verified", static_cast<unsigned long long>(done.verified));
			// 0.10.0: verified also requires every replayed frame's ee_cycle and iop_cycle
			// to equal the recorded ones (before: root hashes only).
			const bool cyclesOk = done.firstCycleMismatch == ~0ull;
			const bool ok = done.firstMismatch == ~0ull && cyclesOk && done.verified == (frame - kf);
			w.kv("verified", verify ? ok : false);
			w.kv("cycles_verified", verify ? cyclesOk : false);
			if (!cyclesOk)
			{
				w.kv("first_cycle_mismatch_frame", static_cast<unsigned long long>(done.firstCycleMismatch));
				w.kv("recorded_ee_cycle", static_cast<unsigned long long>(done.cycleWant[0]));
				w.kv("recorded_iop_cycle", static_cast<unsigned long long>(done.cycleWant[1]));
				w.kv("replayed_ee_cycle", static_cast<unsigned long long>(done.cycleGot[0]));
				w.kv("replayed_iop_cycle", static_cast<unsigned long long>(done.cycleGot[1]));
			}
			if (done.firstMismatch != ~0ull)
			{
				w.kv("first_mismatch_frame", static_cast<unsigned long long>(done.firstMismatch));
				w.key("mismatch_regions");
				w.beginArray();
				for (const auto& r : done.mismatchRegions)
					w.str(r);
				w.endArray();
			}
			WriteStopInfo(w, st);
		}
		w.kvd("seconds", NowSeconds() - t0, 3);
		w.endObject();
		return w.take();
	}
} // namespace AgentDebug
