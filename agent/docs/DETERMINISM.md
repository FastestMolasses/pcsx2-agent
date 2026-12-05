# Determinism and observer effects (measured)

What you can rely on when you compare runs, rewind, or observe. Every statement
here comes from a test in `agent/tests/` ([TESTS.md](TESTS.md)). The numbers
were measured on one machine (Apple M1 Pro, macOS, the x86_64 build with its
recompilers under Rosetta 2, base PCSX2 v2.9.114), with the software renderer
unless noted, on the PS2 BIOS and on one commercial game. The fork has since
moved to PCSX2 v2.9.217; the BIOS tests were re-run there, the game tests were
not ([TESTS.md](TESTS.md)). They are evidence,
not a guarantee for every game: rerun the game tests with your own game and
profile before you rely on a property.

## The model in one paragraph

PCSX2 runs EE and IOP code in compiled blocks and checks for events
(interrupts, timers, DMA completion, the vsync, and the slices in which the IOP
runs) only at the **end of a block**, and it rounds each EE block's cycle count
on its own. So anything that changes where blocks end changes *when* events are
taken and how many cycles pass, and that changes the game's state a few cycles
later (first seen as IOP timer samples and CP0 Count). **Upstream** ends a new
block at the first PC that already has compiled code, so there the code
cache's history is part of the timing, and anything that drops compiled code (a
state load, a checkpoint, `jit_reset`) moves event timing. **Since 0.4.0 the
fork's block shapes are canonical:** a block's extent depends only on its start
PC, the code and the armed stop probes (breakpoints, stop probes, the tick PC,
memwatches), never on what was compiled before. Dropping compiled code is then
timing-neutral, and a run that restores a checkpoint, loads a state or resets
the JIT continues exactly like the same inputs run straight (next section).
What still changes block shapes is arming or disarming a stop probe or a
memwatch, at the PCs concerned. Halting the VM is exact only at a block start
(a stop probe makes its PC one). Everything else in this page follows from
that.

## Canonical block shapes (0.4.0): restore-then-run equals the straight run

A typical driver searches: it restores a checkpoint, tries candidate inputs,
keeps the best, and later plays the chosen inputs straight through with no
restore. The two must agree. Measured with 0.3.0 on one game: from one state
saved by the fork, a `checkpoint_save` (or `jit_reset {cpu:"ee"}`) at tick 100
made ee_cycle differ by 1 at tick 105 against the run without it, and CP0, IOP
registers and IOP RAM followed; a game event that a search had produced at tick
686 happened at tick 688 when the same inputs ran straight, with a different
outcome. `jit_reset {cpu:"iop"}` alone did not diverge within 200 ticks, and a
non-exact save (no cache clear) did not diverge at all. Cause: upstream's block scan stops at an
already-compiled PC (`recRecompile` in `iR5900.cpp`, `iopRecRecompile` in
`iR3000A.cpp`). After a cache clear, blocks start at the same PCs but run
longer, so the 3-bit fixed-point cycle rounding per block, the event tests at
block ends (EE blocks over 6 instructions) and the idle-loop fast-forward
(which needs a block that branches to its own start) all change.

The fork skips that early stop (`AgentDebug::g_canonicalBlocks`, on by
default; `hello.emulator.canonical_blocks`). Blocks that start inside another
block share its end, so upstream's block clearing handles the overlap. The
code cache holds a little more duplicated code.

Evidence (`agent/tests/test_restore.py`): fresh instances
from one fork state, one pad script with `step_ticks {hash:true}`, a straight
run against runs that detour at three ticks (the pad held across one of them,
changing at another) by `checkpoint_save` + 40 ticks of a different pad +
`checkpoint_restore`, by `state_save` + detour + `state_load`, or by
`jit_reset {cpu:"all"}`, plus a mix of all three under 10 `yes` processes
(load average up to 39). Every later tick's stop reason, tick, ee_cycle,
iop_cycle, root hash and ee_ram hash equals the straight run: 500 ticks from
one gameplay state (software renderer; again with MTVU on), and 700 ticks from
a second gameplay state under the Metal renderer (17). The control instance
with upstream blocks diverged right after its first checkpoint (ee_cycle off
by 1 to 2 at the next tick) in every run.

What this means for you:

- A search may restore as often as it likes: the straight take reproduces each
  candidate it kept, tick for tick, given the same pad per tick, the same stop
  probes and the same renderer/MTVU settings.
- Runs on 0.4.0 time differently from runs on earlier builds (block shapes
  differ from the start). A recording made before 0.4.0 replays exactly only
  in an instance launched with upstream blocks (`LaunchConfig.upstream_blocks`
  / `pcsx2_launch {upstream_blocks:true}`, environment
  `PCSX2_AGENTDBG_UPSTREAM_BLOCKS=1`) and the same operations as when it was
  recorded. States are unaffected: a state from any fork build loads and runs
  on 0.4.0 timing from there.
