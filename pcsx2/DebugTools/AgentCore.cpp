// SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
// SPDX-License-Identifier: GPL-3.0+
//
// agent-debug fork: AgentDebug core.
//   - instance configuration (port, write root, lease) and the write-root guard;
//   - the async file writer (the CPU thread never blocks on disk I/O);
//   - side-effect-free guest memory access and the fixed register blocks;
//   - orchestration of the per-vsync and Execute-boundary hooks;
//   - the v2 command table and the core commands (hello, state, mem_*).

#include "AgentDebugInternal.h"
#include "AgentPathGuard.h"
#include "DebugServer.h"

#include "BuildVersion.h"
#include "CDVD/CDVDcommon.h"
#include "Config.h"
#include "GS.h"
#include "GS/GSXXH.h"
#include "GSDumpReplayer.h"
#include "Host.h"
#include "IopMem.h"
#include "Memory.h"
#include "MemoryTypes.h"
#include "MTVU.h"
#include "R3000A.h"
#include "R5900.h"
#include "SaveState.h"
#include "SPU2/defs.h"
#include "VMManager.h"
#include "VU.h"
#include "VUmicro.h"

#include "common/FileSystem.h"
#include "common/Path.h"

#include <cstdlib>
#include <zlib.h>

#include <algorithm>
#include <cerrno>
#include <cstring>
#include <ctime>
#include <filesystem>
#include <system_error>

#ifdef _WIN32
#include "common/RedtapeWindows.h"
#else
#include <unistd.h>
#endif

namespace Host
{
	// Declared in ImGui/FullscreenUI.h; implemented by the Qt host.
	void RequestExitApplication(bool allow_confirm);
}

namespace AgentDebug
{
	// ============================================================ globals
	bool g_eeProbesArmed = false;
	bool g_iopProbesArmed = false;
	bool g_eeMemwatchArmed = false;
	bool g_audioTapActive = false;
	std::atomic<bool> g_skipPresent{false};
	bool g_canonicalBlocks = []() {
		const char* v = std::getenv("PCSX2_AGENTDBG_UPSTREAM_BLOCKS");
		return !(v && v[0] && v[0] != '0');
	}();

	bool g_wholeProbeBlocks = []() {
		const char* v = std::getenv("PCSX2_AGENTDBG_SPLIT_PROBE_BLOCKS");
		return !(v && v[0] && v[0] != '0');
	}();

	// The timing model a recording was made under (FORMATS.md): 1 = upstream
	// blocks, 2 = canonical blocks with split probe blocks (0.4.0-0.7.x), 3 =
	// canonical blocks with whole probe blocks (0.8.0).
	int TimingModel()
	{
		if (!g_canonicalBlocks)
			return 1;
		return g_wholeProbeBlocks ? 3 : 2;
	}

	const char* ProbeBlocksName()
	{
		return (g_canonicalBlocks && g_wholeProbeBlocks) ? "whole" : "split";
	}

	std::atomic<u64> g_vsync{0};
	std::atomic<u64> g_tick{0};
	std::atomic<u32> g_tickPC{0};
	std::atomic<int> g_tickCpu{0};

	static std::atomic<bool> s_externalMutation{false};
	static std::atomic<u64> s_mutationCount{0};
	static bool s_inExecute = false;

	static std::mutex s_safeMutex;
	static std::vector<std::function<void()>> s_safeQueue;

	// ============================================================ config
	static int s_cliPort = 0;
	static std::string s_cliRoot;
	static int s_cliLease = -1;

	static std::string s_root;     // resolved allowed write root ("" = writes refused)
	static std::string s_rootReal; // realpath of the root
	static int s_leaseSeconds = 0;
	static std::atomic<double> s_lastActivity{0.0};
	static std::atomic<bool> s_leaseThreadRun{false};

	void SetCommandLinePort(int port) { s_cliPort = port; }
	void SetCommandLineRoot(const std::string& dir) { s_cliRoot = dir; }
	void SetCommandLineLease(int seconds) { s_cliLease = seconds; }
	void SetCommandLineNoPresent(bool on) { g_skipPresent.store(on); }

	int GetConfiguredPort(int fallback)
	{
		if (s_cliPort > 0 && s_cliPort < 65536)
			return s_cliPort;
		if (const char* env = std::getenv("PCSX2_MCP_PORT"))
		{
			const long v = std::strtol(env, nullptr, 10);
			if (v > 0 && v < 65536)
				return static_cast<int>(v);
			std::fprintf(stderr, "[AgentDebug] ignoring invalid PCSX2_MCP_PORT=%s\n", env);
		}
		return fallback;
	}

	const std::string& AllowedRoot() { return s_root; }

	u64 UnixMillis()
	{
		return static_cast<u64>(std::chrono::duration_cast<std::chrono::milliseconds>(
			std::chrono::system_clock::now().time_since_epoch())
									.count());
	}

	void NoteClientActivity() { s_lastActivity.store(NowSeconds()); }

	// ============================================================ agent exit
	// The shutdown command and the lease end the instance here. Not through the
	// Qt host's exit request (MainWindow::requestExit): that path runs on the UI
	// thread behind every queued UI update, shows the hidden main window, and asks
	// a modal question when a memory card was accessed in the last 300 vsyncs
	// (hidden, so nobody answers). Instead the VM is stopped on the CPU thread
	// (what the host's own shutdownVM does); with -nogui (batch mode) the host then
	// exits when the VM has stopped. A last resort ends the process only after the
	// VM has shut down (memory cards, captures and files are closed by then).
	static std::atomic<bool> s_exitRequested{false};

	static void agentExitThread(const char* why)
	{
		using namespace std::chrono;
		const auto since = [](steady_clock::time_point t) { return duration<double>(steady_clock::now() - t).count(); };
		std::this_thread::sleep_for(milliseconds(100)); // the command's reply goes out first

		const auto t0 = steady_clock::now();
		while (VMManager::GetState() == VMState::Initializing && since(t0) < 60.0)
			std::this_thread::sleep_for(milliseconds(50));

		const bool hadVM = VMManager::GetState() != VMState::Shutdown;
		if (hadVM)
		{
			Host::RunOnCPUThread([]() {
				// Paused: resuming leaves the CPU thread's paused event loop; nothing
				// executes before the stop below, which the CPU thread acts on next.
				if (VMManager::GetState() == VMState::Paused)
					VMManager::SetPaused(false);
				if (VMManager::GetState() == VMState::Running)
					VMManager::SetState(VMState::Stopping);
			});
		}

		const auto t1 = steady_clock::now();
		while (VMManager::GetState() != VMState::Shutdown && since(t1) < 120.0)
			std::this_thread::sleep_for(milliseconds(50));
		const bool vmDown = VMManager::GetState() == VMState::Shutdown;
		std::fprintf(stderr, "[AgentDebug] %s: VM %s after %.2f s\n", why, vmDown ? "shut down" : "still running",
			since(t1));
		std::fflush(stderr);

		// Batch mode (-nogui) exits by itself once the VM has stopped.
		if (!hadVM || !Host::InBatchMode())
			Host::RequestExitApplication(false);

		const auto t2 = steady_clock::now();
		while (since(t2) < 10.0)
			std::this_thread::sleep_for(milliseconds(100));
		std::fprintf(stderr, "[AgentDebug] %s: the host did not exit %.1f s after the VM stopped; terminating\n", why,
			since(t2));
		std::fflush(nullptr);
		std::_Exit(vmDown ? 0 : 3);
	}

