// SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
// SPDX-License-Identifier: GPL-3.0+

// Configuration provenance (0.10.0): the emulation-affecting configuration that
// is in force right now, as flat "key": "value" strings, with one fingerprint.
//
// PCSX2 changes emulation per setting (speed hacks, clamp and rounding modes,
// renderer, frame rates) and per game (the game database's fixes and its clamp
// and rounding overrides are applied on top of the ini when the game starts).
// A capture is reproducible, and comparable with a capture made on another
// machine, only when all of that is known. Everything here is read from the
// EFFECTIVE configuration (EmuConfig after VMManager applied the game database
// and per-game settings), never from the ini. Read-only.
//
// The BIOS is identified by PCSX2's own checksum and description and by an
// XXH3 of the ROM image; no BIOS content leaves the emulator.

#include "AgentDebugInternal.h"

#include "BuildVersion.h"
#include "Config.h"
#include "Patch.h"
#include "VMManager.h"
#include "ps2/BiosTools.h"
#include "DebugServer.h"
#include "SaveState.h"
#include "MTVU.h"

#include <algorithm>
#include <cstdio>
#include <cstring>

namespace AgentDebug
{
	namespace
	{
		using Keys = std::vector<std::pair<std::string, std::string>>;

		const char* b(bool v) { return v ? "true" : "false"; }
		std::string n(long long v) { return std::to_string(v); }
		std::string h32(u32 v)
		{
			char buf[16];
			std::snprintf(buf, sizeof(buf), "0x%08x", v);
			return buf;
		}
		std::string h64(u64 v)
		{
			char buf[24];
			std::snprintf(buf, sizeof(buf), "0x%016llx", static_cast<unsigned long long>(v));
			return buf;
		}

		// What a ground-truth capture is expected to run with, and why. A key that
		// is absent here has no reference value (it is recorded, not judged).
		struct Ref
		{
			const char* key;
			const char* value;
			const char* why;
		};
		const Ref s_reference[] = {
			{"timing.model", "3", "canonical blocks with whole probe blocks: restores and armed stop probes at branch targets are timing-neutral"},
			{"cpu.ee", "recompiler", "probes, ticks and memory watches exist only in the x86-64 recompilers"},
			{"cpu.iop", "recompiler", "probes exist only in the x86-64 recompilers"},
			{"speedhack.ee_cycle_rate", "0", "any other value scales EE time against everything else"},
			{"speedhack.ee_cycle_skip", "0", "skips EE cycles"},
			{"speedhack.fast_cdvd", "false", "shortens disc seek and read times"},
			{"speedhack.mtvu", "false", "VU1 on its own host thread: results arrive on host timing"},
			{"core.patches", "false", "patches rewrite the game's code and data"},
			{"core.cheats", "false", "cheats rewrite the game's memory"},
			{"core.widescreen_patches", "false", "patches rewrite the game's code and data"},
			{"core.no_interlacing_patches", "false", "patches rewrite the game's code and data"},
			{"core.host_fs", "false", "host file access is not the console's"},
			{"core.game_fixes", "true", "the game database's fixes are part of how PCSX2 emulates that game; they are recorded key by key"},
			{"patches.active", "0", "an active patch rewrites the game"},
			{"rtc.manual", "true", "a cold boot otherwise reads the host clock"},
			{"gs.renderer", "13", "GS reads (fields, VRAM) are the exact GS memory only with the software renderer; a hardware renderer also answers the game's GS readbacks differently"},
		};

