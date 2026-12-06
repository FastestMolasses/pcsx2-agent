# MCP tools (generated)

Generated from the bridge's tool table by `python3 agent/mcp-server/pcsx2_agent_mcp.py --dump-tools-md`; do not edit by hand.
Tools act on an instance (`instance`, default: the current one) unless their description says they need none. Commands: [API.md](API.md).

The served list (`tools/list`) is 33961 characters; it is in an agent's context all the time, so keep descriptions short.

## `pcsx2_launch`

Start a hidden emulator on fresh scratch data and make it the current instance. Boots iso (the human's own disc image) or the BIOS (bios_only). profile: its tick PC and symbols are applied once the VM runs; a profile for another game fails the launch. statefile: start from a .p2s made by this build. Takes the run lock (the error 'run lock held' means another agent runs emulators: wait, never remove it); the emulator exits by itself after lease_s without a request. Returns instance {port, pid, root, log}, emulator {pcsx2_version, save_version}, game {serial, crc, title} and versions. root is the only folder the emulator writes to: give file paths relative to it; no tool deletes it. Next: pcsx2_run.

Parameters: `name`, `iso`, `bios_only`, `statefile`, `elf`, `profile`, `allow_profile_mismatch`, `allow_incompatible_engine`, `bios_dir`, `ini`, `app`, `visible`, `renderer`, `unlimited`, `present`, `mtvu`, `pads`, `upstream_blocks`, `boot_recording`, `split_probe_blocks`, `rtc`, `lease_s`, `fastboot`, `clone_iso`, `scratch`, `keep`, `lock`, `wait_vm`

## `pcsx2_attach`

Use an emulator that already runs (one the human started, say) by its DebugServer port; it becomes the current instance. Never shut down by this bridge. An engine this bridge cannot drive (another major version, or too old) is refused. Returns its hello (versions, game). Next: pcsx2_state_info.

Parameters: `port` (required), `name`, `allow_incompatible_engine`

## `pcsx2_instances`

This bridge's instances (launched and attached), the current one, and the session's scratch and keep folders. Needs nothing.

## `pcsx2_use`

Make an instance the current one: the default target of every tool.

## `pcsx2_shutdown`

Shut down the current instance (or all:true); only instances this bridge launched. Removes their scratch data (BIOS copies); the files they wrote stay (cleanup.kept_in). The run lock is released when none remain. Call it when you are done.

Parameters: `all`

## `pcsx2_sessions`

Every emulator session on this machine, any agent's: owner label and PID, age, emulator PIDs and ports, alive or not, and who holds the run lock. reap:true clears sessions whose owner died and whose emulators are gone; clean:true removes the disposable leftovers of ended sessions (BIOS copies, emulator data) and lists the rest with size and contents; dry_run:true only reports. Neither deletes a recording or touches a live session, and no tool stops another agent's session. Needs nothing.

Parameters: `reap`, `clean`, `dry_run`, `sessions`

## `pcsx2_help`

Read a doc page as text. Topics: overview (start here), agent-guide, setup, profiles, mcp-tools, api, protocol-v1, recipes, determinism, formats, safety, performance, troubleshooting, build, upstream-sync, implementation, tests, roadmap, changelog. A long page is cut and the reply names its file. Needs nothing.

Parameters: `topic`

## `pcsx2_profile`

The per-game profile (JSON: tick PC, named memory, symbols; how to make one: pcsx2_help {topic:'profiles'}). load {path} validates it and, when an instance runs, checks its serial/crc against the disc, sets the tick PC and loads its symbols (another game is an error; allow_profile_mismatch overrides); check = that comparison alone; apply {symbols, reset}; read {names?} = the named memory now; show; unload. load, show and unload work without an instance. With a profile loaded, pcsx2_step_ticks takes reads:'profile' and pcsx2_table spans:'profile'. No profile yet: discover (game in a menu or in gameplay; about a minute; presses two buttons) proposes tick PC, counters, the pad word with latency and RNG with evidence and confidence, writes profile.draft.json and evidence.json under the root and applies nothing; review, load, then verify: pass/fail per field of the loaded profile by experiment.

Parameters: `action`, `path`, `apply`, `symbols`, `reset`, `names`, `allow_profile_mismatch`, `states`, `buttons`, `port`, `verify_ticks`, `skip`, `wide`, `out`

## `pcsx2_run`

Run until a condition, in one request. until {vsyncs:N} stops exactly at the Nth vsync; {ticks:N} at the Nth pass of the tick PC (needs a profile or pcsx2_tick); {pc, hits} at a PC. Returns the stop {reason, pc, symbol, vsync, tick, ee_cycle, exact} and vsyncs/s; after timeout_s (300) it halts with reason timeout. async:true returns run_seq at once (then pcsx2_run_wait). The error 'busy' means the run goes on: follow its 'next'. Needs an instance. Next: pcsx2_mem, pcsx2_gs or pcsx2_step_ticks.

Parameters: `until` (required), `timeout_s`, `async`, `halt_on_timeout`

## `pcsx2_step_ticks`

One closed-loop step in one request: set the pad, run N ticks (default 1, or any until), read memory. Returns the stop, paused:true, the pad the game reads, the reads (hex or base64; reads:'profile' adds read_names) and optional region hashes. Deterministic under host load. Needs a paused instance (pcsx2_halt, or a finished pcsx2_run) and a tick PC. Next: the same call for the next tick.

Parameters: `ticks`, `until`, `pad`, `pads`, `reads`, `read_format`, `hash`, `timeout_s`, `halt_on_timeout`

## `pcsx2_run_wait`

Wait for a run to stop: an async pcsx2_run, or one whose reply was lost (the error 'busy' gives its run_seq). Returns stopped and the stop. Needs an instance.

Parameters: `run_seq`, `timeout_s`

## `pcsx2_halt`

Pause at the next vsync boundary and return the stop. Use it before pcsx2_step_ticks or a state load while the VM runs. Needs an instance.

## `pcsx2_state_info`

Where the VM stands: paused, pc, iop_pc, ee/iop cycles, vsync and tick counters, run_seq and last_stop_seq, capture status. Cheap. activity:true adds what the devices do (disc read, IPU, DMA, memory cards, voices, pending events). Needs an instance.

Parameters: `activity`

## `pcsx2_tick`

Set the tick PC: the address whose passes count as ticks, normally the top of the game's main loop (a profile sets it). pc 0 clears; reset (true) zeroes the counter. Returns tick_pc and tick. Needs an instance. Next: pcsx2_run {until:{ticks:N}}.

Parameters: `pc`, `cpu`, `reset`

## `pcsx2_probe`

Probes on EE/IOP PCs. add {pc|pcs|names, kind count|log|stop, path (the call-trace file of kind log)}: count and log probes run inline with no effect on the game; stop probes halt. list {hit_only, path} = hits and first vsync/tick per probe (coverage; a long list goes to path); remove {id|ids|all}; reset zeroes the counts. add returns ids. Needs an instance. Arm many while paused. Next: pcsx2_run, then list.

Parameters: `action`, `pc`, `pcs`, `names`, `kind`, `cpu`, `path`, `label`, `id`, `ids`, `all`, `hit_only`

## `pcsx2_jit_reset`

Drop compiled code (cpu ee|iop|all), as a state load does; it does not change timing. probe_blocks split|whole also selects how a block at an armed stop probe (the tick PC) is compiled: whole (default since 0.8.0) = arming changes no timing at a branch target; split = the 0.4.0-0.7.x timing that recordings made then with the tick armed need. Returns probe_blocks, timing_model, changed. Needs an instance.

Parameters: `cpu`, `probe_blocks`

## `pcsx2_state`

Save states by path (slots are refused). save {path, compression} writes a .p2s under the instance root that replays exactly; load {path} needs a paused VM that booted the same game (another game's state is refused) and a file with this build's save_version; info {path} reads a file's save_version and game without loading it and says whether it loads here (no instance needed); checkpoint_save / checkpoint_restore / checkpoint_list / checkpoint_drop {name} keep states in memory. Needs an instance. Next: pcsx2_run or pcsx2_step_ticks.

Parameters: `action` (required), `path`, `name`, `compression`, `exact`, `tick`, `allow_other_game`

## `pcsx2_input`

Controller input scheduled inside the emulator. timeline {entries: [[offset, buttons, lx, ly, rx, ry], ...] (a step function; offset 0 = the next vsync), port (0), index vsync|tick, hold_last, end}, or for two controllers ports: {"0": [entries], "1": [entries]} (launch with pads:2); clear; log_on {path} / log_off record the pad applied at each vsync into a file under the root; log_info {path}; replay {path} installs a recorded log on a paused VM that stands at the recording's start state (then pcsx2_run the vsyncs it names) and selects the recording's probe block shape (timing recording|keep); status. Buttons, a libpad mask: SELECT 1, L3 2, R3 4, START 8, UP 0x10, RIGHT 0x20, DOWN 0x40, LEFT 0x80, L2 0x100, R2 0x200, L1 0x400, R1 0x800, TRIANGLE 0x1000, CIRCLE 0x2000, CROSS 0x4000, SQUARE 0x8000; sticks 0..255, 0x7f neutral. Needs an instance. Next: pcsx2_run.

Parameters: `action`, `entries`, `ports`, `index`, `mode`, `port`, `hold_last`, `end`, `path`, `reseats`, `timing`

## `pcsx2_card`

The instance's memory cards (scratch files, never the human's). reseat {port 0, slot 0, frames 60, at_vsync | after_vsyncs}: pull the card and put it back `frames` vsyncs later, so that the game reads it again; scheduled by vsync, recorded in input logs and repeated by replays. cancel {port, slot}; status = each card's state and the pending re-seats. Needs an instance.

Parameters: `action`, `port`, `slot`, `frames`, `at_vsync`, `after_vsyncs`

## `pcsx2_capture`

Frame store: every frame's memory, for rewind and offline queries. start {dir (new, under the root), keyframe_every (60), state_every (= keyframe_every; 0 = no rewind), contents (false = hashes only), fields (every frame's picture), regions, max_frames, max_bytes (8 GiB), min_free_gb (2), dry_run (report the disk budget, start nothing)}; then pcsx2_run; stop finalises the store; status. A start whose max_frames do not fit on the disk is refused (the error says how many fit). start returns dir and disk {free_bytes, estimate_bytes, room_frames}; stop: frames, bytes. Recordings that outlive the emulator version (after pcsx2_launch {boot_recording:true}): record_start {dir}, record_state {name}, record_take, record_stop; record_info, record_compare {recording, other}; regenerate {recording, out, app, alignment vsync|tick} replays one from power-on on another build, re-saves its states, reports the first differing tick. Needs an instance. Next: pcsx2_store, pcsx2_restore_frame.