	static bool RequestAgentExit(const char* why)
	{
		if (s_exitRequested.exchange(true))
			return false;
		std::thread(agentExitThread, why).detach();
		return true;
	}

	static void leaseThreadMain()
	{
		while (s_leaseThreadRun.load())
		{
			std::this_thread::sleep_for(std::chrono::milliseconds(250));
			if (s_leaseSeconds <= 0)
				continue;
			const double idle = NowSeconds() - s_lastActivity.load();
			if (idle > s_leaseSeconds && !s_exitRequested.load())
			{
				std::fprintf(stderr, "[AgentDebug] lease expired (%.1f s without a client request): exiting\n", idle);
				RequestAgentExit("lease");
			}
		}
	}

	static void initConfig()
	{
		std::string root = s_cliRoot;
		if (root.empty())
		{
			if (const char* env = std::getenv("PCSX2_AGENTDBG_ROOT"))
				root = env;
		}
		s_root.clear();
		s_rootReal.clear();
		if (!root.empty())
		{
			if (!Path::IsAbsolute(root))
			{
				std::fprintf(stderr, "[AgentDebug] write root must be absolute: %s (writes refused)\n", root.c_str());
			}
			else
			{
				const std::string canon = PathGuard::StripTrailingSeparators(Path::Canonicalize(root));
				if (!FileSystem::DirectoryExists(canon.c_str()))
					FileSystem::CreateDirectoryPath(canon.c_str(), true);
				if (FileSystem::DirectoryExists(canon.c_str()))
				{
					s_root = canon;
					s_rootReal = Path::RealPath(canon);
					std::fprintf(stderr, "[AgentDebug] write root: %s\n", s_root.c_str());
				}
				else
				{
					std::fprintf(stderr, "[AgentDebug] cannot create write root %s (writes refused)\n", canon.c_str());
				}
			}
		}
		else
		{
			std::fprintf(stderr, "[AgentDebug] no write root (-agentdbg-root / PCSX2_AGENTDBG_ROOT): file writes refused\n");
		}

		int lease = s_cliLease;
		if (lease < 0)
		{
			if (const char* env = std::getenv("PCSX2_AGENTDBG_LEASE"))
				lease = static_cast<int>(std::strtol(env, nullptr, 10));
		}
		s_leaseSeconds = lease > 0 ? lease : 0;
		if (const char* env = std::getenv("PCSX2_AGENTDBG_NOPRESENT"); env && env[0] == '1')
			g_skipPresent.store(true);
		s_lastActivity.store(NowSeconds());
		if (s_leaseSeconds > 0 && !s_leaseThreadRun.load())
		{
			s_leaseThreadRun.store(true);
			// Detached: it only sleeps and checks, and a joinable static thread would
			// abort the process at exit.
			std::thread(leaseThreadMain).detach();
			std::fprintf(stderr, "[AgentDebug] lease: exit after %d s without a client request\n", s_leaseSeconds);
		}
	}

	// ============================================================ path guard
	// The string rules (separators, case) live in AgentPathGuard.h, where they are
	// unit-tested for both path conventions.
	static std::filesystem::path nativePath(const std::string& utf8)
	{
		return std::filesystem::path(std::u8string_view(reinterpret_cast<const char8_t*>(utf8.data()), utf8.size()));
	}

	// An existing symbolic link (on Windows also a junction), dangling or not.
	static bool isExistingLink(const std::string& path)
	{
		std::error_code ec;
		const std::filesystem::file_status st = std::filesystem::symlink_status(nativePath(path), ec);
		if (ec)
			return false; // nothing there (or unreadable): not an existing link
		if (st.type() == std::filesystem::file_type::symlink)
			return true;
#ifdef _MSC_VER
		if (st.type() == std::filesystem::file_type::junction)
			return true;
#endif
		return false;
	}

	bool EnsureDirectory(const std::string& dir, std::string* err)
	{
		if (FileSystem::DirectoryExists(dir.c_str()))
			return true;
		if (!FileSystem::CreateDirectoryPath(dir.c_str(), true))
		{
			if (err)
				*err = "cannot create directory " + dir;
			return false;
		}
		return true;
	}

	bool ResolveWritePath(const std::string& path, bool mkdirs, std::string* out, std::string* err)
	{
		if (s_root.empty())
		{
			*err = "file writes are disabled: the emulator was started without a write root "
				   "(-agentdbg-root DIR or PCSX2_AGENTDBG_ROOT)";
			return false;
		}
		if (path.empty())
		{
			*err = "empty path";
			return false;
		}
		std::string full = Path::IsAbsolute(path) ? path : (s_root + "/" + path);
		full = PathGuard::StripTrailingSeparators(Path::Canonicalize(full));
		if (!PathGuard::IsInside(full, s_root))
		{
			*err = "path is outside the write root (" + s_root + "): " + full;
			return false;
		}
		// Symlink escape check: the deepest existing ancestor must resolve under the root.
		std::string probe(Path::GetDirectory(full));
		while (!probe.empty() && !FileSystem::DirectoryExists(probe.c_str()))
		{
			const std::string parent(Path::GetDirectory(probe));
			if (parent == probe)
				break;
			probe = parent;
		}
		const std::string real = PathGuard::StripTrailingSeparators(Path::RealPath(probe));
		if (!PathGuard::IsSameOrInside(real, s_rootReal))
		{
			*err = "path escapes the write root through a link: " + full;
			return false;
		}
		// The final component itself must not be an existing link (a file or folder
		// link, dangling or not): writing through it would leave the write root.
		if (isExistingLink(full))
		{
			*err = "path is an existing symbolic link (refused, it could lead outside the write root): " + full;
			return false;
		}
		if (mkdirs && !EnsureDirectory(std::string(Path::GetDirectory(full)), err))
			return false;
		*out = full;
		return true;
	}

	std::string ResolveReadPath(const std::string& path)
	{
		if (path.empty() || Path::IsAbsolute(path) || s_root.empty())
			return path;
		return Path::Canonicalize(s_root + "/" + path);
	}

	// Bytes an unprivileged process may still write on the volume that holds `dir`
	// (the deepest existing ancestor is asked when `dir` does not exist yet).
	// FREE_DISK_UNKNOWN when the system gives no answer: callers then skip their
	// floor rather than refuse every capture.
	u64 FreeDiskBytes(const std::string& dir)
	{
		std::error_code ec;
		std::filesystem::path p = nativePath(dir);
		for (int i = 0; i < 64; i++)
		{
			const std::filesystem::space_info si = std::filesystem::space(p, ec);
			if (!ec && si.available != static_cast<std::uintmax_t>(-1))
				return static_cast<u64>(si.available);
			const std::filesystem::path parent = p.parent_path();
			if (parent.empty() || parent == p)
				break;
			p = parent;
		}
		return FREE_DISK_UNKNOWN;
	}

	// ============================================================ helpers
	std::string ReplyError(const std::string& msg)
	{
		JW w;
		w.beginObject();
		w.kv("ok", false);
		w.kv("error", msg);
		w.endObject();
		return w.take();
	}

	std::string ReplyOk()
	{
		return "{\"ok\":true}";
	}

	std::string HexEncode(const void* data, size_t n)
	{
		static const char* digits = "0123456789abcdef";
		std::string s;
		s.resize(n * 2);
		const u8* p = static_cast<const u8*>(data);
		for (size_t i = 0; i < n; i++)
		{
			s[i * 2] = digits[p[i] >> 4];
			s[i * 2 + 1] = digits[p[i] & 15];
		}
		return s;
	}

