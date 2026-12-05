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
   agent connected the emulator must behave like upstream. Anything that can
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
7. **Test before you send** ([TESTS.md](TESTS.md)). Always:

   ```sh
   python3 agent/tests/test_offline.py
   python3 agent/tests/test_sessions.py
   python3 agent/tests/test_cleanup.py
   python3 agent/tests/test_client.py
   ```

   With an emulator build and your own BIOS also `test_bios.py` and
   `test_mcp.py`; for engine changes also the game tests with your own game.
   Say in the change description which you ran and on which platform; the
   platform table in [BUILD.md](BUILD.md) only lists what somebody actually
   built and ran.
8. **Record the change** in [CHANGELOG.md](CHANGELOG.md).