Parameters: `action`, `dir`, `keyframe_every`, `state_every`, `contents`, `fields`, `regions`, `max_frames`, `max_bytes`, `min_free_gb`, `dry_run`, `codec`, `hash_threads`, `name`, `page_hashes`, `recording`, `other`, `out`, `app`, `alignment`, `iso`, `bios_dir`, `strict`, `timing_model`

## `pcsx2_restore_frame`

Rewind the emulator to frame F of a store: loads the nearest state keyframe, replays the recorded inputs and checks every replayed frame's hashes. Returns verified true/false (with the first mismatch); the VM ends paused at frame F. Needs an instance that runs the store's game, and a store with state keyframes.

Parameters: `dir` (required), `frame` (required), `verify`, `timeout_s`

## `pcsx2_store`

Offline queries on a frame store; no emulator needed (store = its dir relative to the instance root, or absolute). info; frame {frame}; read {frame, region+offset | space+addr, len} (over 2 KiB goes to a file); diff {frame_a, frame_b, region, bytes}; history {region+offset | space+addr, size, start, end} = every change of a value; first_where {addr|region+offset, size, op (== != < <= > >= &), value, signed}; field_png {frame} writes a picture; inputs; verify {frames}; diverge {other, align frame|vsync|tick} = the first frame at which two stores differ, then regions, pages, bytes.