	bool HexDecode(const std::string& hex, std::vector<u8>* out)
	{
		std::string h = hex;
		if (h.size() >= 2 && h[0] == '0' && (h[1] == 'x' || h[1] == 'X'))
			h = h.substr(2);
		if (h.size() % 2)
			return false;
		out->resize(h.size() / 2);
		for (size_t i = 0; i < out->size(); i++)
		{
			auto nib = [](char c) -> int {
				if (c >= '0' && c <= '9') return c - '0';
				if (c >= 'a' && c <= 'f') return c - 'a' + 10;
				if (c >= 'A' && c <= 'F') return c - 'A' + 10;
				return -1;
			};
			const int hi = nib(h[i * 2]), lo = nib(h[i * 2 + 1]);
			if (hi < 0 || lo < 0)
				return false;
			(*out)[i] = static_cast<u8>((hi << 4) | lo);
		}
		return true;
	}

	u64 Hash64(const void* data, size_t n)
	{
		return GSXXH3_64bits(data, n);
	}

	u32 Crc32(const void* data, size_t n)
	{
		return static_cast<u32>(crc32(0L, static_cast<const Bytef*>(data), static_cast<uInt>(n)));
	}

	bool WriteWholeFile(const std::string& path, const void* data, size_t n, std::string* err)
	{
		if (!FileSystem::WriteBinaryFile(path.c_str(), data, n))
		{
			if (err)
				*err = "cannot write " + path;
			return false;
		}
		return true;
	}

	bool ReadWholeFile(const std::string& path, std::vector<u8>* out, std::string* err)
	{
		auto d = FileSystem::ReadBinaryFile(path.c_str());
		if (!d.has_value())
		{
			if (err)
				*err = "cannot read " + path;
			return false;
		}
		*out = std::move(*d);
		return true;
	}

	// ============================================================ CPU thread helpers
	void RunOnCPU(const std::function<void()>& fn)
	{
		Host::RunOnCPUThread(fn, true);
	}

	void WaitParked()
	{
		RunOnCPU([]() {});
		RunOnCPU([]() {});
	}

	bool VMValid() { return VMManager::HasValidVM(); }
	bool VMPaused() { return VMManager::GetState() == VMState::Paused; }
	bool InExecute() { return s_inExecute; }

	void RequestExecuteExit()
	{
		if (s_inExecute && Cpu)
			Cpu->ExitExecution();
	}

	void QueueSafePoint(std::function<void()> fn)
	{
		{
			std::lock_guard<std::mutex> lock(s_safeMutex);
			s_safeQueue.push_back(std::move(fn));
		}
		RequestExecuteExit();
	}

	void RunSafePointQueue()
	{
		std::vector<std::function<void()>> work;
		{
			std::lock_guard<std::mutex> lock(s_safeMutex);
			work.swap(s_safeQueue);
		}
		for (auto& fn : work)
			fn();
	}

	u64 EECycle() { return cpuRegs.cycle; }
	u64 IOPCycle() { return psxRegs.cycle; }
	u32 EEPC() { return cpuRegs.pc; }

	void NoteExternalMutation(const char* what)
	{
		(void)what;
		s_externalMutation.store(true);
		s_mutationCount.fetch_add(1);
	}

	u64 ExternalWriteCount()
	{
		return s_mutationCount.load();
	}

	bool TakeExternalMutation()
	{
		return s_externalMutation.exchange(false);
	}

	u64 GetVSyncCount() { return g_vsync.load(); }

	// ============================================================ guest memory
	bool ParseSpace(const std::string& s, Space* out)
	{
		if (s.empty() || s == "ee" || s == "EE")
			*out = Space::EE;
		else if (s == "iop" || s == "IOP" || s == "r3000")
			*out = Space::IOP;
		else if (s == "spu2" || s == "spu2_ram" || s == "spu2ram")
			*out = Space::SPU2RAM;
		else if (s == "gs" || s == "gs_vram" || s == "vram")
			*out = Space::GSVRAM;
		else
			return false;
		return true;
	}

	u8* GuestPtr(Space sp, u32 addr, u32* avail)
	{
		switch (sp)
		{
			case Space::EE:
			{
				if (!eeMem)
					return nullptr;
				u32 a = addr;
				// Scratchpad (only in this window; it is not mirrored).
				if (a >= 0x70000000 && a < 0x70004000)
				{
					*avail = 0x70004000 - a;
					return eeMem->Scratch + (a - 0x70000000);
				}
				// kseg0/kseg1 and the uncached mirrors fold onto physical addresses.
				if (a >= 0x80000000 && a < 0xC0000000)
					a &= 0x1FFFFFFF;
				else if ((a >> 28) == 2 || (a >> 28) == 3)
					a &= 0x0FFFFFFF;
				if (a < Ps2MemSize::MainRam)
				{
					*avail = Ps2MemSize::MainRam - a;
					return eeMem->Main + a;
				}
				if (a >= 0x10000000 && a < 0x10010000)
				{
					*avail = 0x10010000 - a;
					return eeHw + (a - 0x10000000);
				}
				if (a >= 0x11000000 && a < 0x11010000)
				{
					const u32 o = a - 0x11000000;
					if (o < 0x1000) { *avail = 0x1000 - o; return vuRegs[0].Micro + o; }
					if (o >= 0x4000 && o < 0x5000) { *avail = 0x5000 - o; return vuRegs[0].Mem + (o - 0x4000); }
					if (o >= 0x8000 && o < 0xC000) { *avail = 0xC000 - o; return vuRegs[1].Micro + (o - 0x8000); }
					if (o >= 0xC000) { *avail = 0x10000 - o; return vuRegs[1].Mem + (o - 0xC000); }
					return nullptr;
				}
				if (a >= 0x12000000 && a < 0x12002000)
				{
					*avail = 0x12002000 - a;
					return g_RealGSMem + (a - 0x12000000);
				}
				if (a >= 0x1FC00000 && a < 0x20000000)
				{
					*avail = 0x20000000 - a;
					return eeMem->ROM + (a - 0x1FC00000);
				}
				return nullptr;
			}
			case Space::IOP:
			{
				if (!iopMem)
					return nullptr;
				u32 a = addr;
				if (a >= 0x80000000 && a < 0xC0000000)
					a &= 0x1FFFFFFF;
				if (a < 0x00800000) // 2 MiB of RAM, mirrored up to 8 MiB
				{
					const u32 o = a & (Ps2MemSize::IopRam - 1);
					*avail = Ps2MemSize::IopRam - o;
					return iopMem->Main + o;
				}
				if (a >= 0x1F800000 && a < 0x1F810000)
				{
					*avail = 0x1F810000 - a;
					return iopHw + (a - 0x1F800000);
				}
				if (a >= 0x1F900000 && a < 0x1F910000)
				{
					*avail = 0x1F910000 - a;
					return reinterpret_cast<u8*>(spu2regs) + (a - 0x1F900000);
				}
				if (a >= 0x1FC00000 && a < 0x20000000 && eeMem)
				{
					*avail = 0x20000000 - a;
					return eeMem->ROM + (a - 0x1FC00000);
				}
				return nullptr;
			}
			case Space::SPU2RAM:
				if (addr < sizeof(_spu2mem))
				{
					*avail = static_cast<u32>(sizeof(_spu2mem)) - addr;
					return reinterpret_cast<u8*>(_spu2mem) + addr;
				}
				return nullptr;
			case Space::GSVRAM:
				return nullptr; // GS thread only; see AgentTaps.cpp
		}
		return nullptr;
	}

