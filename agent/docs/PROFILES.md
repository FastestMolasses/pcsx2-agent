# Per-game profiles

The emulator and the tools know nothing about any game. Everything
game-specific lives in a **profile**: a small JSON file that your project
writes, keeps in its own repository and hands to the tools. This page is the
schema and, since it is the first thing a new project needs, how to get one:
[`profile discover`](#the-automated-way-profile-discover) proposes a draft in
about a minute, [`profile verify`](#checking-a-profile-profile-verify) checks a
finished profile field by field, and [the manual procedure](#by-hand) finds
each value when the tools do not.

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
| `pad.latency_ticks` | no | how many ticks after a pad hold is set the word named by `pad.memory` shows it, counting the tick that set it. Informational: your scripts use it to line inputs up with what the game sees. It belongs to that word: an earlier link of the pad chain (the pad library's buffer) has a smaller one ([the pad chain](#the-pad-chain)) |
| `pad.memory` | no | which `memory` entry holds the pad word (default `"pad"` when that entry exists). Name the game's own button word, not the pad library's buffer |
| `symbols` | no | symbol sets to load: `path` (relative to the profile file; `.sym`, `.csv` or a `name = 0xADDR;` list, see [FORMATS.md](FORMATS.md)), `tag`, optional `base`, `cpu`, and `when {addr, value, size}` for code that is only loaded at times (the set is active while that memory holds that value) |
| `timing.probe_blocks` | no | `"split"` or `"whole"` (0.8.0). Applying the profile selects this probe block shape (`jit_reset {probe_blocks}`). Leave it out for a new project (the engine's default, whole, has no observer effect at a branch target). Set `"split"` when the project keeps recordings made by 0.4.0 to 0.7.x with the tick armed: they replay exactly only with split probe blocks ([DETERMINISM.md](DETERMINISM.md)) |
| `extra` | no | your project's own keys (state-file prefixes, route names, anything). The fork's tools ignore it |

Well-known `memory` names:

| Name | Meaning | Used by |
|---|---|---|
| `loop_counter` | a u32 the game adds 1 to once per main-loop pass (in main memory or in the scratchpad at `0x70000000`; a game usually has several, any one will do) | the game tests check "+1 per tick" with it ([TESTS.md](TESTS.md)); a good sanity column in any per-tick table |
| `vsync_counter` | a u32 the game's vertical-blank handler counts | lag detection: ticks versus vsyncs |
| `pad` | the button word the game computes from the controller's data: 1 = pressed, on while the button is held | measuring `pad.latency_ticks`; checking what the game saw |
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
and never silently. A value it cannot find is reported as not found, with what
was searched; nothing is ever filled in by a guess.

| Value | How it is found | What makes the confidence |
|---|---|---|
| `tick.pc` | Every loop head (the target of a backward branch) and every function entry in the code that is in EE RAM gets an inline count probe; the game runs two windows of vsyncs; the PCs that share the most common hit count are the once-per-frame code. A second pass counts each loop's back edge and logs the stack pointer. The main-loop top is the loop head that is entered through its back edge on every pass, never leaves, and has the most once-per-frame code running deeper on its stack. The first candidates are then armed as the tick, one after the other, and stepped 300 ticks: every stop must be a tick stop at that PC, with at least one vsync between two stops; the engine's `path_may_run_through` for that PC is recorded (true lowers `high` to `medium` and adds a note: arming such a PC is not timing-neutral) | `high`: a loop that never left, verified in the current state and in every state you gave (at least one), with no rival that has half as much code under it. `medium`: verified in one state only, or it did not tick in one of yours, or a rival exists. `low`: only a function entry qualified |
| `memory.loop_counter` | Memory snapshots at five consecutive ticks, of EE main memory above the kernel **and the scratchpad**, give the u32 words that went up by one each time. Each is then read at every one of 64 ticks (`counter_ticks`) and must go up by exactly one on all of them; then one free run of 37 ticks must add exactly 37 (a prediction, and a run that is not stepped tick by tick); then the same 40-tick reading in every other state you gave. A word that misses a single tick is **rejected**, and the evidence says how many it kept ("+1 on 62 of 64 ticks"). A write watch then says who writes each survivor: how often, from which PC, on which stack | `high`: exact on every tick measured, one write per tick, **written on the main loop's stack**. Where the game lagged in some state (a tick took more than one vsync), counting alone decides the kind and the stack no longer matters. `low`: written by another thread, or no writer seen, while every tick took one vsync: such a word counts ticks and vsyncs alike, so it is listed under both kinds |
| `memory.vsync_counter` | the same search and the same exactness, against the vsyncs each tick took | `high`: exact, one write per vsync, **written on the kernel's stack** (an interrupt handler), or separated by counting in a state that lags. `low`: as above |
| `memory.pad`, `pad.latency_ticks` | [The pad chain](#the-pad-chain), from a controlled experiment out of a checkpoint: a neutral pad for 8 ticks (`settle_ticks`), then one button held for 8 ticks and released for 8, with a memory snapshot of main memory and the scratchpad after every tick; then the same with a second button. A word counts when it differs from the neutral snapshot in exactly one bit, in the same way for both buttons (a different bit each). The words found are then read at every tick of a **second run with another pad schedule** (one button, both, the other; a tick later than the first run) and must show exactly the history the first run predicts | `high`: the proposal is a held word in the game's own form (1 = pressed) in a known bit order, both buttons show after the same number of ticks, and its history in the second run was the predicted one. `medium`: the game's own bit order, or only raw words were found (the note says the proposal is then not the game's word). `low`: the second run was not as predicted |
| `memory.rng` | words that change on every tick without a constant step; for the best ones a write watch over 6 ticks, and a fit of `new = old * a + c (mod 2^32)` to consecutive writes | `high`: four or more consecutive writes fit one (a, c). `low`: no fit, only "about half its bits flip every tick" (generators that are not linear congruential look like that), or a later copy of a fitted word |

What is behind those rules:

- **Counters need every tick.** A game is full of words that go up by one on
  most frames (animation clocks, timers that skip a frame now and then). Four
  or five ticks cannot tell them from a counter; sixty-four mostly can, and
  the count is printed either way.
- **Where a word changes in the frame says nothing about its kind.** A main
  loop may wait for the vertical blank at its top, in the middle or at its
  end, so its own counter can change before or after the vsync. The phase is
  in the evidence (`changes`) and decides nothing.
- **Who writes it does.** A vertical-blank handler runs in interrupt context,
  on the kernel's stack; the main loop's own counter is written on the main
  loop's stack. When every tick takes one vsync that is the only thing that
  tells the two kinds apart, and a word written by another thread stays
  undecided: the reply's `counters_note` says so, and a state in which the
  game lags (give it with `states`) decides it by counting.
  ("The main loop's stack" is the megabyte below the stack pointer at the tick
  PC; `evidence.json` has each writer's PC to check a doubtful one.)
- **Write watches are used for "who", never for "when".** They shift the
  game's timing while armed ([EXACTNESS.md](EXACTNESS.md), OBS-10). Every
  latency and every count comes from reads at tick stops, which change nothing.

#### The pad chain

A button does not reach one word; it travels. The controller reports its
buttons as two bytes in which **a 0 bit means pressed**; the pad library
copies those bytes into a buffer in the game's memory (Sony's library keeps
two and fills them in turn, and the two raw words of the one game measured
behave so); the game reads that buffer once per pass and
computes **its own button word, in which 1 means pressed**, often keeps the
word of the pass before next to it, and derives edge words (the buttons that
went down in this pass). Each step can cost a tick, so "the pad latency" is a
property of a word, not of the game.

Discovery reports the chain as links, one per latency:

```
"chain": [{"link": 1, "latency_ticks": 2, "raw_words": 1, "game_words": 0, "edge_words": 0},
          {"link": 2, "latency_ticks": 3, "raw_words": 1, "game_words": 1, "edge_words": 2},
          {"link": 3, "latency_ticks": 4, "raw_words": 0, "game_words": 1, "edge_words": 1}]
```

and every word in `evidence.json` (`pad.words`) with its `kind` (`raw`: on
while held, 0 = pressed; `game`: on while held, 1 = pressed; `edge`: on for a
tick or two when a button goes down or up), `form` (these tools' masks, the
byte-swapped order of Sony's library, or the game's own bit order), `link`,
`latency_ticks` per button and `verified`.

**Which word `pad.memory` should name: the first `game` word.** It is the
word the game's logic reads (or builds its edge words from, in the same
pass), so its latency is the one a script must allow for. A `raw` word shows
a button earlier, before the game has looked at it; a later `game` word is a
copy (the pass before). Both latencies are true; they belong to different
links, and the reply says so (`first_shown_after_ticks`, `latency_note`).
With no `game` word found, the proposal is a raw word at confidence `medium`
with a note that it is not the game's own. Edge words are never proposed:
they are zero almost always.

Two things the experiment guards against, both met on a real game:

- **A controller that is not neutral at the start.** A state saved in the
  middle of a move keeps the pad it was saved with until something sets
  another. The pad word then changes a few ticks after the experiment's first
  neutral pad, and a version that settled for two ticks threw the game's word
  out as noise. The pad is now neutral for `settle_ticks` (8) before anything
  is measured, and `pad_before` shows what the controller held.
- **A word without a single latency.** A buffer that is filled every other
  tick follows one long hold perfectly and still has no fixed latency. The
  second run catches it (`verified: false`, with the tick of the first
  difference).

#### Files, parameters, refusals

The reply is a summary; the full record is in two files under the instance
root (`discover/`, or the folder you name with `out`):

- `profile.draft.json`: a profile with `serial` and `crc` from `hello`, the
  values that were found, a `note` on each memory entry, and
  `extra.draft: true` plus `extra.discover.confidence` per value. It is a
  **draft**: `pcsx2_profile {action:"load"}` loads it like any profile and
  shows `draft: true` until you remove `extra.draft`.
- `evidence.json`: every candidate with its numbers (hit counts, back edges,
  stack pointers, verification runs; per counter the ticks it was exact on in
  each state, the free run, the writer; the rejected words with their counts;
  the pad words with kind, bit order, link and latency), so that a wrong
  proposal can be corrected from the list instead of starting over.

**Nothing is applied.** Discovery takes a checkpoint first and puts the machine
back at the end (equal region hashes, checked by `agent/tests/test_discover.py`),
removes its probes and write watches, and restores the tick PC that was set
before. It runs the game for some hundred frames meanwhile, and the pad
experiment presses two buttons (default `l2` and `r2`; `buttons: ["cross",
"square"]` picks others), all of which the checkpoint undoes. The in-memory
write-watch log keeps discovery's records: read your own from `next_since` on.

It refuses, with what to do, when no game runs, when write watches or log
probes are armed (it uses their record files), when an input timeline or a
replay owns the pad (the pad experiment could not press anything), or when the
build has no probes.
Parameters: `states` (save states of other moments of the same game, made by
this build, to verify the tick and the counters in: a menu, gameplay, and if
you have one a loading screen, where the game lags), `buttons`, `port`
(controller port, 0), `verify_ticks` (300), `counter_ticks` (64),
`hold_ticks`, `release_ticks` and `settle_ticks` (8 each), `skip` (any of
`counters`, `pad`, `rng`), `wide` (scan every non-empty page for code instead
of the pages near a `jr ra`), `out`.

What to check before you trust a draft (then run
[`profile verify`](#checking-a-profile-profile-verify) on it):

- **The tick PC in every mode you will drive.** One state proves one mode. A
  movie or a loading loop that runs inside one main-loop pass does not tick
  (the reply says in which of your states it did not): run those stretches by
  vsyncs. A game with a different loop per mode needs a tick PC common to all,
  or a profile per mode.
- **The counters.** Several words of a game are true counters of passes, and
  the reply says how many share the first one's confidence
  (`with_that_confidence`). The first is the one written closest to the main
  loop; any of them does what a profile needs. Words at confidence `low` are
  undecided between the two kinds, not wrong.
- **The pad word.** Read `chain` and `words[]`. The proposal should be a
  `game` word; if it is a `raw` one, the note says why, and the game's own
  word has to be found in a state where the game takes input. `layout` says
  whether the word uses these tools' masks (`0x4000` = cross) or the
  byte-swapped order of Sony's pad library (cross = `0x0040`). Discover in
  gameplay as well as in a menu.
- **The generator.** A fit proves a linear congruential step, not that the
  game's randomness comes from that word.

#### Measured

On the fork's test program the proposals equal the program's own profile
(tick PC, both counters, the generator with its constants; "no pad block
found", because that program has no pad code); about 15 s. On its **discovery
variant** ([TESTS.md](TESTS.md#the-test-program)), which adds a counter
reached through `$gp`, a counter in the scratchpad that is written after the
vertical blank, a word that counts on 31 passes of 32 and a pad chain, every
answer is right as well (`test_discover.py`, 36/36): the three true counters
are the loop-counter proposals at confidence `high`, the decoy is rejected
("+1 on 62 of 64 ticks"), and the chain is found link by link with the
program's own word proposed. That program's chain is **simulated at its first
link** (the test writes the word a pad library would fill; everything after it
is the program's code), so what it proves is the chain analysis, not a
controller reaching a game.

On one commercial game, compared with its hand-made profile by the same test
(`--iso --profile --state`; ranks and counts only), from three states (a menu
reached 22 s after power-on, gameplay, and gameplay saved while the stick was
held), 12 to 28 s each:

| | before (0.11.0) | now |
|---|---|---|
| checks passed | 13 of 15 and 11 of 15 (the two gameplay states) | 18 of 18 in each of the three states |
| tick PC | first of 10 and of 21 loop heads | the same; confidence `high` when a second state is given |
| loop counter | not among the 3 or 2 proposals | first of 28, 24 and 22; 1 to 3 words share its confidence (`high`) |
| vsync counter | 20th and 6th of 30 | first of 28, 22 and 20; the only one at `high` |
| pad word | first of 7 in one state, not among 5 in the other | first of 7 in all three; the chain has three links (2, 3 and 4 ticks) |
| pad latency | 3 in one state, 2 in the other (profile: 3) | 3 in all three, with "the first link shows a button after 2" |
| `profile verify` on the hand-made profile | did not exist | every field passes in all three states |

Why the old version missed, each established by measurement:

1. **The loop counter is in the scratchpad.** It was searched and found among
   the words that go up by one, but write watches were only placed on main
   memory, so it had no writer evidence; and with every tick taking one vsync
   the kind was then decided by "changes after the vsync start, so a vsync
   counter". This game's loop does its counting after the vertical blank. It
   was listed last among the vsync counters and never as a loop counter.
2. **The vsync counter** was found with the right evidence (one write per
   vsync, on the kernel's stack) and sorted behind some twenty words written
   by another thread, because the order ignored the writer and put larger
   values first.
3. **The pad word** was thrown out as noise in the state that had been saved
   with the stick held: its last change after the pad went neutral fell into
   the two-tick window that measured noise.
4. **The latency** was never wrong: 2 ticks is the first raw word, 3 ticks is
   the game's own word, which the profile names. With the game's word thrown
   out, the old version proposed the raw one and reported its latency with
   confidence `high`.

What the new version shows on that game that nobody had asked for: in the
two gameplay states 4 and 9 of the 33 and 32 words that went up by one on
five ticks were not counters over 64 (a step of 4 now and then, a jump), and
4 more stopped counting in the other state given (in the menu all 29 were
exact); the two raw pad words do not show the predicted history in the
second run (they are filled in turn), while both game words and all three
edge words do. Between 19 and 27 words written by another thread stay
undecided between the two kinds in every state measured, because that game
never took more than one vsync per pass there; they are listed under both at
confidence `low`.

This is one game. A game that runs at half the field rate, one whose logic
runs in a thread, and one with a different loop per mode have not been
measured ([ROADMAP.md](ROADMAP.md)).

### Checking a profile: profile verify

```
pcsx2_profile {action: "load", path: "/path/profile.json"}
pcsx2_profile {action: "verify"}                                # about 10 s
```

Python: `pcsx2dbg.discover.verify_profile(client, inst.root, Profile.load(path))`.
Command line: `python3 -m pcsx2dbg.discover --port 21512 --verify /path/profile.json`.

It takes a finished profile (a reviewed draft, a hand-made one) and runs one
experiment per field against the running game, pass or fail, with what was
measured:

| Field | Experiment | Passes when |
|---|---|---|
| `tick.pc` | armed and stepped 120 ticks (`verify_ticks`) | every stop is a tick stop at that PC, with at least one vsync between two stops. `path_may_run_through` is reported |
| `memory.loop_counter` | read at every one of those ticks, then over one free run of 37 ticks | +1 on every tick, +37 over the run |
| `memory.vsync_counter` | the same readings | + the vsyncs each tick took, on every tick and over the run |
| `pad` (`pad.memory`, `pad.latency_ticks`) | from a checkpoint: a neutral pad for 8 ticks, then each of two buttons held 8 ticks and released for 8, the pad memory read after every tick | a 2-byte word of the pad memory changes in one bit per button (a different bit each), keeps it while the button is held, drops it after the release, and shows it `pad.latency_ticks` ticks after the pad was set |
| `memory.rng` and your own names | none | listed under `not_checked` |

```
"fields": {"tick.pc": {"ok": true, "ticks": 120, "vsyncs_per_tick": {"1": 120}, "path_may_run_through": false},
           "memory.loop_counter": {"ok": true, "ticks": 120, "as_expected": 120, "free_run": {"ticks": 37, "step": 37, "ok": true}},
           "memory.vsync_counter": {"ok": true, "ticks": 120, "as_expected": 120, "note": "every tick took one vsync here, so this cannot tell a counter of ticks from a counter of vsyncs: ..."},
           "pad": {"ok": true, "measured_latency_ticks": 2, "profile_latency_ticks": 2}},
"ok": true, "passed": ["tick.pc", "memory.loop_counter", "memory.vsync_counter", "pad"], "failed": [],
"not_checked": ["rng", ...], "path": "<root>/verify/verify.json"
```

(That reply is from the test program's discovery variant, through Python,
because its pad chain needs the test's stand-in for a pad library. Through
the MCP server the same call was run on the plain test program, launched with
its profile: the three fields without the pad passed, and again for the draft
that `discover` wrote in that session.)

A failure says what was measured instead: `"as_expected": 116` of 120 ticks
for a word that is not a counter, `"the word shows a button 2 tick(s) after
the pad was set; the profile says 3"`, `"the tick PC was not passed within 15
s"` (the rest is then `ok: null`, not checked). The pad word's history per
button is in `verify.json`.

It reads memory at tick stops only: no write watch, no probe besides the
tick, so nothing it measures is shifted by the measuring. Nothing is applied
and the machine is put back (a checkpoint), as with discovery. Run it

- after editing a draft, in every mode you will drive (one state proves one
  mode: a pad word can fail in a scene that takes no input and pass in
  gameplay);
- after an emulator update, before trusting old numbers;
- in a state where the game lags, if you have one: only there do the two
  counters differ, and the reply's note says when it could not tell.

### By hand

The manual procedure: the fallback when discovery finds nothing or the wrong
thing, and the way to check a proposal. In short, per field:

| Field | When discovery did not find it | By hand |
|---|---|---|
| `tick.pc` | "no candidate stopped exactly once per frame": the game is loading or plays a movie, or its loop is in code that was not scanned | bring the game to a menu or gameplay and run again (`wide: true` scans every page); else step 1: the outermost return address of a backtrace taken at a vsync, the backward branch around it, a count probe on its target (one hit per frame) |
| `memory.loop_counter` | `found: false`: no aligned u32 in main memory or the scratchpad went up by one on every tick (the reply says how many did on some); or only `low` proposals | step 2 with dumps of main memory **and** `0x70000000` (16 KiB) at 5 ticks, then read the survivors at 60 more (`pcsx2_step_ticks {ticks: 1, reads: [...]}`); a counter narrower than 32 bits needs a search by byte or half word. A profile works without this entry, but the game tests need it |
| `memory.vsync_counter` | the same; or every proposal is `low` because the game never lags in your states | a write watch on a candidate with a record file (`pcsx2_memwatch {action: "add", path}`): each 96-byte record holds the writer's stack pointer ([FORMATS.md](FORMATS.md)); in kernel memory (below `0x00100000`, usually seen as `0x8...`) it is an interrupt handler. Or compare candidates across a loading screen, where ticks take several vsyncs |
| `memory.pad`, `pad.latency_ticks` | "no pad block found": the state takes no input, the game ignores the two buttons there, or the controller is in the other port | another state (gameplay), other `buttons`, `port: 1`, a longer `hold_ticks`; else step 3. A proposal of kind `raw` means the game's own word was not seen: repeat in a state where the game reacts to buttons |
| `memory.rng` | no linear congruential word | step 4: there is no generic search |

Then check the result with [`profile verify`](#checking-a-profile-profile-verify).

Status: steps 1, 2, 4 and 6 were run
end to end, through the MCP server, on the fork's own test program; the calls
and replies are in [the worked example](#a-worked-example-the-test-program)
below, and you can repeat them with nothing but a build and a BIOS. Step 3
(the pad word and its latency) is written from how it was done for one
commercial game by hand; the automated experiment above is the one that was
run on a game with this version, and on the test program's discovery variant,
whose pad chain is simulated at its first link. On a real game the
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
advances in other game modes. Three or five ticks are not enough to call a
word a counter: read the survivors at 60 more ticks (`pcsx2_step_ticks {ticks:
1, reads: [["0x00200000", 4], ...]}`) and drop every word that misses one.
The same method across `{vsyncs: 1}` steps finds `vsync_counter`.

**Dump the scratchpad too.** Games keep hot variables in the 16 KiB at
`0x70000000`, and a main-loop counter is a likely one (the one commercial game
measured keeps it there): `pcsx2_mem {action: "read", space: "ee", addr:
"0x70000000", len: 16384, path: "sp0.bin"}` next to each RAM dump, compared
the same way.

**Telling the two counters apart.** While every tick takes one vsync they
count alike. A write watch on a candidate (`pcsx2_memwatch`, as in the worked
example) shows its writer; with a record file (`path`) each record also holds
the stack pointer ([FORMATS.md](FORMATS.md)). A vertical-blank handler is
called by the kernel, so its stack pointer is in kernel memory; the main
loop's counter is written on the main loop's stack. Where in the frame a word
changes does not tell
(a loop may count before or after it waits for the vertical blank). A loading
screen, where a pass takes several vsyncs, tells by counting.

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
   to the neutral value; repeat with another button until few addresses track
   the pad. Several will ([the pad chain](#the-pad-chain)): the ones that show
   the inverted mask are the pad library's buffer (0 = pressed), the ones that
   show the mask itself, or its two bytes swapped, are the game's own word and
   its copies. `memory.pad` is the first of the game's own words: the one that
   shows the button earliest among those that read 1 for pressed and stay on
   while it is held.
3. `pad.latency_ticks` is the number of `step_ticks` calls, counting the one
   that set the hold, until `memory.pad` shows the button. New input reaches
   the controller at the next vsync start and the game reads it on a later
   pass, so values of 1 to 3 are typical; the pad library's buffer shows it a
   tick earlier than the game's word in the one game measured. Measure it in
   gameplay, not only in a menu, and after a state load as well.

Before step 1, hold a neutral pad for some ticks (`pcsx2_step_ticks {ticks: 8,
pad: {buttons: 0}}`): a state saved in the middle of a move keeps that pad
until something sets another, and the pad words then change on their own for
a few ticks.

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

[`profile verify`](#checking-a-profile-profile-verify) runs the checks below,
and the pad's, in one call: `pcsx2_profile {action: "verify"}` after the load.
By hand:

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
there are two states to verify in). The replies are those of 0.9.0; since the
change that added the pad chain the reply has more keys (`with_that_confidence`
and `why` on the counters, `counters_note`, the pad's `chain`), shown for the
discovery variant further down; the values for this program are the same:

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

**The discovery variant: counters in three places, a decoy, a pad chain.**
`build.py OUT --discover` writes a second program, `tq.elf`, with what
discovery meets on a real game and known answers
([TESTS.md](TESTS.md#the-test-program)). Its pad chain starts at a word that a
test writes in place of a pad library, so this run went through Python
(`pcsx2dbg.discover.discover` with `testprog.build.SimulatedPad` as the
client, two states; the current version), not through the MCP server:

```
"tick": {"pc": "0x0010009c", "confidence": "high", "kind": "loop", "verified_in_states": 2, ...},
"loop_counter": {"addr": "0x00101000", "confidence": "high", "candidates": 3, "with_that_confidence": 3,
                 "why": ["+1 on 104 of 104 ticks", "+37 over a free run of 37 ticks (37 vsyncs), as predicted",
                         "one write per tick from 0x001000a4 on the main loop's stack"]},
"vsync_counter": {"addr": "0x00101004", "confidence": "high", "candidates": 1, "with_that_confidence": 1,
                  "why": ["+1 on 104 of 104 ticks", "+37 over a free run of 37 ticks (37 vsyncs), as predicted",
                          "one write per tick from 0x001001d4 on the kernel's stack (an interrupt handler)"]},
"rng": {"addr": "0x00101008", "kind": "lcg", "confidence": "high", "multiplier": 1664525, "increment": 1013904223},
"counters_note": "every tick took one vsync in every state measured, so a counter of ticks and a counter of vsyncs count alike: ...",
"pad": {"chosen": "0x00101814", "block": {"addr": "0x00101810", "len": 10}, "latency_ticks": 2, "confidence": "high",
        "port": 0, "link_kind": "game", "first_shown_after_ticks": 1, "verified": true,
        "chain": [{"link": 1, "latency_ticks": 1, "raw_words": 2, "game_words": 0, "edge_words": 0},
                  {"link": 2, "latency_ticks": 2, "raw_words": 0, "game_words": 1, "edge_words": 1},
                  {"link": 3, "latency_ticks": 3, "raw_words": 0, "game_words": 1, "edge_words": 0}],
        "latency_note": "the first word of the chain shows a button after 1 tick(s), the proposed word after 2: both are true, of different links"}
```

From `evidence.json`: the three loop counters (104 ticks = 64 in the current
state and 40 in the other), the rejected word, and the pad words:

```
memory.loop_counter:  {"addr": "0x00101000", "region": "ee_ram",     "confidence": "high", "why": [..., "one write per tick from 0x001000a4 on the main loop's stack"]}
                      {"addr": "0x00101804", "region": "ee_ram",     "confidence": "high", "why": [..., "one write per tick from 0x001000b0 on the main loop's stack"]}   <- reached through gp
                      {"addr": "0x70000100", "region": "ee_scratch", "confidence": "high", "why": [..., "one write per tick from 0x001001b8 on the main loop's stack"]}   <- the scratchpad
memory.rejected:      {"addr": "0x00101800", "why": "+1 on 62 of 64 ticks in state current (steps seen: {'1': 62, '0': 2}): not a counter"}                           <- the decoy
pad.words:            {"addr": "0x00101814", "kind": "game", "role": "held",    "form": "byteswapped", "polarity": "active_high", "latency_ticks": [2, 2], "link": 2, "verified": true}   <- the proposal
                      {"addr": "0x00101810", "kind": "raw",  "role": "held",    "form": "direct",      "polarity": "active_low",  "latency_ticks": [1, 1], "link": 1, "verified": true}
                      {"addr": "0x00101812", "kind": "raw",  "role": "held",    "form": "direct",      "polarity": "active_low",  "latency_ticks": [1, 1], "link": 1, "verified": true}
                      {"addr": "0x00101816", "kind": "game", "role": "held",    "form": "byteswapped", "polarity": "active_high", "latency_ticks": [3, 3], "link": 3, "verified": true}
                      {"addr": "0x00101818", "kind": "edge", "role": "pressed", "form": "byteswapped", "polarity": "active_high", "latency_ticks": [2, 2], "link": 2, "verified": true}
```

And `verify_profile` on the program's own profile, in the same session:

```
"fields": {"tick.pc": {"ok": true, "ticks": 120, "vsyncs_per_tick": {"1": 120}, "twice_in_a_frame": 0, "path_may_run_through": false, "problems": []},
           "memory.loop_counter": {"ok": true, "ticks": 120, "as_expected": 120, "steps": {"1": 120}, "expected": "+1 on every tick",
                                   "free_run": {"ticks": 37, "vsyncs": 37, "step": 37, "ok": true}, "note": "every tick took one vsync here, ..."},
           "memory.vsync_counter": {"ok": true, "ticks": 120, "as_expected": 120, ...},
           "pad": {"ok": true, "port": 0, "buttons": ["0100", "0200"], "measured_latency_ticks": 2, "profile_latency_ticks": 2}},
"ok": true, "passed": ["tick.pc", "memory.loop_counter", "memory.vsync_counter", "pad"], "failed": [],
"not_checked": ["rng", "mix", "timer", "band_rng", "gp_counter", "scratch_counter", "decoy", "pad_prev", "pad_pressed", "pad_raw", "pad_raw_copy"]
verify.json, pad word +0:  l2: "history": "0 0 0 0 1 1 1 1 1 1 1 1 0 0 0 0 0 0 0"    r2: "history": "0 0 0 0 2 2 2 2 2 2 2 2 0 0 0 0 0 0 0"
```

(The history is the word against its neutral value after each tick, from
three ticks before the button went down: the button shows on the second tick
of the hold and goes two ticks after the release.)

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
