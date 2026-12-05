# Changelog

Version numbers are the DebugServer's `server_version` (`hello`, `version`).
Entries without a number changed only the Python side, the build or the docs.
Numbers quoted in an entry were measured on one machine (Apple M1 Pro, macOS,
x86_64 build under Rosetta 2).

## Unreleased: upstream update to PCSX2 v2.9.217 (old save states do not load)

The fork moved from upstream `aa7ab4306e` (PCSX2 v2.9.114, 2026-10-08) to
upstream `ed0665a5cb` (PCSX2 v2.9.217, 2026-12-05): 206 upstream commits. The
fork's commits were replayed on the new base without a conflict; the fifteen
hooked files and every hook were checked against
[UPSTREAM_SYNC.md](UPSTREAM_SYNC.md). `server_version` stays 0.5.0: the
DebugServer's commands and replies did not change. `version.pcsx2_rev` and
`hello.emulator.rev` (`v2.9.217-<n>-g<hash>`) tell the two bases apart.

- **Save-state version: changed, `0x9A590000` to `0x9A5D0000`** (four upstream
  bumps: the pad type numbering, the PS1 CD-ROM struct, the VU registers, the
  FPU registers; [UPSTREAM_SYNC.md](UPSTREAM_SYNC.md) describes each). **Save
  states, checkpoints on disk, state keyframes in frame stores and recordings
  that start from a state, when made before this update, load only with a
  build of branch `base/v2.9.114`**, which keeps the fork on the old base. The
  new build refuses them with `save state version 0x... is not loadable by
  this build`. Frame stores' page data, fields and inputs stay readable
  offline. `AgentDebugExact.bin` is unchanged (its own version, still 3).
- **Emulation changed upstream** in the same range (EE and VU flag and
  rounding cases, an unaligned load in the EE recompiler, memory breakpoints
  in the IOP recompiler, bounds checks in the CD-ROM, VIF and memory-card
  code, a DualShock 1 pad type). The fork adds nothing to these, but an input
  recording made on the old base is not guaranteed to replay tick for tick on
  the new one. Re-record on the new base, or keep using a build of
  `base/v2.9.114` for old material.
- **Engine adaptation (one place).** Upstream replaced the 32-entry FPU
  control-register array with the single `fcr31`. The EE register block
  (`regs`, frame stores, tables) keeps its layout: the FCR0 slot at 0x330 now
  comes from upstream's `FPU_REVISION` constant (the same value, 0x2E30) and
  the FCR31 slot at 0x334 from `fpuRegs.fcr31`.
- **v1 `read_registers`, category `FCR` (upstream's change, passed through):**
  entries 1 to 15 now read as the revision and 16 to 30 as FCR31; they used to
  read 0. Entries 0 and 31 are as before.
- **Dependencies.** Upstream's macOS script now builds Qt 6.12.1 (was 6.11.2)
  and SDL 3.4.22 (was 3.4.18), and builds MoltenVK with CMake instead of
  `xcodebuild`. `agent/scripts/build_deps_macos_x64.sh` follows: its MoltenVK
  deployment-target workaround is gone with the `xcodebuild` calls it patched,
  and `PCSX2_AGENT_DEPS_JOBS=<n>` limits the compile jobs. A prefix built for
  the old base cannot build the new one, and the other way round
  ([BUILD.md](BUILD.md)).
- **Verified on the new base** (macOS on Apple Silicon, x86_64 build under
  Rosetta 2): the dependency prefix and the emulator built from scratch;
  `test_offline.py` 28/28, `test_sessions.py` 35/35, `test_bios.py` 97/97,
  `test_mcp.py` 22/22 (59 tools), the same counts as on the old base. Not run: the three game tests and `v1_smoke.py`
  ([TESTS.md](TESTS.md)).
- **Docs for a fresh machine.** The clone step names the branch; the Python
  client goes into `agent/.venv` and the MCP registration examples use that
  interpreter and pass the BIOS folder and the run lock with `--env`; the
  quick starts begin with the BIOS-only path the tests cover; SETUP.md says
  which BIOS files are used, how much disk a session takes and how to clean
  up; AGENTS.md says that upstream's contribution policy is about upstream,
  not about work on this fork.
- **Docs.** The root `README.md` is now the fork's own (upstream's text is no
  longer carried). [UPSTREAM_SYNC.md](UPSTREAM_SYNC.md) gained the list of
  bases, the save-state file's layout, a pre-flight check and the "keep the
  old state as a branch" step; [ROADMAP.md](ROADMAP.md) gained "States and
  recordings across emulator versions".