	void ReadGuest(Space sp, u32 addr, void* dst, u32 len, bool* allMapped)
	{
		u8* out = static_cast<u8*>(dst);
		u32 done = 0;
		while (done < len)
		{
			u32 avail = 0;
			const u8* p = GuestPtr(sp, addr + done, &avail);
			if (!p || avail == 0)
			{
				out[done++] = 0;
				if (allMapped)
					*allMapped = false;
				continue;
			}
			const u32 n = std::min(avail, len - done);
			std::memcpy(out + done, p, n);
			done += n;
		}
	}

	// ============================================================ register blocks
	void FillEERegBlock(u8* b)
	{
		std::memset(b, 0, CPU_BLOCK_SIZE);
		static_assert(sizeof(cpuRegs.GPR) == 512);
		std::memcpy(b + 0x000, &cpuRegs.GPR, 512);
		std::memcpy(b + 0x200, &cpuRegs.HI, 16);
		std::memcpy(b + 0x210, &cpuRegs.LO, 16);
		static_assert(sizeof(cpuRegs.CP0) == 128);
		std::memcpy(b + 0x220, &cpuRegs.CP0, 128);
		std::memcpy(b + 0x2A0, &cpuRegs.sa, 4);
		std::memcpy(b + 0x2A4, &cpuRegs.pc, 4);
		std::memcpy(b + 0x2A8, &cpuRegs.IsDelaySlot, 4);
		static_assert(sizeof(fpuRegs.fpr) == 128);
		std::memcpy(b + 0x2B0, &fpuRegs.fpr, 128);
		// Upstream keeps only FCR31 in the register file; FCR0 is the constant
		// revision (the value it held in the old 32-entry array after reset).
		const u32 fcr0 = FPU_REVISION;
		std::memcpy(b + 0x330, &fcr0, 4);
		std::memcpy(b + 0x334, &fpuRegs.fcr31, 4);
		std::memcpy(b + 0x338, &fpuRegs.ACC, 4);
		std::memcpy(b + 0x33C, &fpuRegs.ACCflag, 4);
		static_assert(sizeof(vuRegs[0].VF) == 512);
		std::memcpy(b + 0x340, &vuRegs[0].VF, 512);
		for (int i = 0; i < 32; i++)
			std::memcpy(b + 0x540 + i * 4, &vuRegs[0].VI[i], 4);
		std::memcpy(b + 0x5C0, &vuRegs[0].ACC, 16);
		std::memcpy(b + 0x5D0, &vuRegs[0].q, 4);
		std::memcpy(b + 0x5D4, &vuRegs[0].p, 4);
	}

	void FillIOPRegBlock(u8* b)
	{
		std::memset(b, 0, CPU_BLOCK_SIZE);
		static_assert(sizeof(psxRegs.GPR) == 136);
		std::memcpy(b + 0x000, &psxRegs.GPR, 136);
		std::memcpy(b + 0x088, &psxRegs.pc, 4);
		static_assert(sizeof(psxRegs.CP0) == 128);
		std::memcpy(b + 0x090, &psxRegs.CP0, 128);
		static_assert(sizeof(psxRegs.CP2D) == 128);
		std::memcpy(b + 0x110, &psxRegs.CP2D, 128);
		static_assert(sizeof(psxRegs.CP2C) == 128);
		std::memcpy(b + 0x190, &psxRegs.CP2C, 128);
	}

	// ============================================================ async writer
	AsyncWriter& AsyncWriter::Get()
	{
		static AsyncWriter s_writer;
		return s_writer;
	}

	int AsyncWriter::Open(const std::string& path, bool truncate, std::string* err)
	{
		std::FILE* fp = FileSystem::OpenCFile(path.c_str(), truncate ? "wb" : "ab");
		if (!fp)
		{
			if (err)
				*err = "cannot open " + path + ": " + std::strerror(errno);
			return 0;
		}
		std::setvbuf(fp, nullptr, _IOFBF, 1 << 20);
		std::lock_guard<std::mutex> lock(m_mutex);
		if (!m_running)
		{
			m_running = true;
			m_thread = std::thread([this]() { threadMain(); });
		}
		const int h = m_nextHandle++;
		m_files[h] = fp;
		return h;
	}

	void AsyncWriter::push(Op&& op)
	{
		std::unique_lock<std::mutex> lock(m_mutex);
		if (m_pending + op.data.size() > CAPACITY && m_pending > 0)
		{
			const u64 t0 = NowMicros();
			m_spaceCv.wait(lock, [&]() { return m_pending + op.data.size() <= CAPACITY || m_pending == 0 || !m_running; });
			m_blockedUs.fetch_add(NowMicros() - t0);
		}
		m_pending += op.data.size();
		m_queue.push_back(std::move(op));
		m_cv.notify_one();
	}

	void AsyncWriter::Write(int h, const void* data, size_t n)
	{
		if (h <= 0 || n == 0)
			return;
		Op op{Op::WRITE, h, 0, std::vector<u8>(static_cast<const u8*>(data), static_cast<const u8*>(data) + n)};
		push(std::move(op));
	}

	void AsyncWriter::Write(int h, std::vector<u8>&& data)
	{
		if (h <= 0 || data.empty())
			return;
		Op op{Op::WRITE, h, 0, std::move(data)};
		push(std::move(op));
	}

	void AsyncWriter::WriteAt(int h, u64 offset, const void* data, size_t n)
	{
		if (h <= 0)
			return;
		Op op{Op::WRITE_AT, h, offset, std::vector<u8>(static_cast<const u8*>(data), static_cast<const u8*>(data) + n)};
		push(std::move(op));
	}

	void AsyncWriter::Flush(int h)
	{
		if (h <= 0)
			return;
		push(Op{Op::FLUSH, h, 0, {}});
	}

	void AsyncWriter::Close(int h)
	{
		if (h <= 0)
			return;
		push(Op{Op::CLOSE, h, 0, {}});
	}

	void AsyncWriter::Drain()
	{
		std::unique_lock<std::mutex> lock(m_mutex);
		if (!m_running)
			return;
		const u64 seq = ++m_barrierSeq;
		m_queue.push_back(Op{Op::BARRIER, 0, seq, {}});
		m_cv.notify_one();
		m_spaceCv.wait(lock, [&]() { return m_barrierDone >= seq || !m_running; });
	}

	u64 AsyncWriter::PendingBytes()
	{
		std::lock_guard<std::mutex> lock(m_mutex);
		return m_pending;
	}

	std::string AsyncWriter::LastError()
	{
		std::lock_guard<std::mutex> lock(m_mutex);
		return m_lastError;
	}

