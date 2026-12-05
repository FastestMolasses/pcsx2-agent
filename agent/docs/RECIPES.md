# Recipes

Worked workflows for any game. Each recipe is a sequence of MCP tool calls;
the DebugServer commands behind them have the same names ([API.md](API.md)),
and the Python client (`pcsx2dbg`) does the same work without MCP. Parameters:
[MCP_TOOLS.md](MCP_TOOLS.md). What is exact: [DETERMINISM.md](DETERMINISM.md).

Conventions used below:

- **Addresses are placeholders**: `0x00100000` is a tick PC, `0x00100100` and
  up are code, `0x00200000` and up are data. Your game's values come from your
  profile ([PROFILES.md](PROFILES.md)); the names `loop_counter`,
  `vsync_counter`, `pad` and `rng` are the profile's well-known memory names.
- **Paths** without a leading slash are relative to the instance root (the
  `root` in the launch reply).
- **Start** every recipe from a running instance with the profile applied:

  ```text
  pcsx2_launch {iso: "/path/to/game.iso", profile: "/path/to/profile.json",
                statefile: "/path/to/start.p2s"}        # statefile optional: a state saved by this fork
  ```

- **Python** snippets assume `pip install -e agent/python` and this set-up:

  ```python
  from pcsx2dbg.launcher import Session, LaunchConfig
  from pcsx2dbg.profile import Profile
  prof = Profile.load("/path/to/profile.json")
  s = Session(); s.open()                               # takes the run lock; s.close() at the end
  inst = s.launch("a", LaunchConfig(iso="/path/to/game.iso", statefile="/path/to/start.p2s", unlimited=True))
  c = inst.client(); c.wait_vm(); prof.apply(c, inst.root)
  ```