## Unreleased: generalization for public release (breaking)

The fork was written for one project on one machine. This change removes
everything specific to that project and that machine. The DebugServer's
commands and replies are unchanged, apart from the server name; everything
around them was renamed, and there are no aliases for the old names.

- **Layout.** The toolkit folder, which was named after the first project, is
  now `agent/` (Python package, MCP bridge, tests, scripts, profiles, docs).
  `docs/agent-debug/` moved to `agent/docs/` and `tools/agentdebug/` to
  `agent/tests/` and `agent/scripts/`. The entry point is `agent/README.md`;
  the fork branch is `agent-debug`.
- **Environment variables.** Every client-side variable now starts with
  `PCSX2_AGENT_` (`PCSX2_AGENT_APP`, `_BIOS_DIR`, `_INI`, `_SCRATCH`, `_LOCK`,
  `_SCRATCH_BASES`, `_OWNER_LABEL`, `_PROFILE`, `_ISO`, `_PROTECTED`,
  `_DISPLAY`). The earlier client prefix is gone, and so is the variable that
  pointed at a project repository. The CMake options and the signing variable,
  which carried the first project's name, are now
  `PCSX2_AGENT_SKIP_METAL_SHADERS` (compile definition
  `PCSX2_AGENT_NO_METAL_SHADERS`), `PCSX2_AGENT_SIGN_APP` and
  `PCSX2_AGENT_SIGN_IDENTITY`. The emulator-side names are unchanged:
  `PCSX2_MCP_PORT`, `PCSX2_AGENTDBG_ROOT`, `PCSX2_AGENTDBG_LEASE`,
  `PCSX2_AGENTDBG_NOPRESENT`, `PCSX2_AGENTDBG_UPSTREAM_BLOCKS`, `PCSX2_NO_MCP`
  and the `-agentdbg-*` flags.
- **`hello.server` and `version.server` are now `pcsx2-agentdebug`.** A client
  that checked the old name must check the new one.
- **No built-in game or machine defaults.** The BIOS folder must be supplied
  (`PCSX2_AGENT_BIOS_DIR` or the launch argument; none is included and there is
  no default). The base ini is optional (`PCSX2_AGENT_INI`; without it a
  minimal ini is generated). The default scratch base is
  `<temp dir>/pcsx2-agent` and the default run lock is
  `<temp dir>/pcsx2-agent.lock`. The emulator build is `PCSX2_AGENT_APP`, else
  the first usual build output found in the checkout.
- **Per-game profiles.** What the tools need to know about a game (the tick PC,
  named memory ranges, the pad, symbol sets) now comes from a JSON profile the
  user writes: schema `pcsx2-agent-profile/1`, module `pcsx2dbg.profile`
  (`Profile.load(path)`), MCP tool `pcsx2_profile`, `pcsx2_launch {profile}`,
  variable `PCSX2_AGENT_PROFILE`; example with made-up values in
  `agent/profiles/example.json`. It replaces the test profile for one game that
  used to ship with the tests.
- **Tests skip without user inputs.** `test_game.py`, `test_step.py` and
  `test_restore.py` take `--iso` (or `PCSX2_AGENT_ISO`) and `--profile` (or
  `PCSX2_AGENT_PROFILE`; it must name `memory.loop_counter`), the latter two
  also `--state`. `--symbols FILE...` replaces the option that pointed at a
  project repository; `--audio-after-vsyncs N` and `--expect-sound` replace
  the option that timed one game's intro movie. Without their inputs the tests
  print `SKIPPED: ...` and exit 0. New `test_offline.py` needs no emulator, no
  BIOS and no game.