	void AsyncWriter::threadMain()
	{
		std::unique_lock<std::mutex> lock(m_mutex);
		for (;;)
		{
			m_cv.wait(lock, [&]() { return !m_queue.empty() || !m_running; });
			if (m_queue.empty() && !m_running)
				break;
			Op op = std::move(m_queue.front());
			m_queue.pop_front();
			std::FILE* fp = nullptr;
			auto it = m_files.find(op.h);
			if (it != m_files.end())
				fp = it->second;
			lock.unlock();

			bool ok = true;
			switch (op.kind)
			{
				case Op::WRITE:
					if (fp && !op.data.empty())
						ok = std::fwrite(op.data.data(), 1, op.data.size(), fp) == op.data.size();
					m_bytes.fetch_add(op.data.size());
					break;
				case Op::WRITE_AT:
					if (fp)
					{
						std::fflush(fp);
						const s64 end = FileSystem::FTell64(fp);
						ok = FileSystem::FSeek64(fp, static_cast<s64>(op.off), SEEK_SET) == 0 &&
							 std::fwrite(op.data.data(), 1, op.data.size(), fp) == op.data.size();
						std::fflush(fp);
						FileSystem::FSeek64(fp, end, SEEK_SET);
					}
					break;
				case Op::FLUSH:
					if (fp)
						std::fflush(fp);
					break;
				case Op::CLOSE:
					if (fp)
						ok = std::fclose(fp) == 0;
					break;
				case Op::BARRIER:
					break;
			}

			lock.lock();
			if (!ok)
				m_lastError = std::string("write failed: ") + std::strerror(errno);
			if (op.kind == Op::CLOSE)
				m_files.erase(op.h);
			if (op.kind == Op::BARRIER)
				m_barrierDone = std::max(m_barrierDone, op.off);
			m_pending -= op.data.size();
			m_spaceCv.notify_all();
		}
	}

	void AsyncWriter::Shutdown()
	{
		{
			std::unique_lock<std::mutex> lock(m_mutex);
			if (!m_running)
				return;
		}
		Drain();
		{
			std::lock_guard<std::mutex> lock(m_mutex);
			for (auto& kv : m_files)
				std::fclose(kv.second);
			m_files.clear();
			m_running = false;
			m_cv.notify_all();
			m_spaceCv.notify_all();
		}
		if (m_thread.joinable())
			m_thread.join();
	}

	// ============================================================ hooks
	void OnCPUThreadInitialize()
	{
		initConfig();
	}

	void OnCPUThreadShutdown()
	{
		OnVMShutdown();
		Run_OnCPUShutdown();
		Input_Shutdown();
		Store_StopThreads();
		AsyncWriter::Get().Shutdown();
		s_leaseThreadRun.store(false);
	}

	void OnVMShutdown()
	{
		Store_Shutdown();
		Tables_Shutdown();
		Memwatch_Shutdown();
		Audio_Shutdown();
	}

	void OnVSyncStart()
	{
		g_vsync.fetch_add(1, std::memory_order_relaxed);
		Store_OnVSync();
		Tables_OnVSync();
		Audio_OnVSync();
		Input_OnVSyncBeforePad();
		Run_OnVSync();
	}

	void OnVSyncAfterPad()
	{
		Input_OnVSyncAfterPad();
	}

	bool OnExecuteBoundary()
	{
		s_inExecute = false;
		RunSafePointQueue();
		Store_OnSafePoint();
		if (Run_PauseAtBoundary())
			return true;
		if (VMManager::GetState() != VMState::Running)
			return true;
		s_inExecute = true;
		return false;
	}

	void OnExecuteReturned()
	{
		s_inExecute = false;
		// Clean point: pending safe-point work runs now if the VM stopped here
		// (a pause or breakpoint), so nothing a client does while it is parked
		// can leak into a state that belongs to the frame just captured.
		if (VMManager::HasValidVM())
		{
			RunSafePointQueue();
			Store_OnSafePoint();
		}
		Run_OnExecuteReturned();
	}

	// ============================================================ core commands
	static void writeInstance(JW& w)
	{
		w.key("instance");
		w.beginObject();
#ifdef _WIN32
		w.kv("pid", static_cast<long long>(GetCurrentProcessId()));
#else
		w.kv("pid", static_cast<long long>(getpid()));
#endif
		w.kv("port", DebugServer::GetPort());
		w.kv("root", s_root);
		w.kv("lease_s", s_leaseSeconds);
		w.kv("present", !g_skipPresent.load());
		w.kv("pine_enabled", static_cast<bool>(EmuConfig.EnablePINE));
		w.kv("pine_slot", static_cast<int>(EmuConfig.PINESlot));
		w.kv("datapath", EmuFolders::DataRoot);
		w.endObject();
	}

	static void writeEmulator(JW& w)
	{
		w.key("emulator");
		w.beginObject();
		w.kv("tag", BuildVersion::GitTag);
		w.kv("rev", BuildVersion::GitRev);
		w.kv("hash", BuildVersion::GitHash);
#if defined(_M_X86)
		w.kv("arch", "x86_64");
#elif defined(_M_ARM64)
		w.kv("arch", "arm64");
#else
		w.kv("arch", "unknown");
#endif
		const bool vm = VMManager::HasValidVM();
#if defined(_M_X86)
		w.kv("ee", vm ? ((Cpu == &recCpu) ? "recompiler" : "interpreter") : (EmuConfig.Cpu.Recompiler.EnableEE ? "recompiler" : "interpreter"));
		w.kv("iop", vm ? ((psxCpu == &psxRec) ? "recompiler" : "interpreter") : (EmuConfig.Cpu.Recompiler.EnableIOP ? "recompiler" : "interpreter"));
#else
		w.kv("ee", "interpreter");
		w.kv("iop", "interpreter");
#endif
		w.kv("mtvu", static_cast<bool>(THREAD_VU1));
		w.kv("canonical_blocks", g_canonicalBlocks);
		w.kv("probe_blocks", ProbeBlocksName()); // 0.8.0
		w.kv("timing_model", TimingModel());
		w.kv("renderer", static_cast<int>(EmuConfig.GS.Renderer));
		// 0.10.0: one hash of the emulation-affecting configuration in force (the
		// `config` command lists the keys), and whether it is the reference
		// configuration for ground-truth captures.
		{
			char fp[24];
			std::snprintf(fp, sizeof(fp), "0x%016llx", static_cast<unsigned long long>(Config_Fingerprint()));
			w.kv("config_fingerprint", fp);
			w.kv("reference_config", Config_ConformsToReference());
		}
		// 0.6.0: the build's real save-state version (the format state_save and
		// state_load report), the PCSX2 release this build derives from, and the
		// fork's upstream base. A state loads only where save_version is equal.
		w.kvh32("save_version", g_SaveVersion);
		char ver[48];
		std::snprintf(ver, sizeof(ver), "%d.%d.%d", BuildVersion::GitTagHi, BuildVersion::GitTagMid, BuildVersion::GitTagLo);
		w.kv("pcsx2_version", ver);
		w.key("base");
		w.beginObject();
		w.kv("tag", PCSX2_AGENT_BASE_TAG);
		w.kv("commit", PCSX2_AGENT_BASE_COMMIT);
		w.endObject();
		w.endObject();
	}

