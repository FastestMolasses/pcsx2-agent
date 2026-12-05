# MCP tools (generated)

Generated from the bridge's tool table by `python3 agent/mcp-server/pcsx2_agent_mcp.py --dump-tools-md`; do not edit by hand.
Every tool also takes `instance` (default: the current instance). Commands: [API.md](API.md).

## `pcsx2_launch`

Start a HIDDEN emulator instance on a fresh scratch data dir (copies of the BIOS folder + base ini; the human's own emulator data is never touched; run lock held while any instance runs; lease: the emulator exits by itself if the bridge disappears). Boots a disc image (iso: the human's own dump; on macOS one under ~/Documents is cloned into scratch) or the BIOS (bios_only). The BIOS folder comes from bios_dir or PCSX2_AGENT_BIOS_DIR (never included). profile = a per-game profile JSON (or PCSX2_AGENT_PROFILE): its tick PC and symbols are applied once the VM runs, after its serial / crc were compared with the disc that runs (another game = the launch fails and the instance is shut down, unless allow_profile_mismatch). statefile loads a .p2s at boot (the right way to start from a state; it loads only in a build with the same emulator.save_version). Defaults: renderer 13 (software: GS memory holds pixels), presentation off, fixed RTC unless rtc given. Returns ports, PINE socket, the instance root (every file the emulator writes goes there), emulator (PCSX2 version, upstream base, save_version), game (serial, crc, title of what runs) and versions (engine against this client).

Parameters: `name`, `iso`, `bios_only`, `statefile`, `elf`, `profile`, `allow_profile_mismatch`, `bios_dir`, `ini`, `app`, `visible`, `renderer`, `unlimited`, `present`, `mtvu`, `pads`, `upstream_blocks`, `rtc`, `lease_s`, `fastboot`, `clone_iso`, `scratch`, `keep`, `lock`, `wait_vm`

## `pcsx2_attach`

Attach to an already running DebugServer (for example an emulator the human started) by TCP port. Nothing is launched or shut down by the bridge for attached instances (pcsx2_raw refuses 'shutdown' on them: never stop what you did not start).

Parameters: `port` (required), `name`

## `pcsx2_instances`

List instances (launched and attached) and the current one.

## `pcsx2_use`

Make an instance the current one.

## `pcsx2_shutdown`

Shut down an instance (or all:true). The run lock is released when none remain. Only instances this bridge launched; never stop what you did not start.

Parameters: `all`

## `pcsx2_sessions`