Parameters: `action`, `store` (required), `frame`, `frame_a`, `frame_b`, `region`, `space`, `addr`, `offset`, `len`, `size`, `start`, `end`, `op`, `value`, `signed`, `other`, `align`, `bytes`, `out`, `frames`

## `pcsx2_table`

Watch tables: memory sampled inside the emulator into fixed-size rows of a file. add {name, path, trigger vsync|tick|{pc}, every, spans: [{name, src ee|iop|spu2|regs_ee|regs_iop, addr, len}] or 'profile'}; remove {name|all}; list; read {path, start, max} returns rows; columns {path, out} writes one file per column. add, remove and list need an instance; read and columns do not. Next: pcsx2_run, then read.

Parameters: `action`, `name`, `path`, `trigger`, `every`, `spans`, `start`, `max`, `all`, `out`

## `pcsx2_memwatch`

Who writes or reads a memory range (EE), without halting. add {start, end|len, access w|r|rw, onchange, stop (halt instead of log), path}; log {since, max} = the writer's PC (symbolised) and RA, address, size, old and new value, vsync, tick; list; remove {id|all}. At most 16. While one is armed the emulator is slower and event timing may shift: arm for short windows. Needs an instance.

Parameters: `action`, `start`, `end`, `len`, `access`, `stop`, `onchange`, `path`, `since`, `max`, `id`, `all`