	// 0.6.0: what is running, so a client can tell before it applies a profile or
	// loads a state whether they belong to this game. `kind` says where the
	// identity comes from: "disc" (serial and crc are the disc's, as PCSX2's game
	// list and GameDB name them: crc is the CRC of the disc's boot executable),
	// "elf" (an ELF booted directly: serial is its file name, crc its CRC),
	// "bios" (no disc: serial is the BIOS's own, crc 0), "gsdump", or "none" (no
	// VM yet). `current_crc` is the executable running now; it differs from crc
	// while the BIOS still runs before the game's executable starts.
	static void writeGame(JW& w)
	{
		w.key("game");
		w.beginObject();
		const bool vm = VMManager::HasValidVM();
		const char* kind = "none";
		if (vm)
		{
			if (GSDumpReplayer::IsReplayingDump())
				kind = "gsdump";
			else if (CDVDsys_GetSourceType() != CDVD_SourceType::NoDisc)
				kind = "disc";
			else if (VMManager::GetDiscCRC() != 0) // only a directly booted ELF has a CRC without a disc
				kind = "elf";
			else
				kind = "bios";
		}
		w.kv("running", vm);
		w.kv("kind", kind);
		w.kv("has_disc", std::strcmp(kind, "disc") == 0);
		w.kv("serial", vm ? VMManager::GetDiscSerial() : std::string());
		w.kvh32("crc", vm ? VMManager::GetDiscCRC() : 0);
		w.kvh32("current_crc", vm ? VMManager::GetCurrentCRC() : 0);
		w.kv("title", vm ? VMManager::GetTitle(true) : std::string());
		w.kv("disc_version", vm ? VMManager::GetDiscVersion() : std::string());
		w.kv("disc_elf", vm ? VMManager::GetDiscELF() : std::string());
		w.endObject();
	}

	std::string Cmd_Hello(const JV& req, std::string*)
	{
		(void)req;
		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.kv("server", DebugServer::SERVER_NAME);
		w.kv("server_version", DebugServer::SERVER_VERSION);
		w.kv("protocol", 2);
		writeEmulator(w);
		writeGame(w);
		writeInstance(w);
		w.kv("vm", VMManager::HasValidVM());
		size_t n = 0;
		const char* const* names = AgentCommandNames(&n);
		w.key("commands");
		w.beginArray();
		for (size_t i = 0; i < n; i++)
			w.str(names[i]);
		w.endArray();
		w.key("limits");
		w.beginObject();
		w.kv("mem_read_max", 64u << 20);
		w.kv("hex_reply_max", 1u << 20);
		w.kv("probes_max", 65536);
		w.kv("memwatch_max", 16);
		w.kv("tables_max", 32);
		w.endObject();
		w.endObject();
		return w.take();
	}

	std::string Cmd_Heartbeat(const JV&, std::string*)
	{
		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.kv("lease_s", s_leaseSeconds);
		w.kv("vsync", static_cast<unsigned long long>(g_vsync.load()));
		w.endObject();
		return w.take();
	}

	std::string Cmd_Shutdown(const JV&, std::string*)
	{
		if (!RequestAgentExit("shutdown"))
			return "{\"ok\":true,\"note\":\"exit already requested\"}";
		return "{\"ok\":true,\"note\":\"exit requested\"}";
	}

	std::string Cmd_State(const JV&, std::string*)
	{
		JW w;
		w.beginObject();
		w.kv("ok", true);
		const bool vm = VMManager::HasValidVM();
		w.kv("vm", vm);
		w.kv("paused", VMPaused());
		if (vm)
		{
			u32 pc = 0, iopPc = 0;
			u64 ee = 0, iop = 0;
			if (VMPaused())
				RunOnCPU([&]() { pc = cpuRegs.pc; iopPc = psxRegs.pc; ee = cpuRegs.cycle; iop = psxRegs.cycle; });
			else
			{
				pc = cpuRegs.pc;
				iopPc = psxRegs.pc;
				ee = cpuRegs.cycle;
				iop = psxRegs.cycle;
			}
			w.kvh32("pc", pc);
			w.kvh32("iop_pc", iopPc);
			w.kv("ee_cycle", static_cast<unsigned long long>(ee));
			w.kv("iop_cycle", static_cast<unsigned long long>(iop));
		}
		w.kv("vsync", static_cast<unsigned long long>(g_vsync.load()));
		w.kv("tick", static_cast<unsigned long long>(g_tick.load()));
		w.kvh32("tick_pc", g_tickPC.load());
		{
			// 0.7.0: lets a client that lost a run's reply (its own timeout) wait for
			// that run: run_wait {run_seq} while run_seq > last_stop_seq.
			u64 started = 0, stopped = 0;
			Run_Sequence(&started, &stopped);
			w.kv("run_seq", static_cast<unsigned long long>(started));
			w.kv("last_stop_seq", static_cast<unsigned long long>(stopped));
		}
		w.kv("capture_active", Store_Active());
		w.kv("capture_frame", static_cast<unsigned long long>(Store_CurrentFrame()));
		w.kv("external_mutations", static_cast<unsigned long long>(s_mutationCount.load()));
		w.kv("writer_pending_bytes", static_cast<unsigned long long>(AsyncWriter::Get().PendingBytes()));
		w.kv("writer_blocked_us", static_cast<unsigned long long>(AsyncWriter::Get().BlockedMicros()));
		w.endObject();
		return w.take();
	}

	struct RegionInfo
	{
		const char* name;
		Space space;
		u32 base;
		u32 size;
		const char* note;
	};
	static const RegionInfo s_memRegions[] = {
		{"ee_ram", Space::EE, 0x00000000, 32u << 20, "EE main RAM (kseg0/kseg1 and uncached mirrors fold here)"},
		{"ee_scratch", Space::EE, 0x70000000, 16u << 10, "EE scratchpad"},
		{"ee_hw", Space::EE, 0x10000000, 64u << 10, "EE hardware register array (raw values, no handlers)"},
		{"vu0_code", Space::EE, 0x11000000, 4u << 10, "VU0 micro memory"},
		{"vu0_data", Space::EE, 0x11004000, 4u << 10, "VU0 data memory"},
		{"vu1_code", Space::EE, 0x11008000, 16u << 10, "VU1 micro memory"},
		{"vu1_data", Space::EE, 0x1100C000, 16u << 10, "VU1 data memory"},
		{"gs_priv", Space::EE, 0x12000000, 8u << 10, "GS privileged registers as the EE wrote them"},
		{"bios", Space::EE, 0x1FC00000, 4u << 20, "BIOS ROM"},
		{"iop_ram", Space::IOP, 0x00000000, 2u << 20, "IOP RAM (mirrored to 8 MiB)"},
		{"iop_hw", Space::IOP, 0x1F800000, 64u << 10, "IOP hardware register array"},
		{"spu2_regs", Space::IOP, 0x1F900000, 64u << 10, "SPU2 register array (as last written)"},
		{"spu2_ram", Space::SPU2RAM, 0x00000000, 2u << 20, "SPU2 sound RAM (space spu2)"},
		{"gs_vram", Space::GSVRAM, 0x00000000, 4u << 20, "GS local memory (space gs; read on the GS thread)"},
	};

	std::string Cmd_Regions(const JV&, std::string*)
	{
		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.key("regions");
		w.beginArray();
		for (const auto& r : s_memRegions)
		{
			w.beginObject();
			w.kv("name", r.name);
			w.kv("space", r.space == Space::EE ? "ee" : r.space == Space::IOP ? "iop" : r.space == Space::SPU2RAM ? "spu2" : "gs");
			w.kvh32("base", r.base);
			w.kv("size", r.size);
			w.kv("note", r.note);
			w.endObject();
		}
		w.endArray();
		w.endObject();
		return w.take();
	}

	static bool getSpace(const JV& req, Space* sp, std::string* err)
	{
		std::string s = "ee";
		if (const JV* v = req.get("space"))
			s = v->s;
		else if (const JV* c = req.get("cpu"))
			s = c->s;
		if (!ParseSpace(s, sp))
		{
			*err = "unknown space '" + s + "' (ee, iop, spu2, gs)";
			return false;
		}
		return true;
	}

