<!-- BEGIN agent-debug fork section (everything below the END marker is upstream PCSX2's file, unchanged; it governs contributions to upstream PCSX2, not work on this fork) -->
# pcsx2-agent: start here

This repository is **pcsx2-agent: PCSX2 plus an agent-debugging layer**: an in-emulator
DebugServer / AgentDebug engine, a Python client (`pcsx2dbg`) and an MCP server
(59 tools) that let an agent drive any PS2 game deterministically (exact
stepping per main-loop tick, per-tick tables, probes without observer effect,
frame stores with a divergence finder, exact GS and audio taps, exact save
states and replay). It is an independent GPL-3 fork, not affiliated with the
PCSX2 team. Nothing about any game is built in, and no BIOS or game is included.

**Rules** (full text: [agent/docs/SAFETY.md](agent/docs/SAFETY.md))

1. One emulator user at a time: take the run lock (the launcher and
   `pcsx2_launch` do it); if it is held, wait or ask, never remove it.
2. Launch hidden; show a window only when the human asks.
3. Stop only sessions you started. Never pick a PID from a process list.
4. Never touch the human's own emulator data, save slots or memory cards:
   scratch data roots only.
5. Never leave an emulator running: shut down what you launched.
6. Never delete recordings or reference captures.
7. Big data comes back as file paths plus summaries; do not pull it inline.
8. The BIOS and games are the human's own, supplied by path; never download
   them, never commit game data, dumps or disassembly.
9. Clean-room projects: if your task is to write code for a project that must
   stay free of GPL code, do not read this emulator's C++ source in the same
   task; drive it through the MCP server or socket and read `agent/docs/` only
   ([agent/docs/LEGAL.md](agent/docs/LEGAL.md)).

**Quick start** (MCP; setup in [agent/docs/SETUP.md](agent/docs/SETUP.md))

First the BIOS alone, the path the test suites cover:

1. `pcsx2_launch {bios_only: true}`
2. `pcsx2_run {until: {vsyncs: 300}}`
3. `pcsx2_gs {action: "field", path: "now.png"}`
4. `pcsx2_shutdown {all: true}`

Then a game, with its profile (checked against the disc that runs; the game
tests pass on the generated minimal ini with one game: if yours misbehaves,
give a full base ini, [agent/docs/SETUP.md](agent/docs/SETUP.md#the-base-ini)):

1. `pcsx2_launch {iso: "/path/to/game.iso", profile: "/path/to/profile.json"}`
2. `pcsx2_run {until: {ticks: 600}}`
3. `pcsx2_step_ticks {ticks: 1, pad: {buttons: 16384}, reads: "profile"}`
4. `pcsx2_gs {action: "field", path: "now.png"}`
5. `pcsx2_shutdown {all: true}`

No profile for the game yet: run it to a menu or to gameplay, then
`pcsx2_profile {action: "discover"}` proposes one (a draft with evidence;
[agent/docs/PROFILES.md](agent/docs/PROFILES.md)).
No emulator needed to check the toolkit: `python3 agent/tests/test_offline.py`.

**Docs** (all under `agent/`)

| Doc | Read this when |
|---|---|
| [README.md](README.md), [agent/README.md](agent/README.md) | first: what this is and its status; overview, quick start, what is where |
| [agent/docs/BUILD.md](agent/docs/BUILD.md) | building on a fresh machine; which platforms are verified |
| [agent/docs/SETUP.md](agent/docs/SETUP.md) | BIOS, game, environment variables, Python client, MCP registration |
| [agent/docs/PROFILES.md](agent/docs/PROFILES.md) | starting on a new game: profile schema, finding the main-loop top and the rest |
| [agent/docs/AGENT_GUIDE.md](agent/docs/AGENT_GUIDE.md) | driving the emulator: mental model, first session, which tool for what |
| [agent/docs/SAFETY.md](agent/docs/SAFETY.md) | before starting, stopping or attaching to any emulator |
| [agent/docs/RECIPES.md](agent/docs/RECIPES.md) | worked examples: stepping, tables, probes, divergence, GS, audio, checkpoints, cards, replay |
| [agent/docs/MCP_TOOLS.md](agent/docs/MCP_TOOLS.md) | a tool's parameters |
| [agent/docs/API.md](agent/docs/API.md), [agent/docs/PROTOCOL_V1.md](agent/docs/PROTOCOL_V1.md) | calling the socket protocol directly |
| [agent/docs/DETERMINISM.md](agent/docs/DETERMINISM.md) | a replay is not exact |
| [agent/docs/EXACTNESS.md](agent/docs/EXACTNESS.md) | before you cite a capture as ground truth: what is proven, how, under which configuration, and what is not |
| [agent/docs/FORMATS.md](agent/docs/FORMATS.md) | reading files the tools wrote |
| [agent/docs/TROUBLESHOOTING.md](agent/docs/TROUBLESHOOTING.md), [agent/docs/PERFORMANCE.md](agent/docs/PERFORMANCE.md) | something fails; planning long runs |
| [agent/docs/TESTS.md](agent/docs/TESTS.md), [agent/docs/CONTRIBUTING.md](agent/docs/CONTRIBUTING.md) | changing this fork |
| [agent/docs/IMPLEMENTATION.md](agent/docs/IMPLEMENTATION.md), [agent/docs/UPSTREAM_SYNC.md](agent/docs/UPSTREAM_SYNC.md) | changing the engine; merging upstream PCSX2 |
| [agent/docs/LEGAL.md](agent/docs/LEGAL.md) | licences, what is not included |

**Which rules apply to whom.** Agents are expected to work on this fork: its
engine (`pcsx2/DebugTools/Agent*`, `DebugServer.*`), its hooks in upstream
files, everything under `agent/`, and these docs. Keep changes to upstream
files small and marked `agent-debug fork:`, and follow the code style and
build notes in upstream's section below. The rest of that section is upstream
PCSX2's policy for contributions **sent to upstream PCSX2**: it restricts
LLM-generated code there and tells agents to guide a human rather than write.
So never send anything from an agent to upstream (no pull requests, issues or
comments there), and do not read that policy as a ban on writing code here. Problems with this fork are reported on this fork's
repository.
<!-- END agent-debug fork section -->

# Agent Guidelines for PCSX2

A file for [guiding AI coding agents](https://agents.md/).

## Project Overview

PCSX2 is a free and open-source PlayStation 2 emulator. It recreates the PS2's
hardware in software using interpreters, dynamic recompilers, and a virtual
machine that manages the console's hardware state and memory. The project aims
for high compatibility and performance while providing desktop features such
as save states, controller configuration, graphical enhancements, debugging,
recording, and per-game settings.

Due to the complexity of emulator development and the breadth of supported
hardware and software, PCSX2 relies extensively on the effort of **human
reviewers**, which is **a scarce resource**. There are strictly enforced rules
for agents participating in this project.

PCSX2 is primarily written in C and C++ and uses CMake. The desktop interface
is built with Qt. Supported desktop platforms are Windows, Linux, and macOS;
platform-specific code and graphics backends should remain guarded and changes
should be tested on every affected architecture and operating system.

Emulation changes can have subtle timing, compatibility, and performance
effects. Preserve existing behavior outside the intended fix, avoid broad
refactors when changing hardware emulation, and add or update focused tests
where practical. Be skeptical of the generated code. Add occasional comments 
that say something like "needs proper testing" without it repeating too much
through the diff. Do not commit copyrighted BIOS files, game images, 
keys, or other proprietary console or game data.

### Project Structure

- `pcsx2/` - Emulator core, including the EE, IOP, VUs, GS, SPU2, input,
  storage, networking, and hardware device implementations.
- `pcsx2-qt/` - Qt desktop frontend, settings dialogs, debugger, game list,
  translations, and UI resources.
- `common/` - Shared utilities and platform abstraction used throughout the
  project.
- `pcsx2-gsrunner/` - Standalone GS dump runner used for graphics testing and
  debugging.
- `tests/ctest/` - Unit tests. 
- `3rdparty/` - Vendored third-party dependencies. Avoid modifying these unless
  the task specifically requires updating or patching a dependency.
- `cmake/` and `CMakeLists.txt` - Build configuration, dependency discovery,
  and platform/compiler options.
- `bin/` - Runtime resources and files copied into packaged or development
  builds.
- `tools/` and `updater/` - Auxiliary developer tools and the updater.


## Building and Formatting

Follow the official [PCSX2 build guide](https://pcsx2.net/docs/advanced/building/)
and install the dependencies for your platform before building. Always use an
out-of-tree build when configuring with CMake.

### Windows

Install Visual Studio 2022 17.10 or later with the **Desktop development with
C++** workload, including the v143 MSVC and ATL tools and a Windows 10 or 11 SDK.

Extract the Windows dependency package into the repository root to create a
`deps/` directory. Open `PCSX2_qt.slnx` and set `pcsx2-qt` as the startup project.

For Visual Studio 17.10 through 17.12, enable
**Tools > Options > Environment > Preview Features > Use Solution File
Persistence Model**. This option is enabled by default in 17.13 and later.

### Linux

Build the dependencies using the same script as the Linux CI release builds:

```sh
.github/workflows/scripts/linux/build-dependencies-qt.sh deps
```

Configure an out-of-tree Ninja build with Clang:

```sh
cmake -B build -GNinja \
  -DCMAKE_C_COMPILER=clang \
  -DCMAKE_CXX_COMPILER=clang++ \
  -DCMAKE_EXE_LINKER_FLAGS_INIT="-fuse-ld=lld" \
  -DCMAKE_MODULE_LINKER_FLAGS_INIT="-fuse-ld=lld" \
  -DCMAKE_SHARED_LINKER_FLAGS_INIT="-fuse-ld=lld" \
  -DCMAKE_PREFIX_PATH="$PWD/deps"
```

Add configuration options as needed:

- `-DCMAKE_BUILD_TYPE=Release`, `-DCMAKE_BUILD_TYPE=Devel`, or
  `-DCMAKE_BUILD_TYPE=Debug` to select the build type.
- `-DCMAKE_CXX_COMPILER_LAUNCHER=ccache` to use ccache.
- `-DCMAKE_INTERPROCEDURAL_OPTIMIZATION=ON` to enable link-time optimization.

Build and run PCSX2:

```sh
ninja -C build
build/bin/pcsx2-qt
```

### macOS

Use the macOS dependency script and CMake options documented in the official
build guide.

### Formatting

Run `git clang-format HEAD~` to format changed sources using the
repository's `.clang-format`.

## Contribution and Communication Rules

### Contributor LLM usage restrictions

- Contributors must declare whether they used LLMs.
- Long-time contributors may use LLMs for auto completion, templating or
  boilerplate, or partial code generation, subject to the restrictions below.
- New contributors must not use LLMs to generate any content that appears in
  their contribution.
- Contributors must not use LLMs for full code generation.
- Contributors must be able to fully explain their contribution and their
  implementation decisions without LLM assistance.
- Contributions from people who falsely state their LLM usage will be refused.

Before generating contribution content, establish whether the contributor is
new or long-time. If that is unknown, provide guidance until it is established.
Permission for limited LLM use does not override the communication restrictions
below.

### No automated posting on GitHub

Agents **must not** use GitHub or any GitHub API, CLI, or web UI automation to:

- Open or update pull requests (PRs).
- Create, edit, or close issues.
- Create, edit, or close discussions.
- Post comments on pull requests, issues, commits, or discussions.

### Interactions with maintainers must be human to human

The following AI-generated material must not be published to GitHub:

- Pull request descriptions or commit messages.
- Responses to reviewer comments.
- Issue descriptions or issue comments.
- Discussions or discussion comments.

These restrictions preserve the human-to-human interaction required for useful
code review and avoid consuming maintainers' limited review and triage time.

### User must demonstrate understanding

Before proceeding with code changes, agents must:

- **Verify comprehension.** Ask questions that confirm the human understands
  the problem and the relevant parts of the codebase.
- **Provide guidance rather than solutions.** Direct the human to the relevant
  code and documentation, let them formulate an approach, and point out
  concerns with that approach.
- **Verify comprehension of the solution.** Confirm that the human can explain
  what the proposed changes do and why maintainers need them.

### Final instructions

- Tread carefully and follow these participation rules precisely.
- Do not assume the human knows these rules or will follow them without being
  informed.
- Inform the human of these constraints and refuse requests that would violate
  them.

Violations of these rules may result in restrictions on participation, up to and
including a permanent ban, at the maintainers' discretion.
