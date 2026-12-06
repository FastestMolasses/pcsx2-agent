# Determinism and observer effects (measured)

What you can rely on when you compare runs, rewind, or observe, and why (the
block model). The standing ledger of every claim, the repository test behind
it, its units and what is still untested is [EXACTNESS.md](EXACTNESS.md):
where this page and the ledger differ, the ledger is right. Most statements
here come from a test in `agent/tests/` ([TESTS.md](TESTS.md)); some figures
(frame counts, the four-process replay, runs on older versions) were hand
runs, and the ledger says which. Everything
was measured on one machine (Apple M1 Pro, macOS, the x86_64 build with its
recompilers under Rosetta 2), with the software renderer unless noted, on the
PS2 BIOS and on one commercial game (0.8.0 also on the fork's test program).
The fork has had two upstream bases, so each section says where its numbers
come from:

| Section | Numbers measured on | Re-run since |
|---|---|---|
| Canonical block shapes | engine 0.4.0, base PCSX2 v2.9.114 | the tests behind it (`test_restore.py`, `test_game.py`) pass on v2.9.217 at every version since 0.6.0; the cycle figures were not re-measured |
| Whole probe blocks | engine 0.8.0, base PCSX2 v2.9.217 | `test_observer.py` at each later version |
| Exact / Perturbing tables | base PCSX2 v2.9.114 (engine 0.5.0 or earlier); a row that names a later version was measured with that version on v2.9.217 | the game and BIOS tests on v2.9.217 ([TESTS.md](TESTS.md#reference-results)); pass or fail, figures not re-measured |
| Fork fixes that make save states exact | base PCSX2 v2.9.114 (engine 0.5.0 or earlier) | `test_game.py`, `test_restore.py`, `test_bios.py` on v2.9.217 |

They are evidence, not a guarantee for every game: rerun the game tests with
your own game and profile before you rely on a property.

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
Halting the VM is exact only at a block start, so a stop probe makes its PC
one. **Since 0.8.0 that is all a stop probe does** ("whole probe blocks", the
section after next): at a PC that every path reaches by a branch or jump it
changes nothing, armed or not, halting or not. What still changes block shapes
is a stop probe at a PC that some path runs through, a v1 breakpoint, and a
memwatch. Everything else in this page follows from that.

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

## Whole probe blocks (0.8.0): arming the tick PC changes no timing

Until 0.7.x a stop probe (the tick PC, a `stop` probe, a `run {until:{pc}}`
target) was compiled the way upstream compiles a breakpoint: the PC became a
block of **one instruction** (two for a branch). The block that starts there
was split in two, so its cycle rounding moved, and with more than 6
instructions before the split an event test was added. Measured on the fork's
test program (`agent/tests/testprog`), whose tick PC is reached only by jumps:
the run with the tick armed was 4 EE cycles ahead of the same run without it
at the first vsync, and the hashes differed from there on. "Prefer branch
targets" did not avoid it. Armed runs agreed with each other; an armed run did
not agree with an unarmed one.

Since 0.8.0 the EE block that starts at an agent stop probe keeps its extent
and its cycle accounting; only the probe's check is emitted in front of it. On
the IOP, upstream emits a breakpoint's check in place and never ends a block
for it, so a halt in the middle of a block dropped the cycles of the block's
earlier instructions (measured on one game: after such halts the run left the
path of the run that never halted); since 0.8.0 an agent stop probe on the IOP
starts a block, as on the EE. The contract, the same on both CPUs:

| The stop probe's PC | Armed against not armed | Halting against not halting |
|---|---|---|
| every path reaches it by a branch or jump (a loop top, a function entry, an exception vector) | **identical**: every vsync's ee_cycle, iop_cycle and hashes | **identical** |
| some path runs through it (the instruction before it is not a branch's delay slot) | a block ends there on that path: the cycle rounding of that block and, on the EE with more than 6 instructions before it, an event test move. Bounded, and the same in every run with that probe armed | **identical** |

Evidence (`agent/tests/test_observer.py`, one instance, every variant from one
checkpoint, per-vsync ee_cycle, iop_cycle and root hash): on the test program
over 60 vsyncs and on one commercial game over 120 vsyncs from a gameplay
state, the unarmed run equals the run with the tick PC armed, the run that
halts at every tick, the run that halts at a `stop` probe there, the run with
inline `count` probes, and the runs with an IOP stop probe at the IOP's
exception vector (halting and not). At a PC a path runs through (the test
program's `mix_tail`; the IOP vector + 0x10) armed runs agree with each other,
halting or not; against the unarmed run the test program's EE case differs by
1 cycle at the second vsync, the IOP cases did not differ in these windows.

**Recordings made before 0.8.0.** A recording made with a stop probe armed
(every `step_ticks` / `run {ticks}` recording has the tick PC armed) was timed
with split probe blocks, and replays exactly only with them. The engine keeps
that shape, and the tools select it from the recording:

| | |
|---|---|
| Select at launch | `LaunchConfig.split_probe_blocks` / `pcsx2_launch {split_probe_blocks:true}` / `PCSX2_AGENTDBG_SPLIT_PROBE_BLOCKS=1` |
| Select at run time | `jit_reset {probe_blocks:"split"\|"whole"}` (drops the compiled code; timing-neutral by itself) |
| Per game | the profile's `timing.probe_blocks` ([PROFILES.md](PROFILES.md)): applying the profile selects it, so a project that keeps older recordings pins `"split"` in one place |
| What an instance runs | `hello.emulator.probe_blocks` (`whole` \| `split`) and `timing_model`: 1 upstream blocks, 2 canonical blocks with split probe blocks (0.4.0 to 0.7.x), 3 canonical blocks with whole probe blocks (0.8.0) |
| What a recording was made under | a frame store's `run.json` (`emulator.timing_model`, `probe_blocks`, `stop_probes`); an input log's every-slot header ([FORMATS.md](FORMATS.md)). A recording that does not say was made before 0.8.0: model 2 |
| `restore_frame` | reads the store's model and switches the instance to it before the replay (`probe_blocks_changed`); warns (`timing_warning`) when the armed stop probes differ from the store's or the block model cannot be matched |
| `pcsx2dbg.inputs.replay()`, `pcsx2_input {action:"replay"}` | select the log's model first (`timing` in the result); `timing:"keep"` leaves the instance alone |
| A script of your own (pads sent by `step_ticks`) recorded before 0.8.0 | nothing in the script says how it was recorded: launch with `split_probe_blocks`, or pin it in the profile |

Verified: a `step_ticks` hash log of 300 ticks recorded with 0.7.0 (tick armed,
a pad script) from one state replays to identical ee_cycle, iop_cycle and
hashes on 0.8.0 with split probe blocks, selected at launch and at run time,
on the test program and on one commercial game. With whole blocks the test
program differs from tick 1 (1 cycle); the commercial game happened to be
identical over those 300 ticks (its tick block rounds the same either way),
which is luck, not a guarantee. A state file carries no block shapes and runs
under whichever model the instance has.

v1 breakpoints (`set_breakpoint`, the Qt debugger) and memwatches are compiled
as upstream compiles them and still split blocks while armed.

## Exact (no observer effect)

| What | Evidence |
|---|---|
| Stopping at a vsync boundary (`run {vsyncs}`, `halt`) | free run = run with captures and stops at vsyncs; hash logs identical over 600 frames (game) |
| Arming a stop probe (the tick PC) at a PC every path reaches by a branch, and halting there (0.8.0) | cycle counts and hashes at every vsync equal the unarmed run, halting at every tick or never: test program 60 vsyncs, one game 120 vsyncs (`test_observer.py`); before 0.8.0 only "armed in both runs" held |
| Halting at any stop probe (EE or IOP) against not halting, same probes armed | identical at every vsync, also at a PC a path runs through (`test_observer.py`) |
| Inline probes (`count`, `log`, table triggers) | 1,200 armed on function entries: hash log identical to the free run over 600 frames, speed unchanged (237 vs 238 vsyncs/s); 0.8.0: 6 on the test program (59 million hits in 60 vsyncs) and one on a game: every vsync's ee_cycle, iop_cycle and hash equal the unarmed run |
| Captures without state keyframes (`state_every: 0`), with contents and fields | identical to the free run over 600 frames |
| Watch tables, audio tap, GS reads (software renderer), memory reads including the hardware-register arrays, status queries; at every stop and on a second connection during a blocking `run` (0.10.0; the second connection since 0.11.0) | each on against off from one checkpoint: every vsync's ee_cycle, iop_cycle and all-region hash, and at the end every save-state entry and GS local memory (`test_exactness.py`) |
| A run with no stop inside against the same run stopped and hashed at every vsync (0.10.0) | the end record and the whole end state are equal: the stepping in every other test is itself neutral (`test_exactness.py`) |
| Captures, with state keyframes too; saves that are never restored; `restore_frame` then on; presentation on; symbols; a GS dump; `halt` at random host times (0.10.0) | as above (`test_exactness.py`) |
| A state saved in the middle of a disc read, while the IPU decodes, while a memory card is addressed, with voices sounding: restored in the same process (`state_load`, `checkpoint_restore`) and in a fresh one (0.11.0) | against a process that never restored: every vsync's ee_cycle, iop_cycle and all-region hash over 240 vsyncs and the whole end state, at six moments of one game's run from power-on and three of a BIOS boot; from the earliest state every one of 8,475 vsyncs (`test_moments.py`, [EXACTNESS.md](EXACTNESS.md#awkward-moments-measured)) |
| Two cold boots with a fixed clock; `activity`; an input log; saves that are never restored at those moments (0.11.0) | 8,750 vsyncs of one game and 2,800 of the BIOS: every vsync's record equal, end state equal (`test_moments.py`) |
| An input due on the first vsync after a load; input logs with sticks and two pad slots (0.11.0) | the replay equals the uninterrupted run; the same inputs one vsync late differ after 2 vsyncs (`test_moments.py`) |
| Replay from a state saved by this fork (including the pad it was saved with) | live run vs loaded state: byte-identical over 120 frames (BIOS, MTVU on and off) and 240 frames (game); 4 separate processes replaying one state file: identical; `restore_frame` verified at 8 random frames |
| Same checkpoint, same run, twice | identical over 600 frames |
| Closed-loop pad stepping, `step_ticks` (0.3.0) or `pad_set` sent while paused + `run {ticks:1}` | 600 gameplay ticks with a pad script from one fork state: 6 `step_ticks` runs (3 idle, 3 under 10 `yes` processes, host load average up to 38) and 2 `pad_set` + `run` runs: every per-tick ee_cycle, iop_cycle, vsync and region hash identical (`test_step.py`). The pad set while paused reaches the controller at the next vsync start; `step_ticks` refuses a running VM, so it cannot land a vsync early or late |

## Perturbing (by construction; known and bounded)

| What | Effect | What to do |
|---|---|---|
| State keyframes in a capture (`state_every > 0`), `state_save`/`checkpoint_save` with `exact:true` | **no longer perturbing since 0.4.0**: the cache clear is timing-neutral with canonical blocks (measured from one gameplay state: after 900 vsyncs a capture with state keyframes every 60 frames ends with the free run's ee_cycle, iop_cycle and region hashes; with upstream blocks it ends 1 EE cycle off with different hashes, as on 0.3.0, where the first difference was at frame 366: IOP timer samples, CP0 Count; `test_game.py` also reports no differing frame) | nothing; with `upstream_blocks` it still drifts |
| Stop probes (`kind: stop`, `run {until:{pc}}` targets, the tick) at a PC that some path **runs through** | that path ends a block there (different cycle rounding; on the EE an extra event test after more than 6 instructions). Nothing else: since 0.8.0 a stop probe at a PC reached only by branches has no effect (section above). The same in every run with the same probes, halting or not | pick branch targets (loop tops, function entries); otherwise arm the same stop probes in the runs you compare. Recordings say which were armed (`run.json` `stop_probes`) |
| Split probe blocks (`probe_blocks: split`, every version before 0.8.0) | every armed EE stop probe splits the block at its PC, also at a branch target (test program: 4 cycles at the first vsync) | only to replay recordings made that way |
| v1 breakpoints (`set_breakpoint`) | compiled as upstream does: the PC is a one-instruction block while the breakpoint exists | use probes; remove breakpoints before a run you compare |
| Memwatches (and v1 memchecks) | while any is armed every memory instruction compiles as its own block, and every access is checked: slower, and event timing changes (measured, 0.10.0: a log-only watch on 16 bytes that are never written moved ee_cycle by 2 on the test program and by 5 on one game at the first vsync) | arm for short windows; `stop:false` keeps it running |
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

**State bytes do not depend on the process (0.11.0).** A PCSX2 save state also
holds host state that no load reads back: the address of each GIF path's
packet buffer and its two `readAmount` counters, the address each SPU2 voice's
`SBuffer` points at, and the PS1 CD-ROM's `pTransfer` address (null in a
process that never loaded a state, an address after any load). They made two
states of the same emulated instant differ between two processes, between a
run that had loaded a state and one that had not, and for `readAmount`
between two saves in a row, with every cycle count and region hash equal
(found by comparing end states across processes, `agent/tests/test_moments.py`).
Since 0.11.0 the fork writes them as zero when it saves (the live structures
are untouched; a load ignores them as before; the PS1 field only while no PS1
sector is being transferred). Equal machines now give equal state entries
across processes, with one field left for the comparing tool to leave out:
`cpuRegs.code`, a scratch word of the recompiler
([EXACTNESS.md](EXACTNESS.md#what-the-instruments-cover)). Measured: the
entries of states saved at the same vsync by two processes are equal, on a
BIOS boot and on one commercial game at six moments of a run from power-on.
States saved by older engines, or by upstream, still hold those addresses.

## Recordings across emulator versions

**A recording that starts from a save state cannot outlive the emulator
version that made it.** The state is a dump of the emulator's own structures
in the order that build writes them, with one version number for the whole
file; upstream raises that number whenever a structure changes and keeps no
reader for older layouts ([UPSTREAM_SYNC.md](UPSTREAM_SYNC.md)). A newer build
refuses the file, so there is no machine to apply the recorded inputs to: the
inputs, the hashes and the frame stores remain readable, but nothing can be
replayed or verified. The same holds for checkpoints written to disk and for
the state keyframes inside a frame store.

**A recording that starts at power-on can.** Power-on is not a file: every
build constructs it from the same BIOS image, NVRAM, memory-card images, disc
and settings. Given a fixed real-time clock, an instance that is created
paused (`UI/StartPaused`: nothing has executed, the vsync counter is 0) is in
the same machine state on every build, whenever the client connects. From
there the inputs alone determine the run, as far as two builds emulate the
same machine. So a boot-rooted recording (`pcsx2dbg.recording`,
[FORMATS.md](FORMATS.md#9-boot-rooted-recording-pcsx2-agent-recording1-pcsx2dbgrecording))
keeps the launch settings, the identity of the BIOS files and the disc, the
card images, every pad slot's input from the first vsync, and what the program
computed (the profile's words per tick, cycle counts and hashes per vsync);
its states are accelerators, tagged with the save version that wrote them.
`recording.regenerate` replays it from power-on on another build, saves every
state again at the recorded instant, and compares.

What decides whether the replay equals the recording is then only whether the
two builds **emulate identically**, which a state could never tell you and
this comparison measures. Two alignments, each proving something different:

| Alignment | Inputs are applied | When the verdict is `identical` it proves | What it cannot do |
|---|---|---|---|
| `vsync` | at the vsync index they were recorded at | the build computed the same machine state at every vsync: all compared regions' hashes, both cycle counters, every tick's words. The regenerated states stand at exactly the recorded instants | survive any change in emulated timing: once a load or a frame takes one vsync more, every later input lands at another point of the game's logic. The report then gives the first vsync and tick that differ, which is the measurement, but the rest of the replay is another run |
| `tick` | when the game's tick counter reaches the tick they were recorded on, however many vsyncs that takes, and inside a tick that lasts several vsyncs (a load, a movie) as many vsyncs after it began as recorded (the recording's own tick-to-vsync map) | with equal words at every tick (`timing-only` or better): the game's logic went through the same values of the profile's words, tick for tick, although emulated time passed differently | prove that memory the profile does not name is equal (hashes are not comparable once timing differs: counters and timer samples are in RAM); hold for a game whose main loop keeps ticking while it waits for the disc or for a vsync count, where a timing change adds or removes ticks; place a state saved at a vsync boundary exactly once timing differs (it lands as many boundaries after its tick began as recorded) |

On unchanged emulation both alignments give the same run (measured: the test
program, and one commercial game over 8,749 vsyncs with input during loads
and movies, are `identical` either way).

A recording made under an older timing model (blocks split at stop probes,
before 0.8.0) is replayed under that model; the recording says which
(`engine.timing_model`). Measured across the fork's two bases:
[UPSTREAM_SYNC.md](UPSTREAM_SYNC.md#what-survives-an-upstream-update-measured).

What a boot-rooted recording does not carry: the BIOS and the disc themselves
(named by hash and by serial and CRC; a replay with other files says so),
host-side settings outside the launch options when a full base ini was used
(the ini is named by hash), and writes made from outside during the recording
(`mem_write`, register writes: the take is marked, and inputs alone do not
reproduce it).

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
- **Different settings are different machines.** Since 0.10.0 every recording
  carries the configuration it was made under and the tools name the keys
  that differ ([EXACTNESS.md](EXACTNESS.md#the-reference-configuration)).
  Compare runs only between
  instances with the same renderer, MTVU setting and timing model
  (`hello.emulator.timing_model`), started the same way; stop probes at PCs a
  path runs through must be the same too.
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