	static int cpuIndex(const JV& req)
	{
		const JV* c = req.get("cpu");
		if (c && c->isString() && (c->s == "iop" || c->s == "IOP" || c->s == "r3000"))
			return 1;
		return 0;
	}

	std::string Cmd_MemRead(const JV& req, std::string* blob)
	{
		Space sp;
		std::string err;
		if (!getSpace(req, &sp, &err))
			return ReplyError(err);
		u32 addr = 0;
		if (!ResolveAddress(req.get("addr") ? req.get("addr") : req.get("address"), cpuIndex(req), &addr, &err))
			return ReplyError("addr: " + err);
		u64 len = 256;
		if (const JV* l = req.get("len") ? req.get("len") : req.get("length"))
			l->toU64(&len);
		if (len == 0 || len > (64ull << 20))
			return ReplyError("len must be 1..67108864");
		std::string as = "hex";
		if (const JV* a = req.get("as"))
			as = a->s;
		if (as == "hex" && len > (1u << 20))
			return ReplyError("hex replies are limited to 1 MiB; use as:\"blob\" or as:\"file\"");
		if (!VMValid())
			return ReplyError("no VM");

		std::vector<u8> data(static_cast<size_t>(len));
		bool all = true;
		if (sp == Space::GSVRAM)
		{
			std::vector<u8> vram;
			if (!GS_ReadVRAM(&vram, &err))
				return ReplyError(err);
			for (u64 i = 0; i < len; i++)
			{
				const u64 o = addr + i;
				if (o < vram.size())
					data[i] = vram[o];
				else
				{
					data[i] = 0;
					all = false;
				}
			}
		}
		else if (VMPaused())
			ReadGuest(sp, addr, data.data(), static_cast<u32>(len), &all);
		else
			RunOnCPU([&]() { ReadGuest(sp, addr, data.data(), static_cast<u32>(len), &all); });

		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.kvh32("addr", addr);
		w.kv("len", static_cast<unsigned long long>(len));
		w.kv("all_mapped", all);
		w.kvh64("xxh3", Hash64(data.data(), data.size()));
		if (sp == Space::GSVRAM)
		{
			if (const char* note = GS_ReadWarning()) // 0.11.0
				w.kv("renderer_warning", note);
		}
		if (as == "blob")
		{
			w.kv("blob", static_cast<unsigned long long>(data.size()));
			blob->assign(reinterpret_cast<const char*>(data.data()), data.size());
		}
		else if (as == "file")
		{
			std::string path;
			const JV* p = req.get("path");
			if (!p || !p->isString())
				return ReplyError("as:\"file\" needs path");
			if (!ResolveWritePath(p->s, true, &path, &err))
				return ReplyError(err);
			if (!WriteWholeFile(path, data.data(), data.size(), &err))
				return ReplyError(err);
			w.kv("path", path);
		}
		else
		{
			w.kv("hex", HexEncode(data.data(), data.size()));
		}
		w.endObject();
		return w.take();
	}

	std::string Cmd_MemWrite(const JV& req, std::string*)
	{
		Space sp;
		std::string err;
		if (!getSpace(req, &sp, &err))
			return ReplyError(err);
		if (sp == Space::GSVRAM)
			return ReplyError("GS local memory is read-only here");
		u32 addr = 0;
		if (!ResolveAddress(req.get("addr") ? req.get("addr") : req.get("address"), cpuIndex(req), &addr, &err))
			return ReplyError("addr: " + err);
		const JV* h = req.get("hex") ? req.get("hex") : req.get("data");
		std::vector<u8> bytes;
		if (!h || !h->isString() || !HexDecode(h->s, &bytes) || bytes.empty())
			return ReplyError("hex: expected a hex string");
		if (bytes.size() > (1u << 20))
			return ReplyError("at most 1 MiB per write");
		if (!VMValid())
			return ReplyError("no VM");
		bool all = true;
		u32 written = 0;
		RunOnCPU([&]() {
			for (size_t i = 0; i < bytes.size(); i++)
			{
				u32 avail = 0;
				u8* p = GuestPtr(sp, addr + static_cast<u32>(i), &avail);
				if (!p)
				{
					all = false;
					continue;
				}
				// EE RAM pages holding recompiled code are write-protected; the
				// vtlb write path un-protects and drops stale blocks (CPU thread).
				if (sp == Space::EE)
				{
					u32 a = addr + static_cast<u32>(i);
					if (a >= 0x80000000 && a < 0xC0000000)
						a &= 0x1FFFFFFF;
					if (a < Ps2MemSize::MainRam)
					{
						memWrite8(a, bytes[i]);
						written++;
						continue;
					}
				}
				else if (sp == Space::IOP)
				{
					u32 a = (addr + static_cast<u32>(i)) & 0x1FFFFFFF;
					if (a < 0x00800000)
					{
						iopMemWrite8(a, bytes[i]);
						written++;
						continue;
					}
				}
				*p = bytes[i];
				written++;
			}
		});
		NoteExternalMutation("mem_write");
		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.kvh32("addr", addr);
		w.kv("written", written);
		w.kv("all_mapped", all);
		w.endObject();
		return w.take();
	}

	std::string Cmd_MemSearch(const JV& req, std::string*)
	{
		Space sp;
		std::string err;
		if (!getSpace(req, &sp, &err))
			return ReplyError(err);
		if (sp == Space::GSVRAM)
			return ReplyError("search GS memory with mem_read as:\"file\" and search offline");
		u32 start = 0, end = 0;
		if (!ResolveAddress(req.get("start"), cpuIndex(req), &start, &err))
			return ReplyError("start: " + err);
		if (!ResolveAddress(req.get("end"), cpuIndex(req), &end, &err))
			return ReplyError("end: " + err);
		if (end <= start || end - start > (64u << 20))
			return ReplyError("need start < end and a range <= 64 MiB");
		std::vector<u8> pattern, mask;
		if (const JV* p = req.get("pattern"))
		{
			if (!HexDecode(p->s, &pattern) || pattern.empty())
				return ReplyError("pattern: hex string");
		}
		else if (const JV* v = req.get("value"))
		{
			u64 val = 0;
			v->toU64(&val);
			u64 size = 4;
			if (const JV* s = req.get("size"))
				s->toU64(&size);
			if (size != 1 && size != 2 && size != 4 && size != 8)
				return ReplyError("size must be 1, 2, 4 or 8");
			pattern.resize(size);
			std::memcpy(pattern.data(), &val, size);
		}
		else
			return ReplyError("give pattern (hex) or value (+size)");
		if (const JV* m = req.get("mask"))
		{
			if (!HexDecode(m->s, &mask) || mask.size() != pattern.size())
				return ReplyError("mask: hex string of the pattern's length");
		}
		u64 align = 1, maxHits = 1000;
		if (const JV* a = req.get("align"))
			a->toU64(&align);
		if (const JV* m = req.get("max"))
			m->toU64(&maxHits);
		if (align == 0)
			align = 1;
		if (!VMValid())
			return ReplyError("no VM");
		std::vector<u8> data(end - start);
		bool all = true;
		RunOnCPU([&]() { ReadGuest(sp, start, data.data(), static_cast<u32>(data.size()), &all); });
		std::vector<u32> hits;
		u64 total = 0;
		const size_t n = pattern.size();
		for (size_t i = 0; i + n <= data.size(); i += align)
		{
			bool match = true;
			for (size_t k = 0; k < n; k++)
			{
				const u8 m = mask.empty() ? 0xFF : mask[k];
				if ((data[i + k] & m) != (pattern[k] & m))
				{
					match = false;
					break;
				}
			}
			if (match)
			{
				total++;
				if (hits.size() < maxHits)
					hits.push_back(start + static_cast<u32>(i));
			}
		}
		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.kv("total", static_cast<unsigned long long>(total));
		w.kv("truncated", total > hits.size());
		w.key("hits");
		w.beginArray();
		for (u32 a : hits)
			w.hex32(a);
		w.endArray();
		w.endObject();
		return w.take();
	}

