# Merging new upstream PCSX2 into the fork

The fork is upstream PCSX2 plus a small, marked set of changes. This page is
the procedure for moving it to a newer upstream commit: fetch, merge, check
each hook, rebuild, test. It names emulator files and functions;
[IMPLEMENTATION.md](IMPLEMENTATION.md) explains what each one does.

- Fork branch: `agent-debug`.
- Current base: upstream commit `ed0665a5cbd3166bd9b1b5a4a50d5f7722b7f880`
  (PCSX2 v2.9.217, 2026-12-05), save-state version `0x9A5D0000`.
- Upstream: `https://github.com/PCSX2/pcsx2.git`, branch `master`.
- `README.md` at the root is the fork's own file, not upstream's: when a merge
  or rebase conflicts in it, keep ours.

## Bases so far

A save state loads only in a build with the save-state version that wrote it
(`g_SaveVersion`, section 5), so each earlier base stays reachable as a branch.

| Base | Upstream commit | Save-state version | Branch that keeps the fork on it |
|---|---|---|---|
| PCSX2 v2.9.114 (2026-10-08) | `aa7ab4306e269075784c7ac3eb4b45e6e6c53445` | `0x9A590000` | `base/v2.9.114` |
| PCSX2 v2.9.217 (2026-12-05) | `ed0665a5cbd3166bd9b1b5a4a50d5f7722b7f880` | `0x9A5D0000` | `agent-debug` |

**The move from v2.9.114 to v2.9.217 changed the save-state version**
(`0x9A590000` to `0x9A5D0000`, four upstream bumps). Save states, checkpoints
written to disk, the state keyframes inside frame stores and recordings that
start from a state, when made before this update, load only with a build of
branch `base/v2.9.114`. The new build refuses them. Upstream also fixed
emulation details in that range (EE and VU flag and rounding cases, an
unaligned-load case in the EE recompiler, the IOP recompiler's memory
breakpoints), so an input recording from a cold boot made on the old base is
not guaranteed to replay tick for tick on the new one either. Make new
recordings and states with the new build; keep the old ones with a build of
`base/v2.9.114` ([BUILD.md](BUILD.md), "Building an earlier base").

**Do not send anything upstream from an agent.** Upstream's `AGENTS.md`
forbids automated posting on GitHub (pull requests, issues, comments) and
publishing AI-generated descriptions there. Fetch from upstream; push only to
your own fork.

## The save-state file, and what the bumps from v2.9.114 to v2.9.217 changed

How a state is organized (`pcsx2/SaveState.cpp`), so that the cost of loading
an older one can be judged:

- A state (`.p2s`, a checkpoint, a state keyframe in a frame store) is a zip
  archive. Entry `PCSX2 Savestate Version.id` holds `g_SaveVersion` (a `u32`,
  from `pcsx2/SaveState.h`) and the PCSX2 version string. `CheckVersion`
  refuses the whole archive when the stored value is newer than the build's or
  its upper 16 bits differ. Upstream only ever raises the upper 16 bits (the
  commits are tagged `[SAVEVERSION+]`), so in practice every bump refuses every
  older state. There is one version for the whole archive: no entry carries its
  own, and upstream keeps no code that reads an older layout.
- `PCSX2 Internal Structures.dat` is one unstructured byte stream written by
  `SaveStateBase::FreezeInternals`: raw copies of C++ structs and variables in a
  fixed order, with a few 32-byte text tags between groups (`BIOS`, `cpuRegs`,
  `Cycles`, `EE-Subsystems`, `IOP-Subsystems`, and tags inside the subsystems)
  that are checked on load. It holds the EE, IOP and FPU registers, the TLB,
  the event cycles, then the counters, GS registers, VU registers, VIF, SIF,
  IPU, GIF, scratchpad DMA and MTVU state, then the IOP counters, SIO and
  multitap state, the PS1 CD-ROM, the DVD drive, DECI2, input recording and
  file handles. A struct that grows or shrinks by one byte moves everything
  after it; the stream has no lengths or offsets.
- One entry per memory block, raw: `eeMemory.bin`, `iopMemory.bin`,
  `eeHwRegs.bin`, `iopHwRegs.bin`, `Scratchpad.bin`, `vu0Memory.bin`,
  `vu1Memory.bin`, `vu0MicroMem.bin`, `vu1MicroMem.bin`. Their layout is the
  console's, not the emulator's.
