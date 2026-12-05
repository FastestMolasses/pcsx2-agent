# Roadmap

What is open, most useful first within each group, with one line on what it
would take. Nothing here is promised or scheduled; "today" says what exists so
that you can work around the gap. Changes that landed are in
[CHANGELOG.md](CHANGELOG.md); how to contribute is in
[CONTRIBUTING.md](CONTRIBUTING.md).

## 1. Starting on a new game

| Open | Today | What it would take |
|---|---|---|
| `profile discover` checked on more games (a 30 fps game, a threaded one, a game whose loop differs per mode) | run on the test program and once on one commercial game ([PROFILES.md](PROFILES.md#the-automated-way-profile-discover)); its counter ranking was changed after that run and re-run on the test program only | one discovery run per game with a hand-made profile to compare with (`test_discover.py --iso --profile` prints ranks) |
| A test program that reads the pad | `agent/tests/testprog` ignores the controller, so "a pad block is found" and pad latency have no test in this repository | the BIOS's pad modules plus an RPC layer in the hand-assembled program, or a second program built with an open SDK |
| The v1 hold for several pad slots at once (`pad_set`, `pad_press`, `step_ticks {pad}`) | one slot per call; two controllers go through `input_timeline {ports}` | a hold per slot in the engine's v1 pad injection and `ports` in the three commands; the input log already records every slot |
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
| No observer effect for a stop probe at a PC a path runs through | free at a branch target since 0.8.0; at a run-through PC that path's block ends there ([DETERMINISM.md](DETERMINISM.md)) | the check emitted inside the block, with a halt that resumes the rest of that block |
| Block coverage (which branch targets ran) | count probes on chosen PCs; `discover` finds loop heads by scanning RAM | a hook where the recompiler registers a block, and a command that lists them |
| Event logs: CDVD commands, SIF DMA and RPC, EE/IOP DMA, syscalls, interrupts, IOP module loads | not recorded; frame stores show their effects on memory | one record type per event at the existing call sites, written like the call trace |
| IOP memwatch; memwatch at scale | EE only, at most 16, every memory instruction its own block while armed | the IOP recompiler's memory paths; a page-table check instead of a compare pair per watch |
| A capture estimate measured from the scene; ring-mode captures | fixed planning figures with a margin; captures stop at their limits | measure the first frames; a segment ring in the store writer |
| MMIO reads through the hardware handlers; PINE MMIO | `mem_read` reads the register arrays without running handlers | an opt-in read that runs the handler, marked as an external mutation |
| A field tap for a chosen frame buffer at a chosen PC; a de-swizzle helper for raw GS memory | `gs_field` reads the displayed circuit; `gs_vram` gives raw memory | a probe action that reads GS memory on the GS thread; the block tables in `pcsx2dbg` |
| Analog button pressure in input records; controllers on multitap slots from the launcher | pressed/released masks; slots 2..7 need `ini_overrides` | a pressure byte per button in a new record format; launcher settings for the multitap |
| Transport extras (request ids, batches, pushed stop events); a shared-memory view of guest RAM | one reply per request, in order; bulk reads over TCP (32 MiB in about 50 ms) | a framing change behind a capability flag; a mapped file per instance |
| Analysis helpers: bisecting an input script, branch-and-compare automation, a sampling profiler | `diverge`, `history`, `first_where` | client-side code over checkpoints and frame stores |

## 5. Verification

| Open | Today | What it would take |
|---|---|---|
| CI that starts an emulator | CI runs the emulator-free tests on three systems and compiles the engine on Linux and Windows, but must not have a BIOS | a self-hosted runner with the owner's BIOS |
