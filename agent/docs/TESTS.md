# Tests

The tests live in `agent/tests/`. Each is a plain Python script (Python 3.10+,
no test framework): run it from the repository root, read the `[PASS]` /
`[FAIL]` lines, and check the exit code (0 = every check passed or the test
was skipped, 1 = a check failed).

Nothing game-specific ships with the fork (`fixtures/input_log_v1.inputs` is a
pad-only input log recorded on a BIOS boot by engine 0.5.0: 200 records of
buttons and counters, nothing from a BIOS or a game). Six checks need nothing
at all (all six run in CI on Linux, macOS and Windows, see
[Continuous integration](#continuous-integration)), three need an emulator
build and your own BIOS dump, and five more (`test_game.py`, `test_step.py`,
`test_restore.py`, `test_observer.py`, `test_discover.py`) need a game on top
of that; `test_exactness.py`, `test_regen.py` and `test_moments.py` came
later and take a game too (the first two default to the test program, the
last to the BIOS). By default that game is **the fork's own test program**
([below](#the-test-program)): a tiny PS2 program this repository generates,
so those five run for anyone who has a build and a BIOS. They also accept
your own game: a disc image, a profile for it ([PROFILES.md](PROFILES.md))
and, for three of them, a save state of that game made by this fork. A test
whose inputs are missing prints `SKIPPED: <what is missing>` and exits 0.

What the tests prove, claim by claim, and what they do not: [EXACTNESS.md](EXACTNESS.md).

## What every emulator test does

- Runs the emulator hidden, on scratch data under `--scratch`, under the run
  lock (`PCSX2_AGENT_LOCK`, default `<temp dir>/pcsx2-agent.lock`), and shuts
  down only the instances it started.
- Checks that no emulator is left, that no new macOS crash report for PCSX2
  appeared (an abort at exit would otherwise go unnoticed), and that the
  read-only sources (the BIOS folder and the base ini, when one is given) hash
  the same before and after.
- Writes its JSON report into the session's keep folder (the table says
  where; `<keep>` is `<scratch>/keep` unless `PCSX2_AGENT_KEEP` is set).
- Leaves no BIOS copy behind: each instance's data folder is removed when it
  shuts down ([SAFETY.md](SAFETY.md#6-recordings-and-reference-captures-are-never-deleted)).
  What the test recorded stays in the keep folder.
- On macOS, keep `--scratch` outside `~/Documents`: macOS asks before an app
  may open files there, and a hidden emulator blocks on that question.

While a test runs, the scratch folder holds copies of your BIOS; afterwards
the keep folder holds data read from your BIOS or game. Delete the test's
`--scratch` when you are done, and never commit or publish it
([LEGAL.md](LEGAL.md), [SAFETY.md](SAFETY.md)).

## Inputs

| Variable or option | Used by | Meaning |
|---|---|---|
| `PCSX2_AGENT_APP` | all emulator tests | the emulator build (a `.app` bundle on macOS, else the executable). Default: the first usual build output found in this checkout ([BUILD.md](BUILD.md)) |
| `PCSX2_AGENT_BIOS_DIR` | all emulator tests | a folder with the BIOS dumped from your own console. Required, no default; copied into scratch, never written ([SETUP.md](SETUP.md)) |
| `PCSX2_AGENT_INI` | all emulator tests | optional base `PCSX2.ini`; without it a minimal one is generated |
| `PCSX2_AGENT_MIN_FREE_GB` | all emulator tests | optional: the free-disk floor for captures on this machine, in GiB (default 2). The tests' captures need well under 1 GiB, so they run on a nearly full disk without it |
| `--iso` or `PCSX2_AGENT_ISO` | game tests | your own disc image. Neither this nor a profile given: the test program, generated into `<scratch>/testprog/` |
| `--profile` or `PCSX2_AGENT_PROFILE` | game tests | the game's profile JSON. It must name `tick.pc` and `memory.loop_counter` (a u32 the game adds 1 to once per main-loop pass) |
| `--state` | `test_step.py`, `test_restore.py`, `test_observer.py`, `test_exactness.py` | a save state of that game, saved by this fork (`state_save`), at a point where the pad controls something. With the test program the test makes the state itself (tick 200) |
| `--elf` | `test_step.py`, `test_restore.py`, `test_observer.py` | optional `-elf` override for the state load (the disc's boot ELF) |
| `--min-free-gb` | `test_game.py` | free disk space its captures insist on. The engine's default is 2 GiB and a capture is refused below it; the test program's captures total about 60 MB, so a small value is safe there |

## The tests

Times are wall-clock on one machine (Apple M1 Pro, macOS, x86_64 build under
Rosetta 2); the game tests' times depend on the game.

| Test | Needs | What it proves | Time | Report |
|---|---|---|---|---|
| `test_offline.py` | nothing | The parts that work without an emulator: the example profile loads and schema errors name the offending key; the symbol converter merges assignment lists, CSV and nocash files by priority; the launcher refuses, before anything starts, a launch without a build, without a BIOS folder or without anything to boot, and releases the run lock; the MCP bridge over stdio serves exactly the tools in [MCP_TOOLS.md](MCP_TOOLS.md), every doc topic as a resource, the profile tool without an instance, and a clear error for a tool that needs one; on an attached instance (a fake DebugServer) the bridge's file tools resolve relative paths against the root that instance reports or say what to pass, the audio analysis writes its per-vsync CSV, a symbol build says whether it loaded, and a profile for another game is refused; the profile check's cases; one version number (package, MCP server, the engine's build input) and the compatibility rule; the test leaves no folder behind | about 1 s | printed only |
| `check_mcp_stdio.py` | nothing | The MCP server's stdio handshake as a client performs it: `initialize` (protocol version echoed, server info, instructions, the tools capability), the `notifications/initialized` notification, `tools/list` (every tool named `pcsx2_*` with a description and an object schema); exit status 0 when its input closes; no run lock left | under 1 s | printed only |
| `check_docs.py` | nothing | Every relative link in `README.md`, the fork's section of `AGENTS.md` and the Markdown files under `agent/` points at a file that exists, and every `#fragment` at a heading of its target. Links to other hosts are not fetched (`--external` lists them) | under 1 s | printed only |
| `test_sessions.py` | nothing (fake DebugServers; a private temp dir, lock and registry) | Session ownership, "never stop what you did not start": two sessions in parallel; one may not stop the other's (by id, from the command line, with a wrong token); a stray release or `rmdir` cannot remove an owned lock; a forked child cannot close its parent's session; no `shutdown` is sent to a port served by another PID; the reaper keeps live sessions and orphans and removes dead ones; a stop with the session's token works from another process; `reap --locks` removes only a dead holder's lock | about 3 s | printed only |
| `test_cleanup.py` | nothing; `--emulator` adds a part that needs a build and a BIOS | Recordings are never deleted by a tool. Synthetic scratch and keep trees in a private folder, through the real code and the command line: BIOS copies, emulator data, a blank memory card, disc clones and the launcher's own copies are disposable; a memory card with data, files in the emulator's output folders, the write root of the layout before 0.7.0 and anything unrecognised are keepers; refused: a live session, a folder that changed in the last minute, a folder whose emulator runs, a record that names a folder elsewhere, the home folder, the file-system root and protected folders as roots, a path outside its root, a session or data folder that is a link (a link among disposable files is removed as a link and its target is untouched), a keep folder without this fork's `session.json`, `--delete-keepers` without a session or on a live one; `reap`, `stop --rm-scratch` (status 3) and `clean` keep captures; dry runs change nothing; the launcher puts the write root in the keep folder and a session that wrote nothing leaves nothing. With `--emulator`: a BIOS boot's capture still reconstructs after `stop`, and after the owner process exits without closing, `reap` and `clean`; both sessions' BIOS copies are gone; the dead owner's run lock is released | about 2 s; 40 s with `--emulator` | printed only |
| `test_client.py` | nothing (a fake DebugServer in a child process) | Busy or gone. A request that outlives its timeout while the process lives raises `EmulatorBusy` with the command, the time waited, the VM's state, the run in progress and how to wait (`run_wait {run_seq}`) or interrupt (`halt`); a server that accepts but answers nothing, and a live process whose port is closed, are busy and not gone; a killed process raises `EmulatorGone` with the exit status, the cause (a signal, the lease, a shutdown command) and the last log lines; a port nobody listens on says so. No late reply is read as the answer to a newer request: after a timeout, a stalled blob, a garbage line and an interrupt the next request gets its own answer. An idle connection the server dropped is reopened once. The MCP bridge returns both errors as structured replies and forgets a dead instance | about 15 s | printed only |
| `v1_smoke.py --full` | build, BIOS | Every v1 command's reply keys, key order and formats against [PROTOCOL_V1.md](PROTOCOL_V1.md); `version` and `capabilities`; 50 pipelined requests; memcheck `log` never halts; its own emulator is ended through its session only; the read-only sources unchanged. It launches through the launcher, like the other tests | about 20 s | `<keep>/<session id>/smoke_report.json` |
| `test_bios.py` | build, BIOS | Every AgentDebug feature on a BIOS boot, no disc: `hello`/`capabilities` (one version with the client, the upstream base, the real save-state version, `game.kind` bios); `run` (vsyncs, ticks, pc, symbol); the write-root guard, including a write through an existing link; memory read/search/hash; probes (count, log, stop) and the tick; the delay-slot probe warning; IOP inline and block probes; symbols (nocash, assignment lists); state save/load exactness; checkpoints; `step_ticks` (refusals, reads, hashes, the pad, equal to `pad_set` + `run`); input timeline and log; watch tables and the columnar export; the frame store (keyframes, CRCs, offline reconstruction against the stored XXH3 page hashes, fields, inputs, `restore_frame` verified, hash-only mode); memwatch; the audio tap (800.8 samples per field); GS field/VRAM/dump; v1 next to v2. On a second instance without the frame limiter and with two controllers: a timeline per pad slot, the input log's every-slot file, a replay of that log equal to the run it recorded, `restore_frame` with both pads, the one-port forms unchanged, the one-port input log recorded by 0.5.0 (`fixtures/input_log_v1.inputs`) replayed pad for pad and twice to the same hash log, and a store without the every-slot file restored as before; `step_ticks {pads}` (0.11.0): two slots held at once, one cleared, holds across `checkpoint_restore`, a v1 `pad_set` taking a slot over, the refusals, and a 16-vsync script on two slots equal to the same script as an input timeline in cycles, hashes and both controllers; presentation off keeps the memory footprint flat over 3,000 vsyncs, and `shutdown` ends the emulator within 5 s after 1,500 stops. On a third instance with a hardware renderer (Metal on macOS, Vulkan elsewhere; skipped with a note where it does not start): GS reads and a capture with fields carry `renderer_warning`, the reference configuration check names the renderer, and the software renderer's replies carry none | about 2 min | `<keep>/<session id>/report-bios.json` (or `--report`) |
| `test_mcp.py` | build, BIOS | A scripted MCP session through the bridge on a BIOS boot: initialize, tools and resources, launch, run, `pcsx2_step_ticks`, capture, offline store queries, `restore_frame`, memory, a v1 tool, audio analysis, shutdown; inline payloads stay small; no crash report | about 10 s | printed only |
| `test_game.py` | build, BIOS; the test program, or your disc image and profile | On a cold boot of the game: `hello.game` names a disc with a serial and a CRC, the profile matches it, and a profile for another game is refused; the game reaches its tick PC; N single-tick runs each advance the game's own loop counter by exactly 1; determinism from one checkpoint (the same run twice, tick-stepped, with hundreds of inline probes armed, with an observing capture: all equal to the free run); capture throughput per mode; offline reconstruction; one field per frame; random `restore_frame` targets verified; a tick-triggered table; a memwatch on the loop counter; the audio tap; the displayed field; a second instance (own port, PINE slot and data folder, booted with the same state) replays identically in parallel; the divergence finder pinpoints a deliberately different input (on the test program, which ignores the pad: one flipped bit written to its `rng` word after 30 frames); the pad across loads (restores inside and after presses, `state_load` / `checkpoint_restore` restore the saved pad, the pad held before a load does not matter); every shutdown within 5 s | 1 min with the measured game and default options; longer with more probes, restores or vsyncs | `<keep>/<session id>/report-game.json` |
| `test_step.py` | build, BIOS; the test program, or your disc image, profile and `--state` | `step_ticks` exactness and speed: a scripted pad sequence from one state, 3 `step_ticks` runs idle and 3 under artificial CPU load (`yes > /dev/null` processes, killed by their own PIDs), plus `pad_set` on a new connection while paused + `run` + `hash_regions`, idle and under load: every per-tick stop reason, tick, vsync, ee_cycle, iop_cycle, root hash and ee_ram hash identical; every tick executed; the pad script changes the game (the test program ignores the pad: its memory changes every tick by itself, and the check says so); ticks/s against the multi-request driver pattern and a bare `run`; the state file is unchanged | about 3.5 min | `<scratch>/report-step.json` (or `--report`) |
| `test_restore.py` | build, BIOS; the test program, or your disc image, profile and `--state` | Restore-then-run equals the straight run (canonical block shapes): fresh instances from one state, one pad script with `step_ticks {hash:true}`; a straight run against detours at three ticks (`--positions`, default 97,150,333) by `checkpoint_save` + other input + `checkpoint_restore`, by `state_save` + detour + `state_load` (on the test program each detour also flips a bit in its `rng` word, so that the discarded detour really leaves the straight run's path), by `jit_reset {cpu:"all"}`, by a checkpoint detour whose client does not resend the pad (the restored `pad_hold` must equal the pad held at the save), and a mix under CPU load: every later stop reason, tick, ee_cycle, iop_cycle, root hash and ee_ram hash equal; `hello.emulator.canonical_blocks` is true. Control (a metric, not a check): an instance with upstream block shapes reports where it diverges | about 2.5 min | `<scratch>/report-restore.json` (or `--report`) |
| `test_exactness.py` | build, BIOS; the test program, or your disc image, profile and `--state` | The observer effect of every agent feature, and what recordings say about their configuration ([EXACTNESS.md](EXACTNESS.md) is its ledger). One instance, every variant from one checkpoint, against the run that used nothing, in three instruments: every vsync's ee_cycle, iop_cycle and the root hash of all 14 regions; at the end every entry of a save state (what PCSX2 freezes of the whole machine) plus GS local memory; and one run with no stop inside, which measures the stepped baseline itself. Variants: a free run and runs cut at random vsyncs; `state` polls, hardware-register reads, hashes, GS memory reads and status queries on a second connection during one blocking `run` (and `state` polls during an `async` one); GS field and VRAM reads and register reads at every stop; captures (hash-only, contents and fields, state keyframes; stepped and free); tables on the vsync, the tick and a PC; inline count probes on sampled hot EE and IOP PCs and the instructions after them, log probes; the tick PC armed and disarmed mid-run; the audio tap; a GS dump; symbols; presentation on; saves that are never restored; `halt` and v1 `pause` at random host times; `restore_frame`, then on. Controls that must fail: one flipped bit, split probe blocks (test program), a store whose recorded cycle count is off by one, a recording made under another configuration. Metrics for the documented effects (a memwatch, a v1 breakpoint, a stop probe at a PC a path runs through). `config`, its fingerprint, the reference configuration, provenance in stores and next to states, cycle-verified `restore_frame`; consistent counters; address spellings, unaligned reads, the end of RAM, unmapped memory | about 4 min on the test program, 2.5 min on the measured game | `<scratch>/report-exactness.json` (or `--report`) |
| `test_observer.py` | build, BIOS; the test program, or your disc image, profile and `--state` | Observer effects of probes, with cycle counts (0.8.0, whole probe blocks). One instance, every variant from one checkpoint, per-vsync ee_cycle, iop_cycle and root hash: nothing armed (twice) against the tick PC armed, halting at every tick, a `stop` probe halting at every hit, inline `count` probes, and an IOP stop probe at the IOP's exception vector (halting and not): all equal. An IOP stop probe at a PC the block runs through: halting or not, the armed runs agree. Split probe blocks (`jit_reset {probe_blocks:"split"}`): armed and halting equals armed and not halting, and on the test program the armed run must differ from the unarmed one (the 0.7.x effect, the control). On the test program a stop probe at a PC one path runs through: the remaining difference is a metric. A recording's timing metadata (`run.json`, the input log header). `restore_frame` on a store recorded with split blocks, and on the same store stripped of its timing keys (as made before 0.8.0), from an instance on whole blocks: switches and verifies | about 1 min | `<scratch>/report-observer.json` (or `--report`) |
| `test_discover.py` | build, BIOS; the test program's discovery variant, or your disc image and its hand-made profile (`--state`, `--also-state`) | `profile discover` and `profile verify` ([PROFILES.md](PROFILES.md#the-automated-way-profile-discover)) against known answers. On the [discovery variant](#the-discovery-variant) of the test program: a refusal that says what to do (a write watch armed); the proposed tick PC is the true loop top, verified by stepping in two states, confidence high; the three true counters of passes (in main memory, reached through `$gp`, in the scratchpad and written after the vertical blank) are the loop-counter proposals, each exact on every tick of both states and over a free run, written on the main loop's stack; the decoy that counts on 31 passes of 32 is rejected with its count; the vsync counter is the only proposal of its kind (interrupt context); the generator is a linear congruential step with the program's constants; the pad chain is found link by link (two raw words, the program's own word a tick later, its copy, its edge word), the proposal is the program's own word with its latency, and every word's history in a second run with another pad schedule is the predicted one; the same result when discovery starts with buttons held; without the stand-in for the pad library, "no pad block found" with what was searched; `profile verify` passes every field of the program's own profile and fails the right field of three wrong ones (the decoy as loop counter, a pad latency of 3 where it is 2, an edge word as pad word, a tick PC that is never passed); the draft loads as a profile, is marked as a draft, carries the running program's crc and equals the program's own profile where they overlap; nothing was applied by either (tick PC, probes, write watches, checkpoints) and the machine state is back (equal region hashes, equal EE cycle); the loaded draft drives the game (loop_counter +1 on 20 ticks). The pad chain's first word is written by the test, not by a pad library. With your own game it compares the proposals with your profile, runs `profile verify` on it, and prints ranks, counts and classes only, no addresses (several words of a game are true counters of passes, so the counter checks ask that the profile's word is among the proposals that share the first one's confidence) | about 75 s | `<scratch>/report-discover.json` (or `--report`) |
| `test_moments.py` | build, BIOS; the BIOS alone, or your disc image with `--profile` and `--script` (the steps that play it from power-on, as `test_regen.py` takes them) | Saves and restores at awkward moments, long horizons, states across processes and input replay, over one whole run from power-on ([EXACTNESS.md](EXACTNESS.md#awkward-moments-measured)). Four kinds of process: a scan that stops at every vsync, asks `activity` and logs its inputs (the uninterrupted run; its activity picks the moments: a disc read in flight, the IPU busy, a memory card addressed, the most voices, the most at once, an input due on the vsync of a load); a reference that repeats it and saves a state at every moment (at the vsync and at the first tick stop after it) and an end state 240 vsyncs later; a process that restores at each moment (`state_load`, `checkpoint_restore`) and runs on; and a fresh process per moment booted from the state file and driven by a slice of the scan's input log, the earliest one to the end of the script. Compared: every vsync's ee_cycle, iop_cycle and all-region hash, and every save-state entry plus GS local memory, always against a process that never restored; the state two processes save at one instant, entry by entry. Sticks and a second controller are in the inputs (a second pad with stick movement is added when the script has one). Controls that must fail: the inputs one vsync late after a load, each pad slot's stick one step off, one flipped bit | 6 min on the BIOS, 8 min on the measured game | `<scratch>/report-moments.json` (or `--report`) |
| `test_regen.py` | build, BIOS (the test program is built here); optionally `--record-app` (another build), `--refs`, and your game with `--iso --profile --script` | Boot-rooted recordings and regeneration ([RECIPES.md](RECIPES.md#15-a-recording-that-outlives-the-emulator-version)). On one build: a recording of the BIOS with two controllers and a two-take recording of the test program, made from power-on, replay on fresh instances to the same cycle counts and hashes at every vsync and the same words at every tick, with inputs on the vsync timeline and keyed by tick; every state is saved again at its instant; the originals are only read; controls: another button is seen within three vsyncs, and the other timing model is reported with its first tick and cycle delta; a third take recorded in another process from a regenerated end state, and the three-take chain regenerated from power-on in one pass. With `--record-app OLD`: the recordings are made by OLD and regenerated by the build under test and by OLD (the check across an upstream update, [UPSTREAM_SYNC.md](UPSTREAM_SYNC.md)) | 1.5 min; across two builds with a game about 8 min | `report-regen.json`; each replay's `REPORT.txt` |

`test_step.py` and `test_restore.py` play a fixed pad script (directions and
buttons). With your own game they pass only from a state in which that input
is accepted and the game keeps passing its tick PC, for example normal
gameplay with the player in control. A profile may say that its game ignores
the pad (`"extra": {"reads_pad": false}`, as the test program's does); the
tests then make their deliberate differences with a memory write to the
profile's `rng` (or `loop_counter`) word instead of a button.

## The test program

`agent/tests/testprog/build.py` writes a small PS2 program from nothing: it
assembles about ninety EE (MIPS R5900) instructions itself and wraps them in an
ELF file. No SDK, no compiler, no third-party code and no game data: every
byte comes from that one Python file, which says in words what each emitted
instruction does. The game tests build it into `<scratch>/testprog/` when you
give them no game; by hand:

```sh
python3 agent/tests/testprog/build.py /path/to/out     # prints the listing; writes tp.elf, tp.sym, profile.json
```

and start it where a disc image would go (`pcsx2_launch {iso: "/path/to/out/tp.elf",
profile: "/path/to/out/profile.json"}`, `LaunchConfig(iso=...)`). The emulator
boots your BIOS, and the BIOS's own loader loads the ELF: **a BIOS is still
required**, a disc is not.

What it does, once per displayed field:

| Piece | In the profile | What it gives a test |
|---|---|---|
| a main loop whose top is only ever reached by a jump | `tick.pc` (`loop_top`) | an exact tick: one pass = one frame |
| a u32 incremented at the top of each pass | `memory.loop_counter` | "+1 per tick" |
| a u32 incremented by a vertical-blank-start interrupt handler (installed through the BIOS kernel) | `memory.vsync_counter` | ticks against vsyncs; interrupt delivery |
| a linear congruential generator, one step per pass | `memory.rng` | replay equality that means something; the word the tests flip to make a deliberate difference |
| a checksum computed through two alternating entry points, and a read of EE timer 0 | `memory.mix`, `memory.timer` | sensitivity to **emulated timing**: with upstream block shapes the timer samples depend on when the code cache was last cleared (measured: a cache reset one pass earlier or later changes them), with the fork's canonical blocks they do not. This is what gives `test_restore.py` something to catch |
| a display list of 16 colour bars and two bands whose colours follow `rng` and `loop_counter`, sent to the GS by DMA each pass | `memory.band_rng` | GS reads with changing content (640 x 224, NTSC, interlaced) |
| a wait on the GS's vertical-blank flag | | one pass per field, without the kernel's help |

What it cannot do, so what the test program does **not** prove:

- **It never reads the controller.** On a PS2 the pad hangs off the I/O
  processor; reaching it from the EE takes the BIOS's pad modules and an RPC
  layer, far more than a test program should carry. So nothing here shows that
  a pad input reaches a game on the tick you expect: the BIOS suite checks the
  pad at the emulator's side (`test_bios.py`), and a real game checks the rest.
  `pad.latency_ticks` cannot be measured on it.
- **No sound, no disc access, no IOP work of its own, no VU or FPU code.** The
  audio tap records silence at the right length; SPU2, CDVD, the vector units
  and the IOP's side of a game are exercised only by a real game.
- **Tiny code.** About ten compiled blocks: block-shape and code-cache effects
  that need thousands of functions do not occur (the inline-probe check arms 3
  probes here, 1,200 on a game).

So the game tests on the test program prove the toolkit's determinism
machinery end to end on any machine with a BIOS, and a run on your own game
remains the stronger test.

### The discovery variant

`build.py OUT --discover` (`build(out, discover=True)`) writes a second
program, `tq.elf` with `tq.sym` and its own `profile.json`: the program above
plus what `profile discover` has to cope with on a real game, each with a
known answer. It is a separate ELF so that the plain program keeps its bytes
(and with them its CRC, its timing and every number measured on it); only
`test_discover.py` uses it.

| Piece | In the profile | What it gives the test |
|---|---|---|
| a u32 incremented every pass, addressed relative to `$gp` as a compiler's small data is | `memory.gp_counter` | a second true counter of passes |
| a u32 in the scratchpad (`0x70000100`), incremented every pass **after** the wait for the vertical blank | `memory.scratch_counter` | a counter outside main memory, whose phase would make it look like a vsync counter; a write watch on the scratchpad |
| a u32 incremented on 31 passes of 32 | `memory.decoy` | a word that passes any four-tick test and is not a counter |
| a pad chain: `pad_raw` (two button bytes, 0 = pressed) -> `pad_raw_copy` -> `pad` (the program's own word: inverted, bytes swapped, one pass later) -> `pad_prev`, and `pad_pressed` = `pad & ~pad_prev` | `memory.pad`, `pad.latency_ticks` 2, and the other words | raw, game and edge words at three latencies |

**The pad chain is simulated at its first link.** The program still has no
pad code (the paragraph above stands). Nothing in the program writes
`pad_raw`; `testprog.build.SimulatedPad`, a proxy around the client, writes it
whenever a pad state is set through `step_ticks`, as a pad library's buffer
would be filled, and a checkpoint restore puts it back with the rest of
memory. Everything after that first word is the program's own instructions.
So the variant proves the chain analysis (kinds, bit orders, links, a latency
per link, the second run's predictions) and proves nothing about a
controller's way through the BIOS's pad modules: that is still only measured
on a real game.

## Running them

From the repository root. Use a fresh scratch folder per run, and a Python of
3.10 or newer: where this page writes `python3`, the client's virtual
environment (`agent/.venv/bin/python`, [SETUP.md](SETUP.md)) is the safe
choice.

```sh
# no emulator needed (the six checks CI runs)
python3 agent/tests/test_offline.py
python3 agent/tests/test_sessions.py --scratch "${TMPDIR:-/tmp}/pcsx2-agent-sessions-test"   # must not exist yet
python3 agent/tests/test_cleanup.py
python3 agent/tests/test_client.py
python3 agent/tests/check_mcp_stdio.py
python3 agent/tests/check_docs.py

# emulator build + your own BIOS
export PCSX2_AGENT_BIOS_DIR=/path/to/your/bios
export PCSX2_AGENT_APP=/path/to/PCSX2.app          # only when the build is not in a usual place
SCR="${TMPDIR:-/tmp}/pcsx2-agent-test"
python3 agent/tests/test_bios.py --scratch "$SCR"
python3 agent/tests/test_mcp.py  --scratch "$SCR"
python3 agent/tests/v1_smoke.py --full --scratch "$SCR"
python3 agent/tests/test_cleanup.py --emulator --scratch "$SCR-cleanup"

# the game tests on the fork's test program (same build and BIOS; nothing else needed)
python3 agent/tests/test_game.py    --scratch "$SCR-game"
python3 agent/tests/test_step.py    --scratch "$SCR-step"
python3 agent/tests/test_restore.py --scratch "$SCR-restore"
python3 agent/tests/test_observer.py --scratch "$SCR-observer"
python3 agent/tests/test_discover.py --scratch "$SCR-discover"
python3 agent/tests/test_regen.py   --scratch "$SCR-regen"       # BIOS and test program; recordings from power-on
python3 agent/tests/test_exactness.py --scratch "$SCR-exact" --vsyncs 40
python3 agent/tests/test_moments.py --scratch "$SCR-moments"     # the BIOS with two controllers, from power-on

# the same five on your own game
export PCSX2_AGENT_ISO=/path/to/your/game.iso
export PCSX2_AGENT_PROFILE=/path/to/your/profile.json
python3 agent/tests/test_game.py --scratch "$SCR-mygame" --probes 1200
python3 agent/tests/test_step.py    --scratch "$SCR-mystep"    --state /path/to/state.p2s
python3 agent/tests/test_restore.py --scratch "$SCR-myrestore" --state /path/to/state.p2s
python3 agent/tests/test_observer.py --scratch "$SCR-myobserver" --state /path/to/state.p2s --vsyncs 120
python3 agent/tests/test_discover.py --scratch "$SCR-mydiscover" --state /path/to/state.p2s   # prints ranks, no addresses
python3 agent/tests/test_exactness.py --scratch "$SCR-myexact" --state /path/to/state.p2s --vsyncs 120
python3 agent/tests/test_moments.py --scratch "$SCR-mymoments" --script /path/to/steps.json    # the whole script from power-on
```

With `PCSX2_AGENT_ISO` or `PCSX2_AGENT_PROFILE` set, the game tests use your
game; unset both (or pass neither option) for the test program.

Useful options: `test_game.py --symbols FILE...` (symbol lists for the game;
the symbols that carry a size are taken as function entries and become the
probe PCs; without symbols only the tick PC is probed), `--probes N`, `--vsyncs N`,
`--restores N`, `--audio-after-vsyncs N` with `--expect-sound` (tap the audio
at a point where the game is known to play sound, and fail if it is silent),
`--renderer N`; `test_bios.py --mtvu on|off`; `test_step.py` and
`test_restore.py` `--ticks N`, `--mtvu on|off`, `--renderer N`, `--held-lock
PATH` (the caller already holds the run lock).

The write-root guard's path rules (POSIX and Windows conventions, synthetic
paths, no file system) are C++ unit tests in upstream's test binary:

```sh
ninja -C build-x64 core_test
build-x64/tests/ctest/core/core_test --gtest_filter='AgentPathGuard.*'    # 6 tests
```

`v1_smoke.py` reads the same variables as the other emulator tests; `--app`,
`--bios-dir`, `--ini` and `--lock` override them.

Python notes: 3.14 has zstd in the standard library; older versions read frame
stores through the `zstandard` package or the `zstd` command-line tool.
Page-hash verification uses the `xxhash` package or, without it, the system's
libxxhash (0.8 or newer, found through `ctypes`); it is skipped when neither
is there (the store checks then pass without having compared page hashes).
`pip install -e agent/python` installs the client (with `zstandard` on Python
older than 3.14); `pip install -e 'agent/python[verify]'` adds `xxhash`.

## When to run what

| After | Run |
|---|---|
| a change to the Python package, the MCP bridge or the docs list | `test_offline.py`, `test_sessions.py` |
| a change to the DebugServer or the engine | the above + `v1_smoke.py --full`, `test_bios.py`, `test_mcp.py` |
| a change that can move timing (recompiler hooks, save states, input, block shapes) or a merge of upstream PCSX2 ([UPSTREAM_SYNC.md](UPSTREAM_SYNC.md)) | everything, including the three game tests: on the test program always, and on your own game when you have one (a commercial game exercises far more of the emulator: the IOP, sound, the disc, the pad) |
| a change to the engine's C++ or its hooks, before it is merged | also start the `Agent engine build` workflow ([Continuous integration](#continuous-integration)): the only check with compilers other than Apple's clang |

## Continuous integration

Three workflows of the fork's own run on GitHub Actions (`.github/workflows/agent-*.yml`;
upstream's own workflows are disabled on the fork, [UPSTREAM_SYNC.md](UPSTREAM_SYNC.md#ci-on-this-fork)).
**None of them starts an emulator, and no BIOS or game is ever downloaded or
used in CI**: what needs an emulator is only run by people (the tables above).

| Workflow | When | What it runs | What a green run proves | What it does not |
|---|---|---|---|---|
| **Agent CI** (`agent-ci.yml`) | every push and pull request to `agent-debug` that touches `agent/`, `README.md` or `AGENTS.md` | on `ubuntu-latest`, `macos-latest` and `windows-latest`, each with Python 3.10 (the oldest supported) and 3.15 (the current stable release): byte-compile with warnings as errors; `test_offline.py` and `check_mcp_stdio.py` straight from the checkout; `pip install -e agent/python` into a virtual environment; `test_offline.py`, `test_sessions.py`, `check_mcp_stdio.py`, `check_docs.py`; the ten emulator tests print `SKIPPED` | the Python client, the launcher's refusals, session ownership (with real processes), the MCP server's handshake and tool list, and the docs' links work on Linux, macOS and Windows | nothing about the emulator or the engine: no instance is ever launched, so the launch paths for Linux (virtual display) and Windows (hidden window) stay unverified |
| **Agent engine syntax** (`agent-syntax.yml`) | every push and pull request to `agent-debug` that touches `pcsx2/` sources | `agent/scripts/engine_syntax_check.sh` with `clang++-15` and `g++-12` on Ubuntu 22.04 (both with GCC's standard library, no precompiled header): parses the 8 engine translation units and the 14 upstream files that carry a hook; no dependency build, no link | the engine's code is accepted by the Linux compilers: includes are complete, nothing relies on Apple's clang or libc++ | no object code, no link, no Qt files (`pcsx2-qt/`), no Windows compiler |
| **Agent engine build** (`agent-build.yml`) | by hand (Actions, "Run workflow") and Saturdays 05:17 UTC | upstream's reusable build workflows, unchanged: Linux x86_64 with clang 17 (dependencies built once and cached, then the whole emulator, then upstream's unit tests, which include the fork's `agent_path_tests`), and Windows x86_64 with MSVC through CMake (dependencies, emulator, unit tests). GCC on Linux and macOS are optional inputs | the whole emulator, engine and hooks included, compiles and links on Linux and Windows, and the unit tests pass there | the built emulator is never started; the Windows job uploads its build as a workflow artifact (upstream's workflow does that), which nobody has run |

On Windows two of `test_sessions.py`'s 35 checks do not apply (there is no
`fork`), so it reports 33/33 there.

Results of the runs are in the repository's Actions tab; the state when this
page was last updated is in "Reference results" below.

Reading a failure from a terminal:

```sh
gh run list --workflow agent-ci.yml -L 5
gh run view <run id> --log-failed
```

## Reference results

### Current: version 0.11.0 on PCSX2 v2.9.217 (2026-12-05)

One machine (Apple M1 Pro, macOS, x86_64 build under Rosetta 2, Python 3.14);
every check passed. The rows marked "after the discovery follow-up" were run
on the tree after that change (the Python side only, the same emulator
build); the other rows are the 0.11.0 measurements and were not run again.

| Test | Result |
|---|---|
| `test_offline.py` (after the discovery follow-up; 106/106 before it) | 112/112 |
| `test_sessions.py`, `test_client.py` (run again after it) | 35/35, 40/40 |
| `test_cleanup.py --emulator` (without `--emulator`: 66/66; also 82/82 with `PCSX2_AGENT_KEEP` pointing at a keep root that holds other sessions' folders, which stayed untouched) | 82/82 |
| `check_docs.py`, `check_mcp_stdio.py` | pass |
| `v1_smoke.py --full`, `test_bios.py`, `test_mcp.py` (BIOS boot; run again after the discovery follow-up, `test_mcp.py` was 34/34 before it) | 70/70, 158/158, 35/35 |
| write-root guard unit tests (`core_test --gtest_filter='AgentPathGuard.*'`) | 6/6 |
| `test_game.py`, `test_step.py`, `test_restore.py`, `test_observer.py` on the test program (run again after the discovery follow-up) | 43/43, 8/8, 11/11, 27/27 |
| `test_discover.py` on the test program's discovery variant (after the discovery follow-up; 20/20 on the plain program before it) | 36/36 |
| `test_discover.py --iso tp.elf --profile profile.json` on the plain test program (after it; the checks a game gets) | 16/16 |
| `test_regen.py` (BIOS with two controllers, the test program, a three-take chain; recorded and regenerated by this build) | 16/16 |
| `test_exactness.py --vsyncs 40` on the test program | 82/82 |
| `test_moments.py` on the BIOS (2,800 vsyncs from power-on, three moments) | 48/48 |
| `test_moments.py` on one commercial game (`--iso --profile --script`: 8,750 vsyncs from power-on, six moments; [EXACTNESS.md](EXACTNESS.md#awkward-moments-measured)) | 83/83 |
| `test_regen.py --record-app` the v2.9.114 build, in full, with that game (`--iso --profile --script`): recorded there, regenerated here and there | 18/18: BIOS 800 of 800 vsyncs; test program 1,199 of 1,199 vsyncs and 1,189 of 1,189 ticks; the game 8,749 of 8,749 vsyncs and 8,197 of 8,197 ticks; control, vsync alignment and tick alignment each identical ([UPSTREAM_SYNC.md](UPSTREAM_SYNC.md#what-survives-an-upstream-update-measured)). Also 18/18 on engine 0.10.0 before this version's changes |
| on that game from a gameplay state: `test_game.py --probes 1200`, `test_step.py`, `test_restore.py`, `test_observer.py --vsyncs 120`, `test_exactness.py --vsyncs 120` | 41/41, 8/8, 11/11, 25/25, 82/82 |
| `test_discover.py` on that game (after the discovery follow-up; it prints ranks, counts and classes only), from three states: a menu, gameplay with the second gameplay state as `--also-state`, and gameplay saved with the stick held | 18/18 in each: the tick PC is the first of 6, 10 and 21 loop heads; the hand-made profile's loop counter is the first of 28, 24 and 22 proposals (1, 3 and 3 share its confidence, high), its vsync counter the first of 28, 22 and 20 (alone at high), its pad word the first of 7 with latency 3 (the first link of the chain shows a button after 2); `profile verify` passes every field of that profile; nothing was applied, the machine state was put back, the draft drives the game. Before the follow-up, on the two gameplay states: 13/15 and 11/15 ([PROFILES.md](PROFILES.md#measured)) |

The same suite was run on the tree as it stood before 0.11.0 (engine 0.10.0,
rebuilt): 106/106, 35/35, 40/40, 82/82, 70/70, 144/144, 32/32, 43/43, 8/8,
11/11, 27/27, 20/20, 16/16 and `test_exactness.py` 78/78.

That 0.11.0 moved no timing was measured three ways: the recordings of the
previous base replay identically (the row above); from one state file, a
build of the 0.10.0 tree and this build give equal records at every vsync (40
on the test program, 120 on the game from a gameplay state); and their end
states differ only where 0.11.0 writes zero by design: five byte runs in
`PCSX2 Internal Structures.dat` (four in the GIF unit, one in the PS1 CD-ROM
block) and, on the game, six in `SPU2.bin` (voices), every other entry and GS
local memory equal.

CI (GitHub Actions, no emulator) on the 0.11.0 commits: Agent CI green on six
jobs (run 47588691601); Agent engine syntax green (run 47588691628: the 8
engine files and the 14 hooked upstream files with `clang++-15` and
`g++-12`); Agent engine build green on Linux x86_64 (clang) and Windows
x86_64 (MSVC through CMake), run 47588704403. The emulator was still never
started on Windows or Linux.

On the discovery follow-up's commits (no engine source changed, so only Agent
CI ran): green on six jobs, run 47596364637.

### History

The sections below are earlier measurements, oldest base first; they stay for
the record and are not re-stated for the current version.

**Version 0.9.0 on PCSX2 v2.9.217** (2026-12-05; the table that was "current" before 0.11.0).

One machine (Apple M1 Pro, macOS, x86_64 build under Rosetta 2); every check
passed.

| Test | Result |
|---|---|
| `test_offline.py` | 106/106 |
| `test_sessions.py`, `test_client.py` | 35/35, 40/40 |
| `test_cleanup.py --emulator` (without `--emulator`: 66/66) | 82/82 |
| `check_docs.py`, `check_mcp_stdio.py` | pass |
| `v1_smoke.py --full`, `test_bios.py`, `test_mcp.py` (BIOS boot) | 70/70, 144/144, 32/32 |
| write-root guard unit tests (`core_test --gtest_filter='AgentPathGuard.*'`) | 6/6 |
| `test_game.py`, `test_step.py`, `test_restore.py`, `test_observer.py`, `test_discover.py` on the test program | 43/43, 8/8, 11/11, 27/27, 20/20 |
| `test_regen.py` (BIOS with two controllers, the test program, a three-take chain; recorded and regenerated by this build) | 16/16 |
| `test_regen.py --record-app` the v2.9.114 build: recorded there, regenerated here and there, with one commercial game (`--iso --profile --script`, 8,749 vsyncs from power-on) | every replay identical: BIOS, test program and game, both alignments ([UPSTREAM_SYNC.md](UPSTREAM_SYNC.md#what-survives-an-upstream-update-measured)); 17/18 in the run that found a fault in the tick alignment's placement of input inside a tick, since fixed and re-run for the game |
| the first four on one commercial game (`--probes 1200`; a gameplay state; `test_observer.py --vsyncs 120`) | 41/41, 8/8, 11/11, 25/25 |
| `profile discover` on that game | one run by hand, results in [PROFILES.md](PROFILES.md#the-automated-way-profile-discover); `test_discover.py` was not run on it |

CI (GitHub Actions, no emulator): Agent CI green on six jobs; Agent engine
build green on Linux (clang) and, since 2026-12-05, **on Windows**: runner
image windows-2025-vs2026, MSVC 19.52.37029.0 through CMake, 946 build steps,
upstream's unit tests "100% tests passed out of 2". Two runs: 47560576376 on
the commit with the `DebugServer.cpp` fix (before 0.8.0) and 47568282859 on
the 0.8.0 engine (whole probe blocks, the recompiler hooks); no further MSVC
change was needed, and the dependency cache made by the first run was reused
by the second (24 s). 0.9.0 changes no C++ beyond the version string. The
emulator was still never started on Windows or Linux.

**Version 0.4.0 on PCSX2 v2.9.114.** Measured on one machine (Apple M1 Pro, macOS, x86_64 build under Rosetta 2),
DebugServer 0.4.0, one commercial game for the game tests. Check counts change
as tests gain checks; the point is that every check passed.

| Test | Result | Time |
|---|---|---|
| `v1_smoke.py --full` | 70/70 | 19 to 27 s |
| `test_bios.py` | 97/97 | 54 to 56 s |
| `test_mcp.py` | 22/22 | 8 to 9 s |
| `test_sessions.py` | 35/35 | 3 s |
| `test_game.py --probes 1200` | 38/38 | 60 to 64 s |
| `test_step.py` | 8/8 | 211 s |
| `test_restore.py` | 11/11 | about 2.5 min |

Three checks were also run against control builds to show that they test what
they claim: the shutdown check fails on a build without the exit fix (after
1,500 stops the emulator was still running at 20 s); the footprint check's
control build grew about 1 MB per vsync (3.6 GB after 3,000 vsyncs, against 739
to 773 MB with the fix); and with the pad restore disabled, 4 of the 5
pad-across-loads checks fail.

These results predate the generalization for public release
([CHANGELOG.md](CHANGELOG.md), "Unreleased"), and they were measured on the
previous base (PCSX2 v2.9.114): the game tests now take their game knowledge
from a profile, and `test_offline.py` is new.

**Version 0.7.0 on PCSX2 v2.9.217** (the same machine and build type, the
generated minimal ini, Python 3.13; run after safe cleanup, busy-or-gone, the
capture disk budget and the merge of the CI and test-program work):

| Test | Result |
|---|---|
| `test_offline.py` | 66/66 |
| `test_sessions.py` | 35/35 |
| `test_cleanup.py --emulator` | 82/82 (66/66 without the emulator part) |
| `test_client.py` | 40/40 |
| `check_docs.py`, `check_mcp_stdio.py` | pass |
| `v1_smoke.py --full` | 70/70 |
| `test_bios.py` | 144/144 |
| `test_mcp.py` | 31/31 |
| `core_test --gtest_filter='AgentPathGuard.*'` | 6/6 |
| `test_game.py`, `test_step.py`, `test_restore.py` on the test program | 41/41, 8/8, 11/11 |
| the same three with one commercial game (before the merge; the engine differs only by the two portability changes of the merge) | 39/39, 8/8, 11/11 |

**On the current base (PCSX2 v2.9.217), version 0.6.0**, with the dependencies
and the emulator built from scratch (macOS on Apple Silicon, x86_64 build
under Rosetta 2, no `PCSX2_AGENT_INI`, so the generated minimal ini, Python
3.14, page hashes checked through libxxhash):

| Test | Result | Time |
|---|---|---|
| `test_offline.py` | 59/59 | about 1 s |
| `test_sessions.py` | 35/35 | 3 s |
| `v1_smoke.py --full` | 70/70 | 19 s |
| `test_bios.py` | 131/131 | about 80 s |
| `test_mcp.py` | 25/25 | 9 to 11 s |
| `core_test --gtest_filter='AgentPathGuard.*'` | 6/6 | under 1 s |
| `test_game.py` | 39/39 | 45 s |
| `test_step.py --load-procs 6` | 8/8 | about 3 min |
| `test_restore.py` | 11/11 | about 2.5 min |

**The game tests on this base.** They had not been run since the base moved
from v2.9.114, while upstream changed recompiler and VU code in between. They
were run with one commercial game: a cold boot for `test_game.py`, and for the
other two a state saved by this build during normal play with the player in
control. Run before any engine change of 0.6.0 (the engine as it was at the
upstream update, 0.5.0): `test_game.py` 36/36 (the three checks 0.6.0 added
did not exist yet), `test_step.py` 8/8, `test_restore.py` 11/11. Run again on
0.6.0: the counts in the table. What that shows on v2.9.217:

- **Tick stepping is exact**: 200 single-tick runs each advance the game's own
  loop counter by 1; a tick-stepped run equals the free run frame for frame.
- **Probes have no observer effect**: the hash log with inline probes armed
  equals the free run (this game was tested with the tick probe only; give
  `--symbols` for hundreds of probes).
- **Save and load are exact**: `restore_frame` verifies at every tested frame;
  detours through `checkpoint_save` / `checkpoint_restore`, `state_save` /
  `state_load` and `jit_reset` at three ticks leave every later tick equal to
  the straight run (cycle counts and region hashes), also under host load. The
  control instance with upstream block shapes diverges, so canonical block
  shapes are still what makes this hold.
- **Replay is exact**: two instances from one state file give identical hash
  logs; six `step_ticks` runs, idle and under host load, and the `pad_set` +
  `run` pattern give identical per-tick records.
- **The engine changes of 0.6.0 moved no timing**: the per-tick record digest
  of `test_step.py` is the same before and after them, and a log, its start
  state and a frame store recorded by 0.5.0 replay on 0.6.0 to the end hash
  and cycle counts 0.5.0 recorded (BIOS and game; kept on the development
  machine only, since they hold BIOS and game memory).
- Offline reconstruction of 5 frames matched the stored page hashes (46,370
  pages).

Limits of this evidence: one game, one machine, the software renderer, MTVU
off, the tick probe as the only armed probe, and audio tapped at a silent
point. Rerun everything on your own setup rather than relying on these
tables.

**Version 0.8.0** (same machine, build type and base; after whole probe
blocks, the kernel-RAM memwatch fix and the MSVC fix):

| Test | Result |
|---|---|
| `test_offline.py` | 74/74 |
| `test_sessions.py` | 35/35 |
| `test_cleanup.py --emulator` | 82/82 (66/66 without the emulator part) |
| `test_client.py` | 40/40 |
| `check_docs.py`, `check_mcp_stdio.py` | pass |
| `v1_smoke.py --full` | 70/70 |
| `test_bios.py` | 144/144 |
| `test_mcp.py` | 31/31 |
| `core_test --gtest_filter='AgentPathGuard.*'` | 6/6 |
| `test_game.py`, `test_step.py`, `test_restore.py`, `test_observer.py` on the test program | 43/43, 8/8, 11/11, 27/27 |
| the same four on one commercial game (`--probes 1200`; a gameplay state; `test_observer.py --vsyncs 120`) | 41/41, 8/8, 11/11, 25/25 |

Also checked by hand for 0.8.0, not a repository test (it needs a recording
made by the older build): 300-tick `step_ticks` hash logs recorded with 0.7.0
from one state, the tick armed and a pad script playing, replay to identical
ee_cycle, iop_cycle and hashes on 0.8.0 with split probe blocks, selected at
launch and with `jit_reset` (test program; launch option on one commercial
game).

**0.10.0** (the merge of the exactness audit with profile discovery and
boot-rooted recordings; same machine, base and build options), every suite on
the merged tree: `test_offline.py` 106/106, `test_sessions.py` 35/35,
`test_client.py` 40/40, `test_cleanup.py --emulator` 82/82, `v1_smoke.py
--full` 70/70, `test_bios.py` 144/144, `test_mcp.py` 32/32; on the test
program `test_game.py` 43/43, `test_step.py` 8/8, `test_restore.py` 11/11,
`test_observer.py` 27/27, `test_discover.py` 20/20, `test_regen.py` 16/16
(without `--record-app`); on one commercial game `test_game.py --probes 1200`
41/41, `test_step.py` 8/8, `test_restore.py` 11/11, `test_observer.py
--vsyncs 120` 25/25; and `test_exactness.py` 78/78 on the test program
(`--vsyncs 40`) and 78/78 on one commercial game from a gameplay state
(`--vsyncs 120`). Its per-vsync baseline digests on both programs equal the
ones the same test measured on the 0.8.0 engine: the audit's engine changes
moved no timing. Run by
hand with other configurations of the same game (`--set`, `--mtvu`,
`--renderer`, `--load`, `--limited`): the table in
[EXACTNESS.md](EXACTNESS.md#the-reference-configuration).

**The game tests on the test program** (no game; `agent/tests/testprog`), same
machine. On the current base with the engine at 0.6.0 plus later development
changes (it reported 0.7.0), and on the `base/v2.9.114` build (engine 0.5.0,
before the three checks 0.6.0 added to `test_game.py`):

| Test | v2.9.217 base | v2.9.114 base | Time |
|---|---|---|---|
| `test_game.py` | 41/41 | 38/38 | 55 to 60 s |
| `test_step.py` | 7/8, then see below | 8/8 (twice) | 2 to 2.5 min |
| `test_restore.py` | 11/11 | 11/11 (three times) | about 1.5 min |

- `test_step.py`'s per-tick record digest is the same on both bases
  (`c05ea99dfd9d...`): the test program replays identically across the
  upstream update.
- The one failed check was the speed comparison ("step_ticks is faster than
  today's pattern"), measured on two separate instances while other work
  loaded the machine: the instance measured second ran everything slower,
  including the bare `run` loop. The comparison now alternates the two
  patterns in chunks on one instance; rerun after that change on the `base/v2.9.114` build: 8/8 (129 against 119
  ticks/s). It was not rerun on the current base.
- `test_restore.py`'s control instance (upstream block shapes) reports a first
  difference at tick index 150, in the RAM hash (the program's timer sample),
  so on this program too the checks would catch a loss of canonical blocks.
- On the test program `test_game.py` arms 3 inline probes, the audio tap is
  silent, and nothing reads the pad: see [The test program](#the-test-program)
  for what that leaves untested.

**CI on `agent-debug` at 0.8.0** (2026-12-05, run 47565088343 of Agent CI):
green on all six jobs. Besides the steps listed below it now runs
`test_cleanup.py` without its emulator part (66/66 on Ubuntu, macOS and
Windows: the Windows runners may create symbolic links, so nothing was
skipped there; without that privilege four checks print `[SKIP]`) and
`test_client.py` (40/40 on Ubuntu and macOS; 39/39 on Windows with one
`[SKIP]`: the check that interrupts a blocked request needs a timer signal,
which Windows does not have, and there a killed process reports exit code 1
instead of a signal). `test_offline.py` is 74/74 on all three, and
`test_observer.py` is among the emulator tests that must skip cleanly.
Agent engine syntax: green on the 0.8.0 engine. Agent engine build, Windows:
the first run (47553947833) failed in one file, `DebugServer.cpp`
(`winsock2.h` included without `NOMINMAX`, which broke `common/SmallString.h`,
and a second `WIN32_LEAN_AND_MEAN`); that is fixed, and a new run
(47560576376, on the commit with the fix, before 0.8.0) was still building
the Windows dependencies when this was written; it and a run on the 0.8.0
engine have since finished green (see "Current" above).

**CI, as of 2026-12-05, before 0.8.0** (branch `ci-and-testprog`, before the merge into
`agent-debug`):

| Workflow | Result |
|---|---|
| Agent CI | green on all six jobs (Ubuntu, macOS, Windows, each with Python 3.10 and 3.15): `test_offline.py` 59/59, `test_sessions.py` 35/35 (33/33 on Windows), `check_mcp_stdio.py`, `check_docs.py`, the five emulator tests skipping, and `agent_path_tests` 6/6 compiled with each system's own C++ compiler (MinGW's GCC on Windows, so the Windows path rules ran on Windows) |
| Agent engine syntax | green: the 8 engine files and the 11 hooked upstream files parse with `clang++-15` and with `g++-12` (GCC's standard library, no precompiled header). Its first run found nothing in the engine beyond the two header errors below |
| Agent engine build | **Linux: green** (Ubuntu 22.04, clang 17, libstdc++ 12, no precompiled header, link-time optimisation: 912 build steps, `bin/pcsx2-qt` linked, upstream's unit tests "100% tests passed", 36 minutes including the dependency build). The run before it had stopped in the engine: `DebugServer.h` used `u8`/`u32` without their header, and `AgentJson.h`'s `std::pair<std::string, Value>` is not instantiable with libstdc++; both are fixed. **Windows: no result yet**: the dependency job (upstream's, about an hour the first time, cached afterwards) was still running when this was written, and the build job follows it. Until it is green, treat "the engine compiles with MSVC" as unproven. GCC as the compiler of a full build and the macOS job are optional inputs that have not been run |