		void collect(Keys* out)
		{
			Keys& k = *out;
			const auto& cpu = EmuConfig.Cpu;
			const auto& rec = cpu.Recompiler;
			const auto& sh = EmuConfig.Speedhacks;
			const bool vm = VMManager::HasValidVM();

			k.emplace_back("timing.model", n(TimingModel()));
			k.emplace_back("cpu.ee", rec.EnableEE ? "recompiler" : "interpreter");
			k.emplace_back("cpu.iop", rec.EnableIOP ? "recompiler" : "interpreter");
			k.emplace_back("cpu.vu0", rec.EnableVU0 ? "recompiler" : "interpreter");
			k.emplace_back("cpu.vu1", rec.EnableVU1 ? "recompiler" : "interpreter");
			k.emplace_back("cpu.fastmem", b(rec.EnableFastmem));
			k.emplace_back("cpu.ee_cache", b(rec.EnableEECache));
			k.emplace_back("cpu.extra_memory", b(cpu.ExtraMemory));

			// Rounding and denormal handling: the host floating-point control words
			// PCSX2 runs each unit under (the round mode is in bits 13-14).
			k.emplace_back("fp.fpu_fpcr", h32(cpu.FPUFPCR.bitmask));
			k.emplace_back("fp.fpu_div_fpcr", h32(cpu.FPUDivFPCR.bitmask));
			k.emplace_back("fp.vu0_fpcr", h32(cpu.VU0FPCR.bitmask));
			k.emplace_back("fp.vu1_fpcr", h32(cpu.VU1FPCR.bitmask));
			k.emplace_back("clamp.fpu_overflow", b(rec.fpuOverflow));
			k.emplace_back("clamp.fpu_extra_overflow", b(rec.fpuExtraOverflow));
			k.emplace_back("clamp.fpu_full_mode", b(rec.fpuFullMode));
			k.emplace_back("clamp.vu0_overflow", b(rec.vu0Overflow));
			k.emplace_back("clamp.vu0_extra_overflow", b(rec.vu0ExtraOverflow));
			k.emplace_back("clamp.vu0_sign_overflow", b(rec.vu0SignOverflow));
			k.emplace_back("clamp.vu1_overflow", b(rec.vu1Overflow));
			k.emplace_back("clamp.vu1_extra_overflow", b(rec.vu1ExtraOverflow));
			k.emplace_back("clamp.vu1_sign_overflow", b(rec.vu1SignOverflow));

			k.emplace_back("speedhack.ee_cycle_rate", n(sh.EECycleRate));
			k.emplace_back("speedhack.ee_cycle_skip", n(sh.EECycleSkip));
			k.emplace_back("speedhack.fast_cdvd", b(sh.fastCDVD));
			k.emplace_back("speedhack.intc_stat", b(sh.IntcStat));
			k.emplace_back("speedhack.wait_loop", b(sh.WaitLoop));
			k.emplace_back("speedhack.vu_flag_hack", b(sh.vuFlagHack));
			k.emplace_back("speedhack.mtvu", b(vm ? static_cast<bool>(THREAD_VU1) : static_cast<bool>(sh.vuThread)));
			k.emplace_back("speedhack.vu1_instant", b(sh.vu1Instant));

			// The game fixes in force (the ini's and the game database's), by name.
			std::string fixes;
			for (int i = GamefixId_FIRST; i < GamefixId_COUNT; i++)
			{
				const GamefixId id = static_cast<GamefixId>(i);
				if (!EmuConfig.Gamefixes.Get(id))
					continue;
				if (!fixes.empty())
					fixes += ',';
				fixes += Pcsx2Config::GamefixOptions::GetGameFixName(id);
			}
			k.emplace_back("gamefixes", fixes);

			k.emplace_back("core.game_fixes", b(EmuConfig.EnableGameFixes));
			k.emplace_back("core.patches", b(EmuConfig.EnablePatches));
			k.emplace_back("core.cheats", b(EmuConfig.EnableCheats));
			k.emplace_back("core.widescreen_patches", b(EmuConfig.EnableWideScreenPatches));
			k.emplace_back("core.no_interlacing_patches", b(EmuConfig.EnableNoInterlacingPatches));
			k.emplace_back("core.host_fs", b(EmuConfig.HostFs));
			k.emplace_back("core.fast_boot", b(EmuConfig.EnableFastBoot));
			k.emplace_back("patches.active", n(vm ? Patch::GetAllActivePatchesCount() : 0));

			k.emplace_back("rtc.manual", b(EmuConfig.ManuallySetRealTimeClock));
			if (EmuConfig.ManuallySetRealTimeClock)
			{
				char t[32];
				std::snprintf(t, sizeof(t), "%04d-%02d-%02d %02d:%02d:%02d", 2000 + EmuConfig.RtcYear, EmuConfig.RtcMonth,
					EmuConfig.RtcDay, EmuConfig.RtcHour, EmuConfig.RtcMinute, EmuConfig.RtcSecond);
				k.emplace_back("rtc.start", t);
			}

			const auto& gs = EmuConfig.GS;
			k.emplace_back("gs.renderer", n(static_cast<int>(gs.Renderer)));
			char fr[32];
			std::snprintf(fr, sizeof(fr), "%.4f", gs.FramerateNTSC);
			k.emplace_back("gs.framerate_ntsc", fr);
			std::snprintf(fr, sizeof(fr), "%.4f", gs.FrameratePAL);
			k.emplace_back("gs.framerate_pal", fr);
			k.emplace_back("gs.sw_mipmap", b(gs.Mipmap));
			k.emplace_back("gs.sw_autoflush", b(gs.AutoFlushSW));
			if (gs.Renderer != GSRendererType::SW && gs.Renderer != GSRendererType::Null)
			{
				std::snprintf(fr, sizeof(fr), "%.2f", gs.UpscaleMultiplier);
				k.emplace_back("gs.hw_upscale", fr);
			}

			// The BIOS that booted: identity only.
			if (vm)
			{
				k.emplace_back("bios.checksum", h32(BiosChecksum));
				k.emplace_back("bios.description", BiosDescription);
				k.emplace_back("bios.zone", BiosZone);
				k.emplace_back("bios.rom_xxh3", BiosRom.empty() ? std::string() : h64(Hash64(BiosRom.data(), BiosRom.size())));
			}
			std::sort(k.begin(), k.end());
		}

		u64 fingerprintOf(const Keys& k)
		{
			std::string text;
			for (const auto& [key, value] : k)
			{
				text += key;
				text += '=';
				text += value;
				text += '\n';
			}
			return Hash64(text.data(), text.size());
		}

		const std::string* find(const Keys& k, const char* key)
		{
			for (const auto& kv : k)
				if (kv.first == key)
					return &kv.second;
			return nullptr;
		}
	} // namespace