- **Symbols.** `pcsx2dbg.symbols.convert(sources, out)` replaces
  `symbols.build(...)`: it merges any symbol lists (nocash `.sym`, CSV,
  `name = 0xADDR;` assignment lists), lowest priority first, instead of reading
  one project's repository layout. MCP: `pcsx2_symbols {action: "build",
  sources: [...]}` replaces the action that did the same for that layout.
- **Launcher portability.** `launcher.protected_dirs()` (the user's own
  emulator data on macOS, Linux and Windows, plus `PCSX2_AGENT_PROTECTED`)
  replaces the constant `PROTECTED`. `LaunchConfig.visible` shows the window
  when a person asks for it. Besides the macOS path (`open`), there is a direct
  launch path for Linux and Windows (`PCSX2_AGENT_DISPLAY` names an X display
  for hidden runs). **That path is unverified:** the fork has been built and
  run only on macOS on Apple Silicon, as an x86_64 build under Rosetta 2.
- **Signing.** The build signs the app ad hoc. A named identity is used only
  when `PCSX2_AGENT_SIGN_IDENTITY` is set (`agent/scripts/sign_app.sh`).
- **Python packaging.** `agent/python/pyproject.toml`: `pip install -e
  agent/python` installs `pcsx2dbg` (and the `pcsx2-agent-sessions` command).
- **MCP bridge.** 59 tools (new: `pcsx2_profile`). Its docs resources follow
  the new layout.
- **Docs.** Rewritten without the first project's names, addresses and paths.
  Examples use placeholder addresses.
- **One error text.** Loading a save state of another save version now says
  "a state loads only in the PCSX2 version that saved it".

## 0.5.0 (2026-11-17): memory-card re-seat; states carry the cards' seat

- **Why.** In a chain of save states, a game's memory-card check could keep
  answering "same card" with what it had cached from the card the first state
  was made with, whatever card was mounted, so a save could not be written.
  Cause, in upstream: a load ejects the cards only when `FileMcd_GetCRC`
  differs from the value stored in the state, and for an unwritten PS2 card
  that value is only the 8 bytes at file offset 0x210 (page 1), which are FF on
  every freshly created card; and states do not carry the card's terminator
  (`_mcd::term`) or the AutoEject countdown, so the change that an eject in
  the first session produced was gone after the next save and load (terminator
  back to READY, no eject).
- **`card_reseat`** (new): pull a card at an exact vsync start and reinsert it
  `frames` vsyncs later (upstream's force eject: dead air, then NOT_READY), so
  the game's next check sees a changed card. Scheduled by absolute agent vsync;
  the input log marks it (record bytes 16..21; byte 19 = cards out); frame-store
  replays repeat it; input-log timeline replays schedule it per marked record.
  **`card_status`** (new): each card's present / out / terminator / eject ticks /
  checksum, pending and applied re-seats. MCP: `pcsx2_card`.
- **`AgentDebugExact.bin` version 3** carries every card's terminator and
  eject countdown; an exact load restores them (a card the load itself ejects
  keeps that eject). Older states load unchanged. Faithful: the terminator is
  a register of the powered card and an eject in progress is the card's
  physical state at the save; both belong to the machine snapshot.
- **Proof** (one game's save screen, from a state late in a chain): re-seat,
  then the save screen's inputs: the save was written to the card; an
  input-log replay with the re-seat re-scheduled was exact (hashes, ee_cycle,
  card bytes). A version-3 state saved mid-eject restored terminator NOT_READY
  and the countdown after a load.

## 0.4.0 (2026-11-17): canonical block shapes; checkpoints keep the pad hold

- **Restore-then-run now equals the straight run.** Upstream ends a new EE/IOP
  block at the first PC that already has compiled code, so after any cache
  clear (state load, checkpoint save or restore, `jit_reset`, frame-store
  keyframes) blocks came out longer, and the per-block cycle rounding, the
  event tests at block ends and the idle-loop fast-forward changed. Measured on
  0.3.0: a `checkpoint_save` or an EE `jit_reset` at tick 100 put ee_cycle 1
  off at tick 105, then CP0, the IOP registers and IOP RAM; a game event that a
  checkpoint search had produced at tick 686 happened at tick 688, with a
  different outcome, when the same inputs ran straight. The fork's block scans
  now skip that early stop (`AgentDebug::g_canonicalBlocks`), so a block's
  extent depends only on its start PC, the code and the armed stop probes.
  `hello.emulator.canonical_blocks` reports it.
- **Timing differs from earlier builds from the first block.** A recording made
  before 0.4.0 replays exactly only with upstream blocks:
  `LaunchConfig(upstream_blocks=True)`, `pcsx2_launch {upstream_blocks:true}`
  or `PCSX2_AGENTDBG_UPSTREAM_BLOCKS=1` (A/B only). States load as before.
- **`checkpoint_restore` restores the v1 pad hold** (and a `pad_press` in
  progress) that was in force at `checkpoint_save`, instead of leaving the last
  pad sent before the restore held; the reply's new `pad_hold` shows it.
  `state_load` is unchanged (a file carries the controller's pad, not the
  session's hold).
- **Proof** (`agent/tests/test_restore.py`, new): fresh instances from
  one fork state, a pad script with `step_ticks {hash:true}`; detours at three
  ticks (checkpoint + a different pad + restore; `state_save` + detour +
  `state_load`; `jit_reset`; a checkpoint detour whose client does not resend
  the pad; a mix under 10 `yes` processes) leave every later tick's stop, tick,
  ee_cycle, iop_cycle and hashes equal to the straight run. Also run from a
  second gameplay state under the Metal renderer and with MTVU on. A control
  instance with upstream blocks diverges at the first detour.
- The code cache holds a little more duplicated code (a block that starts
  inside another one now runs to the same end instead of linking to it).

## 0.3.0 (2026-11-16): `step_ticks`, the closed-loop tick in one request

- **New v2 command `step_ticks`** (MCP `pcsx2_step_ticks`, Python
  `Client.step_ticks`). One request on the caller's connection: refuses unless
  the VM is paused with no run active; sets the v1 pad hold exactly as
  `pad_set` does (optional; `{clear:true}` releases); runs N ticks (default 1)
  or any `run` `until`, with `run`'s stop semantics; then, still parked,
  returns the stop, `paused`, the hold and the pad the controller holds now,
  memory reads (`[[addr, len(, space)]...]`, hex or base64, 1 MiB) and
  optional region hashes (as `hash_regions`). Contract: [API.md](API.md),
  "step_ticks".
- **Proof** (`agent/tests/test_step.py`, new): 600 ticks of a pad
  script in gameplay from a fork state; 3 runs idle and 3 under 10 `yes`
  processes, plus `pad_set` + `run` idle and under load: all 8 runs identical in
  every per-tick stop, ee_cycle, iop_cycle and region hash.
- **Speed** (gameplay in one game, loaded host): 83.4 ticks/s in one round
  trip against 74.9 for the earlier six-round-trip pattern; bare `run` 84.4
  ([PERFORMANCE.md](PERFORMANCE.md)).
- Refactors with unchanged behaviour: `run`'s `until` parsing and run start are
  shared with `step_ticks`; `hash_regions`' hashing is a shared helper; v1
  `pad_set`'s hold change is a shared helper (its reply bytes are unchanged:
  v1 smoke 70/70).
- `test_bios.py` +15 checks (97), `test_mcp.py` +1 (22).
- Build note: a compiler update invalidates the precompiled headers; delete
  them and rebuild ([BUILD.md](BUILD.md)).

## Session ownership (2026-10-10; Python side only)

- **Never stop what you did not start.** New `pcsx2dbg/sessions.py`. Every
  launcher `Session` writes an owner record (creating PID and start time,
  parent PID, caller label, token hash, emulator PIDs and ports) to
  `<scratch base>/<session id>.session.json`, with a pointer in a sessions
  registry folder in the temp dir (its location can be overridden;
  [SAFETY.md](SAFETY.md)).
  The run lock carries `owner.json`, and only its holder removes it.
  `close()`/`shutdown()` refuse in any process but the creator (a forked
  child). `Instance.shutdown()` sends `shutdown` only to a DebugServer
  reporting the recorded PID and signals only that PID while its start time
  matches. `launch()` also checks that the new port is served by the new PID.
  CLI `python3 -m pcsx2dbg.sessions list | lock | reap [--locks] | stop <id>
  [--token]`; an MCP tool that lists and reaps sessions
  ([MCP_TOOLS.md](MCP_TOOLS.md)); `pcsx2_raw` refuses `shutdown` on an
  instance the bridge did not launch. Session ids gain a random suffix (two
  sessions of one process in the same second).
- `v1_smoke.py` signals only its own emulator (found by its scratch data
  path). Before this, its cleanup terminated every process of the binary,
  including other sessions' emulators.
- Test: `agent/tests/test_sessions.py` (no emulator; 35/35).

## 0.2.2 (2026-10-09): presentation off, shutdown

- **Presentation off no longer leaks GPU work.** The host device submits a
  frame's GPU work when it presents. With presentation off (the launcher
  default) nothing was ever submitted: the footprint grew about 1 MB per vsync
  (3.6 GB after 3,000 vsyncs) until the Metal driver aborted the GS thread
  (about 27,000 vsyncs; seen in long free runs and in a long in-game movie).
  Closed loops hid it, because every pause presents one frame. Now the frame's
  work is submitted every 4 vsyncs; the footprint stays flat (765 MB over
  36,000 BIOS vsyncs). Emulation is unaffected.
- **`shutdown` ends the emulator in about 0.5 s.** It used to exit through
  the host's UI queue: every stop of the run engine queues two UI updates,
  which fell minutes behind in closed loops, so the exit came after the
  launcher's 20 s wait and the launcher killed the emulator every time (a kill
  during the VM's shutdown could also abort it). The exit could also wait on a
  hidden memory-card question. Now the VM is shut down on the emulator's own
  thread, superseded UI updates of hidden instances are skipped, and the lease
  uses the same path. Last resort: the emulator ends itself 10 s after its VM
  has shut down.
- Launcher: `Instance.shutdown()` reports `exit_s`. An `-elf` override is
  passed by its real path (on macOS the temp dir lies under a symbolic link,
  and the emulator accepts only the real path).
- Tests: on a second `test_bios.py` instance without the frame limiter, the
  footprint over 3,000 vsyncs with presentation off and the shutdown time
  after 1,500 stops; `test_bios.py` and `test_game.py` check that every
  shutdown ends within 5 s. The shutdown check fails on a control build
  without the fix (20 s, killed). Suites: 70/70, 82/82, 21/21, 38/38.
- Speed and determinism unchanged (`test_game.py` on one game: free run 282
  vsyncs/s against 271, closed loop 174 ticks/s against 165; the divergence
  frames, functions hit and audio identical to the previous build).

## Metal build (2026-10-09; emulator source unchanged)

- The default build configuration is `-DPCSX2_AGENT_SKIP_METAL_SHADERS=OFF`:
  the Metal shader libraries are built (this needs the Xcode Metal Toolchain),
  Metal is the host presentation device as in upstream, and renderer 17
  (Metal) is available. The option stays for a Mac without the toolchain: ON
  skips the shader libraries and presents through Vulkan (MoltenVK).
- Renderer lists in the bridge's `pcsx2_launch` schema and `LaunchConfig`
  name 17 Metal.
- Suites on the Metal build: v1 smoke 70/70, `test_bios.py` 78/78,
  `test_mcp.py` 21/21, `test_game.py` 37/37; renderers 17 and 13 start hidden
  on scratch data, with the BIOS alone and with a disc.

## Docs and bridge (2026-10-09, after 0.2.1; emulator unchanged)

- One entry-point page for the fork (today `agent/README.md`): build, launch
  options, every MCP tool with an example, byte layouts, performance, tests,
  limits and recipes. Upstream's `AGENTS.md` points at it.
- Bridge: resource `pcsx2://docs/overview` and `pcsx2_help {topic:"overview"}`
  serve it; `pcsx2_help` accepts known topics only (it no longer opens
  arbitrary paths) and reports `truncated`, `chars`, `path` and `resource` for
  pages longer than its 24 KiB inline limit; resource names are file names.
  `test_mcp.py`: 21/21 after the change.