	std::string Cmd_MemHash(const JV& req, std::string*)
	{
		Space sp;
		std::string err;
		if (!getSpace(req, &sp, &err))
			return ReplyError(err);
		u32 addr = 0;
		if (!ResolveAddress(req.get("addr") ? req.get("addr") : req.get("start"), cpuIndex(req), &addr, &err))
			return ReplyError("addr: " + err);
		u64 len = 0, page = 0;
		if (const JV* l = req.get("len"))
			l->toU64(&len);
		if (const JV* p = req.get("page"))
			p->toU64(&page);
		if (len == 0 || len > (64ull << 20))
			return ReplyError("len must be 1..67108864");
		if (page && (len / page) > 65536)
			return ReplyError("too many pages (max 65536)");
		if (!VMValid())
			return ReplyError("no VM");
		std::vector<u8> data(static_cast<size_t>(len));
		bool all = true;
		if (sp == Space::GSVRAM)
		{
			std::vector<u8> vram;
			if (!GS_ReadVRAM(&vram, &err))
				return ReplyError(err);
			for (u64 i = 0; i < len; i++)
				data[i] = (addr + i < vram.size()) ? vram[addr + i] : 0;
		}
		else
			RunOnCPU([&]() { ReadGuest(sp, addr, data.data(), static_cast<u32>(len), &all); });
		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.kvh64("xxh3", Hash64(data.data(), data.size()));
		if (sp == Space::GSVRAM)
		{
			if (const char* note = GS_ReadWarning()) // 0.11.0
				w.kv("renderer_warning", note);
		}
		if (page)
		{
			w.key("pages");
			w.beginArray();
			for (u64 o = 0; o < len; o += page)
				w.hex64(Hash64(data.data() + o, static_cast<size_t>(std::min<u64>(page, len - o))));
			w.endArray();
		}
		w.endObject();
		return w.take();
	}

	std::string Cmd_Display(const JV& req, std::string*)
	{
		if (const JV* p = req.get("present"))
			g_skipPresent.store(!p->b);
		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.kv("present", !g_skipPresent.load());
		w.kv("note", "present:false skips copying frames to the (hidden) window; rendering, GS memory, "
					 "gs_field and emulation are unaffected");
		w.endObject();
		return w.take();
	}

	// ============================================================ dispatch
	struct CommandEntry
	{
		const char* name;
		Handler fn;
	};

	static const CommandEntry s_commands[] = {
		{"hello", Cmd_Hello},
		{"heartbeat", Cmd_Heartbeat},
		{"shutdown", Cmd_Shutdown},
		{"state", Cmd_State},
		{"regions", Cmd_Regions},
		{"config", Cmd_Config}, // 0.10.0
		{"display", Cmd_Display},
		{"activity", Cmd_Activity}, // 0.11.0
		{"help_v2", Cmd_HelpV2},
		// run control
		{"run", Cmd_Run},
		{"run_wait", Cmd_RunWait},
		{"step_ticks", Cmd_StepTicks},
		{"halt", Cmd_Halt},
		{"set_tick_pc", Cmd_SetTickPC},
		{"probe_add", Cmd_ProbeAdd},
		{"probe_remove", Cmd_ProbeRemove},
		{"probe_list", Cmd_ProbeList},
		{"probe_reset", Cmd_ProbeReset},
		{"jit_reset", Cmd_JitReset},
		// states
		{"state_save", Cmd_StateSave},
		{"state_load", Cmd_StateLoad},
		{"checkpoint_save", Cmd_CheckpointSave},
		{"checkpoint_restore", Cmd_CheckpointRestore},
		{"checkpoint_list", Cmd_CheckpointList},
		{"checkpoint_drop", Cmd_CheckpointDrop},
		// input
		{"input_timeline", Cmd_InputTimeline},
		{"input_log", Cmd_InputLog},
		{"input_status", Cmd_InputStatus},
		// memory cards (0.5.0)
		{"card_reseat", Cmd_CardReseat},
		{"card_status", Cmd_CardStatus},
		// frame store
		{"capture_start", Cmd_CaptureStart},
		{"capture_stop", Cmd_CaptureStop},
		{"capture_status", Cmd_CaptureStatus},
		{"restore_frame", Cmd_RestoreFrame},
		{"hash_regions", Cmd_HashRegions},
		// tables / memwatch
		{"table_add", Cmd_TableAdd},
		{"table_remove", Cmd_TableRemove},
		{"table_list", Cmd_TableList},
		{"memwatch_add", Cmd_MemwatchAdd},
		{"memwatch_remove", Cmd_MemwatchRemove},
		{"memwatch_list", Cmd_MemwatchList},
		{"memwatch_log", Cmd_MemwatchLog},
		// taps
		{"audio_tap", Cmd_AudioTap},
		{"gs_field", Cmd_GSField},
		{"gs_vram", Cmd_GSVram},
		{"gs_dump", Cmd_GSDump},
		// memory
		{"mem_read", Cmd_MemRead},
		{"mem_write", Cmd_MemWrite},
		{"mem_search", Cmd_MemSearch},
		{"mem_hash", Cmd_MemHash},
		// symbols
		{"symbols_load", Cmd_SymbolsLoad},
		{"symbols_unload", Cmd_SymbolsUnload},
		{"symbols_list", Cmd_SymbolsList},
		{"resolve", Cmd_Resolve},
	};

	static const char* s_commandNames[std::size(s_commands)];

	const char* const* AgentCommandNames(size_t* count)
	{
		static bool init = false;
		if (!init)
		{
			for (size_t i = 0; i < std::size(s_commands); i++)
				s_commandNames[i] = s_commands[i].name;
			init = true;
		}
		*count = std::size(s_commands);
		return s_commandNames;
	}

	bool IsAgentCommand(const std::string& cmd)
	{
		for (const auto& c : s_commands)
		{
			if (cmd == c.name)
				return true;
		}
		return false;
	}

	std::string HandleCommand(const std::string& cmd, const std::string& line, std::string* blob)
	{
		JV req;
		std::string err;
		if (!AgentJson::Parse(line, &req, &err) || !req.isObject())
			return ReplyError("bad request JSON: " + err);
		for (const auto& c : s_commands)
		{
			if (cmd == c.name)
				return c.fn(req, blob);
		}
		return ReplyError("Unknown command: " + cmd);
	}

	std::string Cmd_HelpV2(const JV&, std::string*)
	{
		JW w;
		w.beginObject();
		w.kv("ok", true);
		w.kv("doc", "agent/docs/API.md (the v2 contract; start at agent/docs/AGENT_GUIDE.md)");
		size_t n = 0;
		const char* const* names = AgentCommandNames(&n);
		w.key("commands");
		w.beginArray();
		for (size_t i = 0; i < n; i++)
			w.str(names[i]);
		w.endArray();
		w.endObject();
		return w.take();
	}
} // namespace AgentDebug
