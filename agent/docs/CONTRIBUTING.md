# Contributing

Short rules; they keep the fork usable by everyone and easy to merge with
upstream PCSX2.

1. **Nothing personal, nothing game-specific, nothing copyrighted.** No home
   paths, user names, signing identities or machine settings; no game titles,
   serials, addresses or game-named files in code, docs, tests or examples; no
   BIOS, game data, captures, save states or disassembly. Game knowledge
   belongs in the user's own profile ([PROFILES.md](PROFILES.md)); examples use
   made-up values such as `SLUS-00000` and `0x00100000`.
2. **Keep upstream files close to upstream.** Changes outside `agent/` and the
   new `pcsx2/DebugTools/Agent*` / `DebugServer.*` files are small hooks marked
   with an `agent-debug fork:` comment. Do not reformat or rename upstream
   code. [UPSTREAM_SYNC.md](UPSTREAM_SYNC.md) lists every hook; update it when
   you add one.
3. **Do not change emulation.** The engine observes and schedules; with no
   agent connected the emulator must run the same machine as with one: the
   fork's timing model ([DETERMINISM.md](DETERMINISM.md); upstream's block
   shapes are the opt-in `PCSX2_AGENTDBG_UPSTREAM_BLOCKS=1`, and that the idle
   engine then equals an unmodified upstream build is an assumption, not a
   measurement: [EXACTNESS.md](EXACTNESS.md)). Anything that can
   change what the guest executes is opt-in and documented in
   [DETERMINISM.md](DETERMINISM.md).
4. **Protocol v1 stays byte-compatible** ([PROTOCOL_V1.md](PROTOCOL_V1.md));
   new features are v2 commands ([API.md](API.md)).
5. **Safety rules are part of the interface** ([SAFETY.md](SAFETY.md)): hidden
   by default, scratch data only, run lock, ownership checks. A change that
   weakens one needs a very good reason.
6. **Docs are a deliverable.** Change the doc with the code. After changing an
   MCP tool, regenerate the tool reference:

   ```sh
   python3 agent/mcp-server/pcsx2_agent_mcp.py --dump-tools-md > agent/docs/MCP_TOOLS.md
   ```

   A tool description says what the tool does, what it returns, what it
   needs and what usually follows, in as few words as that takes: the tool
   list is in every agent's context all the time, and `test_offline.py`
   bounds its size.

   Every command shown in a doc is one you ran, or is marked unverified.
7. **Test before you send** ([TESTS.md](TESTS.md)). Always, on any system
   (these four need no emulator and are what CI runs on Linux, macOS and
   Windows for every push and pull request to `agent-debug`):

   ```sh
   python3 agent/tests/test_offline.py
   python3 agent/tests/test_sessions.py --scratch "${TMPDIR:-/tmp}/pcsx2-agent-sessions-test"
   python3 agent/tests/test_cleanup.py
   python3 agent/tests/test_client.py
   python3 agent/tests/check_mcp_stdio.py
   python3 agent/tests/check_docs.py
   ```

   With an emulator build and your own BIOS also `test_bios.py`, `test_mcp.py`
   and the three game tests on the fork's test program (no game needed); for
   engine changes also the game tests with your own game, when you have one.
   Say in the change description which you ran and on which platform; the
   platform table in [BUILD.md](BUILD.md) only lists what somebody (or CI)
   actually built and ran.

   **CI** ([TESTS.md](TESTS.md#continuous-integration)): `Agent CI` must be
   green. It never starts an emulator, so it says nothing about the engine. A
   change to the engine's C++ or to a hook in an upstream file is parsed by
   the Linux compilers automatically (`Agent engine syntax`, about a minute;
   locally: `agent/scripts/engine_syntax_check.sh g++`) and needs the
   `Agent engine build` workflow as well (Actions, "Run workflow", on your
   branch): it compiles the emulator on Linux and Windows. Portable C++ only:
   what Apple's clang accepts, MSVC and Linux clang may not.
8. **Record the change** in [CHANGELOG.md](CHANGELOG.md).