## 0.2.1 (2026-10-09): review fixes

- **Pad input across state loads.** The controller input is not part of an
  upstream save state, so after a load the game read the pre-load pad until the
  next vsync: `restore_frame` failed verification when the pad left over from an
  earlier action differed from the keyframe's (e.g. restore to frame 53 inside a
  press, then to 89 from keyframe 60: mismatch at 61), and two runs with the
  same input after a load could differ from frame 0. Now `AgentDebugExact.bin`
  version 2 carries the pad input of every DualShock 2 slot and exact loads
  restore it (`state_load`, `checkpoint_restore`, `restore_frame`), and
  `restore_frame` also applies the keyframe frame's recorded input
  (`keyframe_input_applied`). Version-1 entries still load.
  [DETERMINISM.md](DETERMINISM.md), cause 4.
- `input_status` reports `pad`: the pad the game reads now (`port` optional).
- `probe_add` lists count/log probes on branch delay slots (`delay_slot_pcs`,
  `warning`): inline probes are not emitted there and never fire. `table_add`
  warns for a delay-slot trigger PC.
- Write-root guard: a path whose final component is an existing symbolic link
  (dangling or not) is refused.
- The `help` reply and the capabilities comment point at `agent/docs/API.md`
  (there is no PROTOCOL_V2.md).
