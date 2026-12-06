# Implementation notes

This page names emulator files and functions. It is for people who change the
engine or merge a new upstream PCSX2 into the fork
([UPSTREAM_SYNC.md](UPSTREAM_SYNC.md)). To use the tool you do not need it:
read [API.md](API.md), [PROTOCOL_V1.md](PROTOCOL_V1.md), [FORMATS.md](FORMATS.md)
and [DETERMINISM.md](DETERMINISM.md).

Base: upstream PCSX2 commit `ed0665a5cbd3166bd9b1b5a4a50d5f7722b7f880`
(v2.9.217), branch `agent-debug`; earlier bases are listed in
[UPSTREAM_SYNC.md](UPSTREAM_SYNC.md). Platform: built and run only on macOS on
Apple Silicon, as an x86_64 build under Rosetta 2. Linux, Windows and native
arm64 builds are unverified (see "Breakpoint effectiveness by backend" for why
arm64 loses most features).

## Files this fork adds or changes

New files (the engine; GPL-3.0+ like PCSX2):

| File | Contents |
|---|---|
| `pcsx2/DebugTools/DebugServer.{h,cpp}` | The TCP server and the v1 protocol (ported from PCSX2-MCP commit `fe9056c`, written against PCSX2 v2.6.3; kept byte-compatible) + `version`/`capabilities`. Dispatches every AgentDebug command name to `AgentDebug::HandleCommand`; sends blobs after the reply line; `OnVSync()` calls the engine before and after the v1 pad injection. |
| `pcsx2/DebugTools/AgentDebug.h` | The whole surface upstream code sees: flags + hook functions. |
| `pcsx2/DebugTools/AgentDebugInternal.h`, `AgentJson.h` | Engine internals; a JSON DOM parser (bare hex accepted) and writer. |
| `pcsx2/DebugTools/AgentCore.cpp` | Config (port/root/lease/no-present), the agent exit (`shutdown` and the lease: below), write-root guard, async file writer, side-effect-free guest memory access, register blocks, hook orchestration, command table, `hello` (build, upstream base, save version, the running game)/`state`/`regions`/`display`/`mem_*`. |
| `pcsx2/DebugTools/AgentPathGuard.h` | The write-root guard's string rules (separators, ASCII case, "inside a folder") for both path conventions, free of file-system calls; unit-tested by `tests/ctest/core/agent_path_tests.cpp`. |
| `pcsx2/DebugTools/AgentRun.cpp` | Probes (inline and block), tick, run/halt/run_wait, `step_ticks`, state save/load, checkpoints, `jit_reset`, code-cache canonicalisation. |
| `pcsx2/DebugTools/AgentInput.cpp` | Input timeline (one track per pad slot), applied-input log (the 32-byte record of one port and the every-slot record), replay application, memory-card re-seat and seat snapshot. |
| `pcsx2/DebugTools/AgentStore.cpp` | Frame store (hash pool, compressor thread, keyframes, state keyframes, fields), `restore_frame`, `hash_regions`. |
| `pcsx2/DebugTools/AgentWatch.cpp` | Watch tables, logging memwatches. |
| `pcsx2/DebugTools/AgentTaps.cpp` | Audio tap, GS field/VRAM reads (with `renderer_warning` when the renderer is not the software renderer), GS dumps, and `activity` (0.11.0): a read-only sample of the devices' own state (CDVD, IPU, DMA start bits, memory cards, SPU2 voices, scheduled events). |
| `pcsx2/DebugTools/AgentSymbols.cpp` | Symbol sets, resolve/symbolize, import into the symbol database. |
| `pcsx2/DebugTools/AgentConfig.cpp` | Configuration provenance (0.10.0): the effective emulation-affecting configuration as flat keys with one fingerprint, the reference configuration and its deviations, the `config` command, the provenance side files and the recorded-against-live comparison. Reads `EmuConfig` (after the game database was applied), the BIOS identity globals and the active patch count; changes nothing. |