List every recorded emulator session on this machine (any agent's): session id, owner PID and label, owner alive, age, emulator PIDs/ports and whether they are alive, the run lock's holder. reap:true removes only sessions whose owner process is dead AND whose emulators are gone (dry_run:true reports). clean:true removes the disposable leftovers of ended sessions (BIOS copies, emulator data) and lists the rest with owner, age, size and contents (dry_run:true only lists; sessions:[ids] limits it). Neither removes a keeper (a capture, state, table, picture, audio file) or touches a live session. Read-only for other agents' live sessions: there is no tool to stop another session.

Parameters: `reap`, `clean`, `dry_run`, `sessions`

## `pcsx2_help`

Read a doc page (topics: overview = start here, agent-guide, setup, profiles, mcp-tools, api, protocol-v1, recipes, determinism, formats, safety, performance, troubleshooting, build, upstream-sync, implementation, tests, roadmap, changelog).

Parameters: `topic`

## `pcsx2_profile`

The per-game profile (JSON, schema pcsx2-agent-profile/1; pcsx2_help {topic:'profiles'} has the schema and how to find each value for a new game). load {path (default PCSX2_AGENT_PROFILE), apply (true)} validates it and, when an instance runs, compares its serial / crc with the running disc, sets the tick PC and loads its symbol sets; show; check = the comparison alone {checked, match, profile, running, why}; apply {symbols, reset}; read {names?} = the profile's named memory now (hex + little-endian value up to 8 bytes); unload. A profile for another game is an error and is not applied or kept (allow_profile_mismatch:true overrides, for another pressing of the same program). With a profile loaded, pcsx2_step_ticks {reads:'profile'} and pcsx2_table {action:'add', spans:'profile'} use its named memory.

Parameters: `action`, `path`, `apply`, `symbols`, `reset`, `names`, `allow_profile_mismatch`

## `pcsx2_run`

Resume and run until a condition, in ONE request (no per-frame round trips): {vsyncs:N} stops exactly at the Nth vsync boundary; {ticks:N} at the Nth hit of the tick PC (pcsx2_tick); {pc, hits} at the Nth execution of a PC. Replies with the stop (reason, pc, symbol, vsync, tick, ee_cycle, iop_cycle, exact) and vsyncs/s. timeout_s (default 300) then halts. async:true returns at once (use pcsx2_run_wait).

Parameters: `until` (required), `timeout_s`, `async`, `halt_on_timeout`

## `pcsx2_step_ticks`

Closed-loop step in ONE request: refuses unless the VM is paused; sets the pad hold (exactly as pcsx2_pad_set while paused: it reaches the controller at the first vsync start inside the step); runs N ticks (default 1; or any pcsx2_run 'until'); then, still paused, returns the stop (reason, vsync, tick, ee_cycle, ...), paused:true, the pad hold and the pad the game reads now, memory reads [[addr,len(,space)],...] as hex or base64 (reads:'profile' = the loaded profile's named memory; the reply adds read_names), and optional region hashes (hash:true or [names]). Deterministic under host load.

Parameters: `ticks`, `until`, `pad`, `reads`, `read_format`, `hash`, `timeout_s`, `halt_on_timeout`

## `pcsx2_run_wait`

Wait for an async run's stop.

Parameters: `run_seq`, `timeout_s`

## `pcsx2_halt`

Pause at the next vsync boundary (synchronous; returns the stop).

## `pcsx2_state_info`

VM state: paused, pc, iop_pc, 64-bit ee/iop cycles, agent vsync counter, tick, capture status.

## `pcsx2_tick`

Set the tick PC: a probe whose hit count stamps every record (use the game's main-loop top, a branch target, so stops there are exact and unperturbed). pc 0 clears. reset (default true) zeroes the tick counter.

Parameters: `pc`, `cpu`, `reset`

## `pcsx2_probe`

Probes on EE/IOP PCs. action add {pc|pcs|names, kind: count|log|stop, path (call trace file, kind log)}: count and log probes are INLINE (a call in place, no observer effect; 1200 armed = same hash log, same speed); stop probes halt (compiled as a block start). list {hit_only} = function coverage (hits, first vsync/tick, code_changed for overlays); remove {id|ids|all}; reset (zero counts).

Parameters: `action`, `pc`, `pcs`, `names`, `kind`, `cpu`, `path`, `label`, `id`, `ids`, `all`, `hit_only`

## `pcsx2_jit_reset`

Drop compiled code (ee | iop | all), exactly as a state load does.

Parameters: `cpu`

## `pcsx2_state`

Save states by PATH (never by slot): save {path, compression zstd1|zstd3|deflate|store, exact (default true)} is synchronous and replays exactly; load {path, tick?} refuses other save versions (a state saved by another PCSX2 version loads only in that version); checkpoint_save/restore/list/drop {name} keep states in memory (~60 ms).

Parameters: `action` (required), `path`, `name`, `compression`, `exact`, `tick`

## `pcsx2_input`

Controller input without round trips. timeline {entries: [[offset, buttons, lx, ly, rx, ry], ...] (step function; offset 0 = next vsync), port (pad slot, default 0), index vsync|tick, hold_last, end}, or for several controllers at once {ports: {"0": [entries], "1": [entries]}} (slots 0 and 1 = the console's two ports; launch with pads:2); clear; log_on {path} / log_off = the pad state actually applied each vsync: <path> holds 32-byte records of one port (the format of every version) and <path>.ports every pad slot (0.6.0); log_info {path} = a log's format, record count, slots and vsync range; replay {path} = install a recorded log (either format, every recorded slot, its card re-seats) on the paused VM standing at the recording's start state, then run the vsyncs it names; status {port} (also the pad the game reads now, and every slot's pad). New input applies at the next vsync; a state saved by this fork restores the pad it was saved with. Buttons: libpad mask (SELECT 0x1, L3 0x2, R3 0x4, START 0x8, UP 0x10, RIGHT 0x20, DOWN 0x40, LEFT 0x80, L2 0x100, R2 0x200, L1 0x400, R1 0x800, TRIANGLE 0x1000, CIRCLE 0x2000, CROSS 0x4000, SQUARE 0x8000); sticks 0..255, 0x7f/0x80 neutral.

Parameters: `action`, `entries`, `ports`, `index`, `mode`, `port`, `hold_last`, `end`, `path`, `reseats`

## `pcsx2_card`

Memory cards (0.5.0). reseat {port 0 (= the console's slot 1), slot 0, frames 60, at_vsync | after_vsyncs 1}: pull the card at that vsync start and put it back `frames` vsyncs later, as upstream's force eject does (the slot answers as empty, then the card returns NOT_READY, so the game's next card check sees a changed card and re-reads it). Deterministic: scheduled by absolute vsync; the input log marks it (record byte 16 bit 0, port, slot, frames) so a replay repeats it (frame-store replays do; for an input_log replay call reseat {at_vsync} per marked record before running). cancel {port, slot}; status = each card's present/out/terminator/eject ticks + pending and applied re-seats.

Parameters: `action`, `port`, `slot`, `frames`, `at_vsync`, `after_vsyncs`

## `pcsx2_capture`

Frame store (every frame, compact): start {dir, keyframe_every (60), state_every (= keyframe_every; 0 = none: no observer effect at all but no restore_frame), contents (true; false = hash-only log), fields (displayed GS field per frame, software renderer), regions (default|all|[names]), max_frames, max_bytes (8 GiB), min_free_gb (20)}; then run; stop (finalises run.json with stall/bytes stats); status.

Parameters: `action`, `dir`, `keyframe_every`, `state_every`, `contents`, `fields`, `regions`, `max_frames`, `max_bytes`, `min_free_gb`, `codec`, `hash_threads`

## `pcsx2_restore_frame`

Rewind to frame F of a store: loads the nearest state keyframe <= F, replays the recorded inputs, verifies every replayed frame's hashes against the store. Replies verified true/false (+ first mismatch frame and regions). The VM ends paused at frame F's vsync boundary.

Parameters: `dir` (required), `frame` (required), `verify`, `timeout_s`

## `pcsx2_store`

Offline queries on a frame store (no emulator needed; store = dir relative to the instance root or absolute): info; frame {frame}; read {frame, region+offset | space+addr, len}; diff {frame_a, frame_b, region, bytes}; history {region+offset | space+addr, size, start, end}; first_where {addr|region+offset, size, op (== != < <= > >= &), value, signed}; field_png {frame}; inputs; verify {frames}; diverge {other, align frame|vsync|tick}: first differing frame, then regions, pages, bytes.

Parameters: `action`, `store` (required), `frame`, `frame_a`, `frame_b`, `region`, `space`, `addr`, `offset`, `len`, `size`, `start`, `end`, `op`, `value`, `signed`, `other`, `align`, `bytes`, `out`, `frames`

## `pcsx2_table`

Watch tables: memory sampled inside the emulator into fixed-size rows (numpy-mappable). add {name, path, trigger vsync|tick|{pc}, every, spans:[{name, src ee|iop|spu2|regs_ee|regs_iop, addr, len}] or 'profile' (the loaded profile's named memory)}; remove {name}; list; read {path, start, max}; columns {path, out} = one file per column (columnar) + columns.json.

Parameters: `action`, `name`, `path`, `trigger`, `every`, `spans`, `start`, `max`, `all`

## `pcsx2_memwatch`

Logging watchpoints (EE): who writes/reads a range, with writer PC, RA, address, size, old/new value, vsync/tick/cycle, without halting (stop:true halts). add {start, end|len, access w|r|rw, onchange, stop, path}; log {since, max} (symbolised PCs); list; remove {id|all}. Max 16; while any is armed, memory instructions compile as single blocks (slower, and event timing may change).

Parameters: `action`, `start`, `end`, `len`, `access`, `stop`, `onchange`, `path`, `since`, `max`, `id`, `all`

## `pcsx2_audio`

Emulated-time audio: start {path .wav} (sample 0 = next vsync; 48 kHz s16 stereo exactly as the SPU2 mixed it; <path>.marks = sample index at every vsync), stop, status, analyze {path, per_vsync (true), out?, start?, max?} (agents cannot listen): replies with a summary (peak, silent vsyncs, first/last/loudest vsync with sound, onsets) and writes one CSV row per vsync (vsync, tick, start sample, samples, rms_l, rms_r, peak) to out (default <path>.vsync.csv); max N (up to 200) also returns rows start..start+N inline. Paths: relative to the instance root, or absolute.

Parameters: `action`, `path`, `per_vsync`, `out`, `start`, `max`

## `pcsx2_gs`

GS reads (in order with the EE's GS traffic): field {path, format png|rgba} = the displayed CRTC circuit from GS local memory (software renderer for rendered pixels) + PMODE/SMODE/DISPFB/DISPLAY registers; vram {path} = all 4 MiB of GS local memory; dump {path, frames} = a GS dump (.gs.zst: initial GS state + every GIF transfer and vsync of the next N frames; replay headless with this fork's pcsx2-gsrunner).

Parameters: `action`, `path`, `format`, `circuit`, `frames`

## `pcsx2_display`

present:false/true: skip/do copying frames to the hidden window (no effect on emulation; off removes the display-refresh cap).

Parameters: `present`

## `pcsx2_mem`

Memory without side effects (backing arrays, no MMIO handlers): read {space ee|iop|spu2|gs, addr, len, path?} (inline hex up to 4 KiB, else path); write {space, addr, hex} (logged as an external mutation); search {space, start, end, pattern hex|value+size, mask, align, max}; hash {space, addr, len, page}; regions.

Parameters: `action`, `space`, `addr`, `len`, `path`, `hex`, `start`, `end`, `pattern`, `mask`, `value`, `size`, `align`, `max`, `page`

## `pcsx2_hash_regions`

XXH3 hashes of the machine regions now (root + per region; pages:true adds page vectors). Equal roots = equal machine state.

Parameters: `regions`, `pages`

## `pcsx2_symbols`

Symbols (names + addresses only): build {sources:[paths], tag (main), out?, load (true)} merges the project's own symbol lists (.sym, .csv with address+name columns, or 'name = 0xADDR;' lists; lowest priority first) into one nocash .sym file and loads it into the current instance (without an instance the file is written and the reply's note says it was not loaded; each source reports count and skipped lines, and a warning names sources that gave no symbol); load {path, tag, base, cpu, when {addr, value, size}} (conditional sets for code loaded at run time); unload {tag}; list; resolve {name|addr}. A profile's symbols list is loaded by pcsx2_profile.

Parameters: `action`, `sources`, `out`, `load`, `path`, `tag`, `base`, `cpu`, `when`, `name`, `addr`

## `pcsx2_raw`

Send any DebugServer command (v1 or v2) with params; replies are truncated at 8 KiB.

Parameters: `cmd` (required), `params`

## `pcsx2_status`

v1 status: alive, paused, pc, cycles (low 32 bits of the EE cycle counter).

## `pcsx2_read_memory`

v1 byte-wise read through the debug interface (max 65536; prefer pcsx2_mem).

Parameters: `address` (required), `length`, `cpu`

## `pcsx2_write_memory`

v1 write (hex data) on the CPU thread.

Parameters: `address` (required), `data` (required), `cpu`

## `pcsx2_read_string`

v1 NUL-terminated string read.

Parameters: `address` (required), `max_length`

## `pcsx2_read_registers`

v1 registers (category -1 = all).

Parameters: `category`, `cpu`

## `pcsx2_write_register`

v1 register write (value: hex STRING up to 32 digits).

Parameters: `category` (required), `index` (required), `value` (required)

## `pcsx2_set_pc`

v1 set PC (VM paused).

Parameters: `value` (required)

## `pcsx2_disassemble`

v1 disassembly for interactive debugging only. The output is the game's own code: do not paste it into any repository, document or commit that must stay free of copyrighted game code.

Parameters: `address` (required), `count`

## `pcsx2_evaluate`

v1 expression (registers, loaded symbols).

Parameters: `expression` (required)

## `pcsx2_set_breakpoint`

v1 halting breakpoint (prefer pcsx2_run {until:{pc}} or stop probes).

Parameters: `address` (required), `condition`, `temporary`

## `pcsx2_remove_breakpoint`

v1 remove breakpoint.

Parameters: `address` (required)

## `pcsx2_list_breakpoints`

v1 list breakpoints.

## `pcsx2_clear_all_breakpoints`

v1 clear ALL breakpoints and memchecks.

## `pcsx2_set_watchpoint`

v1 memcheck (type read|write|readwrite|onchange, action break|log|both); prefer pcsx2_memwatch.

Parameters: `address` (required), `end`, `type`, `action`

## `pcsx2_remove_watchpoint`

v1 remove memcheck.

Parameters: `address` (required), `end`

## `pcsx2_list_watchpoints`

v1 list memchecks (hits monotonic).

## `pcsx2_pause`

v1 pause (lands at the next vsync).

## `pcsx2_continue`

v1 resume.

## `pcsx2_step`

v1 single step (temporary breakpoint at pc+4, not branch-aware).

## `pcsx2_step_over`

v1 step over a call.

## `pcsx2_get_threads`

v1 EE/IOP kernel threads.

## `pcsx2_get_modules`

v1 IOP modules (cpu iop).

## `pcsx2_get_backtrace`

v1 stack walk.

Parameters: `max_frames`

## `pcsx2_pad_set`

v1 hold pad state every vsync until clear (ignored while an input timeline runs).

Parameters: `buttons`, `lx`, `ly`, `rx`, `ry`, `clear`

## `pcsx2_pad_press`

v1 press buttons for N vsyncs.

Parameters: `buttons`, `frames`

## `pcsx2_watch_change`

v1 host-polled change watch (pauses near the change; prefer pcsx2_memwatch).

Parameters: `address` (required), `size`

## `pcsx2_watch_list`

v1 list polled watches.

## `pcsx2_watch_clear`

v1 clear polled watches.

Parameters: `id`

