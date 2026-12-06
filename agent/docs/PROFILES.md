# Per-game profiles

The emulator and the tools know nothing about any game. Everything
game-specific lives in a **profile**: a small JSON file that your project
writes, keeps in its own repository and hands to the tools. This page is the
schema and, since it is the first thing a new project needs, how to get one:
[`profile discover`](#the-automated-way-profile-discover) proposes a draft in
about a minute, and [the manual procedure](#by-hand) finds or checks each value.

An example with made-up values: [`../profiles/example.json`](../profiles/example.json).

## Giving the tools a profile

| Where | How |
|---|---|
| MCP | `pcsx2_launch {iso, profile: "/path/profile.json"}`, or `pcsx2_profile {action: "load", path}` at any time |
| Environment | `PCSX2_AGENT_PROFILE=/path/profile.json` (the MCP server loads it at the first launch; the tests use it as the default for `--profile`) |
| Python | `Profile.load(path)` (no argument: the environment variable), then `prof.apply(client, inst.root)` |

Applying a profile to a running instance sets the tick PC and loads the symbol
sets. The MCP server applies it once the VM runs; BIOS-only launches skip it.

## Schema `pcsx2-agent-profile/1`

```json
{
  "schema": "pcsx2-agent-profile/1",
  "name": "Example Game",
  "serial": "SLUS-00000",
  "tick": { "pc": "0x00100000", "cpu": "ee" },
  "memory": {
    "loop_counter":  { "addr": "0x00200000", "len": 4 },
    "vsync_counter": { "addr": "0x00200004", "len": 4 },
    "pad":           { "addr": "0x00200010", "len": 2, "space": "ee", "note": "button word" },
    "rng":           { "addr": "0x00200020", "len": 4 }
  },
  "pad": { "port": 0, "latency_ticks": 2, "memory": "pad" },
  "symbols": [
    { "path": "symbols/main.sym", "tag": "main" },
    { "path": "symbols/module3.sym", "tag": "module3",
      "when": { "addr": "0x00200030", "value": 3, "size": 4 } }
  ],
  "extra": { "state_prefix": "SLUS-00000" }
}
```

Every address above is a placeholder. Numbers are JSON numbers or `"0x..."`
strings.

| Key | Required | Meaning |
|---|---|---|
| `schema` | yes | exactly `"pcsx2-agent-profile/1"` |
| `tick.pc` | **yes** | PC of the game's **main-loop top**: executed once per pass of the main loop, and a branch target: every path reaches it by a branch or jump, so arming it changes no timing and a stop there is exact ([DETERMINISM.md](DETERMINISM.md)). 4-byte aligned. This defines a "tick" for `run {until:{ticks}}`, `step_ticks`, tick tables and every record's tick stamp |
| `tick.cpu` | no | `ee` (default) or `iop` |
| `name` | no | free text for humans |
| `serial` | no, recommended | the disc's serial as `hello.game.serial` reports it (`pcsx2_launch` shows it). Compared with the running disc before the profile is applied; punctuation and case are ignored, so `SLUS-000.00` and `slus_00000` are the same serial |
| `crc` | no | the disc's CRC as `hello.game.crc` reports it (a number or a `"0x..."` string): tells apart discs that share a serial (revisions, patched images). Compared too |
| `memory` | no | named ranges: `{addr, len (default 4, up to 1 MiB), space ee\|iop\|spu2\|gs (default ee), note}`. `pcsx2_step_ticks {reads:"profile"}`, `pcsx2_table {spans:"profile"}` and `pcsx2_profile {action:"read"}` use all of them, in file order. Any names are allowed; four have a documented meaning (below) |
| `pad.port` | no | controller port your inputs go to (default 0) |
| `pad.latency_ticks` | no | how many ticks after a pad hold is set the game's own pad memory shows it. Informational: your scripts use it to line inputs up with what the game sees |
| `pad.memory` | no | which `memory` entry holds the pad word (default `"pad"` when that entry exists) |
| `symbols` | no | symbol sets to load: `path` (relative to the profile file; `.sym`, `.csv` or a `name = 0xADDR;` list, see [FORMATS.md](FORMATS.md)), `tag`, optional `base`, `cpu`, and `when {addr, value, size}` for code that is only loaded at times (the set is active while that memory holds that value) |
| `timing.probe_blocks` | no | `"split"` or `"whole"` (0.8.0). Applying the profile selects this probe block shape (`jit_reset {probe_blocks}`). Leave it out for a new project (the engine's default, whole, has no observer effect at a branch target). Set `"split"` when the project keeps recordings made by 0.4.0 to 0.7.x with the tick armed: they replay exactly only with split probe blocks ([DETERMINISM.md](DETERMINISM.md)) |
| `extra` | no | your project's own keys (state-file prefixes, route names, anything). The fork's tools ignore it |

Well-known `memory` names:

| Name | Meaning | Used by |
|---|---|---|
| `loop_counter` | a u32 the game adds 1 to once per main-loop pass | the game tests check "+1 per tick" with it ([TESTS.md](TESTS.md)); a good sanity column in any per-tick table |
| `vsync_counter` | a u32 the game's vertical-blank handler counts | lag detection: ticks versus vsyncs |
| `pad` | the button word the game stores after reading the controller | measuring `pad.latency_ticks`; checking what the game saw |
| `rng` | the state of the game's random number generator | comparing two runs, seeding analysis |

A wrong schema, a missing `tick.pc` or a malformed entry is refused with a
message that names the key.

## Finding the values for a new game

Start an instance with no profile and bring the game to a steady state (a menu
or gameplay, not a loading screen or a movie), then let the tool propose the
values. Check what it proposes; do by hand what it could not find.

```
pcsx2_launch {iso: "/path/to/your/game.iso"}
pcsx2_run {until: {vsyncs: 1800}}        # past logos; press buttons with pcsx2_pad_press if needed
```

### The automated way: profile discover

```
pcsx2_profile {action: "discover"}                                        # about a minute
pcsx2_profile {action: "discover", states: ["/path/menu.p2s"]}           # also verify the tick in other states
```

Python: `pcsx2dbg.discover.discover(client, inst.root, states=[...])`. Command
line: `python3 -m pcsx2dbg.discover --port 21512` for a running instance, or
`--iso game.iso --settle-vsyncs 1800` to launch one.

It proposes, each with its evidence and a confidence (`high`, `medium`, `low`)
and never silently:

| Value | How it is found | What makes the confidence |
|---|---|---|
| `tick.pc` | Every loop head (the target of a backward branch) and every function entry in the code that is in EE RAM gets an inline count probe; the game runs two windows of vsyncs; the PCs that share the most common hit count are the once-per-frame code. A second pass counts each loop's back edge and logs the stack pointer. The main-loop top is the loop head that is entered through its back edge on every pass, never leaves, and has the most once-per-frame code running deeper on its stack. The first candidates are then armed as the tick, one after the other, and stepped 300 ticks: every stop must be a tick stop at that PC, with at least one vsync between two stops; the engine's `path_may_run_through` for that PC is recorded (true lowers `high` to `medium` and adds a note: arming such a PC is not timing-neutral) | `high`: a loop that never left, verified in the current state and in every state you gave (at least one), with no rival that has half as much code under it. `medium`: verified in one state only, or it did not tick in one of yours, or a rival exists. `low`: only a function entry qualified |
| `memory.loop_counter` | u32 words that went up by exactly one on each of four ticks; then where in the frame each one changes, and who writes it (a write watch: how often, from which PC, on which stack) | `high`: one write per tick, on the main loop's stack, before the vsync |
| `memory.vsync_counter` | the same search; a word written on another stack than the main loop's (an interrupt handler, another thread), or one that grows by the number of vsyncs a tick took when ticks take more than one | `high`: written on the kernel's stack after the vsync start, or the game runs slower than the field rate (the two kinds then count differently) |
| `memory.pad`, `pad.latency_ticks` | a controlled experiment from a checkpoint: neutral pad, one button held for 8 ticks, released for 8, with a memory snapshot after every tick; then the same with a second button. A word counts when it differs from the neutral snapshot in exactly one bit, in the same way for both buttons (a different bit each). Roles: `held` (on from tick n of the hold to its end, off after the release), `pressed` and `released` (on for one or two ticks: edge-triggered words). The latency is n: the number of ticks, counting the one that set the pad, until the word shows the button | `high`: a held word, the same latency for both buttons, in a known bit order |
| `memory.rng` | words that change on every tick without a constant step; for the best ones a write watch over 6 ticks, and a fit of `new = old * a + c (mod 2^32)` to consecutive writes | `high`: four or more consecutive writes fit one (a, c). `low`: no fit, only "about half its bits flip every tick" (generators that are not linear congruential look like that), or a later copy of a fitted word |

The reply is a summary; the full record is in two files under the instance
root (`discover/`, or the folder you name with `out`):

- `profile.draft.json`: a profile with `serial` and `crc` from `hello`, the
  values that were found, a `note` on each memory entry, and
  `extra.draft: true` plus `extra.discover.confidence` per value. It is a
  **draft**: `pcsx2_profile {action:"load"}` loads it like any profile and
  shows `draft: true` until you remove `extra.draft`.
- `evidence.json`: every candidate with its numbers (hit counts, back edges,
  stack pointers, verification runs, writers, the pad words with role, bit
  order and latency), so that a wrong proposal can be corrected from the list
  instead of starting over.

**Nothing is applied.** Discovery takes a checkpoint first and puts the machine
back at the end (equal region hashes, checked by `agent/tests/test_discover.py`),
removes its probes and write watches, and restores the tick PC that was set
before. It runs the game for some hundred frames meanwhile, and the pad
experiment presses two buttons (default `l2` and `r2`; `buttons: ["cross",
"square"]` picks others), all of which the checkpoint undoes. The in-memory
write-watch log keeps discovery's records: read your own from `next_since` on.

It refuses, with what to do, when no game runs, when write watches or log
probes are armed (it uses their record files), or when the build has no probes.
Parameters: `states` (save states of other moments of the same game, made by
this build, to verify the tick in), `buttons`, `port` (controller port, 0),
`verify_ticks` (300), `skip` (any of `counters`, `pad`, `rng`), `wide` (scan
every non-empty page for code instead of the pages near a `jr ra`), `out`.

What to check before you trust a draft:

- **The tick PC in every mode you will drive.** One state proves one mode. A
  movie or a loading loop that runs inside one main-loop pass does not tick
  (the reply says in which of your states it did not): run those stretches by
  vsyncs. A game with a different loop per mode needs a tick PC common to all,
  or a profile per mode.
- **The counters.** `evidence.json` lists up to 64 candidates per kind; a game
  has many words that count frames (animation timers, per-object clocks). The
  first one is the one written closest to the main loop; pick the one your
  project means.
- **The pad word.** `words[]` lists every word that followed both buttons. The
  proposal is the first held, active-high word (the game's own button word);
  active-low words are the raw controller data or copies of it and usually
  show the button a tick earlier. `layout` says whether the word uses these
  tools' masks (`0x4000` = cross) or the byte-swapped order of Sony's pad
  library (cross = `0x0040`). Measure the latency in gameplay, not only in a
  menu.
- **The generator.** A fit proves a linear congruential step, not that the
  game's randomness comes from that word.

Measured: on the fork's test program the proposals equal the program's own
profile (tick PC, both counters, the generator with its constants; "no pad
block found", because the program has no pad code); about 15 s. That program
cannot show a pad block being found, so the pad experiment's positive result
has only ever been checked on a real game (the one run below), not by a test
in this repository. On one
commercial game (one run, from a gameplay state plus a state 30 s after a cold
boot; 99 s): 3,655 PCs were probed (1,382 loop heads and 2,322 function
entries in 313 code pages), 187 of them ran once per frame, and of 18 loop
heads in that group the true main-loop top ranked first and was verified in
gameplay; it did not tick in the cold-boot state and the reply said so
(confidence `medium`). The pad experiment found seven words, among them the
project's own pad word; the earliest word showed the button after 2 ticks, the
project's word after 3. The project's two counters were not among the
candidates that run listed (it listed 12 and 8 of 33 words and had writer
evidence for 16); listing and ranking were changed after that run (every
candidate gets a write watch, the lists hold 64, the writer's stack decides the
kind) and the changed version was then run on the test program only. That
project's profile names no generator; the tool proposed two linear
congruential words.

Measured again with the changed version, by the repository test this time
(`test_discover.py` with that game, its hand-made profile and one gameplay
state; 0.11.0, 21 s): 11 of its 15 checks passed. The tick PC was the first
of 21 loop heads and verified in that state (confidence `medium`: one state);
nothing was applied and the machine state was put back; the draft loaded and
drove the game. The four that failed are the comparison with the hand-made
profile: its loop counter was not among the 2 words listed, its vsync counter
was the 7th of 30, none of the 5 words that followed both buttons was its pad
word, and the earliest of them showed a button after 2 ticks where the
profile's word shows it after 3. So on this game the tool finds the tick PC
and gives leads, not answers, for the rest: check every proposal by hand
(below) before you rely on it ([EXACTNESS.md](EXACTNESS.md), DISC-02 to
DISC-04).

### By hand

The manual procedure: the fallback when discovery finds nothing or the wrong
thing, and the way to check a proposal. Status: steps 1, 2, 4 and 6 were run
end to end, through the MCP server, on the fork's own test program; the calls
and replies are in [the worked example](#a-worked-example-the-test-program)
below, and you can repeat them with nothing but a build and a BIOS. The test
program ignores the pad, so step 3 (the pad word and its latency) is written
from how it was done for one commercial game by hand; the automated experiment
above is the one that was run on a game with this version. On a real game the
outputs (disassembly, memory) are the game's own code and data: keep them out
of repositories ([LEGAL.md](LEGAL.md)). All addresses in the steps are
placeholders.

#### Step 1: the tick PC (main-loop top)

You want one address that the game executes exactly once per pass of its main
loop and that is the target of a branch (the loop's back edge).

If your project already has symbols or a disassembly: it is the address the
main loop's closing branch jumps back to. Otherwise find it with the debugger:

1. **Find the main loop function.** Paused at a vsync, the game is usually
   waiting for the next frame somewhere below its main loop.
   `pcsx2_get_backtrace {}` lists return addresses; the outermost frames are
   in the main loop (or in `main` itself).
2. **Find the loop's top.** `pcsx2_disassemble {address, count}` around the
   outermost return address: look for the backward branch or jump that closes
   the loop; its target is the candidate.
3. **Count it.** Arm inline counters on a few candidates and run:

   ```
   pcsx2_probe {action: "add", pcs: ["0x00100000", "0x00100040"], kind: "count"}
   pcsx2_run {until: {vsyncs: 600}}
   pcsx2_probe {action: "list", hit_only: true}
   pcsx2_probe {action: "remove", all: true}
   ```

   The right one has about one hit per displayed frame: near 600 for a game
   running at the field rate, near 300 at half rate, and fewer while the game
   lags or loads. A candidate with thousands of hits is inside an inner loop;
   one with a handful is outside the main loop.
4. **Check that arming it is timing-neutral.** `pcsx2_tick {pc: "0x00100000"}`
   replies `path_may_run_through`. `false` means every path reaches the PC by
   a branch or jump, so arming it changes no timing. `true` means some path
   runs into it from the instruction before: arming it ends that path's block
   there, which can move emulated timing by cycles (the reply's `timing_note`,
   [DETERMINISM.md](DETERMINISM.md)); move to the branch target itself. Then
   `pcsx2_run {until: {ticks: 1}}` a few times: every stop must report
   `reason: "tick"` and that PC. The stop's `exact` field does not help here:
   it is `true` for every stop except a halt that timed out
   ([EXACTNESS.md](EXACTNESS.md), STEP-08).
5. **Check it across the game.** Games may have more than one loop (a movie
   player, a loading loop, a different loop per mode). A tick PC that stops
   being hit there makes `ticks` runs time out; either pick a point common to
   all loops or use vsync-based runs in those stretches.

#### Step 2: `loop_counter` (optional, recommended)

A u32 that increases by 1 per tick proves the tick PC and makes a good first
table column. With the tick set, dump EE RAM at three consecutive ticks and
keep the words that went up by one each time.

With the MCP tools, write the three dumps (32 MiB each; they land under the
instance's root folder, the `root` path in the `pcsx2_launch` reply):

```
pcsx2_mem {action: "read", space: "ee", addr: 0, len: 33554432, path: "ram0.bin"}
pcsx2_run {until: {ticks: 1}}
pcsx2_mem {action: "read", space: "ee", addr: 0, len: 33554432, path: "ram1.bin"}
pcsx2_run {until: {ticks: 1}}
pcsx2_mem {action: "read", space: "ee", addr: 0, len: 33554432, path: "ram2.bin"}
```

and compare them with a few lines of Python (standard library only; save as
`plus_one.py` outside the repository and run
`python3 plus_one.py <root>/ram0.bin <root>/ram1.bin <root>/ram2.bin`):

```python
import array, sys
d = []
for path in sys.argv[1:4]:
    words = array.array("I")                      # u32, little-endian on x86-64 and arm64 hosts
    words.frombytes(open(path, "rb").read())
    d.append(words)
hits = [i * 4 for i in range(len(d[0])) if d[1][i] == d[0][i] + 1 and d[2][i] == d[1][i] + 1]
print([hex(a) for a in hits[:50]])
```

The same in one Python session instead of the MCP tools, where `inst` and `c`
come from the launcher as in [SETUP.md](SETUP.md#6-first-run-check)
(`inst = s.launch("a", LaunchConfig(iso=...))`, `c = inst.client()`) and numpy
is installed with `agent/.venv/bin/pip install numpy`:

```python
import numpy as np
dumps = []
for i in range(3):
    c.call("mem_read", space="ee", addr=0, len=0x2000000, **{"as": "file"}, path=f"ram{i}.bin")
    dumps.append(np.fromfile(inst.root / f"ram{i}.bin", dtype="<u4"))
    c.call("run", until={"ticks": 1})
hits = np.nonzero((dumps[1] == dumps[0] + 1) & (dumps[2] == dumps[1] + 1))[0] * 4
print([hex(a) for a in hits[:50]])
```

Repeat with more ticks until few candidates remain; prefer one that also
advances in other game modes. The same method across `{vsyncs: 1}` steps finds
`vsync_counter`. (Some games keep such counters in the scratchpad at
`0x70000000`: dump that range too.)

#### Step 3: the pad word and its latency

1. Pause at a tick with no buttons held. Then hold one distinctive button and
   step one tick at a time, searching for its mask each time (libpad masks are
   in the `pcsx2_input` description; games often store the word inverted, so
   search both forms):

   ```
   pcsx2_step_ticks {ticks: 1, pad: {buttons: 16384}}                       # CROSS = 0x4000
   pcsx2_mem {action: "search", space: "ee", start: "0x00100000", end: "0x02000000", value: 16384, size: 2, align: 2}
   pcsx2_mem {action: "search", space: "ee", start: "0x00100000", end: "0x02000000", value: 49151, size: 2, align: 2}   # 0xBFFF
   ```

2. Release (`pad: {clear: true}`), step, and keep the addresses that returned
   to the neutral value; repeat with another button until one address tracks
   the pad. That is `memory.pad`.
3. `pad.latency_ticks` is the number of `step_ticks` calls, counting the one
   that set the hold, until `memory.pad` shows the button. New input reaches
   the controller at the next vsync start and the game reads it on a later
   pass, so values of 1 to 3 are typical. Measure it in gameplay, not only in
   a menu, and after a state load as well.

#### Step 4: the random number generator (optional)

Discovery finds a linear congruential generator; for other kinds there is no
generic search. Usual routes: your project's symbols; a
`pcsx2_memwatch` on a suspect word to see which function writes it and how
often; or a frame-store value history (`pcsx2_store {action: "history"}`) of
candidates that change every tick in an irregular way.

#### Step 5: symbols (optional)

Any list of names and addresses your project owns: a linker map turned into
`name = 0xADDR;` lines, a CSV with `address,name[,size]` columns, or nocash
`.sym` files. Put them next to the profile and list them under `symbols`. For
code that is loaded only at times (overlays, modules), make one set per module
and give it a `when` condition on the memory word that identifies the loaded
module. Check with `pcsx2_symbols {action: "resolve", addr: "0x00100000"}`.

#### Step 6: verify the profile

```
pcsx2_profile {action: "load", path: "/path/profile.json"}     # validates, sets the tick, loads symbols
pcsx2_step_ticks {ticks: 1, reads: "profile"}                   # repeat: loop_counter +1 each time
pcsx2_table {action: "add", name: "t", path: "tables/t.tbl", trigger: "tick", spans: "profile"}
pcsx2_run {until: {ticks: 600}}
pcsx2_table {action: "remove", name: "t"}                       # the file is complete when this returns
pcsx2_table {action: "read", path: "tables/t.tbl", max: 5}
```

Then run the game tests with it ([TESTS.md](TESTS.md)); `test_game.py` checks
tick stepping, determinism and probes against your game in about a minute.

## A worked example: the test program

The fork's test program ([TESTS.md](TESTS.md#the-test-program)) is a real,
if tiny, PS2 program, so the procedure above can be followed on it and the
answers checked against the profile that `build.py` writes next to it. The
replies below are from one session through the MCP server (engine 0.9.0,
macOS; shortened with `...`): first the manual steps, then the same answers
from `discover`. The program is the fork's own code, so its disassembly may be
shown here; a game's may not.

```sh
python3 agent/tests/testprog/build.py /path/to/out      # tp.elf, tp.sym, profile.json
```

**Launch without a profile, reach a steady state.** A directly booted ELF
reports `kind: "elf"`; its "serial" is only the file's name, its CRC is real:

```
pcsx2_launch {iso: "/path/to/out/tp.elf", unlimited: true}
pcsx2_raw {cmd: "hello"}
  -> "game": {"running": true, "kind": "elf", "has_disc": false, "serial": "tp", "crc": "0xa342189b", ...}
pcsx2_run {until: {vsyncs: 600}}
  -> "stop": {"reason": "vsync", "pc": "0x0010012c", "vsync": 602, "tick": 0, "exact": true}
```

**Step 1, the loop's top.** The program never calls a function, so the stack
walk has nothing to say (`pcsx2_get_backtrace` returned the current PC and the
BIOS loader's frame). Disassembling around the PC of the vsync stop shows the
wait it is sitting in and, right behind it, the jump that closes the loop:

```
pcsx2_disassemble {address: "0x00100114", count: 12}
  0x00100114  lw    t6,(s3)
  0x00100118  andi  t6, 0x0100
  0x0010011c  bnez  t6, ->$0x00100114        <- an inner wait (a DMA transfer)
  0x00100120  nop
  0x00100124  li    t7, 0x8
  0x00100128  sw    t7, 0x1000(s1)
  0x0010012c  lw    t7, 0x1000(s1)           <- the PC of the vsync stop
  0x00100130  andi  t7, 0x0008
  0x00100134  beqz  t7, ->$0x0010012C        <- an inner wait (the vertical blank)
  0x00100138  nop
  0x0010013c  j     ->$0x0010008C            <- the back edge: the candidate
  0x00100140  nop
```

Count the candidate and the two inner loops over 600 vsyncs:

```
pcsx2_probe {action: "add", pcs: ["0x0010008c", "0x00100114", "0x0010012c"], kind: "count"}
pcsx2_run {until: {vsyncs: 600}}
pcsx2_probe {action: "list", hit_only: true}
  -> {"pc": "0x0010008c", "hits": 600, ...}          one per frame: the main-loop top
     {"pc": "0x00100114", "hits": 18600, ...}        31 per frame: an inner loop
     {"pc": "0x0010012c", "hits": 590106375, ...}    about a million per frame: the idle wait
pcsx2_probe {action: "remove", all: true}
```

Check it: arming it reports `path_may_run_through: false` (the loop top is
only reached by a jump), every stop reports the tick reason and that PC, and
one vsync passes per tick (`exact` is in every stop and is not a measurement):

```
pcsx2_tick {pc: "0x0010008c"}  -> "tick_pc": "0x0010008c", "path_may_run_through": false
pcsx2_run {until: {ticks: 1}}  -> "stop": {"reason": "tick", "pc": "0x0010008c", "vsync": 1202, "tick": 1, "exact": true}
pcsx2_run {until: {ticks: 1}}  -> "stop": {"reason": "tick", "pc": "0x0010008c", "vsync": 1203, "tick": 2, "exact": true}
pcsx2_run {until: {ticks: 1}}  -> "stop": {"reason": "tick", "pc": "0x0010008c", "vsync": 1204, "tick": 3, "exact": true}
```

**Step 2, the counters.** Three RAM dumps one tick apart (`pcsx2_mem {action:
"read", space: "ee", addr: 0, len: 33554432, path: "ram0.bin"}`, then
`pcsx2_run {until: {ticks: 1}}`, twice more), compared with the `plus_one.py`
of step 2:

```
['0x1160', '0x101000', '0x101004']
```

Three words went up by one per tick. `0x1160` is below `0x00100000`: that is
the BIOS kernel's memory, a counter of its own. The other two are the
program's. A write watch says who writes one of them:

```
pcsx2_memwatch {action: "add", start: "0x00101000", len: 4, access: "w"}
pcsx2_run {until: {ticks: 2}}
pcsx2_memwatch {action: "log", since: 0, max: 20}
  -> {"seq": 0, "kind": "write", "pc": "0x00100094", "addr": "0x00101000", "size": 4, "old": "ac040000", "new": "ad040000", "tick": 5, ...}
     {"seq": 1, "kind": "write", "pc": "0x00100094", "addr": "0x00101000", "size": 4, "old": "ad040000", "new": "ae040000", "tick": 6, ...}
pcsx2_memwatch {action: "remove", all: true}
```

`0x00100094` is the third instruction of the main loop: that word is
`loop_counter`. The other one, `0x00101004`, is the `vsync_counter` (the
profile `build.py` wrote says the same; its writer is the interrupt handler).
A watch on the kernel's word `0x1160` logged its writer too, a kernel PC
writing through the `0x80001160` mirror (until 0.7.x such a watch stopped the
run early instead).

**Step 4, words that change every tick.** The same three dumps, keeping the
words that differ in each pair and are not the counters, found 14 words: nine
in kernel memory (below `0x00100000`; several equal the program's values,
because the kernel saves the interrupted program's registers), and in the
program

```
0x101008  0x3b3b5383  0x09836306  0xbd255ead     no pattern: the generator's state (rng)
0x10100c  0xda797e00  0x639901c6  0xd6b93a86     no pattern: the checksum (mix)
0x101010  0x0000b3ba  0x00003d55  0x0000c6f3     16 bits, no pattern: the timer sample
0x1014c0  0x3b3b5383  0x09836306  0xbd255ead     equal to 0x101008: a copy (the colour in the display list)
0x101500  0x000012a8  0x000012ac  0x000012b0     +4 per tick: derived from the loop counter
```

A generator's state is the word whose next value depends only on itself: here
`0x101008` (each value is the previous one times 1664525 plus 1013904223).

**Step 6, verify.** Load the profile (the CRC is checked against the running
ELF) and read its memory at two ticks:

```
pcsx2_profile {action: "load", path: "/path/to/out/profile.json"}
  -> "loaded": {"crc": "0xa342189b", "tick": {"pc": "0x0010008c", "cpu": "ee"}, "memory": {"loop_counter": {"addr": "0x00101000", ...}, ...}}
pcsx2_step_ticks {ticks: 1, reads: "profile"}
  -> "stop": {"reason": "tick", "pc": "0x0010008c", "symbol": "loop_top", "exact": true}, "read_names": ["loop_counter", "vsync_counter", "rng", "mix", "timer", "band_rng"],
     "reads": ["b1040000", "b1040000", "dc314be5", "249a5d2b", "fd760000", "dc314be5"]
pcsx2_step_ticks {ticks: 1, reads: "profile"}
  -> "reads": ["b2040000", "b2040000", "8b239ab5", "a4de1097", "9a000000", "8b239ab5"]
pcsx2_table {action: "add", name: "t", path: "tables/t.tbl", trigger: "tick", spans: "profile"}
  -> "row_size": 48, "header_size": 256
pcsx2_run {until: {ticks: 600}}
  -> "stop": {"reason": "tick", "pc": "0x0010008c", "symbol": "loop_top", "vsync": 1812, "tick": 602, "exact": true}, "ticks_run": 600
pcsx2_table {action: "remove", name: "t"}
  -> {"removed": 1, "rows": 600}
```

`loop_counter` and `vsync_counter` each went up by one (the values are
little-endian hex: `0x04b1`, `0x04b2`), the stop names the symbol from the
profile's symbol file, and the table has one row per tick. (Reading the table
before it is removed fails: its file is complete only after `remove`.)

**The same from `discover`.** In the same session, with no profile loaded and
no tick set, after saving a state and running 300 vsyncs further (so that
there are two states to verify in):

```
pcsx2_state {action: "save", path: "earlier.p2s"}
pcsx2_run {until: {vsyncs: 300}}
pcsx2_profile {action: "discover", states: ["<root>/earlier.p2s"]}
  -> "tick": {"pc": "0x0010008c", "confidence": "high", "kind": "loop", "verified_in_states": 2,
              "why": ["runs once per game frame (the largest group of equally frequent code)",
                      "entered through its back edge on 24 of 24 passes and never left: the loop iterates once per frame",
                      "the stack pointer is the same on every pass"]},
     "tick_candidates": [{"pc": "0x0010008c", "kind": "loop", "score": 12.0, "verified": [true, true]}],
     "frame_groups": [{"hits": [60, 120], "per_vsync": 1.0, "pcs": 1, "loop_heads": 1}],
     "loop_counter": {"addr": "0x00101000", "confidence": "high", "candidates": 1},
     "vsync_counter": {"addr": "0x00101004", "confidence": "high", "candidates": 1},
     "rng": {"addr": "0x00101008", "kind": "lcg", "confidence": "high", "multiplier": 1664525, "increment": 1013904223},
     "pad": {"found": false, "note": "no pad block found: no word followed both buttons (held 8 ticks, released 8) on port 0. Either the program does not read the controller in this state (...), the controller is in another port (port:1), or it needs more ticks to react (hold_ticks)"},
     "evidence": "<root>/discover/evidence.json", "draft": "<root>/discover/profile.draft.json",
     "next": "review the draft and the evidence, edit what is wrong, then load it: ... Nothing was applied."
```

The evidence behind two of those lines (`evidence.json`):

```
tick.candidates[0]:    "back_edges": [{"branch": "0x0010013c", "conditional": false, "executed": 24, "fell_through": 0}],
                       "sp": "0x001ffff0", "sp_constant": true, "never_left": true,
                       "verify": [{"ticks": 300, "vsyncs_per_tick": {"1": 299}, "twice_in_a_frame": 0, "ok": true, "state": "current"}, ...]
memory.loop_counter:   {"addr": "0x00101000", "changes": "before the vsync", "stack": "main", "writes_per_tick": 1.0, "writer_pc": "0x00100094", "depth_below_loop": 0}
memory.vsync_counter:  {"addr": "0x00101004", "changes": "after the vsync", "stack": "kernel", "writes_per_tick": 1.0, "writer_pc": "0x00100154"}
```

The draft it wrote (`extra.draft` marks it; the serial is absent because a
directly booted ELF has none):

```json
{
  "schema": "pcsx2-agent-profile/1",
  "name": "DRAFT from profile discover: review before use",
  "crc": "0xa342189b",
  "tick": { "pc": "0x0010008c", "cpu": "ee" },
  "memory": {
    "loop_counter":  { "addr": "0x00101000", "len": 4, "note": "draft, confidence high; 0 other candidates in the evidence" },
    "vsync_counter": { "addr": "0x00101004", "len": 4, "note": "draft, confidence high; 0 other candidates in the evidence" },
    "rng":           { "addr": "0x00101008", "len": 4, "note": "draft, confidence high; 6 consecutive writes fit new = old * 1664525 + 1013904223 (mod 2^32)" }
  },
  "extra": { "draft": true, "discover": { "version": "0.9.0", "confidence": { "tick.pc": "high", "memory.loop_counter": "high", "memory.vsync_counter": "high", "memory.rng": "high" }, "evidence": "evidence.json" } }
}
```

```
pcsx2_profile {action: "load", path: "<root>/discover/profile.draft.json"}
  -> "loaded": {"name": "DRAFT from profile discover: review before use", "crc": "0xa342189b", "tick": {"pc": "0x0010008c", "cpu": "ee"}, ..., "draft": true},
     "applied": {"game": {"checked": true, "match": true, ...}, "tick": {"tick_pc": "0x0010008c", ...}}
pcsx2_step_ticks {ticks: 1, reads: "profile"}
  -> "stop": {"reason": "tick", "pc": "0x0010008c", "exact": true}, "read_names": ["loop_counter", "vsync_counter", "rng"], "reads": ["36080000", "36080000", "6f952d07"]
```

## The profile is checked against the running game

A profile's addresses belong to one program. Applying it to another game sets
a tick PC that is never passed (or worse, one that is) and reads memory that
means something else, and nothing would say so. So before a profile is
applied, its `serial` and `crc` are compared with what the engine reports as
running (`hello.game`, [API.md](API.md)):

| Situation | Result |
|---|---|
| the serial (and the crc, when the profile has one) are equal | applied; `game.match` is true |
| another serial or another crc | **an error.** Nothing is applied; `pcsx2_launch {profile}` shuts the instance down again and says so; `pcsx2_profile {action:"load"}` does not keep the profile |
| the profile names neither | applied, `checked` false: add `serial` to get the check |
| a BIOS boot, or the VM has not started | not checked (`pcsx2_launch {bios_only}` does not apply a profile anyway) |
| an ELF booted directly (`-elf` without a disc) | only `crc` is compared: the "serial" PCSX2 reports is the file's name |
| an engine older than 0.6.0 (it does not report the game) | applied, `checked` false, with the reason |

Override, for another pressing of the same program whose addresses you know to
be equal: `pcsx2_launch {profile, allow_profile_mismatch: true}`,
`pcsx2_profile {action: "load" | "apply", allow_profile_mismatch: true}`, or
`Profile.apply(client, root, allow_mismatch=True)` in Python. The reply then
carries a `warning`. `pcsx2_profile {action: "check"}` (Python:
`Profile.check_game(client.call("hello"))`) only compares and returns
`{checked, match, profile, running, why}`.

To fill the two keys for a new game: launch it without a profile and copy
`game.serial` and `game.crc` from the reply of `pcsx2_launch` (they are in
`hello.game`). They identify your disc; they are not game content.

## Keeping profiles

A profile contains only addresses and names, but it describes one specific
game build: keep it in your project, next to the things that identify that
build (serial, executable hash). Do not contribute real games' profiles to this
repository ([CONTRIBUTING.md](CONTRIBUTING.md)).
