# Merging new upstream PCSX2 into the fork

The fork is upstream PCSX2 plus a small, marked set of changes. This page is
the procedure for moving it to a newer upstream commit: fetch, merge, check
each hook, rebuild, test. It names emulator files and functions;
[IMPLEMENTATION.md](IMPLEMENTATION.md) explains what each one does.

- Fork branch: `agent-debug`.
- Current base: upstream commit `aa7ab4306e269075784c7ac3eb4b45e6e6c53445`
  (PCSX2 v2.9.114).
- Upstream: `https://github.com/PCSX2/pcsx2.git`, branch `master`.

**Do not send anything upstream from an agent.** Upstream's `AGENTS.md`
forbids automated posting on GitHub (pull requests, issues, comments) and
publishing AI-generated descriptions there. Fetch from upstream; push only to
your own fork.

## 1. Fetch

```sh
# once: name the upstream repository
git remote add upstream https://github.com/PCSX2/pcsx2.git
git remote set-url --push upstream no-push://disabled      # fetch only

git fetch upstream
git merge-base agent-debug upstream/master                 # the current base
git log --oneline agent-debug..upstream/master | wc -l     # how far behind
```

If your clone already has upstream under another remote name (for example
`origin`), use that name instead.

## 2. Merge or rebase

Before you start, make sure the working tree is clean and no emulator from
this checkout's build is running.

```sh
git switch agent-debug

# either: keep history, one merge commit (best for a published branch)
git merge upstream/master

# or: replay the fork's commits on top (linear history; rewrites the branch)
git rebase upstream/master
```

The fork touches few upstream files, so most merges conflict in at most a
handful of places. Resolve each conflict by keeping upstream's new code and
re-applying the fork's edit around it; every fork edit is marked with the
comment `agent-debug fork` (two one-line edits in the recompilers say `Fork:`).
The fork's own files (`pcsx2/DebugTools/Agent*`, `DebugServer.*`, `agent/`)
never conflict, but may stop compiling when an upstream API they call changes
(step 4).

## 3. Check every hook

List what the fork changes in upstream's tree, against the new base:

```sh
git diff --name-status "$(git merge-base agent-debug upstream/master)" agent-debug -- pcsx2 pcsx2-qt
git grep -n "agent-debug fork\|Fork:" -- pcsx2 pcsx2-qt ':!pcsx2/DebugTools'
git grep -n "AgentDebug::\|DebugServer::" -- pcsx2 pcsx2-qt ':!pcsx2/DebugTools'
```

The first command must list the twelve new files under `pcsx2/DebugTools/`
(`AgentCore.cpp`, `AgentDebug.h`, `AgentDebugInternal.h`, `AgentInput.cpp`,
`AgentJson.h`, `AgentRun.cpp`, `AgentStore.cpp`, `AgentSymbols.cpp`,
`AgentTaps.cpp`, `AgentWatch.cpp`, `DebugServer.cpp`, `DebugServer.h`) and
exactly these fifteen modified upstream files. Check each hook is still in the
named function and still means the same:

| Upstream file | Marked edits | What the hook does | Conflict risk |
|---|---|---|---|
| `pcsx2/VMManager.cpp` | 5 | `CPUThreadInitialize`: `AgentDebug::OnCPUThreadInitialize()` then `DebugServer::StartFromEnvironment()`, after `ReloadPINE()`. `CPUThreadShutdown`: `DebugServer::Stop()`, `AgentDebug::OnCPUThreadShutdown()`. Start of `Shutdown`: `AgentDebug::OnVMShutdown()` (finish captures while memory is valid). `Execute`: `OnExecuteBoundary()` before `Cpu->Execute()` (returns without executing when a vsync stop is pending) and `OnExecuteReturned()` after it. `VSyncOnCPUThread`: `DebugServer::OnVSync()` after `Pad::UpdateMacroButtons()`, before `Patch::ApplyVsyncPatches()` | medium: a busy file |
| `pcsx2/R5900.cpp` | 2 | `isBreakpointNeeded`: also true for agent block-probe PCs (`IsEEProbePC`), for the PC and for a delay slot | low |
| `pcsx2/R3000A.cpp` | 2 | `psxIsBreakpointNeeded`: the same for the IOP (`IsIOPProbePC`) | low |
| `pcsx2/x86/ix86-32/iR5900.cpp` | 5 | `dynarecCheckBreakpoint`: `OnEEBreakpointCheck` halts at a stop probe. `dynarecMemcheck`: `OnEEMemcheck` logs a memwatch access and continues or halts. `recompileNextInstruction`: emits the inline probe call (`iFlushCall` + `OnEEInlineProbe`) for non-delay-slot instructions. `recRecompile`: the block scan's "next PC is already compiled, end the block here" test is skipped while `g_canonicalBlocks` is set | **high**: recompiler block compilation changes often, and the canonical-blocks edit is one condition inside the scan loop |
| `pcsx2/x86/iR3000A.cpp` | 4 | `psxDynarecCheckBreakpoint`: `OnIOPBreakpointCheck`. `psxRecompileNextInstruction`: the inline probe call (`_psxFlushCall` + `OnIOPInlineProbe`). `iopRecRecompile`: the same canonical-blocks condition in its scan loop | **high**, as above |
| `pcsx2/SaveState.cpp` | 11 | `g_AgentDebugExactLoad` and the stashed pad and card blocks; `PreLoadPrep` clears them; `PostLoadPrep` calls `UpdateVSyncRate(!g_AgentDebugExactLoad)` and restores the pad inputs and card seats; class `SavestateEntry_AgentExact` (`AgentDebugExact.bin`) and its place in `SavestateEntries[]` right after the SPU2 entry; `SaveState_AddToZip` gains an explicit compression method and level; new `SaveState_ZipToDiskEx`, `SaveState_ZipToMemory`, `SaveState_UnzipFromMemory`; `SaveState_UnzipFromDisk` is split so that `SaveState_UnzipFromZip` does the work and sets the exact-load flag when the entry is present | **high**: the largest edit, and upstream changes this file with every save-state change |
| `pcsx2/SaveState.h` | 1 | declares `g_AgentDebugExactLoad`. The fork does not change `g_SaveVersion` | low for the edit; see "Save-state version" below |
| `pcsx2/Counters.cpp` | 1 | `rcntFreeze`: skip `cpuRcntSet()` on an exact load | low |
| `pcsx2/IopCounters.cpp` | 1 | `psxRcntFreeze`: skip `psxRcntUpdate()` on an exact load | low |
| `pcsx2/SPU2/spu2.cpp` | 2 | `spu2Output`: forwards each mixed sample to `OnSPU2Output` while the audio tap is active | low |
| `pcsx2/GS/Renderers/Common/GSRenderer.cpp` | 3 | `AgentSubmitWithoutPresent()` (a one-pixel readback every 4 vsyncs so GPU work is submitted) and, in `GSRenderer::VSync`, a branch taken while `g_skipPresent` is set, placed before upstream's own skip-present branch | medium: `VSync`'s present path changes now and then |
| `pcsx2/GS/GSUtil.cpp` | 1 | `GetPreferredRenderer`: Vulkan on macOS when built with `PCSX2_AGENT_NO_METAL_SHADERS` | low |
| `pcsx2/CMakeLists.txt` | 5 | the new sources and headers in `pcsx2DebugToolsSources` / `pcsx2DebugToolsHeaders`; option `PCSX2_AGENT_SKIP_METAL_SHADERS` (defines `PCSX2_AGENT_NO_METAL_SHADERS`, and skips the `.metallib` steps in `setup_main_executable`); option `PCSX2_AGENT_SIGN_APP` (adds `agent/scripts/sign_app.sh` to the `pcsx2-postprocess-bundle` target after macdeployqt) | medium: source lists and the macOS bundle steps change |
| `pcsx2-qt/QtHost.cpp` | 2 | `ParseCommandLineOptions`: `-agentdbg-port`, `-agentdbg-root`, `-agentdbg-lease`, `-agentdbg-nopresent` | low |
| `pcsx2-qt/MainWindow.cpp` | 2 | `onVMPaused` / `onVMResumed`: in `-nogui` mode, return at once when the VM state has already moved on | low |

The "marked edits" column is the number of lines the second command prints
for that file at the current base; a different number after a merge means an
edit was lost or duplicated. Outside the emulator tree the fork also adds a
short note at the top of upstream's `AGENTS.md`; re-apply it if upstream
rewrites that file.

## 4. Check the upstream APIs the engine calls

These are used by the fork's own files, so a change shows up as a compile
error or, worse, as changed behaviour. Confirm each still exists and means
the same:

- Debugger: `CBreakPoints` (AddBreakPoint, AddMemCheck,
  ChangeMemCheckInstrumentation, GetBreakpoints, GetMemChecks, SetSkipFirst,
  Get/SetBreakpointTriggered, GetNumMemchecks), `MemCheck::totalHits`,
  `DebugInterface`, `MipsStackWalk::Walk`.
- Input and cards: `PadBase::SetRawPressureButton` / `SetRawAnalogs` /
  `GetRawInput` / `GetButtons`; `mcds[port][slot]` with `_mcd::term` and
  `autoEjectTicks`, `Terminator::READY` / `NOT_READY`, `FileMcd_IsPresent`,
  `FileMcd_GetCRC`, `sioConvertPortAndSlotToPad`, and the order of
  `Sio2::DoState`'s checksum test relative to `PostLoadPrep`.
- Save states: `SaveState_DownloadState`, the save-state entry list and the
  structure of `SaveState_UnzipFromDisk`, `BaseSavestateEntry`,
  `VMManager::Internal::ClearCPUExecutionCaches` / `HasBootedELF`,
  `mmap_ResetBlockTracking`, `rcntFreeze` / `psxRcntFreeze` / `PostLoadPrep`.
- SPU2: `spu2Output`, `V_Voice::SBuffer`, `pcm_cache_data`,
  `pcm_DecodedSamplesPerBlock`.