## `pcsx2_audio`

Audio exactly as the game mixed it (an agent cannot listen, so analyze). start {path .wav} records from the next vsync (48 kHz stereo; <path>.marks = the sample index at every vsync); stop; status; analyze {path, out?, start?, max?} returns a summary (peak, silent vsyncs, first/last/loudest vsync with sound, onsets) and writes one CSV row per vsync to out (default <path>.vsync.csv). Paths: relative to the instance root, or absolute. start, stop and status need an instance; analyze does not.

Parameters: `action`, `path`, `per_vsync`, `out`, `start`, `max`

## `pcsx2_gs`

Write the picture or GS memory to a file. field {path, format png|rgba} = the displayed picture and the display registers; vram {path} = the 4 MiB of GS memory; dump {path, frames} = a GS dump of the next N frames. Exact and read-only with the software renderer only (else renderer_warning). Returns the path and dimensions; read the PNG to look. Needs an instance.

Parameters: `action`, `path`, `format`, `circuit`, `frames`

## `pcsx2_display`

present true/false: copy frames to the hidden window or not. No effect on emulation; off is faster. Needs an instance.

Parameters: `present`

## `pcsx2_mem`

Guest memory, read without side effects. read {space ee|iop|spu2|gs, addr, len, path?}: hex inline up to 4 KiB, more needs path (a file under the root); write {space, addr, hex} (counted as an external mutation); search {space, start, end, pattern hex | value+size, mask, align, max}; hash {space, addr, len, page}; regions = the named ranges. Needs an instance.

Parameters: `action`, `space`, `addr`, `len`, `path`, `hex`, `start`, `end`, `pattern`, `mask`, `value`, `size`, `align`, `max`, `page`

## `pcsx2_hash_regions`

XXH3 hashes of the machine's regions now: a root hash and one per region (pages:true adds page vectors). Equal roots mean equal hashed regions; cycle counters, GS memory and device internals are not hashed: compare ee_cycle and iop_cycle too (docs: exactness). Needs an instance.

Parameters: `regions`, `pages`

## `pcsx2_symbols`

Symbols (names and addresses only). build {sources: [paths], tag, out?, load (true)} merges symbol lists (.sym, .csv, 'name = 0xADDR;') into one .sym file and loads it; without an instance it is only written, and the reply says so. load {path, tag, base, cpu, when {addr, value, size}}; unload {tag}; list; resolve {name|addr}. Once loaded, any address parameter takes a name. A profile's symbols load with pcsx2_profile.

Parameters: `action`, `sources`, `out`, `load`, `path`, `tag`, `base`, `cpu`, `when`, `name`, `addr`

## `pcsx2_raw`