Upstream files the fork changes (18; the list is what
`git diff --name-status ed0665a5cbd3166bd9b1b5a4a50d5f7722b7f880 -- pcsx2 pcsx2-qt`
prints). Every edit carries the comment `agent-debug fork` (two one-line edits
in the recompilers say `Fork:`):

| File | Change |
|---|---|
| `pcsx2/VMManager.cpp` | Hooks: CPU-thread initialize/shutdown, VM shutdown, the Execute boundary, the vsync (below). |
| `pcsx2/R5900.cpp`, `pcsx2/R3000A.cpp` | `isBreakpointNeeded` / `psxIsBreakpointNeeded` also return block-probe PCs. |
| `pcsx2/x86/ix86-32/iR5900.cpp` | `dynarecCheckBreakpoint` (block probes), `dynarecMemcheck` (memwatch), `recompileNextInstruction` (inline probe call), `recRecompile` (canonical block shapes). |
| `pcsx2/x86/iR3000A.cpp` | `psxDynarecCheckBreakpoint` (block probes), `psxRecompileNextInstruction` (inline probe call), `iopRecRecompile` (canonical block shapes). |
| `pcsx2/SPU2/spu2.cpp` | `spu2Output`: audio tap. |
| `pcsx2/SPU2/spu2freeze.cpp`, `pcsx2/Gif_Unit.cpp`, `pcsx2/CDVD/Ps1CD.cpp` | Process-independent state bytes (0.11.0): the host state that upstream writes into a save state and never reads back (each voice's `SBuffer` address, each GIF path's `buffer` address and its two `readAmount` counters, the PS1 CD-ROM's `pTransfer` address while no PS1 sector is being transferred) is saved as zero. The live structures are not touched. |
| `pcsx2/GS/Renderers/Common/GSRenderer.cpp` | `VSync`: skip presentation when `g_skipPresent`, with the present path's housekeeping (`AgePool`, `AgentSubmitWithoutPresent`: below). |
| `pcsx2/SaveState.{h,cpp}` | `AgentDebugExact.bin` entry (`SavestateEntry_AgentExact`, listed after the SPU2 entry); `g_AgentDebugExactLoad`; `PreLoadPrep` / `PostLoadPrep`; `SaveState_AddToZip` takes an explicit compression; new `SaveState_ZipToDiskEx`, `SaveState_ZipToMemory`, `SaveState_UnzipFromMemory` (`SaveState_UnzipFromDisk` split into `SaveState_UnzipFromZip`). |
| `pcsx2/Counters.cpp`, `pcsx2/IopCounters.cpp` | `rcntFreeze` / `psxRcntFreeze`: keep the saved scheduling on exact loads. |
| `pcsx2-qt/QtHost.cpp` | `-agentdbg-port/-root/-lease/-nopresent` flags in `ParseCommandLineOptions`. |
| `pcsx2-qt/MainWindow.cpp` | `onVMPaused` / `onVMResumed`: with `-nogui`, skip an update a later VM transition has superseded (below). |
| `pcsx2/CMakeLists.txt` | `AgentVersion.h` generated from `agent/python/pcsx2dbg/_version.py` (the fork's version and upstream base: one source for the engine and the Python side); the new sources and headers; option `PCSX2_AGENT_SKIP_METAL_SHADERS` (defines `PCSX2_AGENT_NO_METAL_SHADERS`); option `PCSX2_AGENT_SIGN_APP` (runs `agent/scripts/sign_app.sh` after macdeployqt: ad-hoc signing unless `PCSX2_AGENT_SIGN_IDENTITY` names an identity). |
| `pcsx2/GS/GSUtil.cpp` | `GetPreferredRenderer`: Vulkan as the preferred renderer on macOS when the Metal shaders are skipped. |

One upstream file outside those two folders: `tests/ctest/core/CMakeLists.txt`
lists the fork's `tests/ctest/core/agent_path_tests.cpp` in `core_test`.

Outside the emulator tree:

| Path | Contents |
|---|---|
| `agent/python/pcsx2dbg/` | Python package (`pip install -e agent/python`): `_version` (the fork's version and upstream base, read by the emulator build too), `client` (DebugServer client, version compatibility), `launcher` (hidden instances on scratch data), `sessions` (ownership, run lock, registry), `profile` (per-game profiles, checked against the running game), `symbols` (symbol list converter), `inputs` (input logs: read, replay), `pxfs` / `tables` / `audio` (offline readers). |
| `agent/mcp-server/pcsx2_agent_mcp.py` | The MCP bridge (stdio; 59 tools; the docs as resources). |
| `agent/tests/` | The tests ([TESTS.md](TESTS.md)). |
| `agent/scripts/` | `build_deps_macos_x64.sh`, `sign_app.sh` ([BUILD.md](BUILD.md)). |
| `agent/profiles/example.json` | An example profile with made-up values ([PROFILES.md](PROFILES.md)). |
| `agent/docs/`, `agent/README.md` | Documentation ([../README.md](../README.md) is the entry point). |
| `AGENTS.md` (upstream's file) | A short note at the top that points agents at `agent/README.md`. |

Licences are stated per file (SPDX headers) and in [LEGAL.md](LEGAL.md).

Keep these lists complete: [UPSTREAM_SYNC.md](UPSTREAM_SYNC.md) uses them to
check a merge.

## Hook points

| Hook | Where | Thread |
|---|---|---|
| `AgentDebug::OnCPUThreadInitialize()` then `DebugServer::StartFromEnvironment()` | `VMManager::Internal::CPUThreadInitialize`, after `ReloadPINE()` | CPU, before any VM |
| `DebugServer::Stop()`, `AgentDebug::OnCPUThreadShutdown()` | `VMManager::Internal::CPUThreadShutdown` | CPU |
| `AgentDebug::OnVMShutdown()` | start of `VMManager::Shutdown` | CPU |
| `DebugServer::OnVSync()` → `AgentDebug::OnVSyncStart()`, the v1 pad, `AgentDebug::OnVSyncAfterPad()` | `VMManager::Internal::VSyncOnCPUThread`, after `Pad::UpdateMacroButtons()` and before `Patch::ApplyVsyncPatches()` | CPU, every vsync |
| `AgentDebug::OnExecuteBoundary()` / `OnExecuteReturned()` | `VMManager::Execute`, around `Cpu->Execute()` | CPU |
| `IsEEProbePC` / `IsIOPProbePC` | `isBreakpointNeeded` / `psxIsBreakpointNeeded` (compile time) | CPU |
| `OnEEBreakpointCheck` / `OnIOPBreakpointCheck` | `dynarecCheckBreakpoint` / `psxDynarecCheckBreakpoint`, after skip-first | CPU (compiled code) |
| `IsEEInlineProbePC` + emitted call to `OnEEInlineProbe` (IOP likewise) | `recompileNextInstruction` / `psxRecompileNextInstruction`, non-delay-slot instructions | compile / CPU |
| `OnEEMemcheck` | `dynarecMemcheck`, after skip-first | CPU (compiled code) |
| `g_canonicalBlocks` | the block scans in `recRecompile` / `iopRecRecompile` (the "next PC is already compiled: end the block here" test) | CPU (compile time) |
| `KeepEEProbeBlockWhole`, `IOPProbeStartsBlock` (`g_wholeProbeBlocks`, 0.8.0) | `recRecompile` (start-PC breakpoint test, the scan's "stop before breakpoints", the check emitted before the skip paths; `recompileNextInstruction` skips the second emission), `iopRecRecompile` (the scan) | CPU (compile time) |
| `OnSPU2Output` | `spu2Output`, behind `g_audioTapActive` | CPU |
| `g_skipPresent` | `GSRenderer::VSync` (its own branch, before upstream's skip path) | GS |
| `g_AgentDebugExactLoad`, `SnapshotPadInputs` / `RestorePadInputs`, `SnapshotCardSeats` / `RestoreCardSeats` | `SaveState.cpp` (the exact entry, `PostLoadPrep`), `rcntFreeze`, `psxRcntFreeze` | CPU |
| `SetCommandLinePort` / `Root` / `Lease` / `NoPresent` | `QtHost::ParseCommandLineOptions` | UI, at start-up |
| stale pause/resume updates skipped (`Host::InNoGUIMode()` and `VMManager::GetState()`) | `MainWindow::onVMPaused` / `onVMResumed` | UI |

## Threads and clean points

- Client threads parse requests and wait; every state change runs on the CPU
  thread through `Host::RunOnCPUThread(fn, true)` (at once while paused, at the
  next vsync pump while running).
- **Execute boundary.** `VMManager::Execute` returns to the Qt loop whenever the
  CPU provider exits; `OnExecuteBoundary` runs queued safe-point work (state
  save/load, checkpoints, frame-store state keyframes), then pauses there if a
  vsync stop is pending. Work requested while running calls
  `Cpu->ExitExecution()` (safe exit at the end of the event test).
  `OnExecuteReturned` also runs pending safe-point work when the VM stopped
  (pause, breakpoint), so nothing a client does while it is parked can leak into
  a state that belongs to the frame just captured.
  Save states taken in the middle of `VSyncStart` (for example upstream's
  pump-time saves) leave `vsyncCounter.Mode` un-updated and replay the vsync start
  after a load; the boundary avoids that.
- Vsync stops record the stop at `OnVSyncStart`, set `s_pauseAtBoundary`, and
  publish after `VMManager::SetPaused(true)` at the boundary. Probe stops halt
  from compiled code (`SetPaused` + `recExitExecution`) and publish in
  `OnExecuteReturned`.
- `OnVSyncStart` order: the vsync counter, the frame store, tables, the audio
  marks, input before the pad (memory-card re-seats, then the timeline), the
  run engine. The v1 pad hold is applied next, then `OnVSyncAfterPad` (the
  applied-input log).
- Frame store: the CPU thread hashes pages on a 4-thread pool and stages dirty
  pages; one compressor thread (XOR with private shadow copies + zstd); one
  state-zip thread; one async writer thread for every file the engine writes.
  GS-thread field reads are queued with `MTGS::RunOnGSThread` (in order with GIF
  data) and hand images to the compressor; stopping a capture waits for the GS
  queue first.
- Captures, tables and memwatch read the backing arrays directly; `mem_write`
  uses `memWrite8`/`iopMemWrite8` for RAM on the CPU thread (pages holding
  compiled code are write-protected).

## Probes

- Slots per (cpu, pc) in hash maps; registrations (ids) reference slots.
- **Inline** slot (count/log/table refs only): `recompileNextInstruction` emits
  `iFlushCall(FLUSH_EVERYTHING | FLUSH_PC)` + a call; the block is not split, so
  event tests are unchanged (measured: no observer effect with 1,200 probes).
- **Block** slot (stop refs, tick, run-until): returned by `isBreakpointNeeded`,
  so the recompiler makes the PC a block start and calls
  `dynarecCheckBreakpoint`; halts there are exact. Upstream compiles a
  breakpoint PC as a block of one instruction (`s_nEndBlock = i + n * 4`); with
  `g_wholeProbeBlocks` (0.8.0, default; needs canonical blocks) an agent probe
  with no upstream breakpoint or memcheck at that PC keeps the scan going, so
  the block has the extent, the cycle rounding, the idle-loop and timeout-loop
  treatment it has without the probe, and the check is emitted once in front
  (before `skipMPEG_By_Pattern` / `recSkipTimeoutLoop`, which replace the
  block's code). A block that runs into a probe PC still ends there (the
  scan's "stop before breakpoints"). On the IOP upstream emits the check in
  place and does not end blocks for breakpoints; with the flag the scan ends a
  block before an agent stop probe (the `link_next_block` exit), because a halt
  from the middle of a block skips that block's cycle accounting. Probes in a
  delay slot keep upstream's shape (the branch starts a block). The flag is
  switched at run time by `jit_reset {probe_blocks}` on the CPU thread, with
  both recompilers reset; `TimingModel()` (1, 2, 3) goes into `hello`,
  `run.json` and the input-log header, and `restore_frame` sets the flag from
  the store's manifest before it loads the keyframe.
- A change of a slot's kind drops the compiled code around the PC
  (`Cpu->Clear` on the physical address: the clear functions ignore addresses
  above the highest compiled physical address, so kseg0/kseg1 PCs are folded;
  ROM code resets the recompiler). Batches over 64 PCs reset the recompiler once.
- Skip-first: resuming from a probe halt sets skip-first at that PC so the hit
  is not counted twice; resuming from a vsync stop does not (a hit at the next
  PC must count).

## Exact save states

Measured in the BIOS and in one game; details in
[DETERMINISM.md](DETERMINISM.md).

1. `SavestateEntry_AgentExact` (`AgentDebugExact.bin`, optional, after the SPU2
   entry; u32 magic `AGSV`, u32 version; then per SPU2 core (2) and voice (24):
   u8 whether `SBuffer` was set, 3 pad bytes, and its 28 decoded s16 samples).
   Upstream's `ThawIt` wipes the decode cache and points every voice at a
   zeroed line.
2. Its presence sets `g_AgentDebugExactLoad` during the load:
   `rcntFreeze` skips `cpuRcntSet()`, `psxRcntFreeze` skips `psxRcntUpdate()`,
   `PostLoadPrep` calls `UpdateVSyncRate(false)`.
3. Version 2 of the entry appends 256 bytes of pad input
   (`AgentDebug::SnapshotPadInputs`: per unified slot 0..7, 32 bytes: u8 1 =
   DualShock 2 present, u8 18 = inputs stored, u16 0, u32 `GetButtons()` word,
   u8[18] `GetRawInput(0..17)` pressures, u8 lx, ly, rx, ry, u8[2] 0). `FreezeIn`
   stashes it and `PostLoadPrep` applies it after every entry has loaded (the PAD
   entry may recreate a pad) through `SetRawPressureButton` / `SetRawAnalogs`.
   Version-1 entries still load (no pad block). `restore_frame` additionally
   applies the keyframe frame's `inputs.bin` record after the load.
   Version 3 (0.5.0) appends 32 bytes of memory-card seat
   (`AgentDebug::SnapshotCardSeats`: per port 0..1 x slot 0..3, 4 bytes: u8
   `_mcd::term`, u8 1 = valid, u16 `autoEjectTicks`). `PostLoadPrep` applies it
   after `Sio2::DoState`'s checksum test: a card that test ejected keeps its
   eject (the longer countdown), any other card gets the saved terminator and
   countdown back. Version-1 and -2 entries still load. `FreezeIn` accepts an
   entry only when its size matches its version; anything else loads as an
   upstream state.
4. `State_Canonicalize()` after every fork save (`exact`, default true; always
   for frame-store keyframes): `vu1Thread.WaitVU()`, `mmap_ResetBlockTracking()`,
   `VMManager::Internal::ClearCPUExecutionCaches()`, the same as a load. Since
   0.4.0 (canonical block shapes, below) the cache clear no longer changes
   timing; it is kept for the page-protection reset.

## Canonical block shapes (0.4.0)

`AgentDebug::g_canonicalBlocks` (AgentCore.cpp; false only when
`PCSX2_AGENTDBG_UPSTREAM_BLOCKS` is set to a non-zero value at start-up). The
block scans in `recRecompile` (`iR5900.cpp`, the "already compiled, end here"
test with `willbranch3`) and `iopRecRecompile` (`iR3000A.cpp`, the
`link_next_block` test) skip their early stop while it is set, so a block ends
only at a branch/jump/syscall/eret (and its delay slot), a 4 KiB page boundary
(EE), a backward branch target inside the block, or a breakpoint/probe/
memcheck PC. A block that starts inside another one therefore ends where the
outer one ends; `recClear`'s backwards walk (it stops at the first block ending
at or before the cleared address) and its "impossible block clearing" check
stay valid under that nesting. Reported as `hello.emulator.canonical_blocks`.
Measurements: [DETERMINISM.md](DETERMINISM.md).

## `step_ticks` (0.3.0)

`Cmd_StepTicks` (AgentRun.cpp) parses everything first (`parseUntil`, shared
with `Cmd_Run`), then does one `RunOnCPU` transaction: refuse unless
`VMPaused() && !InExecute()` and `!s_run.active` (and, with a pad,
`!Input_BlocksV1Pad()`); `DebugServer::SetPadHold()` (the same
`setPadHoldLocked` the v1 `pad_set` branch uses, so the hold reaches the pad
in `applyV1Pad` at the next `OnVSync`, exactly like `pad_set`);
`startRunOnCPU()` (shared with `Cmd_Run`: installs `s_run`, arms a temporary
`until.pc` probe, `resumeFromPause()`). It waits on `waitStop` like `run`
(timeout: `haltNow`), then a second `RunOnCPU` reads `ReadGuest` spans,
`Store_HashNow` (AgentStore.cpp, factored out of `Cmd_HashRegions`) and
`Input_ReadPad` (AgentInput.cpp) while parked. The pad is deliberately not
written into the controller at request time: that would let the game see it
before the next vsync, unlike `pad_set` + `run` and unlike a real controller.

`pads` (0.11.0) goes through `DebugServer::SetPadHoldSlot()`, once per named
slot inside the same transaction. The v1 injection state keeps its one slot
(`s_pad`, untouched, so `pad_set` and `pad_press` behave and reply as
before); the other slots have holds of their own (`s_slotHold[8]`, a mask of
slots with a hold or a pending release frame), applied by `applySlotHolds`
right after `applyV1Pad` in `OnVSync` and skipped for the slot the v1
injection is active on. `SetPadHoldSlot` on the slot the v1 hold is on changes
the v1 hold; a v1 `pad_set` drops that slot's own hold. `SnapshotPadInject` /
`RestorePadInject` (checkpoints) carry both, and the input log marks both as
source v1.

## Memory-card re-seat (0.5.0)

`Cmd_CardReseat` (AgentInput.cpp) queues an event for an absolute agent vsync.
`Card_OnVSync` runs first in `Input_OnVSyncBeforePad` (the vsync start, before
upstream's AutoEject countdown for that vsync): for a due event it sets
`mcds[port][slot].autoEjectTicks = frames + 1` and `term =
Terminator::NOT_READY`, which is what upstream's force eject does. An event
whose vsync has already passed is recorded as missed and not applied.
`Card_FillRecord` marks the applied-input record of that vsync (bytes 16..21,
[FORMATS.md](FORMATS.md)); `Input_ApplyCardRecord` re-queues a marked record
during a frame-store replay. The card file is never reopened.

## Other behaviour worth knowing

- v1 `set_memcheck action:"log"` = BREAK + instrumentation + continue-on-hit;
  `list_memchecks.hits` = `totalHits`.
- `capabilities.fork_commands` lists every v2 command; `features` gained
  `protocol_v2`, `probes`, `frame_store`, `audio_tap`.
- Presentation can be skipped (`display {present:false}`, `-agentdbg-nopresent`):
  `GSRenderer::VSync` then takes its own branch instead of presenting; the
  hidden window otherwise blocks presents at the display refresh rate (120 Hz
  on the test machine). That branch must do what the present path does besides
  the copy to the window, because upstream's skip path is only ever taken a
  few frames in a row:
  - **GPU submission.** `GSDeviceMTL` (and `GSDeviceVK`) submit the frame's
    command buffer in `EndPresent`. Never presenting, every merged frame piled
    up in one unsubmitted command buffer: about 1 MB per vsync with the software
    renderer (footprint 3.6 GB after 3,000 vsyncs, 26 GB after 27,000), until
    the Metal driver asserted in `IOGPUMetalDeviceShmem` under
    `GSDeviceMTL::BeginRenderPass` and aborted the GS thread (seen in a long
    free run and during a long in-game movie). Closed loops hid it: every
    pause presents through `PresentCurrentFrame`.
    `AgentSubmitWithoutPresent()` (in `GSRenderer.cpp`) submits through the one
    device-generic call that does it, a readback: every 4 vsyncs it copies one
    pixel of the merged frame (or of a pooled 1x1 target on blank frames) into
    a download texture and flushes it (submit and wait). No backend file is
    changed. Footprint after the fix: flat (765 MB over 36,000 BIOS vsyncs,
    measured on one machine).
  - **`AgePool()`** each non-idle frame, so the texture pool ages as it does
    when presenting.
- **Agent exit** (`shutdown`, the lease): `AgentCore.cpp` `RequestAgentExit` →
  `agentExitThread`. It stops the VM on the CPU thread (`SetPaused(false)` to
  leave the paused event loop, then `SetState(Stopping)`, which is what
  `EmuThread::shutdownVM` does) and lets the batch-mode host (`-nogui`) quit
  from `MainWindow::onVMStopped`; without batch mode it then calls
  `Host::RequestExitApplication`. It does not use `MainWindow::requestExit`,
  which runs behind the UI queue, shows the hidden main window
  (`pauseAndLockVM`) and opens a modal "memory card busy" question for 300
  vsyncs after any memory-card read or write. Last resort: 10 s after the VM
  has shut down, `fflush` and `_Exit(0)` (`_Exit(3)` if the VM did not stop
  within 120 s).
- **UI backlog.** Each run-engine stop calls `VMManager::SetPaused`, and each
  transition queues `onVMPaused` / `onVMResumed` to the UI thread, which cost
  milliseconds each under Rosetta (status-bar relayout). A closed loop made
  them faster than the UI thread could drain them, so after 3,000 ticks the UI
  thread was minutes behind and every exit through it (the old `shutdown`)
  outlived the launcher's 20 s wait, which then killed the emulator (and a
  kill during VM shutdown aborted in `Log::ExecuteCallbacks`). With `-nogui`,
  the handlers return at once when the VM state has already moved on; the last
  queued one always matches the state.
- The Qt host turns an unknown `-` flag into a modal error box; the launcher
  therefore passes instance options as environment variables.
- The write-root guard (`ResolveWritePath`, AgentCore.cpp) confines every file
  the engine writes to the configured root and refuses a path whose final
  component is an existing symbolic link (on Windows also a junction). Without
  a root, every write is refused. The comparison rules are in
  `AgentPathGuard.h` (host separators; ASCII case folded on Windows only),
  unit-tested for both conventions; links are tested with
  `std::filesystem::symlink_status`. The Windows side has never been run.
- **Every pad slot (0.6.0).** `Input_OnVSyncAfterPad` builds, besides the
  32-byte record, an 80-byte record of slots 0..7 (`Pad::GetPad(slot)`; a slot
  counts when it holds a DualShock 2) and hands both to the store and the log.
  `s_slotSource[slot]` (CPU thread) says who set each slot at this vsync. A
  timeline is a vector of tracks, one per slot, on one base; `tracks[0]` is
  "the timeline's port" of the 32-byte record. `restore_frame` reads
  `inputs_ports.bin` when its header is a version it knows and applies each
  recorded slot after the one-port record; a store without the file replays
  as before. Measured on one game and the BIOS: a log, its start state and a
  store made by 0.5.0 replay on 0.6.0 to the end hash and cycle counts 0.5.0
  recorded, so the change moved no timing.

## Breakpoint effectiveness by backend

- x86 EE/IOP recompilers: checks compiled in (breakpoints, block probes,
  memchecks, inline probes).
- Interpreters: breakpoint/memcheck checks only in Debug/Devel builds
  (`execI` under `PCSX2_DEVBUILD`); probes are not implemented for the
  interpreters. Upstream arm64 has only the interpreters, so a Release arm64
  build cannot use breakpoints, probes or memwatches.
  `capabilities.features.ee_breakpoints` / `probes` report this at run time.
