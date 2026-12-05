# Tests

The tests live in `agent/tests/`. Each is a plain Python script (Python 3.10+,
no test framework): run it from the repository root, read the `[PASS]` /
`[FAIL]` lines, and check the exit code (0 = every check passed or the test
was skipped, 1 = a check failed).

Nothing game-specific ships with the fork (`fixtures/input_log_v1.inputs` is a
pad-only input log recorded on a BIOS boot by engine 0.5.0: 200 records of
buttons and counters, nothing from a BIOS or a game). Four tests need nothing at
all, three need an emulator build and your own BIOS dump (and one of the
four has an optional part that does), and three also need your own
game: a disc image, a profile for it ([PROFILES.md](PROFILES.md)) and, for two
of them, a save state of that game made by this fork. A test whose inputs are
missing prints `SKIPPED: <what is missing>` and exits 0.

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
| `PCSX2_AGENT_MIN_FREE_GB` | all emulator tests | optional: the free-disk floor for captures on this machine, in GiB. Captures refuse to start with less than 20 GiB free unless a lower floor is given; set this on a fuller disk (the tests' captures need well under 1 GiB) |
| `--iso` or `PCSX2_AGENT_ISO` | game tests | your own disc image |
| `--profile` or `PCSX2_AGENT_PROFILE` | game tests | the game's profile JSON. It must name `tick.pc` and `memory.loop_counter` (a u32 the game adds 1 to once per main-loop pass) |
| `--state` | `test_step.py`, `test_restore.py` | a save state of that game, saved by this fork (`state_save`), at a point where the pad controls something |
| `--elf` | `test_step.py`, `test_restore.py` | optional `-elf` override for the state load (the disc's boot ELF) |

## The tests

Times are wall-clock on one machine (Apple M1 Pro, macOS, x86_64 build under
Rosetta 2); the game tests' times depend on the game.

| Test | Needs | What it proves | Time | Report |
|---|---|---|---|---|
| `test_offline.py` | nothing | The parts that work without an emulator: the example profile loads and schema errors name the offending key; the symbol converter merges assignment lists, CSV and nocash files by priority; the launcher refuses, before anything starts, a launch without a build, without a BIOS folder or without anything to boot, and releases the run lock; the MCP bridge over stdio serves exactly the tools in [MCP_TOOLS.md](MCP_TOOLS.md), every doc topic as a resource, the profile tool without an instance, and a clear error for a tool that needs one; on an attached instance (a fake DebugServer) the bridge's file tools resolve relative paths against the root that instance reports or say what to pass, the audio analysis writes its per-vsync CSV, a symbol build says whether it loaded, and a profile for another game is refused; the profile check's cases; one version number (package, MCP server, the engine's build input) and the compatibility rule; the test leaves no folder behind | about 1 s | printed only |
| `test_sessions.py` | nothing (fake DebugServers; a private temp dir, lock and registry) | Session ownership, "never stop what you did not start": two sessions in parallel; one may not stop the other's (by id, from the command line, with a wrong token); a stray release or `rmdir` cannot remove an owned lock; a forked child cannot close its parent's session; no `shutdown` is sent to a port served by another PID; the reaper keeps live sessions and orphans and removes dead ones; a stop with the session's token works from another process; `reap --locks` removes only a dead holder's lock | about 3 s | printed only |
| `test_cleanup.py` | nothing; `--emulator` adds a part that needs a build and a BIOS | Recordings are never deleted by a tool. Synthetic scratch and keep trees in a private folder, through the real code and the command line: BIOS copies, emulator data, a blank memory card, disc clones and the launcher's own copies are disposable; a memory card with data, files in the emulator's output folders, the write root of the layout before 0.7.0 and anything unrecognised are keepers; refused: a live session, a folder that changed in the last minute, a folder whose emulator runs, a record that names a folder elsewhere, the home folder, the file-system root and protected folders as roots, a path outside its root, a session or data folder that is a link (a link among disposable files is removed as a link and its target is untouched), a keep folder without this fork's `session.json`, `--delete-keepers` without a session or on a live one; `reap`, `stop --rm-scratch` (status 3) and `clean` keep captures; dry runs change nothing; the launcher puts the write root in the keep folder and a session that wrote nothing leaves nothing. With `--emulator`: a BIOS boot's capture still reconstructs after `stop`, and after the owner process exits without closing, `reap` and `clean`; both sessions' BIOS copies are gone; the dead owner's run lock is released | about 2 s; 40 s with `--emulator` | printed only |
| `test_client.py` | nothing (a fake DebugServer in a child process) | Busy or gone. A request that outlives its timeout while the process lives raises `EmulatorBusy` with the command, the time waited, the VM's state, the run in progress and how to wait (`run_wait {run_seq}`) or interrupt (`halt`); a server that accepts but answers nothing, and a live process whose port is closed, are busy and not gone; a killed process raises `EmulatorGone` with the exit status, the cause (a signal, the lease, a shutdown command) and the last log lines; a port nobody listens on says so. No late reply is read as the answer to a newer request: after a timeout, a stalled blob, a garbage line and an interrupt the next request gets its own answer. An idle connection the server dropped is reopened once. The MCP bridge returns both errors as structured replies and forgets a dead instance | about 15 s | printed only |
| `v1_smoke.py --full` | build, BIOS | Every v1 command's reply keys, key order and formats against [PROTOCOL_V1.md](PROTOCOL_V1.md); `version` and `capabilities`; 50 pipelined requests; memcheck `log` never halts; its own emulator is ended through its session only; the read-only sources unchanged. It launches through the launcher, like the other tests | about 20 s | `<keep>/<session id>/smoke_report.json` |
| `test_bios.py` | build, BIOS | Every AgentDebug feature on a BIOS boot, no disc: `hello`/`capabilities` (one version with the client, the upstream base, the real save-state version, `game.kind` bios); `run` (vsyncs, ticks, pc, symbol); the write-root guard, including a write through an existing link; memory read/search/hash; probes (count, log, stop) and the tick; the delay-slot probe warning; IOP inline and block probes; symbols (nocash, assignment lists); state save/load exactness; checkpoints; `step_ticks` (refusals, reads, hashes, the pad, equal to `pad_set` + `run`); input timeline and log; watch tables and the columnar export; the frame store (keyframes, CRCs, offline reconstruction against the stored XXH3 page hashes, fields, inputs, `restore_frame` verified, hash-only mode); memwatch; the audio tap (800.8 samples per field); GS field/VRAM/dump; v1 next to v2. On a second instance without the frame limiter and with two controllers: a timeline per pad slot, the input log's every-slot file, a replay of that log equal to the run it recorded, `restore_frame` with both pads, the one-port forms unchanged, the one-port input log recorded by 0.5.0 (`fixtures/input_log_v1.inputs`) replayed pad for pad and twice to the same hash log, and a store without the every-slot file restored as before; presentation off keeps the memory footprint flat over 3,000 vsyncs, and `shutdown` ends the emulator within 5 s after 1,500 stops | about 1.5 min | `<keep>/<session id>/report-bios.json` (or `--report`) |
| `test_mcp.py` | build, BIOS | A scripted MCP session through the bridge on a BIOS boot: initialize, tools and resources, launch, run, `pcsx2_step_ticks`, capture, offline store queries, `restore_frame`, memory, a v1 tool, audio analysis, shutdown; inline payloads stay small; no crash report | about 10 s | printed only |
| `test_game.py` | build, BIOS, disc image, profile | On a cold boot of your game: `hello.game` names a disc with a serial and a CRC, the profile matches it, and a profile for another game is refused; the game reaches its tick PC; N single-tick runs each advance the game's own loop counter by exactly 1; determinism from one checkpoint (the same run twice, tick-stepped, with hundreds of inline probes armed, with an observing capture: all equal to the free run); capture throughput per mode; offline reconstruction; one field per frame; random `restore_frame` targets verified; a tick-triggered table; a memwatch on the loop counter; the audio tap; the displayed field; a second instance (own port, PINE slot and data folder, booted with the same state) replays identically in parallel; the divergence finder pinpoints a deliberately different input; the pad across loads (restores inside and after presses, `state_load` / `checkpoint_restore` restore the saved pad, the pad held before a load does not matter); every shutdown within 5 s | 1 min with the measured game and default options; longer with more probes, restores or vsyncs | `<keep>/<session id>/report-game.json` |
| `test_step.py` | build, BIOS, disc image, profile, `--state` | `step_ticks` exactness and speed: a scripted pad sequence from one state, 3 `step_ticks` runs idle and 3 under artificial CPU load (`yes > /dev/null` processes, killed by their own PIDs), plus `pad_set` on a new connection while paused + `run` + `hash_regions`, idle and under load: every per-tick stop reason, tick, vsync, ee_cycle, iop_cycle, root hash and ee_ram hash identical; every tick executed; the pad script changes the game; ticks/s against the multi-request driver pattern and a bare `run`; the state file is unchanged | about 3.5 min | `<scratch>/report-step.json` (or `--report`) |
| `test_restore.py` | build, BIOS, disc image, profile, `--state` | Restore-then-run equals the straight run (canonical block shapes): fresh instances from one state, one pad script with `step_ticks {hash:true}`; a straight run against detours at three ticks (`--positions`, default 97,150,333) by `checkpoint_save` + other input + `checkpoint_restore`, by `state_save` + detour + `state_load`, by `jit_reset {cpu:"all"}`, by a checkpoint detour whose client does not resend the pad (the restored `pad_hold` must equal the pad held at the save), and a mix under CPU load: every later stop reason, tick, ee_cycle, iop_cycle, root hash and ee_ram hash equal; `hello.emulator.canonical_blocks` is true. Control (a metric, not a check): an instance with upstream block shapes reports where it diverges | about 2.5 min | `<scratch>/report-restore.json` (or `--report`) |

`test_step.py` and `test_restore.py` play a fixed pad script (directions and
buttons). They pass only from a state in which that input is accepted and the
game keeps passing its tick PC, for example normal gameplay with the player in
control.

## Running them

From the repository root. Use a fresh scratch folder per run, and a Python of
3.10 or newer: where this page writes `python3`, the client's virtual
environment (`agent/.venv/bin/python`, [SETUP.md](SETUP.md)) is the safe
choice.

```sh
# no emulator needed
python3 agent/tests/test_offline.py
python3 agent/tests/test_sessions.py --scratch "${TMPDIR:-/tmp}/pcsx2-agent-sessions-test"   # must not exist yet
python3 agent/tests/test_cleanup.py
python3 agent/tests/test_client.py

# emulator build + your own BIOS
export PCSX2_AGENT_BIOS_DIR=/path/to/your/bios
export PCSX2_AGENT_APP=/path/to/PCSX2.app          # only when the build is not in a usual place
SCR="${TMPDIR:-/tmp}/pcsx2-agent-test"
python3 agent/tests/test_bios.py --scratch "$SCR"
python3 agent/tests/test_mcp.py  --scratch "$SCR"
python3 agent/tests/v1_smoke.py --full --scratch "$SCR"
python3 agent/tests/test_cleanup.py --emulator --scratch "$SCR-cleanup"

# your own game
export PCSX2_AGENT_ISO=/path/to/your/game.iso
export PCSX2_AGENT_PROFILE=/path/to/your/profile.json
python3 agent/tests/test_game.py --scratch "$SCR" --probes 1200
python3 agent/tests/test_step.py    --scratch "$SCR-step"    --state /path/to/state.p2s
python3 agent/tests/test_restore.py --scratch "$SCR-restore" --state /path/to/state.p2s
```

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
| a change that can move timing (recompiler hooks, save states, input, block shapes) or a merge of upstream PCSX2 ([UPSTREAM_SYNC.md](UPSTREAM_SYNC.md)) | everything, including the three game tests with your own game |

## Reference results

Measured on one machine (Apple M1 Pro, macOS, x86_64 build under Rosetta 2),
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