- GS: `MTGS::RunOnGSThread` / `WaitGS`, `GSState::Flush` /
  `InvalidateLocalMem`, `GSLocalMemory::m_psm[].rp`, the GS devices still
  submitting GPU work in `EndPresent` and on a download texture's `Flush`
  (`AgentSubmitWithoutPresent` relies on the latter), `GSDevice::AgePool` /
  `CreateRenderTarget` / `CreateDownloadTexture` / `Recycle`.
- VM and host: `VMManager::SetPaused` / `SetState` / `GetState`,
  `EmuThread::shutdownVM` (the agent exit mirrors it), batch mode quitting in
  `MainWindow::onVMStopped`, `Host::RunOnCPUThread`, `Host::InNoGUIMode`.
- Recompilers: `recompileNextInstruction` + `iFlushCall`,
  `psxRecompileNextInstruction` + `_psxFlushCall`, `Cpu->Clear` /
  `psxCpu->Clear` semantics (physical addresses, `maxrecmem`),
  `recExitExecution`, `Cpu->ExitExecution`.

## 5. Likely trouble spots

- **Save-state version.** Check `g_SaveVersion` in `pcsx2/SaveState.h`. When
  upstream raises it, every save state made before the merge is refused by the
  new build: `.p2s` files, the state keyframes inside frame stores (so
  `restore_frame` no longer works on old stores; their page data, fields and
  inputs remain readable offline) and anything a project built on them. Say so
  in the changelog, and regenerate the states you depend on with the new
  build. The `AgentDebugExact.bin` entry has its own version number and is
  not affected.
- **Did upstream fix what the exact entry works around?** If upstream starts
  saving the SPU2 decode cache, the pad input or the memory cards' terminator,
  or changes what the counters' freeze functions recompute on load, re-derive
  the entry instead of keeping both mechanisms
  ([DETERMINISM.md](DETERMINISM.md), "Fork fixes that make save states exact").
- **Recompiler block compilation.** If the block scan in `recRecompile` or
  `iopRecRecompile` is restructured, re-apply the rule rather than the line: a
  block's extent must not depend on which other PCs already have compiled
  code. Then confirm `recClear`'s backwards walk still handles a block that
  starts inside another one. `test_restore.py` is the test for this; its
  control instance (upstream block shapes) should still diverge.
- **CMake.** New upstream source lists or a reworked macOS bundle step can
  drop the fork's sources, the Metal-shader option or the signing step
  silently: a build that links but has no DebugServer listening on port 21512
  means the sources or the `VMManager` hooks were lost.
- **Presentation.** If `GSRenderer::VSync` or the devices' `EndPresent`
  change, re-check that the no-present branch still does everything the
  present path does except the copy to the window. `test_bios.py` measures the
  memory footprint over 3,000 vsyncs with presentation off.
- **Shutdown.** If `EmuThread::shutdownVM` or `MainWindow::onVMStopped`
  change, re-check the agent exit. `test_bios.py` checks that `shutdown` ends
  the emulator within 5 s after 1,500 stops.

## 6. Rebuild

Follow [BUILD.md](BUILD.md).

- Rebuild the dependencies only if upstream changed its dependency scripts
  (`git diff ORIG_HEAD -- .github/workflows/scripts`); the fork's
  `agent/scripts/build_deps_macos_x64.sh` wraps upstream's macOS script.
- Reconfigure and rebuild the emulator. After a compiler update, delete the
  precompiled headers in the build folder first.
- Do not rebuild or re-sign the app while an emulator from that build folder
  is running; take the run lock for the link and signing steps.

The fork has been built and run only on macOS on Apple Silicon, as an x86_64
build under Rosetta 2. Linux, Windows and native arm64 builds are unverified.

## 7. Test

Run everything in [TESTS.md](TESTS.md), in this order, and stop at the first
failure:

1. `test_offline.py` and `test_sessions.py` (no emulator).
2. `v1_smoke.py --full` (v1 replies still byte-compatible), `test_bios.py`,
   `test_mcp.py` (emulator build + your BIOS).
3. `test_game.py`, `test_step.py` and `test_restore.py` with your own game,
   profile and a state saved by the **new** build. These are the determinism
   checks; a merge that moves event timing shows up here and nowhere else.

A test that prints `SKIPPED` has proved nothing: supply its inputs.

## 8. Record the result

- Update the base commit and PCSX2 version wherever they are cited
  (`git grep -n aa7ab4306 -- agent AGENTS.md`), including the top of this page
  and [IMPLEMENTATION.md](IMPLEMENTATION.md).
- Add a [CHANGELOG.md](CHANGELOG.md) entry: the new base, a save-version
  change if there was one, and anything whose behaviour changed. Raise
  `DebugServer::SERVER_VERSION` (`pcsx2/DebugTools/DebugServer.h`) when
  behaviour visible to clients changed.
- If the file or hook lists changed, update [IMPLEMENTATION.md](IMPLEMENTATION.md)
  and the table in step 3.
- If MCP tools changed, regenerate the tool list:
  `python3 agent/mcp-server/pcsx2_agent_mcp.py --dump-tools-md > agent/docs/MCP_TOOLS.md`.
