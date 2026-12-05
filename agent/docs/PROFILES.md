# Per-game profiles

The emulator and the tools know nothing about any game. Everything
game-specific lives in a **profile**: a small JSON file that your project
writes, keeps in its own repository and hands to the tools. This page is the
schema and, since it is the first thing a new project needs, the procedure for
finding each value.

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
| `tick.pc` | **yes** | PC of the game's **main-loop top**: executed once per pass of the main loop, and a branch target (so a stop there is exact). 4-byte aligned. This defines a "tick" for `run {until:{ticks}}`, `step_ticks`, tick tables and every record's tick stamp |
| `tick.cpu` | no | `ee` (default) or `iop` |
| `name` | no | free text for humans |
| `serial` | no, recommended | the disc's serial as `hello.game.serial` reports it (`pcsx2_launch` shows it). Compared with the running disc before the profile is applied; punctuation and case are ignored, so `SLUS-000.00` and `slus_00000` are the same serial |
| `crc` | no | the disc's CRC as `hello.game.crc` reports it (a number or a `"0x..."` string): tells apart discs that share a serial (revisions, patched images). Compared too |
| `memory` | no | named ranges: `{addr, len (default 4, up to 1 MiB), space ee\|iop\|spu2\|gs (default ee), note}`. `pcsx2_step_ticks {reads:"profile"}`, `pcsx2_table {spans:"profile"}` and `pcsx2_profile {action:"read"}` use all of them, in file order. Any names are allowed; four have a documented meaning (below) |
| `pad.port` | no | controller port your inputs go to (default 0) |
| `pad.latency_ticks` | no | how many ticks after a pad hold is set the game's own pad memory shows it. Informational: your scripts use it to line inputs up with what the game sees |
| `pad.memory` | no | which `memory` entry holds the pad word (default `"pad"` when that entry exists) |
| `symbols` | no | symbol sets to load: `path` (relative to the profile file; `.sym`, `.csv` or a `name = 0xADDR;` list, see [FORMATS.md](FORMATS.md)), `tag`, optional `base`, `cpu`, and `when {addr, value, size}` for code that is only loaded at times (the set is active while that memory holds that value) |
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

Status of this section: it is written from the tool interfaces and from how the
values were found for one game during development. The exact call sequences
below were **not re-run since the fork was made game-agnostic** (they need a
game); treat each as a procedure to adapt.
All addresses are placeholders. The outputs (disassembly, memory) are the
game's own code and data: keep them out of repositories ([LEGAL.md](LEGAL.md)).

Start an instance with no profile and bring the game to a steady state (a menu
or gameplay), then pause:

```
pcsx2_launch {iso: "/path/to/your/game.iso"}
pcsx2_run {until: {vsyncs: 1800}}        # past logos; press buttons with pcsx2_pad_press if needed
```

### Step 1: the tick PC (main-loop top)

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
4. **Check exactness.** `pcsx2_tick {pc: "0x00100000"}`, then
   `pcsx2_run {until: {ticks: 1}}` a few times: every stop must report
   `reason: "tick"`, that PC, and `exact: true`. If `exact` is false the
   address is not a block start; move to the branch target itself.
5. **Check it across the game.** Games may have more than one loop (a movie
   player, a loading loop, a different loop per mode). A tick PC that stops
   being hit there makes `ticks` runs time out; either pick a point common to
   all loops or use vsync-based runs in those stretches.

### Step 2: `loop_counter` (optional, recommended)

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

### Step 3: the pad word and its latency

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

### Step 4: the random number generator (optional)

There is no generic search. Usual routes: your project's symbols; a
`pcsx2_memwatch` on a suspect word to see which function writes it and how
often; or a frame-store value history (`pcsx2_store {action: "history"}`) of
candidates that change every tick in an irregular way.

### Step 5: symbols (optional)

Any list of names and addresses your project owns: a linker map turned into
`name = 0xADDR;` lines, a CSV with `address,name[,size]` columns, or nocash
`.sym` files. Put them next to the profile and list them under `symbols`. For
code that is loaded only at times (overlays, modules), make one set per module
and give it a `when` condition on the memory word that identifies the loaded
module. Check with `pcsx2_symbols {action: "resolve", addr: "0x00100000"}`.

### Step 6: verify the profile

```
pcsx2_profile {action: "load", path: "/path/profile.json"}     # validates, sets the tick, loads symbols
pcsx2_step_ticks {ticks: 1, reads: "profile"}                   # repeat: loop_counter +1 each time
pcsx2_table {action: "add", name: "t", path: "tables/t.tbl", trigger: "tick", spans: "profile"}
pcsx2_run {until: {ticks: 600}}
pcsx2_table {action: "read", path: "tables/t.tbl", max: 5}
```

Then run the game tests with it ([TESTS.md](TESTS.md)); `test_game.py` checks
tick stepping, determinism and probes against your game in about a minute.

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
