# pcsx2-agent

A fork of the [PCSX2](https://github.com/PCSX2/pcsx2) PlayStation 2 emulator
with a debugging layer built for AI coding agents: an in-emulator debug server,
a Python client (`pcsx2dbg`) and an MCP server (59 tools) that let an agent
drive any PS2 game deterministically and observe it without disturbing it.
Nothing about any game is built in.

## What an agent can do with it

- Step exactly: run to a vsync, a PC, or the Nth pass of the game's main loop
  (a "tick"); step one tick with pad input and memory reads in one request.
- Record per-tick memory tables and arm count/log probes: neither changes the
  run by one cycle (measured, [agent/docs/EXACTNESS.md](agent/docs/EXACTNESS.md)).
  Memory watches find the writer of an address; they do change timing while
  armed.
- Capture frame stores (every frame's memory, hashes and inputs), query them
  offline, and find the first frame where two runs diverge.
- Read the GS exactly (displayed field, VRAM, GS dumps); tap the audio in
  emulated time.
- Save exact states and in-memory checkpoints, rewind to any recorded frame,
  and replay input tick for tick.
- Pull and re-insert memory cards deterministically, and read their status.
- Run hidden, headless instances on scratch data, under a run lock, with owner
  records so an agent stops only what it started.

## Quick start

1. **Clone and build** (branch `agent-debug`; macOS steps, about 40 minutes):
   [agent/docs/BUILD.md](agent/docs/BUILD.md).
2. **Supply your own BIOS**, dumped from your console, as a folder path in
   `PCSX2_AGENT_BIOS_DIR`: [agent/docs/SETUP.md](agent/docs/SETUP.md).
3. **Install the Python client** (Python 3.10+) and check it without an emulator:
   `python3 -m venv agent/.venv && agent/.venv/bin/pip install -e agent/python && agent/.venv/bin/python agent/tests/test_offline.py`
4. **Register the MCP server** with that interpreter and your BIOS folder
   (command and `.mcp.json` form: [agent/docs/SETUP.md](agent/docs/SETUP.md#5-mcp-server)).
5. **First calls**, BIOS only (the tested path): `pcsx2_launch {bios_only: true}`,
   `pcsx2_run {until: {vsyncs: 300}}`, `pcsx2_gs {action: "field", path: "now.png"}`,
   `pcsx2_shutdown {all: true}`. Then your game: `pcsx2_launch {iso, profile}` and
   `pcsx2_step_ticks`, with a small JSON profile per game
   ([agent/docs/PROFILES.md](agent/docs/PROFILES.md)). Rules: [AGENTS.md](AGENTS.md).

## Status

- **Base**: PCSX2 v2.9.217. Save states and recordings made on an earlier base
  load only with a build of that base (branch `base/v2.9.114`;
  [agent/docs/UPSTREAM_SYNC.md](agent/docs/UPSTREAM_SYNC.md)).
- **Built and tested**: one configuration, macOS on Apple Silicon as an x86_64
  build under Rosetta 2. On this base (version 0.11.0): `test_offline.py`
  112/112, `test_sessions.py` 35/35, `test_cleanup.py --emulator` 82/82 (66/66
  without `--emulator`), `test_client.py` 40/40, `v1_smoke.py --full` 70/70,
  `test_bios.py` 158/158, `test_mcp.py` 35/35 (BIOS boot, no game); the five
  game tests on the fork's test program (`test_game.py` 43/43, `test_step.py`
  8/8, `test_restore.py` 11/11, `test_observer.py` 27/27, `test_discover.py`
  36/36 on its discovery variant) and with one commercial game (41/41, 8/8,
  11/11, 25/25; `test_discover.py` 18/18 there in each of three states: the
  tick PC, counters, pad word and pad latency it proposes are the hand-made
  profile's); `test_exactness.py` 82/82 and 82/82 on the two; and
  `test_moments.py` 48/48 on a BIOS boot and 83/83 on that game over
  8,750 vsyncs from power-on: tick stepping, exact save/load (also in the
  middle of a disc read, a movie, a memory-card access and with voices
  sounding, and in a fresh process), replay and observation without observer
  effect hold on this base, feature by feature in cycles and whole-machine
  state ([agent/docs/TESTS.md](agent/docs/TESTS.md);
  [agent/docs/EXACTNESS.md](agent/docs/EXACTNESS.md): 111 claims, 13 proven,
  59 proven with limits, 20 disproved and fixed or documented, 19 untested).
- **Platform risk**: that configuration depends on Rosetta 2, which Apple plans
  to phase out, and the layer lives in the x86-64 recompilers, so there is no
  native arm64 path yet ([agent/docs/ROADMAP.md](agent/docs/ROADMAP.md)).
- **CI** (GitHub Actions, no emulator, no BIOS, no game): the emulator-free
  tests pass on Linux, macOS and Windows with Python 3.10 and 3.15; the
  whole emulator with the engine builds on Linux (clang) and on Windows
  (MSVC 19.52 through CMake), and its sources are also parsed by GCC; the
  emulator itself was never started on Linux or Windows
  ([agent/docs/TESTS.md](agent/docs/TESTS.md#continuous-integration)).
- **The game tests need no game**: they run on a small test program the
  repository generates (a BIOS is still required): five tests, 43/43, 8/8,
  11/11, 27/27 and 36/36 on macOS; with your own game they test far more of
  the emulator.
- **Never run**: the emulator with this layer on Linux, Windows or an Intel
  Mac. The game tests were run with one commercial game only; run them with
  yours before you rely on exact replay.
- **Known issues and gaps**: [agent/docs/ROADMAP.md](agent/docs/ROADMAP.md),
  [agent/docs/TROUBLESHOOTING.md](agent/docs/TROUBLESHOOTING.md).

Before you cite a capture as ground truth, read
[agent/docs/EXACTNESS.md](agent/docs/EXACTNESS.md): every exactness claim, the
test behind it and its units, what was disproved, what is untested, and the
reference configuration for comparable captures.

## Documentation

- [AGENTS.md](AGENTS.md): agents start here (rules, quick start, doc index).
- [agent/README.md](agent/README.md): overview, Python example, what is where.
- [agent/docs/](agent/docs/): build, setup, profiles, recipes, tool and
  protocol reference, determinism, formats, tests, upstream sync, legal.

## Upstream and legal

- This is PCSX2 plus the agent layer. For the emulator itself (features,
  compatibility, official builds) see [PCSX2](https://github.com/PCSX2/pcsx2)
  and <https://pcsx2.net>.
- An independent fork, **not affiliated with or endorsed by the PCSX2 team**.
  Report problems with this fork on this fork's repository, never to upstream.
- Licences: the emulator, including the engine in `pcsx2/DebugTools/`, is
  GPL-3.0+ (`COPYING.GPLv3`); the `agent/` folder (Python client, MCP server,
  tests, docs) is MIT, except one build script that wraps an upstream script
  ([agent/docs/LEGAL.md](agent/docs/LEGAL.md)).
- **No BIOS and no games are included.** You need a BIOS dumped from your own
  console and your own legally obtained games.