- One entry per plug-in style component, each its own serializer: `SPU2.bin`,
  `USB.bin`, `PAD.bin`, `GS.bin`, `Achievements.bin`; plus `Screenshot.png`.
- The fork adds one optional entry, `AgentDebugExact.bin`, listed right after
  `SPU2.bin`: a magic number, its **own** version (1 to 3; older ones still
  load), the SPU2 voices' decoded sample blocks, the input the pads held and
  the memory cards' seat. Its presence makes a load exact
  (`g_AgentDebugExactLoad`). The fork does not touch `g_SaveVersion` or the
  version check, and upstream ignores the entry.

The four bumps between the two bases, in order:

| Version | Upstream commit | What changed in the saved data |
|---|---|---|
| `0x9A5A` | `d69c14fde` "Core: Bump savestate version" (with the DualShock 1 pad, `b04b04906`) | `PAD.bin`: a new pad type was inserted into the `ControllerType` enum before DualShock 2, and the entry stores that enum as one byte per port. Same size and field order; the **meaning of a value** changed (1 was DualShock 2 and is now DualShock 1, and every later type moved up by one). A new serializer exists for the new type; the DualShock 2 block itself did not change |
| `0x9A5B` | `174fc2531` "CDVD: Address unchecked transfer accesses" | Internal Structures, PS1 CD-ROM struct (`cdr`): a new `u32 TransferRemaining` was carved out of the struct's reserved tail (`Unused` shrank by 4 bytes). Total size and every other offset are unchanged; an old state has zero there, and upstream's own load code already recomputes the field from the saved mode and transfer pointer |
| `0x9A5C` | `222285122` "VU: Change back nextBlockCycles to 32bit" | Internal Structures, VU registers (written field by field in `vuMicroFreeze`): `nextBlockCycles` went from 8 bytes to 4, once for VU0 and once for VU1. Everything after each one moves up by 4 bytes. The value is a small offset, so the old 8-byte value converts without loss |
| `0x9A5D` | `a8ef87f27` "Core: Remove FP control registers that don't exist" | Internal Structures, FPU register struct (`fpuRegs`, in the `cpuRegs` group): the 32-entry control-register array became the single `fcr31`. The struct is 124 bytes shorter and everything after it moves up. Only entry 31 was ever live (entry 0 was the constant revision), so nothing is lost |

All four are mechanical: one changed meaning, one field in reserved space, one
field narrowed, one array reduced to its live element. None needs information
an old state does not have. What a version-tolerant loader costs is not these
four rewrites but finding the byte offsets inside the unstructured stream (they
depend on everything written before them) and proving the result
([ROADMAP.md](ROADMAP.md), "States and recordings across emulator versions").
The same range also changed emulation code without changing the layout, which
no state conversion can undo; see "Bases so far".

## 1. Fetch

```sh
# once: name the upstream repository
git remote add upstream https://github.com/PCSX2/pcsx2.git
git remote set-url --push upstream no-push://disabled      # fetch only

git fetch upstream master
git fetch upstream --tags                                   # the version tags (v2.9.N)
git merge-base agent-debug upstream/master                 # the current base
git log --oneline agent-debug..upstream/master | wc -l     # how far behind
git describe --tags upstream/master                        # the new version
```

If your clone already has upstream under another remote name (for example
`origin`), use that name instead. If you keep a local `master` that mirrors
upstream, fast-forward it (`git branch -f master upstream/master` while on
`agent-debug`) and use `master` below.

Before changing anything, look at what the update brings, because two answers
decide how much work it is:

```sh
OLD=$(git merge-base agent-debug upstream/master)
git diff $OLD upstream/master -- pcsx2/SaveState.h | grep g_SaveVersion      # save-state version changed?
git diff --stat $OLD upstream/master -- .github/workflows/scripts/macos cmake/SearchForStuff.cmake   # dependencies changed?
git diff --stat $OLD upstream/master -- pcsx2/VMManager.cpp pcsx2/R5900.cpp pcsx2/R3000A.cpp \
    pcsx2/x86/ix86-32/iR5900.cpp pcsx2/x86/iR3000A.cpp pcsx2/SaveState.cpp pcsx2/SaveState.h \
    pcsx2/Counters.cpp pcsx2/IopCounters.cpp pcsx2/SPU2/spu2.cpp \
    pcsx2/GS/Renderers/Common/GSRenderer.cpp pcsx2/GS/GSUtil.cpp pcsx2/CMakeLists.txt \
    pcsx2-qt/QtHost.cpp pcsx2-qt/MainWindow.cpp tests/ctest/core/CMakeLists.txt \
    AGENTS.md README.md                                                  # which hooked files upstream touched
```

## 2. Merge or rebase

Before you start, make sure the working tree is clean and no emulator from
this checkout's build is running. Then keep the current state reachable: it is
the only source that can build an emulator for states made on the old base.