- Build: macdeployqt's own signing step can leave the app unsigned; the app is
  re-signed ad hoc afterwards.
- Tests: `test_bios.py` 78 checks (+ link refusal, delay-slot warning),
  `test_game.py` 37 checks (+ pad across loads: restores inside and after
  presses, state/checkpoint pad, pad before a load irrelevant). A control build
  with the pad restore disabled fails 4 of the 5 new game checks.

## 0.2.0 (2026-10-09): AgentDebug engine, protocol v2, new bridge

- DebugServer: v1 kept byte-compatible; new v2 commands ([API.md](API.md)).
  `version` reports server_version 0.2.0; `hello` reports protocol 2.
- Run control without round trips: `run {until: vsyncs | ticks | pc+hits}`,
  `halt`, `run_wait`, `set_tick_pc`; probes (inline count/log with no observer
  effect, block stop probes), hash-indexed, armed by targeted invalidation;
  `jit_reset`.
- Frame store pxfs/1: per-vsync XXH3 page hashes, XOR+zstd dirty pages, raw
  keyframes, save-state keyframes, field stream, input log, hash-only mode,
  `restore_frame` with per-frame verification; `hash_regions`.
- Watch tables (+ columnar export), logging memwatches, emulated-time audio
  tap, GS field/VRAM reads, GS dumps, bulk memory read/write/search/hash with
  blobs, symbols (nocash, splat, csv; conditional sets), `display {present}`.
- States by path (synchronous), in-memory checkpoints; exact save states
  (SPU2 decode state entry, exact scheduling restore, code-cache
  canonicalisation).
- Instance options: `-agentdbg-port/-root/-lease/-nopresent` (and environment
  variables); write-root guard; lease.
- New Python package `pcsx2dbg` (client, launcher, pxfs/table/audio readers,
  a symbol-list converter) and MCP bridge `pcsx2_agent_mcp.py` (55 tools, docs
  as resources); tests `test_bios.py` (75 checks), `test_game.py` (32 checks),
  `test_mcp.py` (21 checks). What is left: [ROADMAP.md](ROADMAP.md).

## 0.1.0 (2026-10-09): the v1 DebugServer on PCSX2 v2.9.114

- The v1 DebugServer (PCSX2-MCP commit `fe9056c`, written against PCSX2
  v2.6.3) ported to PCSX2 v2.9.114, every v1 command and reply byte-compatible;
  new `version` and `capabilities`; every mutation runs on the CPU thread.
