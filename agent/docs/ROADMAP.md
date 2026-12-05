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

## Profiles

| Item | Today |
|---|---|
| Report the running disc's serial in `hello`, and check it against the profile's `serial` | the profile's `serial` is informational; nothing stops a profile for another game from being applied |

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
| An input log for more than one pad port | the input log records one port (the timeline's, else port 0) |

## Tools and bridge

| Item | Today |
|---|---|
| `pcsx2_table {action:"read"}` and `pcsx2_audio {action:"analyze"}` with relative paths on attached instances | give absolute paths |
| Symbol names in `pcsx2_store` queries | numeric addresses only |
| A de-swizzle helper for raw GS memory in `pcsx2dbg` | not shipped |