Contents: [1 Exact stepping](#1-exact-stepping) ·
[2 Per-tick tables](#2-per-tick-tables) ·
[3 Probes](#3-probes-without-observer-effect) ·
[4 Who writes a variable](#4-who-writes-this-variable) ·
[5 Record a run](#5-record-a-run) ·
[6 Exact replay](#6-exact-replay) ·
[7 Divergence finder](#7-find-where-two-runs-diverge) ·
[8 GS reads](#8-gs-reads-the-picture) ·
[9 Audio](#9-audio-tap-and-analysis) ·
[10 Checkpoints and states](#10-checkpoints-and-save-states) ·
[11 Memory cards](#11-memory-cards) ·
[12 A/B instances](#12-two-instances-ab) ·
[13 External logs](#13-compare-against-an-external-per-tick-log) ·
[14 Symbols](#14-symbols)

## 1. Exact stepping

**The tick PC.** A tick is one hit of the game's main-loop top. The profile
sets it; by hand:

```text
pcsx2_tick {pc: "0x00100000"}        # a branch target, so stops there are exact
```

**Run until a condition, in one request.**

```text
pcsx2_run {until: {ticks: 300}}                       # the 300th hit of the tick PC from now
pcsx2_run {until: {vsyncs: 600}}                      # exactly 600 vsync boundaries
pcsx2_run {until: {pc: "0x00100100", hits: 1}}        # the next execution of a PC (use a block start)
```

The reply's `stop` gives `reason`, `pc`, `vsync`, `tick`, `ee_cycle`,
`iop_cycle` and `exact`. After the stop the VM is paused. If the condition is
never met the run ends with `reason: "timeout"`; during a movie or loader that
runs inside one main-loop pass, ticks do not advance, so run by vsyncs there.

**Closed loop: one request per tick.** `pcsx2_step_ticks` needs a paused VM,
sets the pad, runs the ticks and returns values read at the stop:

```text
pcsx2_run        {until: {ticks: 1}}                  # park at a loop top first
pcsx2_step_ticks {ticks: 1, pad: {buttons: 16384, lx: 127, ly: 0}, reads: "profile"}
pcsx2_step_ticks {ticks: 1, reads: "profile"}         # pad omitted: the hold stays
pcsx2_step_ticks {ticks: 1, pad: {clear: true}}       # release the hold
```

- `buttons` is the libpad mask, 1 = pressed (CROSS 0x4000 = 16384; the full
  list is in `pcsx2_input`'s description); sticks are 0..255 with 0x7F
  neutral.
- `reads: "profile"` reads the profile's named memory; the reply has `reads`
  (one string per range) and `read_names`. Explicit ranges:
  `reads: [["0x00200000", 4], ["0x00200010", 2], [4096, 16, "iop"]]`.
- `hash: true` adds the region hashes and the root hash of the machine state
  at the stop: the cheapest way to compare two runs tick by tick.
- The reply's `pad.now` is what the controller holds at the stop: the
  confirmation that the pad applied.
- The pad reaches the controller at the first vsync start inside the step.
  The game's own pad word changes later (the profile's `pad.latency_ticks`).

Python:

```python
c.call("run", until={"ticks": 1})
for buttons in script:                                   # one pad word per tick
    r = c.step_ticks(1, pad={"buttons": buttons}, reads=prof.reads(), hash=["ee_ram"])
    values = dict(zip(prof.read_names(), r["data"]))     # bytes per named range
    tick, cycle = r["stop"]["tick"], r["stop"]["ee_cycle"]
```

**Open loop: upload the whole input script once.**

```text
pcsx2_input {action: "timeline", index: "tick",
             entries: [[0, 0], [30, 16384], [32, 0], [90, 16, 127, 0]]}
pcsx2_run   {until: {ticks: 600}}
pcsx2_input {action: "clear"}
```

A timeline is a step function: entry `[offset, buttons, lx, ly, rx, ry]` holds
from its offset until the next entry (missing sticks are neutral). Offsets
count ticks from now (`index: "tick"`) or vsyncs from the next vsync
(`index: "vsync"`, the default). While a timeline owns the pad, `pcsx2_pad_set`
and `pcsx2_pad_press` are accepted but not applied.

**Writing a value on an exact tick.** `step_ticks` covers the pad and reads.
To change memory at a point inside the tick (for example the game's own pad
word, right after the game read the controller), use three requests per tick:

```text
pcsx2_run {until: {pc: "0x00100140", hits: 1}}        # a block start after the game's pad read
pcsx2_mem {action: "write", space: "ee", addr: "0x00200010", hex: "0040"}
pcsx2_run {until: {ticks: 1}}
```

The write counts as an external mutation (an active capture flags the frame
and forces a keyframe), and the `until.pc` target is a block start in every
run that uses it: compare only runs driven the same way.

## 2. Per-tick tables

A watch table samples memory inside the emulator into fixed-size rows: no
round trip per row.

```text
pcsx2_table {action: "add", name: "rows", path: "rows.tbl", trigger: "tick", spans: "profile"}
pcsx2_run   {until: {ticks: 600}}
pcsx2_table {action: "remove", name: "rows"}          # the file is complete when this returns
pcsx2_table {action: "read", path: "rows.tbl", start: 0, max: 20}
pcsx2_table {action: "columns", path: "rows.tbl"}     # one raw file per column + columns.json
```

- `spans: "profile"` takes the profile's named memory. Explicit spans:
  `spans: [{name: "counter", src: "ee", addr: "0x00200000", len: 4},
  {name: "pc", src: "regs_ee", addr: 676, len: 4}]`. Sources: `ee`, `iop`,
  `spu2`, and the fixed register blocks `regs_ee` and `regs_iop` (offsets in
  [FORMATS.md](FORMATS.md), section 6; 676 = 0x2A4 is the EE PC).
- `trigger`: `"tick"`, `"vsync"`, or `{pc: "0x00100100"}` (sampled each time
  that PC executes; inline, so not on a branch delay slot). `every: N` keeps
  every Nth sample.
- Every row carries `seq`, `vsync`, `tick` and `ee_cycle`, then the spans.
- At most 32 tables at once.

Python (numpy optional):

```python
from pcsx2dbg.tables import Table
t = Table(inst.root / "rows.tbl")
rows = t.rows(0, 20)              # dicts: seq, vsync, tick, ee_cycle, <span name>: bytes
a = t.numpy()                     # structured memmap: a["tick"], a["loop_counter"], ...
```

## 3. Probes without observer effect

**Count probes: which code runs, and how often.**

```text
pcsx2_probe {action: "add", pcs: ["0x00100100", "0x00100200"], kind: "count"}   # or names: [...] with symbols loaded
pcsx2_run   {until: {ticks: 600}}
pcsx2_probe {action: "list", hit_only: true, path: "coverage.json"}   # hits, first_vsync, first_tick, symbol
pcsx2_probe {action: "remove", all: true}
```

**Log probes: call order and arguments.**

```text
pcsx2_probe {action: "add", pc: "0x00100100", kind: "log", path: "calls.bin"}
pcsx2_run   {until: {ticks: 60}}
pcsx2_probe {action: "remove", all: true}
```

`calls.bin` holds 64-byte records: vsync, tick, cycle, PC, RA, SP, a0 to a3,
v0 ([FORMATS.md](FORMATS.md), section 4).

**Stop probes: halt at a PC.**

```text
pcsx2_probe {action: "add", pc: "0x00100100", kind: "stop"}
pcsx2_run   {until: {vsyncs: 600}}                    # stop.reason = "probe" when it is reached
```

What to know:

- **Count and log probes are inline**: a call in place, no block split. A run
  with them armed has the same per-frame hashes and the same speed as a run
  without (measured with 1,200 armed).
- **A stop probe makes its PC a block start**, which is what makes the halt
  exact. Since 0.8.0 that is all it does: at a PC every path reaches by a
  branch (a loop top, a function entry) a run with the probe armed, halting or
  not, is cycle-identical to a run without it. At a PC a path runs through,
  that path's block ends there, the same in every run with the probe: arm
  identical ones in the runs you compare
  ([DETERMINISM.md](DETERMINISM.md#whole-probe-blocks-080-arming-the-tick-pc-changes-no-timing)).
- **Delay slots.** A count or log probe on a branch delay slot never fires.
  `add` lists such PCs in `delay_slot_pcs` with a `warning`: probe the branch
  or its target.
- **Code loaded at run time.** Modules that are loaded and replaced share
  addresses. Arm their probes while the right module is in memory and check
  `code_changed` in the list (the bytes at the PC changed since arming).
- Arm many probes while the VM is paused (arming 1,200 took about 4 ms).

## 4. Who writes this variable?

```text
pcsx2_memwatch {action: "add", start: "0x00200000", len: 4, access: "w"}
pcsx2_run      {until: {vsyncs: 120}}
pcsx2_memwatch {action: "log", since: 0, max: 100}    # pc, pc_symbol, ra, addr, size, old, new, vsync, tick
pcsx2_memwatch {action: "remove", all: true}
```

Options: `onchange: true` logs only writes that change the value;
`path: "w.bin"` also writes 96-byte records to a file; `stop: true` halts at
the writer; `access: "r"` or `"rw"` traces reads. Load symbols first to get
`pc_symbol`.

Memwatches are EE-only, at most 16, and while any is armed every memory
instruction compiles as its own block: the run is slower and event timing may
move. Arm them for short windows. DMA writes are not CPU accesses: if a value
changes in a frame store but no memwatch record explains it, DMA wrote it.

## 5. Record a run

**A frame store: every frame, rewindable.**

```text
pcsx2_capture {action: "start", dir: "take", fields: true}     # keyframe_every 60, state_every 60
pcsx2_audio   {action: "start", path: "take.wav"}              # optional
... drive the game: pcsx2_run / pcsx2_step_ticks / pcsx2_input timeline ...
pcsx2_audio   {action: "stop"}
pcsx2_capture {action: "stop"}                                 # frames, bytes, stall statistics
pcsx2_store   {action: "info", store: "take"}
```

The store holds per frame: the hashes of every region page, the changed pages
(XOR + zstd), the applied pad (`inputs.bin`), optionally the displayed field,
and a save state every `state_every` frames. `dir` must be new or empty.

Options:

- `state_every: 0`: no state keyframes: faster, but no `restore_frame`.
- `contents: false`: a hash-only log (page hashes, no contents): enough for
  the divergence finder, smallest and fastest.
- `keyframe_every: 300`: fewer full keyframes for long captures (keyframes
  dominate disk use).
- `regions: "all"` adds the VU1 regions; `max_frames`, `max_bytes` and
  `min_free_gb` stop the capture cleanly.
- `dry_run: true`: start nothing and reply with the disk budget (the
  estimate for `max_frames`, free space, how many frames fit). A capture
  that names `max_frames` is refused up front if it would not fit.

**Query it offline** (no emulator needed; the store may be an absolute path):

```text
pcsx2_store {action: "diff", store: "take", frame_a: 100, frame_b: 101, region: "ee_ram", bytes: true}
pcsx2_store {action: "history", store: "take", space: "ee", addr: "0x00200000", size: 4}
pcsx2_store {action: "first_where", store: "take", addr: "0x00200000", size: 4, op: "<", value: 30}
pcsx2_store {action: "read", store: "take", frame: 120, space: "ee", addr: "0x00200000", len: 64}
pcsx2_store {action: "field_png", store: "take", frame: 120}
pcsx2_store {action: "inputs", store: "take", start: 0, max: 120}
pcsx2_store {action: "verify", store: "take"}
```

`history` lists every change of a value with its frame; `first_where` returns
the first frame, vsync and tick where the comparison holds (`op`: `==`, `!=`,
`<`, `<=`, `>`, `>=`, `&`). Store queries take numeric addresses, not symbol
names.

```python
from pcsx2dbg import pxfs
st = pxfs.Store(inst.root / "take")
img = st.image("ee_ram", 101)                        # the whole region at frame 101
print(st.diff_bytes("ee_ram", 100, 101)[:10])        # (offset, length) ranges
region, off = st.region_for("ee", prof.addr("loop_counter"))
print(st.history(region, off, 4)[:10])               # (frame, bytes) at every change
frame = st.find_vsync(1234)                          # the frame of an agent vsync
```

**An input log: the smallest recording.** A start state plus the applied pad
per vsync is enough to replay a run exactly ([section 6](#6-exact-replay)):

```text
pcsx2_state {action: "save", path: "take_start.p2s"}           # with the VM paused
pcsx2_input {action: "log_on", path: "take.inputs"}            # 32-byte records, one per vsync
pcsx2_state_info {}                                            # note vsync: the take's start
... drive the game ...
pcsx2_run   {until: {vsyncs: 1}}                               # end on a vsync boundary; note stop.vsync: the take's end
pcsx2_input {action: "log_off"}
pcsx2_hash_regions {}                                          # the end state's root hash, to check a replay
```

The log is two files: `take.inputs` (32-byte records of one port: the timeline's first slot, else port 0) and
`take.inputs.ports` (every pad slot, since 0.6.0). Keep both; a replay uses every slot when the second file is
there ([FORMATS.md](FORMATS.md)). `pcsx2_input {action: "log_info", path}` summarises a log.

Keep what must last: the instance root is scratch ([SAFETY.md](SAFETY.md),
section 6).

## 6. Exact replay

**Rewind inside a frame store.**

```text
pcsx2_restore_frame {dir: "take", frame: 412}
```

It loads the nearest state keyframe at or before the frame, replays the
recorded input, and compares every replayed frame's hashes with the store.
The reply has `verified` (and `first_mismatch_frame`, `mismatch_regions` when
false). The VM ends paused at that frame's vsync boundary and the pad holds
that frame's recorded input. Stop an active capture first. A store from an
earlier session works by absolute path, in an instance launched the same way
that has booted the game.

**Rewind and branch.**

```text
pcsx2_restore_frame {dir: "take", frame: 412}
pcsx2_state   {action: "checkpoint_save", name: "b412"}        # carries the pad too
pcsx2_input   {action: "timeline", entries: [[0, 16384], [10, 0]]}
pcsx2_capture {action: "start", dir: "branch1", state_every: 0}
pcsx2_run     {until: {vsyncs: 300}}
pcsx2_capture {action: "stop"}
pcsx2_store   {action: "diverge", store: "take", other: "branch1", align: "vsync"}
```

The branch's input starts at the next vsync; until then the game reads the pad
restored with the frame. To branch with a different input at frame 412
itself, restore frame 411 and start the timeline there.

**Replay an input log.** Use an instance that runs the game and was launched
with the same options as the take. Pause it and load the take's start state,
so that the replay starts from the same paused point as the take did
(an instance launched with `statefile` starts running at once):

```text
pcsx2_halt  {}
pcsx2_state {action: "load", path: "/path/to/take_start.p2s"}   # the reply has paused: true
```

**Which instant a record belongs to.** Record k (counting from 0) is the pad
the controller held from the (k+1)-th vsync start after `log_on`: the vsync
at which that input was applied, whatever set it. It is not the tick at which
the game reads it (that is later, by the game's own latency). A `pad_set` or
`step_ticks {pad}` sent while the VM is paused reaches the controller at the
first vsync start of the run that follows, so with `log_on` given at the same
paused point, an input set before the n-th one-vsync step is record n-1.
`replay` installs record k at the (k+1)-th vsync start after the install, so
from the same paused start state there is nothing to add or subtract. Checked
on a BIOS boot (0.9.0): a 48-vsync take with five presses and releases set
through `step_ticks {pad}`, replayed from its start state, gave the same
EE cycle, pad state and region hashes at every one of the 48 vsync stops and
the same end hash, while the same stretch without the presses differed from
the step after the first press. Not covered by that check: input from a real
host controller or keyboard (a visible window), which the log records the same
way, at the vsync it was applied; if a recorder of your own keeps another
time base (the tick it sent the input on, or the tick the game saw it), convert
with this rule rather than with an offset found by trial.

Then install the log and run as many vsyncs as it has records. Over MCP:

```text
pcsx2_input {action: "replay", path: "/path/to/take.inputs"}   # every recorded pad slot + its card re-seats;
                                                                # the reply has vsyncs: N
pcsx2_run   {until: {vsyncs: N}}
pcsx2_hash_regions {}                                           # equals the take's end hash
```

In Python (`pcsx2dbg.inputs`; the same code the MCP action runs):

```python
from pcsx2dbg.inputs import read_log, replay

log = read_log("/path/to/take.inputs")       # format 1 (one port) or 2 (every pad slot)
r = replay(c, log)                           # the VM is paused at the start state
c.call("run", until={"vsyncs": r["vsyncs"]}, timeout_s=600)
print(c.call("hash_regions")["root_hash"])   # equals the take's end hash
```

`replay` schedules a `card_reseat` for every marked record and uploads one
timeline track per recorded slot (offset 0 = the next vsync), holding the last
state. `log.timeline()` gives the `input_timeline` parameters if you want to
edit them first; `log.records[i]["pads"]` is the pad of every slot at vsync i.

Conditions for an exact replay: the same start state, the same launch options
(renderer, MTVU), the recording's timing model (0.8.0: the log's header and a
store's `run.json` name it, and `replay` / `restore_frame` select its probe
block shape: a log recorded before 0.8.0 replays with split probe blocks, as
it was made; the reply's `timing` says what was selected), the same stop
probes at PCs a path runs through, and
the log turned on at the point where the replay installs the timeline (both
paused at the start state). The record layout is in
[FORMATS.md](FORMATS.md) ("Input records"). Frame-store replays
(`restore_frame`) repeat marked card re-seats by themselves; `replay`
schedules them for an input log. `test_bios.py` replays a two-controller log
and a one-port log recorded by 0.5.0; still confirm each replay of your own
takes by its end hash (or capture both runs hash-only and use
[section 7](#7-find-where-two-runs-diverge)).

## 7. Find where two runs diverge

Capture both runs the same way from the same state (a hash-only log is
enough), then ask for the first difference:

```text
pcsx2_state   {action: "checkpoint_save", name: "C"}
pcsx2_capture {action: "start", dir: "a", contents: false, state_every: 0}
pcsx2_run     {until: {vsyncs: 600}}
pcsx2_capture {action: "stop"}
pcsx2_state   {action: "checkpoint_restore", name: "C"}
... the variant: other input, probes, a memory write ...
pcsx2_capture {action: "start", dir: "b", contents: false, state_every: 0}
pcsx2_run     {until: {vsyncs: 600}}
pcsx2_capture {action: "stop"}
pcsx2_store   {action: "diverge", store: "a", other: "b", align: "frame"}
```

The reply names the first frame whose root hash, EE cycle or IOP cycle
(0.10.0) differs, and `same_length` says whether both stores hold the same
number of frames (only the common prefix is compared); it also names the
regions that differ and their pages; with contents in both stores
(`contents: true`) also up to 64 differing bytes with their addresses.
`align: "vsync"` or `"tick"` pairs frames by counter instead of by index, for
runs that started at different points. `store` and `other` are relative to
the same instance's root; give absolute paths for stores of different
instances or sessions.

For a quick equality check without a capture, compare
`pcsx2_hash_regions {}` (or `pcsx2_step_ticks {hash: true}`) between the runs:
equal root hashes mean equal contents of the hashed regions. The cycle
counters, GS local memory and device internals are not hashed: compare
`ee_cycle` and `iop_cycle` as well ([EXACTNESS.md](EXACTNESS.md#what-the-instruments-cover)).

## 8. GS reads (the picture)

```text
pcsx2_gs {action: "field", path: "now.png"}           # the displayed circuit, from GS local memory
pcsx2_gs {action: "field", path: "now.rgba", format: "rgba", circuit: 1}
pcsx2_gs {action: "vram", path: "vram.bin"}           # all 4 MiB of GS local memory
pcsx2_gs {action: "dump", path: "gsdump", frames: 60} # gsdump.gs.zst, complete after 60 more frames have run
```

- `field` returns width, height, pixel format, the display registers as the
  EE wrote them (PMODE, SMODE, DISPFB, DISPLAY, BGCOLOR) and a hash of the
  pixels. With the software renderer (13, the default) these are the exact
  pixels in GS memory; hardware renderers do not keep rendered pixels there.
- **One field per frame, offline:** capture with `fields: true`, then
  `pcsx2_store {action: "field_png", store: "take", frame: F}`.
- **Which tick does a picture show?** `field` reads what the CRTC displays at
  the stop. A double-buffered game displays the picture it built during tick
  t one or more ticks later, and the lag is game-specific. Measure it once:
  the DISPFB registers as the EE wrote them are in the reply's `regs` and in
  the `gs_priv` region, and a frame buffer that is not displayed yet can be
  read raw with `pcsx2_mem {action: "read", space: "gs", ...}` or `vram`
  (GS local memory is in the GS's block order; no de-swizzle helper ships
  here).
- **GS dump:** the upstream dump format (initial GS state, then every GIF
  transfer and vsync), for replay in the GS runner (`pcsx2-gsrunner`) or the
  emulator's GS debugger.
- Pixel comparisons between runs need the same frame index and, for
  interlaced field rendering, the same field parity.

## 9. Audio tap and analysis

```text
pcsx2_audio {action: "start", path: "span.wav"}       # sample 0 = the next vsync
pcsx2_run   {until: {vsyncs: 1800}}                   # 30 s of emulated time (NTSC), faster than real time
pcsx2_audio {action: "stop"}                          # samples, seconds, vsync_marks, peak
pcsx2_audio {action: "analyze", path: "span.wav"}     # samples, seconds, peak, onset vsyncs, silent vsyncs
```

The WAV is what the SPU2 mixed, sample-exact, in emulated time: 48,000 Hz,
16-bit stereo, no host audio device, no time stretching. `span.wav.marks`
gives the sample index at every vsync (800.8 samples per NTSC field), so the
audio of the frame at vsync V starts at that mark's sample. Start a capture on
the same vsync to line audio up with fields.

An agent cannot listen, so judge by numbers. Per-vsync loudness in Python:

```python
from pcsx2dbg.audio import AudioTap
tap = AudioTap(inst.root / "span.wav")
for p in tap.per_vsync()[:10]:
    print(p["vsync"], p["tick"], p["samples"], round(p["rms_l"]), round(p["rms_r"]), p["peak"])
print(tap.analyse())
```

A silent WAV usually means the game is silent in that span: analyse a longer
window before suspecting the tap.

## 10. Checkpoints and save states

**Checkpoints: in memory, for search and A/B within one session.**

```text
pcsx2_state {action: "checkpoint_save", name: "c1"}
... try something ...
pcsx2_state {action: "checkpoint_restore", name: "c1"}   # about 65 ms; also restores the pad hold of the save
pcsx2_state {action: "checkpoint_list"}
pcsx2_state {action: "checkpoint_drop", name: "c1"}
```

At most 16. A search may restore as often as it likes: the same pad per tick
after a restore gives the same ticks, cycles and hashes as a run that never
restored, so a candidate found by search reproduces when it is played
straight.

**Save states: files, across sessions.**

```text
pcsx2_state {action: "save", path: "states/boss.p2s"}        # under the root; complete when it returns
pcsx2_state {action: "load", path: "states/boss.p2s"}        # this instance already runs the game
pcsx2_launch {iso: "/path/to/game.iso", statefile: "/path/to/boss.p2s", profile: "/path/to/profile.json"}
```

- States are saved by path, never by slot.
- A state saved by this fork replays exactly: it carries the SPU2 decode
  state, the event scheduling, the pad it was saved with and the memory
  cards' seat.
- Start a new instance from a state with `statefile` at launch. A game state
  loaded into an instance that is still in the BIOS replays differently
  (`load` then returns a `warning`).
- `load {tick: N}` sets the tick counter, so ticks continue the numbering of
  the run that saved the state.
- States from other PCSX2 versions (another save version) are refused.
- After a load the game reads the saved pad until the next vsync; set new
  input before you resume.

## 11. Memory cards

Why a re-seat exists: on a state load, PCSX2 ejects the cards only when its
card checksum differs from the one in the state, and that checksum cannot
tell most unwritten cards apart. A game that cached "same card" before the
state was saved then keeps believing it, whatever card file is mounted.
Pulling the card and putting it back is what a player would do; `pcsx2_card`
does it at an exact vsync.

```text
pcsx2_card {action: "status"}                          # per card: present, out, terminator, pending and applied re-seats
pcsx2_card {action: "reseat", port: 0, slot: 0, frames: 60}   # out for 60 vsyncs from the next vsync
pcsx2_run  {until: {vsyncs: 120}}
pcsx2_card {action: "status"}
```

- `port: 0` is the console's memory card slot 1; `slot` is 0 unless a
  multitap is used. `at_vsync` (absolute agent vsync) or `after_vsyncs`
  (default 1) chooses the vsync; `frames` is 1..3600.
- While out, the slot answers as empty; afterwards the card returns "not
  ready", so the game's next card check sees a changed card and reads it
  again. The card file is not reopened.
- Refused: no card in that slot, a vsync that is not in the future, a window
  that overlaps a pending re-seat of the same card.
  `pcsx2_card {action: "cancel", port: 0, slot: 0}` drops pending ones.
- **Replays.** The input log marks the vsync of each re-seat. Frame-store
  replays repeat it; an input-log replay schedules it again
  ([section 6](#6-exact-replay)).
- **States.** A state saved by this fork between a re-seat and the game's
  next card check still shows the changed card after a load.

The instance's memory-card folder is scratch and starts empty. To give the
game a card, point the instance at a folder that holds a **copy** of a card
file, never at the human's own card folder. From Python that is
`LaunchConfig(ini_overrides={"Folders": {"MemoryCards": "/path/to/card-copy-folder"}})`
plus the ini's `[MemoryCards]` file names (unverified: not covered by the
tests).

## 12. Two instances (A/B)

```text
pcsx2_launch {name: "a", iso: "/path/to/game.iso", statefile: "/path/to/start.p2s", profile: "/path/to/profile.json"}
pcsx2_launch {name: "b", iso: "/path/to/game.iso", statefile: "/path/to/start.p2s"}

# put both at the same paused point, with the same tick numbering
pcsx2_halt    {instance: "a"}
pcsx2_state   {instance: "a", action: "load", path: "/path/to/start.p2s", tick: 0}
pcsx2_halt    {instance: "b"}
pcsx2_state   {instance: "b", action: "load", path: "/path/to/start.p2s", tick: 0}

pcsx2_capture {instance: "a", action: "start", dir: "run", contents: false, state_every: 0}
pcsx2_capture {instance: "b", action: "start", dir: "run", contents: false, state_every: 0}
pcsx2_run     {instance: "a", until: {ticks: 600}}
pcsx2_input   {instance: "b", action: "timeline", index: "tick", entries: [[100, 16384], [110, 0]]}
pcsx2_run     {instance: "b", until: {ticks: 600}}
pcsx2_capture {instance: "a", action: "stop"}
pcsx2_capture {instance: "b", action: "stop"}
pcsx2_store   {action: "diverge", store: "<root of a>/run", other: "<root of b>/run", align: "frame"}
```

Each instance has its own port, PINE slot, data folder and root (`<root of
a>` is the `root` in a's launch reply; `pcsx2_instances` lists them). Every
tool takes `instance`; `pcsx2_use {instance: "b"}` changes the default. Both
instances belong to one session and share its run lock. A profile loaded once
is applied to every later launch of the bridge.

An instance launched with `statefile` starts running at once, so the two are
at different points when you reach them: the pause-and-load step above puts
both at the same point (frame 0 of each capture is then the same vsync, and
`tick: 0` gives both the same tick numbering). For a valid comparison launch
both the same way (renderer, MTVU, block shapes) and arm the same stop
probes. `pcsx2_run {async: true}` plus `pcsx2_run_wait` runs them at the same
time. `upstream_blocks: true` on one instance compares canonical against
upstream block shapes, which is expected to differ.

Python: `a = s.launch("a", cfg); b = s.launch("b", cfg)` in one `Session`,
then one client per instance.

## 13. Compare against an external per-tick log

When another program (a reimplementation, a port, a model of the game) logs
values per game frame, record the same values from the emulator at the tick
PC and compare row by row:

```text
pcsx2_table   {action: "add", name: "rows", path: "rows.tbl", trigger: "tick", spans: "profile"}
pcsx2_capture {action: "start", dir: "orig", fields: true, state_every: 0}
... feed the other program's recorded input (a timeline indexed by tick, or step_ticks) ...
pcsx2_table   {action: "remove", name: "rows"}
pcsx2_capture {action: "stop"}
```

- Compare the table's columns with the external rows tick by tick
  (`Table.numpy()`); the first differing tick is the divergence.
- Every table row carries its vsync; `pxfs.Store(...).find_vsync(vsync)`
  gives the frame, and `pcsx2_store {action: "field_png", frame}` its picture.
- **Input latency.** The emulator applies input the way a console does: at a
  vsync start, and the game sees it some ticks later
  (`pad.latency_ticks`). If the other program applies a recorded pad on the
  same tick, either shift the script by the latency or write the game's pad
  word directly on each tick ([section 1](#1-exact-stepping), "Writing a
  value on an exact tick").

## 14. Symbols

```text
pcsx2_symbols {action: "build", sources: ["/path/to/symbols.txt", "/path/to/functions.csv"], tag: "main"}
pcsx2_symbols {action: "load", path: "/path/to/module3.sym", tag: "module3",
               when: {addr: "0x00200030", value: 3, size: 4}}
pcsx2_symbols {action: "resolve", addr: "0x00100100"}
pcsx2_symbols {action: "list"}
```

`build` merges your project's own symbol lists (nocash `.sym`, a CSV with
address and name columns, or `name = 0xADDR;` lists; lowest priority first)
into one `.sym` file under the instance root and loads it. A set with `when`
is active only while the word at `addr` has that value: use one set per
module for code that is loaded at run time. A profile's `symbols` list does
the same at launch. Symbol files contain names and addresses only. With
symbols loaded, addresses in tool calls may be names (`"main_loop"`,
`"main_loop+0x10"`), stops and memwatch records carry `symbol`, and
`pcsx2_probe {names: [...]}` arms probes by name.

## 15. A recording that outlives the emulator version

A recording rooted at a save state dies with the emulator version that saved
the state; one rooted at power-on can be replayed on any build
([DETERMINISM.md](DETERMINISM.md#recordings-across-emulator-versions)). Record
from power-on, keep states only as accelerators, and regenerate after every
emulator update.

```text
pcsx2_launch {iso: "/path/game.iso", profile: "/path/profile.json", boot_recording: true}   # paused at power-on
pcsx2_capture {action: "record_start", dir: "run1"}        # input log, per-tick words, per-vsync hashes: on
pcsx2_input {action: "timeline", entries: [[400, 8, 127, 127, 127, 127], [405, 0, 127, 127, 127, 127]]}
pcsx2_run {until: {vsyncs: 2400}}
pcsx2_capture {action: "record_state", name: "menu"}       # an accelerator for this emulator version
pcsx2_step_ticks {ticks: 1, pad: {buttons: 16384}}         # ... play: timelines, step_ticks, runs
pcsx2_capture {action: "record_take", name: "level1"}      # optional: the next take starts here
pcsx2_capture {action: "record_stop"}                      # <root>/run1 is complete; move it where you keep recordings
```

After an emulator update (or to check a build), replay it there:

```text
pcsx2_capture {action: "regenerate", recording: "/keep/run1", out: "/keep/run1-on-new", app: "/new/build/PCSX2.app",
               iso: "/path/game.iso", alignment: "vsync"}
```

It launches an instance of its own on that build, paused at power-on, applies
the recorded inputs, saves every state again at its instant (`out/recording/
<take>/states/`: later takes can start from them), and writes
`out/regeneration.json` and `out/REPORT.txt`. Read the verdict:

| Verdict | Do |
|---|---|
| `identical` | nothing: the build computes what the recording computed; use `out/recording` as the recording from now on |
| `timing-only`, or `game-visible` under `vsync` alignment | run again with `alignment: "tick"`: if every tick's words are then equal, the game's logic is unchanged and only emulated time differs; the report names the first tick whose timing moved |
| `game-visible` under `tick` alignment | the build computes other values from that tick on (the report names the tick, the words and both sides' cycle counts): the recording has to be made again from the last state that still agrees |

From Python (`pcsx2dbg.recording`; the same from the command line with
`python3 -m pcsx2dbg.recording record|regenerate|compare|info`):

```python
from pcsx2dbg import recording
from pcsx2dbg.launcher import LaunchConfig, Session
from pcsx2dbg.profile import Profile
with Session() as s:
    cfg = recording.boot_config(LaunchConfig(iso="/path/game.iso", pads=2))
    inst = s.launch("rec", cfg)
    rec = recording.Recorder.begin(inst, "run1", cfg=cfg, profile=Profile.load("/path/profile.json"))
    rec.pads({"0": [[400, 8, 127, 127, 127, 127], [405, 0, 127, 127, 127, 127]]})   # or drive inst.client() yourself
    rec.run(vsyncs=2400)
    rec.state("menu")
    rec.next_take("level1")
    rec.run(ticks=1800)
    path = rec.finish()
report = recording.regenerate(path, out="/keep/run1-on-new", app="/new/build/PCSX2.app", iso="/path/game.iso")
print(recording.report_text(report))
```

A later take in another process: launch from the last take's end state
(`<rec>/<take>/states/end.p2s`, with `UI/StartPaused`) and
`recording.Recorder.resume(inst, path)`; the instance must stand exactly
there. The whole chain still regenerates from the first take's power-on in
one pass, and each take's recorded start is checked against the replay's end
of the take before it. Rules: record with a fixed set of stop probes (the
profile's tick PC is armed from power-on); do not write memory from outside
during a recording; memory cards are given at launch (`LaunchConfig.cards`)
so that their images travel with the recording.

## Checking a determinism claim yourself

Use [section 7](#7-find-where-two-runs-diverge) with your variant between the
two captures. [DETERMINISM.md](DETERMINISM.md) explains what is expected to be
exact and what is not.