	u64 Config_Fingerprint()
	{
		Keys k;
		collect(&k);
		return fingerprintOf(k);
	}

	bool Config_ConformsToReference()
	{
		Keys k;
		collect(&k);
		for (const Ref& r : s_reference)
		{
			const std::string* v = find(k, r.key);
			if (v && *v != r.value)
				return false;
		}
		return true;
	}

	// Writes the object value: {fingerprint, keys{}, reference{name, conforms, deviations[]}}.
	void Config_Write(JW& w)
	{
		Keys k;
		collect(&k);
		w.beginObject();
		w.kv("fingerprint", h64(fingerprintOf(k)));
		w.key("keys");
		w.beginObject();
		for (const auto& [key, value] : k)
			w.kv(key.c_str(), value);
		w.endObject();
		w.key("reference");
		w.beginObject();
		w.kv("name", "reference-1");
		bool conforms = true;
		w.key("deviations");
		w.beginArray();
		for (const Ref& r : s_reference)
		{
			const std::string* v = find(k, r.key);
			if (!v || *v == r.value)
				continue;
			conforms = false;
			w.beginObject();
			w.kv("key", r.key);
			w.kv("value", *v);
			w.kv("reference", r.value);
			w.kv("why", r.why);
			w.endObject();
		}
		w.endArray();
		w.kv("conforms", conforms);
		w.endObject();
		w.endObject();
	}

	// Compares a recorded config object ({fingerprint, keys{}}) with the one in
	// force. Writes "config_recorded_fingerprint", "config_fingerprint" and, when
	// they differ, "config_differing" [{key, recorded, now}] and "config_warning".
	// Returns the number of differing keys (0 also when nothing was recorded).
	size_t Config_WriteDiff(const JV* recorded, JW& w)
	{
		Keys k;
		collect(&k);
		w.kv("config_fingerprint", h64(fingerprintOf(k)));
		const JV* rk = recorded ? recorded->get("keys") : nullptr;
		if (!rk || !rk->isObject())
		{
			w.kv("config_recorded", false); // made before 0.10.0: nothing to compare
			return 0;
		}
		w.kv("config_recorded", true);
		struct Diff
		{
			std::string key, recorded, now;
		};
		std::vector<Diff> diffs;
		for (const auto& [key, value] : k)
		{
			const JV* r = rk->get(key.c_str());
			if (!r)
				diffs.push_back({key, "(not recorded)", value});
			else if (!r->isString() || r->s != value)
				diffs.push_back({key, r->isString() ? r->s : std::string("(not a string)"), value});
		}
		for (const auto& m : rk->o)
			if (!find(k, m.first.c_str()))
				diffs.push_back({m.first, m.second.isString() ? m.second.s : std::string("(not a string)"), "(absent)"});
		if (diffs.empty())
			return 0;
		w.key("config_differing");
		w.beginArray();
		std::string names;
		for (const Diff& d : diffs)
		{
			w.beginObject();
			w.kv("key", d.key);
			w.kv("recorded", d.recorded);
			w.kv("now", d.now);
			w.endObject();
			if (!names.empty())
				names += ", ";
			names += d.key;
		}
		w.endArray();
		w.kv("config_warning", "this instance's configuration differs from the recording's (" + names +
								   "): it is a different machine, a replay may not be exact");
		return diffs.size();
	}

	// {serial, crc} of what runs: enough to refuse a recording of another game.
	std::string Config_GameJson()
	{
		const bool vm = VMManager::HasValidVM();
		JW w;
		w.beginObject();
		w.kv("serial", vm ? VMManager::GetDiscSerial() : std::string());
		w.kvh32("crc", vm ? VMManager::GetDiscCRC() : 0);
		w.kv("external_writes", static_cast<unsigned long long>(ExternalWriteCount()));
		w.endObject();
		return w.take();
	}

	// A small JSON file next to a recording (a state file, an input log) that
	// says what it was made under: `<path>.json`.
	std::string Config_SidecarJson(const char* kind)
	{
		JW w;
		w.beginObject();
		w.kv("format", "pcsx2-agent-provenance/1");
		w.kv("kind", kind);
		w.kv("server_version", DebugServer::SERVER_VERSION);
		w.kv("pcsx2_rev", BuildVersion::GitRev);
		w.kvh32("save_version", g_SaveVersion);
		w.key("game");
		w.raw(Config_GameJson());
		w.key("config");
		Config_Write(w);
		w.endObject();
		return w.take();
	}

	std::string Cmd_Config(const JV& req, std::string*)
	{
		std::string out;
		// On the CPU thread: the game database is applied there, and the BIOS
		// globals change while a VM boots.
		RunOnCPU([&]() {
			JW w;
			w.beginObject();
			w.kv("ok", true);
			w.key("config");
			Config_Write(w);
			if (const JV* a = req.get("against"))
				Config_WriteDiff(a, w);
			w.kv("external_writes", static_cast<unsigned long long>(ExternalWriteCount()));
			w.endObject();
			out = w.take();
		});
		return out;
	}
} // namespace AgentDebug
