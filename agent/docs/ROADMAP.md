# Roadmap

What is not done. Nothing here is promised or scheduled; each item says what
exists today so that you can work around the gap. Changes that landed are in
[CHANGELOG.md](CHANGELOG.md); how to contribute is in
[CONTRIBUTING.md](CONTRIBUTING.md).

## Platforms and verification

| Item | Today |
|---|---|
| Verify the Linux launch path (hidden run on a virtual X display, `PCSX2_AGENT_DISPLAY`) | the code exists, never run; the build is untested there too ([BUILD.md](BUILD.md)) |
| Verify the Windows launch path (hidden start-up window, `psutil` for process ownership, the write-root and free-disk checks) | the code exists, never run |
| Native x86-64 hosts (Intel Mac, Linux, Windows) | never built or run with this layer; the recompilers it hooks are x86-64 |
| Native arm64 (Apple Silicon without Rosetta 2) | not available: PCSX2 has no arm64 EE/IOP/VU recompilers, and this layer's probes, ticks and memwatches live in the x86-64 recompilers. Today's Apple Silicon builds are x86_64 under Rosetta 2, which Apple has announced it will phase out after macOS 27 (check Apple's current statement) |
| Probes, ticks and memwatches in the interpreters | recompilers only |
| A window-less (surfaceless) host | the hidden window with presentation off already removes the speed cap |
| An engine path that does not depend on the x86-64 recompilers (probes, ticks and stops in the interpreters) | the hedge against losing x86 translation on Apple Silicon, and the way to native arm64; today the layer exists only in the recompilers |
| A dependency build in a neutral path (for example under `/opt` or a fixed temp folder) | the dependency prefix is built inside the checkout, so libraries and released binaries would embed that local path; needed before binaries are published |
| A CI job for the emulator-free tests (`test_offline.py`, `test_sessions.py`) and the MCP handshake, and a decision on upstream's heavy build workflows | nothing runs automatically; upstream's workflows are still in `.github/` and would run (and fail or burn minutes) on a fork that enables Actions |

## States and recordings across emulator versions

Today a state loads only in a build with the save-state version that wrote it,
and upstream raised that version four times between the fork's first two bases
([UPSTREAM_SYNC.md](UPSTREAM_SYNC.md) lists each change). Three ways to carry
states and recordings over an update; none is implemented.

**a. Per-bump migrations (the realistic option).** A small registry in the
fork's own save-state code maps each old version to a function that produces
the next version by rewriting only the archive entries that changed. A load
with an older version runs the chain when every step exists and otherwise
refuses with today's message. The four bumps so far are all mechanical (an
enum value renumbered, a field in reserved space, a field narrowed, an array
reduced to one element). The work is in two places: finding the changed bytes,
because `PCSX2 Internal Structures.dat` is one unstructured stream whose
offsets depend on everything written before them (a migration has to walk the
old layout up to the change, or anchor on the stream's text tags), and the
proof. Every migration ships with one: load the migrated state in the new
build and the original in a build of the old base, run both for N ticks with
the same inputs, and require equal per-tick tables (the divergence finder
already does the comparison). The upstream-sync procedure gains a step: "if
the save version was raised, write the migration or record why none is
possible". Limits: a migration converts the saved data, not the emulator, so
when upstream also changed emulation in the same range the two runs may
differ for that reason and the proof then says so; and a bump that adds state
the old build never tracked can only be filled with a default.

**b. Regeneration by replay (the fallback that always exists).** A recording
carries the inputs keyed to game ticks plus per-tick rows. A tool replays the
chain in the new build from the state it began with, made again from a cold
boot, re-saves each boundary state, and requires the per-tick rows to equal
the old recording, reporting the first tick that differs. It depends on the
game-visible behaviour being the same in both emulator versions, and on inputs
keyed to ticks rather than vsyncs, so that a change in load timing does not
misalign them. Still missing: a recording format that always includes the
script from boot to the first state (a chain that starts from a hand-made
state cannot be regenerated), a converter from per-vsync input logs to
per-tick ones using the recorded mapping, and the tool itself.

**c. A version-independent state format: not planned.** It would mean
replacing upstream's serialization in dozens of files with a described format,
a permanent conflict source on every merge, and much of what a state holds
(event cycles, recompiler-facing scheduling, component internals) has no
meaning outside the emulator version that wrote it.

## Profiles

| Item | Today |
|---|---|
| Report the running disc's serial and CRC, and the build's save-state version, in `hello`; check the serial against the profile's `serial` | the profile's `serial` is informational, so nothing stops a profile for another game from being applied; a client cannot tell before loading whether a state fits the build |
| A `profile discover` helper that automates the [PROFILES.md](PROFILES.md) procedures (main-loop top, frame counter, pad block, pad latency) | the procedures are manual, and they are the first hour of every new game |

## Engine

| Item | Today |
|---|---|
| Memory writes at a PC inside the one-request tick (`step_ticks` with pokes) | `step_ticks` does pad + run + reads + hashes; a write at a PC needs `run {until:{pc}}` + `mem_write` + `run` (three requests, [RECIPES.md](RECIPES.md) section 1) |
| Event logs: CDVD commands, SIF DMA and RPC, EE/IOP DMA, syscalls, interrupts, IOP module loads | not recorded; frame stores show their effects on memory |
| IOP memwatch | memwatches are EE-only |
| Memwatch at scale (thousands of ranges without splitting blocks) | at most 16, and every memory instruction becomes its own block while one is armed |
| Block coverage in the recompilers (which branch targets ran) | count probes on chosen PCs |
| Transport extras: request ids, batches, pushed stop events | one reply per request, in order; `run {async}` + `run_wait` for long runs |
| MMIO reads through the hardware handlers; PINE MMIO | `mem_read` reads the register arrays without running handlers; PINE refuses MMIO addresses |
| Shared-memory view of guest RAM | bulk reads over TCP (32 MiB in about 50 ms) |
| A field tap for a chosen frame buffer at a chosen PC | `gs_field` reads the displayed circuit; `gs_vram` or `mem_read {space:"gs"}` gives raw GS memory |
| Ring-mode captures (keep only the last N minutes) | captures stop at `max_frames`, `max_bytes` or the free-space floor |
| Analysis helpers: bisecting an input script, branch-and-compare automation, a sampling profiler | `diverge`, `history` and `first_where` exist |
| Loading save states from other PCSX2 versions | refused; regenerate states with this build |
| An input log for every pad port | the input log records one port (the timeline's, else port 0), so a two-player recording cannot be replayed from its log |

## Tools and bridge

| Item | Today |
|---|---|
| `pcsx2_table {action:"read"}` and `pcsx2_audio {action:"analyze"}` with relative paths on attached instances | they fail with a `TypeError` instead of resolving the path or naming the problem; give absolute paths |
| `pcsx2_symbols {action:"build"}` warning about what it could not parse | lines or whole sources in a format it does not recognize are dropped without a message (the reply shows only a per-source count), so a symbol set can be silently incomplete |
| `sessions reap` and `stop --rm-scratch` keeping a session's captures (or refusing while unsaved captures exist), removing the BIOS copy on a clean close, and a command that removes closed sessions' leftover folders | removing scratch removes the recordings in it; every scratch folder keeps a BIOS copy; folders of cleanly closed sessions are only listed (`unowned folder`) and must be deleted by hand ([SETUP.md](SETUP.md#disk-use-and-cleaning-up)) |
| `test_offline.py` removing its own temporary folder | each run leaves a small folder of made-up files in the temp dir, which `sessions list` then reports as unowned |
| A small open-source homebrew test program built from this repository's own code | the three "game" tests need a commercial disc, so nobody else can run them and they were not re-run for the release |
| Symbol names in `pcsx2_store` queries | numeric addresses only |
| A de-swizzle helper for raw GS memory in `pcsx2dbg` | not shipped |
