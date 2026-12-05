# Legal

## What this is

A fork of [PCSX2](https://github.com/PCSX2/pcsx2) with an agent-debugging
layer. It is an independent project: **not affiliated with, sponsored by or
endorsed by the PCSX2 team**, Sony Interactive Entertainment or any game
publisher. "PlayStation" and "PS2" are trademarks of Sony Interactive
Entertainment; they are used here only to say what the emulator emulates.
Please do not report problems with this fork to the PCSX2 project.

## Licences

- **The emulator** (everything outside `agent/`, including the engine added in
  `pcsx2/DebugTools/Agent*.cpp`, `AgentDebug*.h`, `AgentJson.h` and
  `DebugServer.*`): GNU General Public License v3.0 or later, as upstream
  (`COPYING.GPLv3`). If you distribute a build, the GPL's source obligations
  apply to you.
- **`DebugServer.cpp/.h`** were ported from the PCSX2-MCP project
  (hkmodd/PCSX2-MCP, commit `fe9056c`); the file headers record the provenance.
- **The `agent/` folder** (Python client, MCP server, tests, docs, the file
  formats they describe): MIT, as each file's SPDX header says. Exception:
  `agent/scripts/build_deps_macos_x64.sh` is GPL-3.0+ (it wraps an upstream
  script).
- Third-party code bundled by upstream keeps its own licences (`3rdparty/`).

## What is not included, and what you must supply

- **No BIOS.** A PlayStation 2 BIOS is copyrighted by Sony. Dump it from your
  own console and point `PCSX2_AGENT_BIOS_DIR` at the folder
  ([SETUP.md](SETUP.md)). Do not download one.
- **No games.** Use disc images you made from discs you own.
- **No game data of any kind**: no save states, memory cards, captures,
  recordings, symbol lists or profiles of real games. The one profile shipped
  (`agent/profiles/example.json`) has made-up values.

Do not use this software for piracy, and do not add copyrighted material to
this repository.

## What the tools produce is your responsibility

Frame stores, memory dumps, GS dumps, save states, audio taps, field images and
disassembly contain the game's (and the BIOS's) copyrighted code and data. Keep
them on your machine, in scratch or in ignored folders. Do not commit them,
attach them to issues, or paste them into public documents. Scratch folders
also hold a copy of your BIOS: delete them when you are done.

## Advisory for clean-room projects

Some projects must stay free of GPL code, for example a clean-room
reimplementation or a decompilation with its own licence. Reading this
emulator's source can taint such work. Keep a firewall:

- An agent (or person) that has read this repository's emulator source should
  not write code for the GPL-free project in the same task or session.
- Agents working for the GPL-free project should use this emulator as a black
  box, through its socket protocol, the MCP server or the `pcsx2dbg` client
  (the `agent/` folder is MIT), and read the docs in `agent/docs/` rather than
  the C++ source.
- Measurements taken from a running game (memory values, timings, hashes) are
  facts about the game, not about this emulator's code.

This is general guidance, not legal advice.