Send any DebugServer command (v1 or v2: pcsx2_help {topic:'api'}) with params. Returns the raw reply, cut at 8 KiB. Needs an instance. 'shutdown' works only on an instance this bridge launched.

Parameters: `cmd` (required), `params`

## `pcsx2_status`

v1: alive, paused, pc, cycles (pcsx2_state_info says more). Needs an instance.

## `pcsx2_read_memory`

v1: read bytes through the debug interface (at most 65536; prefer pcsx2_mem). Needs an instance.

Parameters: `address` (required), `length`, `cpu`

## `pcsx2_write_memory`

v1: write memory from a hex string (pcsx2_mem also logs the write). Needs an instance.

Parameters: `address` (required), `data` (required), `cpu`

## `pcsx2_read_string`

v1: read a NUL-terminated string. Needs an instance.

Parameters: `address` (required), `max_length`

## `pcsx2_read_registers`

v1: registers (category -1 = all). Needs an instance.

Parameters: `category`, `cpu`

## `pcsx2_write_register`

v1: write a register (value: a hex string of up to 32 digits). Needs an instance.

Parameters: `category` (required), `index` (required), `value` (required)

## `pcsx2_set_pc`

v1: set the PC of a paused VM. Needs an instance.

Parameters: `value` (required)

## `pcsx2_disassemble`

v1: disassembly, for live debugging only: it is the game's own code, so never paste it into a repository, document or commit. Needs an instance.

Parameters: `address` (required), `count`

## `pcsx2_evaluate`

v1: evaluate an expression (registers, loaded symbols). Needs an instance.

Parameters: `expression` (required)

## `pcsx2_set_breakpoint`

v1: a halting breakpoint (prefer pcsx2_run {until:{pc}} or a stop probe). Needs an instance.

Parameters: `address` (required), `condition`, `temporary`

## `pcsx2_remove_breakpoint`

v1: remove a breakpoint. Needs an instance.

Parameters: `address` (required)

## `pcsx2_list_breakpoints`

v1: list breakpoints. Needs an instance.

## `pcsx2_clear_all_breakpoints`

v1: remove every breakpoint and memcheck. Needs an instance.

## `pcsx2_set_watchpoint`

v1: a memcheck (type read|write|readwrite|onchange, action break|log|both); prefer pcsx2_memwatch. Needs an instance.

Parameters: `address` (required), `end`, `type`, `action`

## `pcsx2_remove_watchpoint`

v1: remove a memcheck. Needs an instance.

Parameters: `address` (required), `end`

## `pcsx2_list_watchpoints`

v1: list memchecks and their hit counts. Needs an instance.

## `pcsx2_pause`

v1: pause at the next vsync (pcsx2_halt also returns the stop). Needs an instance.

## `pcsx2_continue`

v1: resume; returns at once (pcsx2_run runs to a condition). Needs an instance.

## `pcsx2_step`

v1: one instruction (a temporary breakpoint at pc+4; not branch-aware). Needs an instance.

## `pcsx2_step_over`

v1: step over a call. Needs an instance.

## `pcsx2_get_threads`

v1: the EE or IOP kernel threads. Needs an instance.

## `pcsx2_get_modules`

v1: the loaded IOP modules (cpu iop). Needs an instance.

## `pcsx2_get_backtrace`

v1: a stack walk: the return addresses of the current thread. Needs an instance.

Parameters: `max_frames`

## `pcsx2_pad_set`

v1: hold a pad state at every vsync until clear:true (buttons as in pcsx2_input; ignored while a timeline runs). Needs an instance.

Parameters: `buttons`, `lx`, `ly`, `rx`, `ry`, `port`, `clear`

## `pcsx2_pad_press`

v1: press buttons for `frames` vsyncs. Needs an instance.

Parameters: `buttons`, `frames`

## `pcsx2_watch_change`

v1: pause near a change of a value, polled from the host (prefer pcsx2_memwatch). Needs an instance.

Parameters: `address` (required), `size`

## `pcsx2_watch_list`

v1: list the polled watches. Needs an instance.

## `pcsx2_watch_clear`

v1: clear polled watches. Needs an instance.

Parameters: `id`