- `exact` saves and state keyframes still clear the caches (now harmless,
  kept for the page-protection reset); `exact:false` saves continue
  identically too.
- `checkpoint_restore` (0.4.0) also restores the debug server's v1 pad hold
  (and a `pad_press` in progress) that was in force at `checkpoint_save`; the
  reply's `pad_hold` shows it. Before 0.4.0 the last pad sent before the
  restore (a candidate's) stayed held and reached the game at the next vsync
  unless the client sent the pad again. `state_load` leaves the hold alone (a
  state file carries the controller's pad, not a session's hold). Input
  timelines are not rewound by any restore.

## Exact (no observer effect)

| What | Evidence |
|---|---|
| Stopping at a vsync boundary (`run {vsyncs}`, `halt`) | free run = run with captures and stops at vsyncs; hash logs identical over 600 frames (game) |
| Stopping at a PC that is already a block start (a loop top such as the tick PC) | 240 single-tick halts, hash log identical to the free run; 200 consecutive `run {ticks:1}` each advanced the game's loop counter by exactly 1 |
| Inline probes (`count`, `log`, table triggers) | 1,200 armed on function entries: hash log identical to the free run over 600 frames, speed unchanged (237 vs 238 vsyncs/s) |
| Captures without state keyframes (`state_every: 0`), with contents and fields | identical to the free run over 600 frames |
| Watch tables, audio tap, GS reads, memory reads | read-only taps |
| Replay from a state saved by this fork (including the pad it was saved with) | live run vs loaded state: byte-identical over 120 frames (BIOS, MTVU on and off) and 240 frames (game); 4 separate processes replaying one state file: identical; `restore_frame` verified at 8 random frames |
| Same checkpoint, same run, twice | identical over 600 frames |
| Closed-loop pad stepping, `step_ticks` (0.3.0) or `pad_set` sent while paused + `run {ticks:1}` | 600 gameplay ticks with a pad script from one fork state: 6 `step_ticks` runs (3 idle, 3 under 10 `yes` processes, host load average up to 38) and 2 `pad_set` + `run` runs: every per-tick ee_cycle, iop_cycle, vsync and region hash identical (`test_step.py`). The pad set while paused reaches the controller at the next vsync start; `step_ticks` refuses a running VM, so it cannot land a vsync early or late |

## Perturbing (by construction; known and bounded)

| What | Effect | What to do |
|---|---|---|
| State keyframes in a capture (`state_every > 0`), `state_save`/`checkpoint_save` with `exact:true` | **no longer perturbing since 0.4.0**: the cache clear is timing-neutral with canonical blocks (measured from one gameplay state: after 900 vsyncs a capture with state keyframes every 60 frames ends with the free run's ee_cycle, iop_cycle and region hashes; with upstream blocks it ends 1 EE cycle off with different hashes, as on 0.3.0, where the first difference was at frame 366: IOP timer samples, CP0 Count; `test_game.py` also reports no differing frame) | nothing; with `upstream_blocks` it still drifts |
| Block probes (`kind: stop`, `run {until:{pc}}` targets, the tick) | the probe's PC becomes a block start on every path through it: a path that used to run through that PC inside a longer block now ends a block there (an extra event-test point, different cycle rounding). With canonical blocks this is the only way an armed tool changes block shapes, and it is the same in every run with the same probes | arm the same stop probes (the tick PC) in runs you compare; prefer branch targets (loop tops, function entries), which most paths reach by a branch anyway |
| Memwatches (and v1 memchecks) | while any is armed every memory instruction compiles as its own block, and every access is checked: slower, and event timing can change | arm for short windows; `stop:false` keeps it running |
| Arming/disarming a stop probe or memwatch in the middle of a run | the block shapes around its PCs change from then on (the cache drop itself is timing-neutral since 0.4.0) | for exact A/B comparisons, arm the same probes at the same point in both runs, or start both from the same `checkpoint_restore`/`state_load` and arm right after it, as the tests do |
| v1 `pause` from a client while running | lands at the next vsync boundary (exact) | fine |
| A breakpoint halt in the middle of a block (v1 breakpoints are compiled as block starts, so this does not occur with v1/v2 tools) | n/a | n/a |

## Fork fixes that make save states exact

Upstream PCSX2 save states do not continue exactly like the session that saved
them. Four causes were measured and fixed in this fork (states saved by this
fork carry the entry `AgentDebugExact.bin`; upstream ignores it, and states
without it load exactly as upstream; the entry's layout is in
[IMPLEMENTATION.md](IMPLEMENTATION.md)):

1. **SPU2 ADPCM decode cache.** Upstream does not save it and wipes it on load,
   re-pointing every voice at a zeroed cache line: a voice in the middle of a
   28-sample block plays zeros, and a voice at a block boundary skips a decode
   (its predictor drifts). Seen as different SPU2 output-area RAM and IOP RAM
   in the first frame after a load. The entry stores each voice's decoded block
   and whether one was pending.
2. **Event scheduling recomputed on load.** The counters' freeze functions call
   `cpuRcntSet()` and `psxRcntUpdate()` (which also runs SPU2/DEV9/USB catch-ups)
   and `UpdateVSyncRate(true)` re-derives timing. All of it is already in the
   state; for fork states the saved scheduling is kept (vsync timing is still
   rescaled if the frame-rate settings differ).
3. **Code caches.** A load clears them, so blocks are recompiled from different
   entry points than in the saving session. After a fork save, the saving
   session's caches are cleared too (`exact`, default on), so both continue
   identically. Measured residual before this step: IOP timer samples off by 1
   cycle after 5 frames.
4. **Controller input is not part of an upstream save state.** The pad's
   buttons, pressures and sticks live in the host-side pad object, and a load
   keeps whatever it held before the load. The game reads the pad during the
   frame, so until the next vsync applies new input it read the *previous*
   session's pad: two runs with identical input after a load could differ from
   frame 0, and `restore_frame` failed verification when the pad left over from
   an earlier action differed from the keyframe's (reproduced: restore to frame
   53 inside an UP press, then to frame 89 from keyframe 60: mismatch at frame
   61; the same restore repeated passed). Fixed twice over:
   - states saved by this fork carry the pad input of every DualShock 2 slot
     (`AgentDebugExact.bin` version 2) and an exact load puts it back;
     `state_load`, `checkpoint_restore` and `restore_frame` all get it;
   - `restore_frame` also sets the pad to the keyframe frame's recorded input
     (`inputs.bin`) right after the load (`keyframe_input_applied` in the
     reply), which also covers keyframes saved before version 2.

   What this means for you: after a load the game reads the pad the state was
   saved with, until the next vsync start, where whatever owns the pad then
   (an input timeline, a v1 `pad_set` hold still in force, a replay) applies
   its value. Upstream states and version-1 fork states keep the pre-load pad
   as upstream does. Version 3 (0.5.0) also carries the memory cards'
   terminators and eject countdowns, so a card pulled and reinserted before the
   save (`card_reseat`) still reads as changed after the load; upstream and
   older fork states load with every terminator READY and no eject.
   `input_status` (MCP: `pcsx2_input {action:"status"}`) shows the pad the game
   reads now. Checked by `test_game.py` ("pad across loads"): restores inside
   and after presses all verify and leave the recorded pad; `state_load` and
   `checkpoint_restore` restore a held UP after the pad was released; two runs
   from one state with different pads before the load are identical.

## Pitfalls that look like nondeterminism

- **A game state loaded into a VM that never booted the game** (an instance
  halted in the BIOS right after launch) diverged in the measured case at frame
  179 (VIF1 / DMA channel 1 registers). Instances launched with `-statefile`, or that ran the
  game before the load, are identical. `state_load` returns a `warning` in the
  bad case. Launch with the state instead (`-statefile`,
  `LaunchConfig(statefile=...)`, `pcsx2_launch {statefile}`).
- **Cold boots read the host clock** unless the RTC is fixed. The MCP bridge's
  `pcsx2_launch` fixes it to 2026-01-01 00:00:00 by default; from Python set
  `LaunchConfig.rtc` yourself (it has no default).
- **Different settings are different machines.** Compare runs only between
  instances with the same renderer, MTVU setting, block shapes and armed stop
  probes, started the same way.
- **MTVU** (VU1 on its own thread) did not cause divergence in these tests
  (single-instance repeats and four-process replays were identical with MTVU on
  and off), but it runs VU1 on host timing; prefer `mtvu: false` when you need
  certainty.

## How to check a claim yourself

With MCP tools (the same names exist as DebugServer commands, [API.md](API.md)):

```text
pcsx2_state {action: "checkpoint_save", name: "C"}
pcsx2_capture {action: "start", dir: "a", contents: false, state_every: 0}   # hash-only log
pcsx2_run {until: {vsyncs: 600}};  pcsx2_capture {action: "stop"}
pcsx2_state {action: "checkpoint_restore", name: "C"}
... the variant (probes, stepping, inputs) ...
pcsx2_capture {action: "start", dir: "b", contents: false, state_every: 0}
pcsx2_run {until: {vsyncs: 600}};  pcsx2_capture {action: "stop"}
pcsx2_store {action: "diverge", store: "a", other: "b"}   # first frame, regions, pages
```
