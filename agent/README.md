# pcsx2-agent

A fork of [PCSX2](https://github.com/PCSX2/pcsx2) (the PlayStation 2 emulator)
with a debugging layer built for AI coding agents and scripts. It lets a program
drive any PS2 game deterministically and observe it without disturbing it:

- **Exact run control**: run to a vsync, to the Nth pass of the game's main
  loop (a "tick"), or to a PC, in one request; step one tick at a time with pad
  input and memory reads in the same request.
- **Observation without observer effect**: inline count/log probes, per-tick
  watch tables, an emulated-time audio tap, GS reads (displayed field, VRAM,
  GS dumps; exact with the software renderer): each measured against the run
  without it, in cycles and whole-machine state
  ([docs/EXACTNESS.md](docs/EXACTNESS.md)). Logging memory watches find the
  writer of an address; they change timing while armed.
- **Frame stores**: every frame's memory (delta-compressed), hashes and inputs,
  queried offline: read, diff, value history, "first frame where", and a
  divergence finder between two runs.
- **Exact states and replay**: save states and in-memory checkpoints that
  replay tick for tick; rewind to any recorded frame, verified by hashes.
- **Safe multi-agent operation**: hidden instances on scratch data, a run lock,
  a lease that ends orphaned emulators, owner records so an agent stops only
  what it started.

Three ways in: an **MCP server** (59 tools), a **Python package** (`pcsx2dbg`),
or the **socket protocol** itself (newline-delimited JSON over TCP on
127.0.0.1).

Nothing about any game is built in. You supply your own BIOS, your own disc
image and a small per-game **profile** (JSON). See [docs/LEGAL.md](docs/LEGAL.md).

## Status

Base: PCSX2 v2.9.217 ([docs/UPSTREAM_SYNC.md](docs/UPSTREAM_SYNC.md); states
made on an earlier base load only with a build of that base). Built and run on
**macOS on Apple Silicon, as an x86_64 build under Rosetta 2**; on this base
(version 0.11.0) `test_offline.py` 112/112, `test_sessions.py` 35/35,
`test_cleanup.py --emulator` 82/82 (66/66 without `--emulator`),
`test_client.py` 40/40, `v1_smoke.py --full` 70/70, `test_bios.py` 158/158
and `test_mcp.py` 35/35 pass; the five game tests pass on the fork's own test
program, with no game (`test_game.py` 43/43, `test_step.py` 8/8,
`test_restore.py` 11/11, `test_observer.py` 27/27, `test_discover.py` 36/36
on its discovery variant), and with one commercial game (41/41, 8/8, 11/11, 25/25;
`test_discover.py` 18/18 there in each of three states: its proposals are the
hand-made profile's; [docs/TESTS.md](docs/TESTS.md)); `test_exactness.py` 82/82 and 82/82 on the two,
`test_moments.py` 48/48 on a BIOS boot and 83/83 on that game from power-on. What they
prove and what they do not, claim by claim: [docs/EXACTNESS.md](docs/EXACTNESS.md). CI
runs the emulator-free tests on Linux, macOS and Windows and builds the
emulator on Linux (clang) and on Windows (MSVC through CMake); it
starts no emulator, so the launcher's Linux and Windows paths remain
unverified. A native arm64 build is not available.
Details: [docs/BUILD.md](docs/BUILD.md).

## Quick start

From the repository root (commands and what was verified: [docs/BUILD.md](docs/BUILD.md),
[docs/SETUP.md](docs/SETUP.md)):

```sh
# 1. build the emulator (macOS: dependencies first, see docs/BUILD.md)
# 2. install the Python client (Python 3.10+) into a virtual environment
python3 -m venv agent/.venv
agent/.venv/bin/pip install -e agent/python
# 3. check the toolkit without an emulator (a few seconds)
agent/.venv/bin/python agent/tests/test_offline.py
# 4. register the MCP server with that interpreter, your own BIOS dump and the
#    run lock shared by everything on this machine that starts an emulator
claude mcp add pcsx2-agent \
  --env PCSX2_AGENT_BIOS_DIR=/path/to/your/bios-folder \
  --env PCSX2_AGENT_LOCK=/path/to/one/shared/pcsx2-agent.lock \
  -- "$PWD/agent/.venv/bin/python" "$PWD/agent/mcp-server/pcsx2_agent_mcp.py"
```

Then, as an agent (MCP), first the BIOS alone (the path the test suites cover):

1. `pcsx2_launch {bios_only: true}`
2. `pcsx2_run {until: {vsyncs: 300}}`
3. `pcsx2_gs {action: "field", path: "now.png"}`
4. `pcsx2_shutdown {all: true}`

and then your game (the game tests pass on the generated minimal ini with one
game; if yours misbehaves, [docs/SETUP.md](docs/SETUP.md#the-base-ini)
describes the full-ini path). A profile is checked against the disc that runs:

1. `pcsx2_launch {iso: "/path/to/your/game.iso", profile: "/path/to/profile.json"}`
2. `pcsx2_run {until: {ticks: 600}}`
3. `pcsx2_step_ticks {ticks: 1, pad: {buttons: 16384}, reads: "profile"}`
4. `pcsx2_gs {action: "field", path: "now.png"}`
5. `pcsx2_shutdown {all: true}`

No profile yet? Launch without one and follow [docs/PROFILES.md](docs/PROFILES.md)
to find the game's main-loop top; `pcsx2_tick {pc}` sets it by hand.

The same in Python:

```python
from pcsx2dbg.launcher import Session, LaunchConfig
from pcsx2dbg.profile import Profile

prof = Profile.load("/path/to/profile.json")
with Session() as s:                                   # takes the run lock
    inst = s.launch("a", LaunchConfig(iso="/path/to/your/game.iso", unlimited=True))
    c = inst.client()
    c.wait_vm(120)
    prof.apply(c, inst.root)                           # tick PC + symbols
    c.call("run", until={"ticks": 600})
    r = c.call("step_ticks", ticks=1, pad={"buttons": 0x4000}, reads=prof.reads())
# instances shut down, lock released
```

## What is where

| Path | What |
|---|---|
| `mcp-server/pcsx2_agent_mcp.py` | MCP server (stdio, standard library only): 59 tools, server instructions, the docs as resources `pcsx2://docs/...` |
| `python/pcsx2dbg/` | `client` (DebugServer v1/v2), `launcher` (hidden instances on scratch data, lock, lease), `sessions` (owner records, run lock, list / stop / reap / clean), `cleanup` (what a session leaves on disk and the only code that deletes it), `profile` (per-game profile), `symbols` (symbol lists to `.sym`), `pxfs` (frame-store reader, diff / history / diverge, PNG), `recording` (boot-rooted recordings; regeneration on another emulator build), `tables`, `audio` |
| `profiles/example.json` | an example profile with made-up values |
| `mcp.example.json` | an example `.mcp.json` |
| `tests/` | `test_offline.py`, `test_sessions.py`, `check_mcp_stdio.py`, `check_docs.py`, `test_cleanup.py`, `test_client.py` (no emulator; all six run in CI on Linux, macOS and Windows); `test_bios.py`, `test_mcp.py`, `v1_smoke.py` (your BIOS); `test_game.py`, `test_step.py`, `test_restore.py`, `test_observer.py`, `test_discover.py` (your BIOS and the fork's own test program in `tests/testprog/`, or your game + profile) |
| `scripts/` | `build_deps_macos_x64.sh`, `sign_app.sh` |
| `../pcsx2/DebugTools/Agent*.cpp`, `DebugServer.*` | the in-emulator engine (GPL-3.0+) |

## Documentation

| Doc | Read this when |
|---|---|
| [docs/BUILD.md](docs/BUILD.md) | you need to build the emulator on a fresh machine |
| [docs/SETUP.md](docs/SETUP.md) | you need to supply a BIOS and a game, set the environment, install the client or register the MCP server |
| [docs/PROFILES.md](docs/PROFILES.md) | you start on a new game: the profile schema and how to find each value |
| [docs/AGENT_GUIDE.md](docs/AGENT_GUIDE.md) | you are an agent about to drive the emulator: mental model, first session, which tool for what |
| [docs/SAFETY.md](docs/SAFETY.md) | before you start, stop or attach to any emulator |
| [docs/RECIPES.md](docs/RECIPES.md) | you want a worked example: stepping, tables, probes, divergence, GS, audio, checkpoints, cards, recording and replay |
| [docs/MCP_TOOLS.md](docs/MCP_TOOLS.md) | you need a tool's parameters (generated from the server) |
| [docs/API.md](docs/API.md) | you call the socket protocol (v2 commands) directly |
| [docs/PROTOCOL_V1.md](docs/PROTOCOL_V1.md) | you use the v1 debugger commands (registers, breakpoints, memchecks) |
| [docs/DETERMINISM.md](docs/DETERMINISM.md) | a replay is not exact, or you need to know what "exact" covers |
| [docs/EXACTNESS.md](docs/EXACTNESS.md) | you are about to cite this tool as ground truth: every exactness claim, the test that proves it and in which units, what is not proven, the reference configuration |
| [docs/FORMATS.md](docs/FORMATS.md) | you read a file the tools wrote (frame store, table, input log, audio marks, profile) |
| [docs/PERFORMANCE.md](docs/PERFORMANCE.md) | you plan a long capture or a tight loop |
| [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) | something fails |
| [docs/TESTS.md](docs/TESTS.md) | you changed something and need to know which test proves it |
| [docs/IMPLEMENTATION.md](docs/IMPLEMENTATION.md) | you change the engine or its hooks in the emulator |
| [docs/UPSTREAM_SYNC.md](docs/UPSTREAM_SYNC.md) | you merge a newer upstream PCSX2 into this fork |
| [docs/CONTRIBUTING.md](docs/CONTRIBUTING.md) | you want to send a change |
| [docs/LEGAL.md](docs/LEGAL.md) | licences, what is and is not included, the clean-room advisory |
| [docs/ROADMAP.md](docs/ROADMAP.md), [docs/CHANGELOG.md](docs/CHANGELOG.md) | known gaps; history |

## Licence

The emulator, including the engine in `pcsx2/DebugTools/`, is GPL-3.0+ (see
`../COPYING.GPLv3`). The files in this `agent/` folder (Python client, MCP
server, tests, docs, file formats) are MIT, except
`scripts/build_deps_macos_x64.sh` (GPL-3.0+, it wraps an upstream script). This
is an independent fork: not affiliated with or endorsed by the PCSX2 team. Full
text: [docs/LEGAL.md](docs/LEGAL.md).
