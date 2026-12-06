# Roadmap

What is open, most useful first within each group, with one line on what it
would take. Nothing here is promised or scheduled; "today" says what exists so
that you can work around the gap. Changes that landed are in
[CHANGELOG.md](CHANGELOG.md); how to contribute is in
[CONTRIBUTING.md](CONTRIBUTING.md).

## 1. Starting on a new game

| Open | Today | What it would take |
|---|---|---|
| `profile discover` checked on more games: one at half the field rate or one that lags, a threaded one, a game whose loop differs per mode | right in every proposal on the test program and its discovery variant, and on one commercial game in three states (`test_discover.py`, 18/18 each: tick PC, loop counter, vsync counter, pad word and latency are the hand-made profile's; [PROFILES.md](PROFILES.md#measured)). On that game 19 to 27 words written by another thread stay undecided between "counts ticks" and "counts vsyncs", because it never took more than one vsync per pass in the states measured | one discovery run per game with a hand-made profile to compare with (`test_discover.py --iso --profile` prints ranks and classes, and why a word was missed); a state that lags given through `states` decides the undecided counters by counting |
| Counters that are not an aligned u32 in main memory or the scratchpad | not searched; the reply says so (`not_scanned`) | byte and half-word series in the snapshot comparison; 64-bit and float counters |
| A test program that reads the pad | the discovery variant (`build.py --discover`) has a pad chain whose first word a test writes in place of a pad library (`SimulatedPad`): the chain analysis, the latency per link and `profile verify`'s pad check are tested; a controller's way through the BIOS's pad modules is not | the BIOS's pad modules plus an RPC layer in the hand-assembled program, or a second program built with an open SDK |
| v1 `pad_set` and `pad_press` for several pad slots at once | one slot per call; `step_ticks {pads}` (0.11.0) and `input_timeline {ports}` hold several | `ports` in the two v1 commands would change v1 replies; a v2 `pad_hold` command over the per-slot holds that `step_ticks {pads}` already uses |
| A state of another game refused at launch (`pcsx2_launch {statefile}`) and by the engine's `state_load` itself | the file names its game (`pcsx2_state {action:"info"}`), and the MCP `load` action refuses another game's state; a direct `state_load` and a launch do not check | the launcher comparing `state_info(...).game` with the profile's serial before starting; the same comparison inside the engine's load |
| Symbol names in `pcsx2_store` queries | numeric addresses only | resolve through the loaded symbol sets in the bridge |

## 2. Platforms

| Open | Today | What it would take |
|---|---|---|
| An engine path without the x86-64 recompilers (probes, ticks and stops in the interpreters) | the layer exists only in the x86-64 recompilers; Apple Silicon builds are x86_64 under Rosetta 2, which Apple plans to phase out | the probe, tick and memwatch checks in the EE and IOP interpreters' fetch loops, with a timing contract of their own; it is also the way to native arm64 |
| Run the emulator on Windows and Linux (launch paths, hidden window, process ownership, the write-root guard's link test) | the engine compiles on both in CI (MSVC and clang, [TESTS.md](TESTS.md#continuous-integration)); the emulator was never started there | a machine of each kind with a BIOS: `test_bios.py`, `test_mcp.py` and the game tests on the test program |
| A dependency build in a neutral path | the dependency prefix is built inside the checkout, so binaries embed that path | build the prefix under a fixed folder (`/opt` or a temp folder); needed before binaries are published |
| The Windows project files (`pcsx2/pcsx2.vcxproj`) list the engine's sources | only the CMake build compiles the engine | add the `Agent*` and `DebugServer` files to the project and its filters |
| `test_bios.py`'s memory-footprint check outside macOS | it uses the macOS `footprint` tool; elsewhere the numbers are recorded without a check | the resident-set figure from `psutil` or `/proc` |

## 3. States and recordings across emulator versions

A state loads only in a build with the save-state version that wrote it, and
upstream raises that version from time to time
([UPSTREAM_SYNC.md](UPSTREAM_SYNC.md) lists each change).

| Open | Today | What it would take |
|---|---|---|
| Per-bump migrations | refused with the reason; regenerate the state with this build | a registry mapping each old version to a function that rewrites the archive entries that changed, each shipped with a proof (the migrated state and the original run N ticks in their builds and give equal per-tick tables); the bumps so far were mechanical, the work is locating the changed bytes in the unstructured `PCSX2 Internal Structures.dat` stream |
| Regeneration by replay for recordings that were not made boot-rooted | boot-rooted recordings exist and regenerate on another build (`pcsx2dbg.recording`, [RECIPES.md](RECIPES.md#15-a-recording-that-outlives-the-emulator-version); measured across the two bases in [UPSTREAM_SYNC.md](UPSTREAM_SYNC.md#what-survives-an-upstream-update-measured)). A project's older takes (state-rooted, pads sent per tick by a script) have no boot prefix and no input log | a converter from a project's per-tick pad scripts to takes of a recording (`tick`-indexed tracks), plus one new boot-rooted take that reaches the first old take's start, checked by that take's recorded words |
| Memory-card images at the end of a take | the images an instance starts with travel with the recording; a take recorded in another process from an end state uses whatever cards that instance has | flush and copy the cards at `finish` (the emulator writes them lazily), and give them to the launch that continues |
| A third alignment for games that tick while they wait | `vsync` and `tick` ([DETERMINISM.md](DETERMINISM.md#recordings-across-emulator-versions)); a game whose loop keeps ticking during a load gains or loses ticks when timing changes | re-anchoring at chosen words (for example a scene id changing), so that each section is tick-keyed from its own anchor |
| A version-independent state format | not planned | it would replace upstream's serialization in dozens of files (a permanent merge conflict) |

## 4. Engine

| Open | Today | What it would take |
|---|---|---|
| Memory writes at a PC inside the one-request tick (`step_ticks` with pokes) | `run {until:{pc}}` + `mem_write` + `run` (three requests, [RECIPES.md](RECIPES.md) section 1) | a `pokes` list applied by the stop probe's handler |
| No observer effect for a stop probe at a PC a path runs through | free at a branch target since 0.8.0; at a run-through PC that path's block ends there ([DETERMINISM.md](DETERMINISM.md)); measured drift 0 to 1 EE cycle, flagged by `path_may_run_through` | the design below ("An exact stop probe inside a block"); not attempted: it needs a second way into a compiled block and a new field in the fork's state entry |
| Block coverage (which branch targets ran) | count probes on chosen PCs; `discover` finds loop heads by scanning RAM | a hook where the recompiler registers a block, and a command that lists them |
| Event logs: CDVD commands, SIF DMA and RPC, EE/IOP DMA, syscalls, interrupts, IOP module loads | not recorded; frame stores show their effects on memory | one record type per event at the existing call sites, written like the call trace |
| IOP memwatch; memwatch at scale | EE only, at most 16, every memory instruction its own block while armed | the IOP recompiler's memory paths; a page-table check instead of a compare pair per watch |
| A capture estimate measured from the scene; ring-mode captures | fixed planning figures with a margin; captures stop at their limits | measure the first frames; a segment ring in the store writer |
| MMIO reads through the hardware handlers; PINE MMIO | `mem_read` reads the register arrays without running handlers | an opt-in read that runs the handler, marked as an external mutation |
| A field tap for a chosen frame buffer at a chosen PC; a de-swizzle helper for raw GS memory | `gs_field` reads the displayed circuit; `gs_vram` gives raw memory | a probe action that reads GS memory on the GS thread; the block tables in `pcsx2dbg` |
| Analog button pressure in input records; controllers on multitap slots from the launcher | pressed/released masks; slots 2..7 need `ini_overrides` | a pressure byte per button in a new record format; launcher settings for the multitap |
| Transport extras (request ids, batches, pushed stop events); a shared-memory view of guest RAM | one reply per request, in order; bulk reads over TCP (32 MiB in about 50 ms) | a framing change behind a capability flag; a mapped file per instance |
| Analysis helpers: bisecting an input script, branch-and-compare automation, a sampling profiler | `diverge`, `history`, `first_where` | client-side code over checkpoints and frame stores |

### An exact stop probe inside a block (design note)

Why ending the block at the probe can never be exact, however the cycles are
split: inside a block the guest sees the cycle count of the block's **start**
(a timer read in the second half of a block samples the value from before the
first half), the block's cycles are scaled and rounded once at its end, and
events are tested only there. A block cut at the probe PC moves all three for
the path that runs through: the second half sees a later count, two roundings
replace one, and (EE, more than 6 instructions before the cut) an event test
is added. So the path that runs through must keep **one block**, compiled as
without the probe, and the probe must be a check inside it:

1. **The check.** At the probe PC inside the block: flush every cached
   register and constant (what an inline count probe already does, measured to
   be neutral), store the PC, call the stop handler. No cycle is added and no
   event is tested there. The path that jumps to the PC keeps today's whole
   block that starts at it.
2. **The halt.** A halt there leaves the machine in the middle of a block:
   `pc` is the probe PC, the cycle counters still hold the block's start. The
   stop must say so (a flag and the block's start PC), because that state is
   not a block boundary.
3. **The resume.** Continuing must run the rest of that same block, so that
   its end adds the whole block's cycles once and tests events once. That is
   a second entry into the compiled block, placed right after the check
   (legal because everything was flushed), reached through a one-shot
   override of the dispatcher instead of the block that starts at the PC.
   After a cache drop (`jit_reset`, a state load) the block is compiled again
   from its start PC, which is deterministic with canonical blocks, and the
   entry is looked up again.
4. **States.** A state saved at such a halt must carry the block's start PC
   (in the fork's own `AgentDebugExact.bin` entry, so upstream's format does
   not change); a load restores the override. Loaded by upstream or by an
   older engine, the same file resumes at a block boundary and differs by the
   dropped part of the block: the state's side file has to say that it was
   saved inside a block.
5. **The IOP** needs the same three pieces in its recompiler (upstream's
   in-place breakpoint check there drops the block's earlier cycles on a
   halt, which is why 0.8.0 made IOP stop probes start a block).
6. **Versioning.** A new `timing_model` value (4) and a third
   `probe_blocks` shape; models 2 and 3 stay selectable so that recordings
   made with a run-through probe armed under them replay as recorded.
7. **Acceptance.** `test_exactness.py`'s run-through metric becomes a check:
   armed against unarmed, halting at every hit against never halting, a save
   at the halt restored in another process, each equal in every vsync's
   cycles and hashes and in the end state; recordings made under models 2 and
   3 with such a probe armed still replay identically under their own model.

## 5. Verification

| Open | Today | What it would take |
|---|---|---|
| CI that starts an emulator | CI runs the emulator-free tests on three systems and compiles the engine on Linux and Windows, but must not have a BIOS | a self-hosted runner with the owner's BIOS |