```sh
git branch base/v<old version> agent-debug     # for example base/v2.9.114; add a row to "Bases so far"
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

The first command must list the fourteen new files under `pcsx2/DebugTools/`
(`AgentConfig.cpp`, `AgentCore.cpp`, `AgentDebug.h`, `AgentDebugInternal.h`, `AgentInput.cpp`,
`AgentJson.h`, `AgentPathGuard.h`, `AgentRun.cpp`, `AgentStore.cpp`,
`AgentSymbols.cpp`, `AgentTaps.cpp`, `AgentWatch.cpp`, `DebugServer.cpp`,
`DebugServer.h`) and exactly these fifteen modified upstream files. One more
upstream file is changed outside `pcsx2` and `pcsx2-qt`:
`tests/ctest/core/CMakeLists.txt` (last row), next to the fork's own
`tests/ctest/core/agent_path_tests.cpp`. Check each hook is still in the
named function and still means the same:

| Upstream file | Marked edits | What the hook does | Conflict risk |
|---|---|---|---|
| `pcsx2/VMManager.cpp` | 5 | `CPUThreadInitialize`: `AgentDebug::OnCPUThreadInitialize()` then `DebugServer::StartFromEnvironment()`, after `ReloadPINE()`. `CPUThreadShutdown`: `DebugServer::Stop()`, `AgentDebug::OnCPUThreadShutdown()`. Start of `Shutdown`: `AgentDebug::OnVMShutdown()` (finish captures while memory is valid). `Execute`: `OnExecuteBoundary()` before `Cpu->Execute()` (returns without executing when a vsync stop is pending) and `OnExecuteReturned()` after it. `VSyncOnCPUThread`: `DebugServer::OnVSync()` after `Pad::UpdateMacroButtons()`, before `Patch::ApplyVsyncPatches()` | medium: a busy file |
| `pcsx2/R5900.cpp` | 2 | `isBreakpointNeeded`: also true for agent block-probe PCs (`IsEEProbePC`), for the PC and for a delay slot | low |
| `pcsx2/R3000A.cpp` | 2 | `psxIsBreakpointNeeded`: the same for the IOP (`IsIOPProbePC`) | low |
| `pcsx2/x86/ix86-32/iR5900.cpp` | 10 | `dynarecCheckBreakpoint`: `OnEEBreakpointCheck` halts at a stop probe. `dynarecMemcheck`: `OnEEMemcheck` logs a memwatch access and continues or halts. `recompileNextInstruction`: emits the inline probe call (`iFlushCall` + `OnEEInlineProbe`) for non-delay-slot instructions. `recRecompile`: the block scan's "next PC is already compiled, end the block here" test is skipped while `g_canonicalBlocks` is set. Whole probe blocks (0.8.0): `recRecompile` asks `KeepEEProbeBlockWhole` at the start PC, skips the "breakpoint = block of its own" exit and the scan's "stop before breakpoints" test for that PC, and emits the check (`encodeBreakpoint`) before the two skip paths; `recompileNextInstruction` does not emit it again (`s_agentWholeProbePC`) | **high**: recompiler block compilation changes often, and the canonical-blocks edit is one condition inside the scan loop |
| `pcsx2/x86/iR3000A.cpp` | 5 | `psxDynarecCheckBreakpoint`: `OnIOPBreakpointCheck`. `psxRecompileNextInstruction`: the inline probe call (`_psxFlushCall` + `OnIOPInlineProbe`). `iopRecRecompile`: the same canonical-blocks condition in its scan loop, and (0.8.0) the scan ends a block before an agent stop probe (`IOPProbeStartsBlock`) through the same `link_next_block` exit | **high**, as above |
| `pcsx2/SaveState.cpp` | 11 | `g_AgentDebugExactLoad` and the stashed pad and card blocks; `PreLoadPrep` clears them; `PostLoadPrep` calls `UpdateVSyncRate(!g_AgentDebugExactLoad)` and restores the pad inputs and card seats; class `SavestateEntry_AgentExact` (`AgentDebugExact.bin`) and its place in `SavestateEntries[]` right after the SPU2 entry; `SaveState_AddToZip` gains an explicit compression method and level; new `SaveState_ZipToDiskEx`, `SaveState_ZipToMemory`, `SaveState_UnzipFromMemory`; `SaveState_UnzipFromDisk` is split so that `SaveState_UnzipFromZip` does the work and sets the exact-load flag when the entry is present | **high**: the largest edit, and upstream changes this file with every save-state change |
| `pcsx2/SaveState.h` | 1 | declares `g_AgentDebugExactLoad`. The fork does not change `g_SaveVersion` | low for the edit; see "Save-state version" below |
| `pcsx2/Counters.cpp` | 1 | `rcntFreeze`: skip `cpuRcntSet()` on an exact load | low |
| `pcsx2/IopCounters.cpp` | 1 | `psxRcntFreeze`: skip `psxRcntUpdate()` on an exact load | low |
| `pcsx2/SPU2/spu2.cpp` | 2 | `spu2Output`: forwards each mixed sample to `OnSPU2Output` while the audio tap is active | low |
| `pcsx2/GS/Renderers/Common/GSRenderer.cpp` | 3 | `AgentSubmitWithoutPresent()` (a one-pixel readback every 4 vsyncs so GPU work is submitted) and, in `GSRenderer::VSync`, a branch taken while `g_skipPresent` is set, placed before upstream's own skip-present branch | medium: `VSync`'s present path changes now and then |
| `pcsx2/GS/GSUtil.cpp` | 1 | `GetPreferredRenderer`: Vulkan on macOS when built with `PCSX2_AGENT_NO_METAL_SHADERS` | low |
| `tests/ctest/core/CMakeLists.txt` | 1 | `agent_path_tests.cpp` in the `core_test` sources: the write-root guard's path rules, run by upstream's `unittests` target | low |
| `pcsx2/CMakeLists.txt` | 6 | the block before `pcsx2DebugToolsSources` that reads the fork's version and upstream base from `agent/python/pcsx2dbg/_version.py` and writes `<build>/common/include/AgentVersion.h` (included by `DebugServer.h`); the new sources and headers in `pcsx2DebugToolsSources` / `pcsx2DebugToolsHeaders`; option `PCSX2_AGENT_SKIP_METAL_SHADERS` (defines `PCSX2_AGENT_NO_METAL_SHADERS`, and skips the `.metallib` steps in `setup_main_executable`); option `PCSX2_AGENT_SIGN_APP` (adds `agent/scripts/sign_app.sh` to the `pcsx2-postprocess-bundle` target after macdeployqt) | medium: source lists and the macOS bundle steps change |
| `pcsx2-qt/QtHost.cpp` | 2 | `ParseCommandLineOptions`: `-agentdbg-port`, `-agentdbg-root`, `-agentdbg-lease`, `-agentdbg-nopresent` | low |
| `pcsx2-qt/MainWindow.cpp` | 2 | `onVMPaused` / `onVMResumed`: in `-nogui` mode, return at once when the VM state has already moved on | low |

The "marked edits" column is the number of lines the second command prints
for that file at the current base; a different number after a merge means an
edit was lost or duplicated. Outside the emulator tree the fork also adds a
short note at the top of upstream's `AGENTS.md` (re-apply it if upstream
rewrites that file) and replaces upstream's `README.md` with its own (keep
ours; upstream's text is not carried). A rebase or merge that applies without
a conflict proves nothing about the hooks: still run the three commands and
read each hook in its function (`git grep -n -p` prints the enclosing function
with each match).

## 4. Check the upstream APIs the engine calls

These are used by the fork's own files, so a change shows up as a compile
error or, worse, as changed behaviour. Confirm each still exists and means
the same:

- What runs, for `hello.game` (`writeGame` in `AgentCore.cpp`):
  `VMManager::GetDiscSerial`, `GetDiscCRC`, `GetCurrentCRC`, `GetTitle`,
  `GetDiscVersion`, `GetDiscELF`, `CDVDsys_GetSourceType()` with
  `CDVD_SourceType::NoDisc`, `GSDumpReplayer::IsReplayingDump()`, and the
  rule in `VMManager::UpdateDiscDetails` that a run without a disc has CRC 0
  unless an ELF was booted directly (the `kind` values depend on it).
  `BuildVersion::GitTagHi/Mid/Lo` give `emulator.pcsx2_version`.
- Pads, for the input files and timelines (`AgentInput.cpp`):
  `Pad::GetPad(unifiedSlot)` over slots 0..7, `PadBase::GetType`,
  `SetRawPressureButton`, `SetRawAnalogs`, `GetRawInput`, and the slot
  numbering of `sioConvertPortAndSlotToPad` (documented in FORMATS.md).
- Debugger: `CBreakPoints` (AddBreakPoint, AddMemCheck,
  ChangeMemCheckInstrumentation, GetBreakpoints, GetMemChecks, SetSkipFirst,
  Get/SetBreakpointTriggered, GetNumMemchecks), `MemCheck::totalHits`,
  `DebugInterface`, `MipsStackWalk::Walk`.
- Register files copied into the register blocks (`FillEERegBlock` and its
  IOP counterpart in `AgentCore.cpp`): `cpuRegs`, `fpuRegs`, `vuRegs`,
  `psxRegs`. The block layout is part of the protocol; when upstream changes a
  struct, change the copy, not the layout. (v2.9.217 replaced
  `fpuRegs.fprc[32]` with `fpuRegs.fcr31`; the block's FCR0 slot now holds the
  constant `FPU_REVISION`, the value the array held.)
- Input and cards: `Pad::ControllerType::DualShock2` (the engine drives only
  that pad type), `PadBase::SetRawPressureButton` / `SetRawAnalogs` /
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

- Rebuild the dependencies if upstream changed its dependency script (the
  third command in section 1; library versions are the variables at the top of
  `.github/workflows/scripts/macos/build-dependencies.sh`). The fork's
  `agent/scripts/build_deps_macos_x64.sh` wraps that script by editing lines of
  it, and prints the difference: read that output, because an edit whose line
  upstream rewrote is dropped without an error. Build the new prefix into a
  new folder or after moving the old one aside; an earlier base needs the
  prefix it was built with.
- Keep the old build: move `build-x64` aside (for example to
  `build-x64-base-v2.9.114`) rather than building over it. The app inside
  still runs from the new place and is the quickest way to load an old state.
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
  (`git grep -n "ed0665a5c\|2\.9\.217" -- agent AGENTS.md README.md`),
  including the top of this page, "Bases so far" and
  [IMPLEMENTATION.md](IMPLEMENTATION.md). `UPSTREAM_BASE_TAG` and
  `UPSTREAM_BASE_COMMIT` in `agent/python/pcsx2dbg/_version.py` are the
  machine-read copy: the build puts them into `hello.emulator.base`, and
  `test_bios.py` compares.
- Record what was built and which tests ran on the new base, with counts
  ([BUILD.md](BUILD.md), [TESTS.md](TESTS.md), the root `README.md`).
- Add a [CHANGELOG.md](CHANGELOG.md) entry: the new base, a save-version
  change if there was one, and anything whose behaviour changed. Raise the
  fork's version (`__version__` in `agent/python/pcsx2dbg/_version.py`, the
  one place it is written; [API.md](API.md#versions)) when behaviour visible
  to clients changed.
- If the file or hook lists changed, update [IMPLEMENTATION.md](IMPLEMENTATION.md)
  and the table in step 3.
- If MCP tools changed, regenerate the tool list:
  `python3 agent/mcp-server/pcsx2_agent_mcp.py --dump-tools-md > agent/docs/MCP_TOOLS.md`.

## CI on this fork

The fork has three workflows of its own, all named `agent-*.yml` so that they
never collide with an upstream file ([TESTS.md](TESTS.md#continuous-integration)
says what they prove):

| Workflow | Runs on | Does |
|---|---|---|
| `agent-ci.yml` | pushes and pull requests to `agent-debug` that touch `agent/`, `README.md`, `AGENTS.md` or the workflow | the emulator-free checks on Linux, macOS and Windows with Python 3.10 and 3.15 |
| `agent-syntax.yml` | pushes and pull requests to `agent-debug` that touch `pcsx2/` sources (so also every upstream merge) | parses the engine and the hooked upstream files with clang and GCC on Linux, no dependency build (about a minute) |
| `agent-build.yml` | by hand, and Saturdays 05:17 UTC | compiles the emulator with the engine on Linux (clang) and Windows (MSVC through CMake) by calling upstream's reusable build workflows |

Upstream's workflow files are left exactly as upstream wrote them (deleting or
editing them would conflict on every merge). The ones that would start by
themselves on a fork are **disabled through the GitHub API** instead; that
state lives in the repository's settings on GitHub, not in git.

| Upstream workflow | Trigger | On this fork | Why |
|---|---|---|---|
| `linux_build_matrix.yml`, `macos_build_matrix.yml`, `windows_build_matrix.yml` | every push to any branch, pull requests | **disabled** (2026-12-05) | they build every configuration (ten jobs) on each push and upload the packages; the first push of a fork branch started all three |
| `cron_clean_caches.yml` | daily schedule | disable when GitHub lists it | deletes this repository's Actions caches on its own rule; `agent-build.yml` relies on the dependency caches |
| `lint_gamedb.yml` | pushes that change `GameIndex.yaml` | disable when listed | would run on every upstream merge; the file is upstream's |
| `check_pr_commits.yml`, `triage_pr.yml`, `windows_deps_dispatch.yml` | `pull_request_target` | disable when listed | they label, check or dispatch for upstream's review process; the last one would call another repository with a secret this fork does not have |
| `release_cut_new.yml` | pushes to `master`, by hand | disable when listed | cuts releases; its jobs are guarded by `github.repository == 'PCSX2/pcsx2'`, but nothing here should be able to start it |
| `cron_publish_flatpak.yml`, `cron_update_base_translation.yml`, `cron_update_controller_db.yml` | schedules | disable when listed | guarded the same way: every run would be an empty one |
| `linux_build_qt.yml`, `windows_build_qt.yml`, `windows_deps_build.yml`, `macos_build.yml`, `linux_build_flatpak.yml` | `workflow_call` only | left enabled | they never start by themselves; `agent-build.yml` calls the first four |

"Disable when GitHub lists it": the API only knows a workflow once GitHub has
seen it start (or scheduled it), and on 2026-12-05 it listed just the three
build matrices, which a push had started. The others are not on the list yet,
so they could not be disabled; none of them can post to upstream or publish
anything from a fork (their jobs are either guarded by the repository name or
act on this repository only). After each push that could register more of
them (the first push of `agent-debug` with Actions enabled, a push of
`master`, an upstream merge that adds workflows, the first pull request), run:

```sh
agent/scripts/disable_upstream_workflows.sh OWNER/REPO            # shows what it would do
agent/scripts/disable_upstream_workflows.sh OWNER/REPO --apply    # disables every upstream workflow that is active
```

It keeps `agent-*.yml` and the reusable build workflows, and refuses to run
against upstream's repository. (Run on 2026-12-05 without `--apply`: it kept
the two fork workflows and reported the three matrices as already disabled.)
To undo one: `gh api -X PUT repos/OWNER/REPO/actions/workflows/<id>/enable`.

Nothing in the fork's workflows can write to upstream: they have
`permissions: contents: read`, use no secrets, and their jobs carry
`if: github.repository != 'PCSX2/pcsx2'`, so even a pull request that carried
these files to upstream would run nothing there.

After an upstream merge, check that upstream did not change the inputs of the
reusable workflows `agent-build.yml` calls (`jobName`, `artifactPrefixName`,
`compiler`, `cmakeflags`, `buildAppImage`; `configuration`, `buildSystem`),
then start `agent-build.yml` by hand: it is the only check that the engine
still compiles with compilers other than Apple's clang.
