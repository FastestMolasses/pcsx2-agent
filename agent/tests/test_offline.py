#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: MIT
"""Checks that need no emulator, no BIOS and no game (a few seconds).

  * the per-game profile: the shipped example loads; schema errors are refused
    with a message that names the key;
  * the symbol converter: assignment lists, CSV and nocash .sym merge by priority;
  * the launcher refuses, before anything starts, a launch without an emulator
    build, without a BIOS folder or without anything to boot, and releases the
    run lock;
  * the MCP server over stdio: initialize, tools/list (names equal the tool
    table and docs/MCP_TOOLS.md), resources (every doc topic exists), the
    profile tool without an instance, and a clear error for a tool that needs one;
  * the bridge's own file tools on an ATTACHED instance (a fake DebugServer in
    this process): relative paths resolve against the root that instance
    reports, or fail with a message that says what to pass; the audio analysis
    writes its per-vsync table; a symbol build says whether it loaded;
  * profile discover's pure parts: the code scan (loop heads, back edges,
    function entries) on a hand-assembled program, the once-per-frame groups,
    the ranking, the linear congruential fit, the pad roles, the draft;
  * boot-rooted recordings: the reader, the per-vsync table, the comparison's
    verdicts (identical, timing-only, game-visible, differs) and what it
    reports for each, input tracks by vsync and by tick, the launch a replay
    needs, regenerate's refusals, the readable report, the command line;
  * one version number: the package, the MCP server and the engine's build
    input agree, and the compatibility rule gives the documented answers.

Without --scratch the test works in a temporary folder and removes it.

    python3 agent/tests/test_offline.py [--scratch "$TMPDIR/pcsx2agent-offline"]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
AGENT = HERE.parent
sys.path.insert(0, str(AGENT / "python"))
sys.path.insert(0, str(HERE))

import pcsx2dbg  # noqa: E402
from pcsx2dbg import sessions as owner_sessions  # noqa: E402
from pcsx2dbg import symbols  # noqa: E402
from pcsx2dbg.client import compatibility  # noqa: E402
from pcsx2dbg.launcher import LaunchConfig, LaunchError, Session  # noqa: E402
from pcsx2dbg.profile import SCHEMA, Profile, ProfileError, ProfileMismatch  # noqa: E402
from test_bios import Checks  # noqa: E402

SERVER = AGENT / "mcp-server" / "pcsx2_agent_mcp.py"


def profile_checks(T: Checks, tmp: Path):
    ex = Profile.load(AGENT / "profiles/example.json")
    T.ok("example profile loads", ex.tick_pc == 0x00100000 and ex.serial == "SLUS-00000" and "loop_counter" in ex.memory,
         ex.summary())
    T.ok("example profile: reads and table spans follow memory order",
         [r[0] for r in ex.reads()] == [m["addr"] for m in ex.memory.values()]
         and [s["name"] for s in ex.table_spans()] == list(ex.memory), ex.reads())
    T.ok("example profile: symbol paths resolve next to the profile",
         ex.symbols[0]["path"] == AGENT / "profiles/symbols/main.sym" and ex.symbols[1]["when"]["value"] == 3, ex.symbols)
    bad = [({}, "schema"), ({"schema": SCHEMA}, "tick.pc"), ({"schema": SCHEMA, "tick": {"pc": "zz"}}, "tick.pc"),
           ({"schema": SCHEMA, "tick": {"pc": 0x100002}}, "aligned"),
           ({"schema": SCHEMA, "tick": {"pc": 0x100000}, "memory": {"x": {"len": 4}}}, "memory.x"),
           ({"schema": SCHEMA, "tick": {"pc": 0x100000}, "pad": {"memory": "nope"}}, "pad.memory")]
    msgs = []
    for data, word in bad:
        try:
            Profile(data)
            msgs.append((word, "accepted"))
        except ProfileError as e:
            msgs.append((word, word in str(e)))
    T.ok("schema errors are refused and name the key", all(m[1] is True for m in msgs), msgs)
    # ---- the profile against the running game (hello.game, engine 0.6.0+)
    def game(serial="SLUS-00000", crc="0x12345678", has_disc=True):
        return {"game": {"running": True, "has_disc": has_disc, "serial": serial, "crc": crc, "title": "t"}}

    base = {"schema": SCHEMA, "tick": {"pc": 0x100000}}
    p_serial = Profile({**base, "serial": "SLUS-00000"})
    p_both = Profile({**base, "serial": "slus_000.00", "crc": "0x12345678"})
    p_none = Profile(base)
    got = [p_serial.check_game(game())["match"], p_both.check_game(game())["match"],
           p_serial.check_game(game(serial="SLUS-99999"))["match"], p_both.check_game(game(crc="0x00000001"))["match"],
           p_none.check_game(game())["match"], p_serial.check_game(game(serial="", crc="0x00000000", has_disc=False))["match"],
           p_serial.check_game({"server_version": "0.5.0"})["match"]]
    T.ok("profile check: same serial (any spelling) and crc match; another serial or crc do not; no serial in "
         "the profile, no disc, or an engine that does not report the game = not checked",
         got == [True, True, False, False, None, None, None], got)
    try:
        p_serial.require_game(game(serial="SLUS-99999"))
        T.ok("a profile for another game is refused by default", False)
    except ProfileMismatch as e:
        T.ok("a profile for another game is refused by default, naming both serials and the override",
             "SLUS-00000" in str(e) and "SLUS-99999" in str(e) and "allow_mismatch" in str(e), str(e))
    chk = p_serial.require_game(game(serial="SLUS-99999"), allow_mismatch=True)
    T.ok("allow_mismatch applies it, with a warning", chk["match"] is False and "warning" in chk, chk)
    try:
        Profile({**base, "crc": "nope"})
        T.ok("a crc that is not a number is refused", False)
    except ProfileError as e:
        T.ok("a crc that is not a number is refused", "crc" in str(e), str(e))
    old = os.environ.pop("PCSX2_AGENT_PROFILE", None)
    try:
        try:
            Profile.load(None)
            T.ok("no path and no PCSX2_AGENT_PROFILE: refused", False)
        except ProfileError as e:
            T.ok("no path and no PCSX2_AGENT_PROFILE: refused", "PCSX2_AGENT_PROFILE" in str(e), str(e))
        os.environ["PCSX2_AGENT_PROFILE"] = str(AGENT / "profiles/example.json")
        T.ok("PCSX2_AGENT_PROFILE names the profile", Profile.load().name == ex.name)
    finally:
        os.environ.pop("PCSX2_AGENT_PROFILE", None)
        if old is not None:
            os.environ["PCSX2_AGENT_PROFILE"] = old


def symbol_checks(T: Checks, tmp: Path):
    (tmp / "a.txt").write_text("alpha = 0x00100000; // type:func size:0x40\nbeta = 0x00100040;\nnot a symbol line\n")
    (tmp / "b.csv").write_text("vram,name,size_bytes\n0x00100040,beta_named,0x20\n0x00100080,gamma,8\n")
    (tmp / "c.sym").write_text("00100080 gamma_final,00000008\n001000c0 delta\n")
    r = symbols.convert([tmp / "a.txt", tmp / "b.csv", tmp / "c.sym"], tmp / "out/main.sym")
    text = (tmp / "out/main.sym").read_text().splitlines()
    T.ok("symbols: three formats merged, a later source wins at the same address",
         text == ["00100000 alpha,00000040", "00100040 beta_named,00000020", "00100080 gamma_final,00000008",
                  "001000c0 delta"] and r["count"] == 4, text)
    T.ok("symbols: the written file reads back", len(symbols.read_sym(tmp / "out/main.sym")) == 4)
    by = {Path(x["path"]).name: x for x in r["sources"]}
    T.ok("symbols: a line that was not understood is counted, with its line number",
         by["a.txt"]["skipped_lines"] == 1 and by["a.txt"]["first_skipped"] == [3] and by["b.csv"]["skipped_lines"] == 0
         and "warning" not in r, r["sources"])
    (tmp / "d.map").write_text("# a linker map this converter does not read\n.text 0x00100000 0x40 main.o\n")
    r = symbols.convert([tmp / "a.txt", tmp / "d.map"], tmp / "out/warn.sym")
    T.ok("symbols: a source that gave no symbol is named in a warning",
         "d.map" in r.get("warning", "") and r["count"] == 2 and r["sources"][1]["skipped_lines"] == 1, r)


def version_checks(T: Checks, tmp: Path):
    """One version number for the engine, the client and the MCP server."""
    src = (AGENT / "python/pcsx2dbg/_version.py").read_text()
    m = re.findall(r'^__version__ = "(\d+\.\d+\.\d+)"$', src, re.M)
    T.ok("_version.py holds the version in the form the emulator build reads", m == [pcsx2dbg.__version__], m)
    cm = (AGENT.parent / "pcsx2/CMakeLists.txt")
    if cm.is_file():      # a checkout (not a copied package): the engine takes its version from the same file
        T.ok("the emulator build takes server_version from _version.py",
             "agent/python/pcsx2dbg/_version.py" in cm.read_text()
             and "SERVER_VERSION = PCSX2_AGENT_VERSION" in (AGENT.parent / "pcsx2/DebugTools/DebugServer.h").read_text())
    log = (AGENT / "docs/CHANGELOG.md").read_text()
    T.ok("CHANGELOG.md has an entry for this version", re.search(rf"^## {re.escape(pcsx2dbg.__version__)} ", log, re.M) is not None)
    mine = pcsx2dbg.__version__
    major, minor = (int(x) for x in mine.split(".")[:2])
    lo = pcsx2dbg.MIN_ENGINE
    cases = {mine: (True, True), f"{major}.{minor}.99": (True, True), f"{major}.{minor + 1}.0": (True, False),
             f"{lo[0]}.{lo[1]}.0": (True, (lo[0], lo[1]) == (major, minor)), f"{major + 1}.0.0": (False, False),
             None: (False, False), "garbage": (False, False)}
    if lo[1] > 0:
        cases[f"{lo[0]}.{lo[1] - 1}.0"] = (False, False)
    got = {v: (compatibility(v)["compatible"], compatibility(v)["same"]) for v in cases}
    T.ok("compatibility rule: same MAJOR.MINOR, newer engine, oldest engine, too old, other MAJOR, no version",
         got == cases and all(compatibility(v)["note"] for v in cases if not compatibility(v)["same"]), got)


def launcher_checks(T: Checks, tmp: Path):
    lock, base = tmp / "run.lock", tmp / "scratch"
    fake_app = tmp / "fake-emulator"
    fake_app.write_text("not an emulator\n")
    bios = tmp / "bios"
    bios.mkdir()
    cases = [("no emulator build", LaunchConfig(app=None, bios_dir=bios, bios_only=True), "no emulator"),
             ("no BIOS folder", LaunchConfig(app=fake_app, bios_dir=None, bios_only=True), "PCSX2_AGENT_BIOS_DIR"),
             ("empty BIOS folder", LaunchConfig(app=fake_app, bios_dir=bios, bios_only=True), "empty")]
    (tmp / "bios2").mkdir()
    (tmp / "bios2/placeholder.bin").write_bytes(b"\0" * 16)
    cases.append(("nothing to boot", LaunchConfig(app=fake_app, bios_dir=tmp / "bios2"), "nothing to boot"))
    cases.append(("missing disc image", LaunchConfig(app=fake_app, bios_dir=tmp / "bios2", iso=tmp / "none.iso"),
                  "no disc image"))
    for i, (what, cfg, word) in enumerate(cases):
        got = None
        with Session(scratch_base=base, lock=lock, label="test_offline") as s:
            try:
                s.launch(f"i{i}", cfg)
            except LaunchError as e:
                got = str(e)
        T.ok(f"launch refused before anything starts: {what}", got is not None and word in got, got)
    T.ok("run lock released and no session record left", not lock.exists() and not list(base.glob("*.session.json")),
         [str(p) for p in base.glob("*")][:5])


class MCP:
    def __init__(self, env: dict):
        self.p = subprocess.Popen([sys.executable, str(SERVER)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  text=True, env=env)
        self.id = 0

    def rpc(self, method, params=None):
        self.id += 1
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.id, "method": method, "params": params or {}}) + "\n")
        self.p.stdin.flush()
        return json.loads(self.p.stdout.readline())

    def tool(self, tool_name, /, **args):
        r = self.rpc("tools/call", {"name": tool_name, "arguments": args})["result"]
        text = r["content"][0]["text"]
        return r["isError"], (json.loads(text) if text.startswith(("{", "[")) else text)

    def close(self):
        self.p.stdin.close()
        return self.p.wait(60)


def mcp_checks(T: Checks, tmp: Path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("PCSX2_AGENT_")}
    env.update(PCSX2_AGENT_SCRATCH=str(tmp / "mcp-scratch"), PCSX2_AGENT_LOCK=str(tmp / "mcp.lock"),
               PCSX2_SESSIONS_REGISTRY=str(tmp / "mcp-registry"), TMPDIR=str(tmp))
    m = MCP(env)
    try:
        init = m.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                    "clientInfo": {"name": "test_offline", "version": "0"}})["result"]
        T.ok("initialize: server info and instructions", init["serverInfo"]["name"] == "pcsx2-agentdebug"
             and "profile" in init["instructions"].lower(), init["serverInfo"])
        listed = m.rpc("tools/list")["result"]
        tools = [t["name"] for t in listed["tools"]]
        # The list is in an agent's context all the time: its size is a budget
        # (37,812 characters before the 0.7.0 description pass).
        size = len(json.dumps(listed))
        T.metric("mcp_tool_list_chars", size)
        T.ok("the tool list stays within its size budget (34,000 characters)", size <= 34000, size)
        no_inst = {"pcsx2_launch", "pcsx2_attach", "pcsx2_instances", "pcsx2_sessions", "pcsx2_help"}
        vague = [t["name"] for t in listed["tools"]
                 if not (40 <= len(t["description"]) <= 1300)
                 or ("instance" in t["inputSchema"]["properties"]) == (t["name"] in no_inst)
                 or (t["name"] not in no_inst and "instance" not in t["description"].lower()
                     and "no emulator" not in t["description"].lower())]
        T.ok("every description is short, and says whether the tool needs an instance", not vague, vague)
        T.ok("no schema repeats the instance parameter's description or additionalProperties",
             all("description" not in t["inputSchema"]["properties"].get("instance", {})
                 and "additionalProperties" not in t["inputSchema"] for t in listed["tools"]))
        doc = (AGENT / "docs/MCP_TOOLS.md").read_text()
        documented = re.findall(r"^## `([a-z0-9_]+)`", doc, re.M)
        dumped = subprocess.run([sys.executable, str(SERVER), "--dump-tools-md"], capture_output=True, text=True).stdout
        T.ok(f"tools/list: {len(tools)} tools, all named pcsx2_*, no duplicates",
             len(tools) == len(set(tools)) and all(t.startswith("pcsx2_") for t in tools), len(tools))
        T.ok("docs/MCP_TOOLS.md lists exactly the served tools, in order", documented == tools,
             {"only_served": sorted(set(tools) - set(documented)), "only_documented": sorted(set(documented) - set(tools))})
        T.ok("docs/MCP_TOOLS.md is the current --dump-tools-md output", doc == dumped)
        T.metric("mcp_tools", len(tools))
        res = [r["uri"] for r in m.rpc("resources/list")["result"]["resources"]]
        err, topics = m.tool("pcsx2_help", topic="?")
        T.ok("every help topic is served as a resource (the doc file exists)",
             not err and sorted(res) == sorted(f"pcsx2://docs/{t}" for t in topics["topics"]),
             sorted(set(f"pcsx2://docs/{t}" for t in topics["topics"]) - set(res)))
        err, h = m.tool("pcsx2_help", topic="profiles")
        T.ok("pcsx2_help profiles", not err and "pcsx2-agent-profile/1" in h.get("text", ""), str(h)[:120])
        # A save state's version, read from the file alone (0.7.0).
        import struct
        import zipfile
        from pcsx2dbg import states
        good = tmp / "made-up.p2s"
        with zipfile.ZipFile(good, "w") as z:
            z.writestr("PCSX2 Savestate Version.id", struct.pack("<I", 0x9A5D0000) + b"Unknown".ljust(32, b"\0"))
            z.writestr("AgentDebugExact.bin", b"\0" * 16)
            z.writestr("eeMemory.bin", b"\0" * 64, zipfile.ZIP_DEFLATED)
        info = states.state_info(good)
        T.ok("state_info reads a save state's version from the file, without an emulator",
             info["save_version"] == "0x9a5d0000" and info["exact"] and not info["screenshot"]
             and info["entries"]["eeMemory.bin"] == 64, info)
        T.ok("loads_in: the same version loads, another does not and says what to do, an old engine is unknown",
             states.loads_in(info, {"emulator": {"save_version": "0x9a5d0000"}})["loads_here"] is True
             and states.loads_in(info, {"emulator": {"save_version": "0x9a510000"}})["loads_here"] is False
             and "make the state again" in states.loads_in(info, {"emulator": {"save_version": "0x9a510000"}})["why"]
             and states.loads_in(info, {"emulator": {"save_version": 0}})["loads_here"] is None)
        T.ok("state_info: a state without the internal-structures entry has no game, and says why",
             info["game"] is None and "Internal Structures" in info["game_why"]
             and states.same_game(info, {"game": {"kind": "disc", "serial": "SLUS-00000", "crc": "0x12345678"}})["same_game"] is None,
             info.get("game_why"))

        def made_up(name, elf, crc, executed=True, method=zipfile.ZIP_DEFLATED):
            body = (b"BIOS".ljust(32, b"\0") + struct.pack("<I", 0xB105) + b"Made-up BIOS v0".ljust(256, b"\0")
                    + struct.pack("<II", crc, len(elf)) + elf + bytes([executed]) + b"cpuRegs".ljust(32, b"\0") + bytes(64))
            with zipfile.ZipFile(tmp / name, "w") as z:
                z.writestr("PCSX2 Savestate Version.id", struct.pack("<I", 0x9A5D0000) + b"Unknown".ljust(32, b"\0"))
                z.writestr("PCSX2 Internal Structures.dat", body, method)
            return states.state_info(tmp / name)

        disc = made_up("disc.p2s", b"cdrom0:\\SLUS_000.00;1", 0x12345678)
        host = made_up("host.p2s", b"host:/some/private/folder/tp.elf", 0xA342189B, method=zipfile.ZIP_STORED)
        early = made_up("early.p2s", b"cdrom0:\\SLUS_000.00;1", 0x12345678, executed=False)
        run = lambda **g: {"game": {"kind": "disc", "serial": "SLUS-00000", "crc": "0x12345678", "current_crc": "0x12345678", **g}}  # noqa: E731
        T.ok("state_info reads the game from the file: the executable's crc, its name on the disc and the serial it "
             "spells; of a host file only the name; the BIOS description",
             disc["game"] == {"crc": "0x12345678", "elf": "cdrom0:\\SLUS_000.00;1", "serial": "SLUS-00000",
                              "elf_executed": True, "bios": "Made-up BIOS v0"}
             and host["game"]["elf"] == "tp.elf" and host["game"]["serial"] is None and "folder" not in json.dumps(host["game"]),
             [disc["game"], host["game"]])
        other = states.same_game(disc, run(serial="SLES-11111", crc="0x0badf00d", current_crc="0x0badf00d"))
        T.ok("same_game: equal crc = the same game; equal serial with another crc = the same, with a note; another "
             "game = false and what to do; a BIOS instance or a state saved before the executable ran = not compared",
             states.same_game(disc, run())["same_game"] is True
             and states.same_game(disc, run(crc="0x99999999", current_crc="0x99999999"))["why"].startswith("same serial")
             and other["same_game"] is False and "SLUS-00000" in other["why"] and "pcsx2_launch {iso, statefile}" in other["why"]
             and states.same_game(disc, {"game": {"kind": "bios", "crc": "0x00000000"}})["same_game"] is None
             and states.same_game(early, run(serial="SLES-11111", crc="0x0badf00d"))["same_game"] is None
             and states.same_game(host, {"game": {"kind": "elf", "serial": "tp", "crc": "0xa342189b", "current_crc": "0x00000000"}})["same_game"] is True,
             other)
        bad = tmp / "not-a-state.p2s"
        bad.write_bytes(b"this is not an archive")
        refused = 0
        for path in (bad, tmp / "absent.p2s"):
            try:
                states.state_info(path)
            except states.StateFileError:
                refused += 1
        T.ok("state_info refuses a file that is not a save state, and a missing one", refused == 2, refused)
        err, r = m.tool("pcsx2_state", action="info", path=str(good))
        T.ok("pcsx2_state info works without an instance and says how to compare",
             not err and r["save_version"] == "0x9a5d0000" and r["loads_here"] is None and r["entries"] == 3, r)
        err, r = m.tool("pcsx2_state", action="info", path=str(tmp / "disc.p2s"))
        T.ok("pcsx2_state info names the state's game", not err and r["game"]["serial"] == "SLUS-00000"
             and r["game"]["crc"] == "0x12345678", r)
        err, r = m.tool("pcsx2_profile", action="show")
        T.ok("pcsx2_profile show without a profile", not err and r.get("profile") is None, r)
        err, r = m.tool("pcsx2_profile", action="load", path=str(AGENT / "profiles/example.json"))
        T.ok("pcsx2_profile load without an instance: validated, not applied",
             not err and r["loaded"]["serial"] == "SLUS-00000" and r["applied"] is None, r)
        err, r = m.tool("pcsx2_profile", action="load", path=str(tmp / "missing.json"))
        T.ok("pcsx2_profile load of a missing file: a clear error", err and "cannot read the profile" in str(r), r)
        err, r = m.tool("pcsx2_state_info")
        T.ok("a tool that needs an instance says so", err and "pcsx2_launch" in str(r), r)
        err, r = m.tool("pcsx2_launch", bios_only=True, app=str(tmp / "fake-emulator"))
        T.ok("pcsx2_launch without a BIOS folder: refused with the variable's name",
             err and "PCSX2_AGENT_BIOS_DIR" in str(r), r)
        err, r = m.tool("pcsx2_sessions")
        T.ok("pcsx2_sessions lists (no emulator needed)", not err and "sessions" in r, str(r)[:200])
        # Many ended sessions in an isolated registry: the listing stays parseable and bounded.
        base = tmp / "mcp-scratch"

        def ended(r):
            return sum(1 for x in r.get("sessions", []) if x.get("ended"))
        was = os.environ.get("PCSX2_SESSIONS_REGISTRY")
        os.environ["PCSX2_SESSIONS_REGISTRY"] = env["PCSX2_SESSIONS_REGISTRY"]  # never the machine's registry
        try:
            for i in range(40):
                rec = owner_sessions.SessionRecord.create(base, f"old{i:02d}", None,
                                                          {"pid": 1, "label": "agent"}, "0" * 64, None)
                rec.data["closed"] = "close"
                rec.data["created"] = 1000 + i
                rec.save()
        finally:
            if was is None:
                os.environ.pop("PCSX2_SESSIONS_REGISTRY", None)
            else:
                os.environ["PCSX2_SESSIONS_REGISTRY"] = was
        err, r = m.tool("pcsx2_sessions")
        T.ok("pcsx2_sessions with 40 ended sessions: parseable, newest 10 shown, the rest counted",
             not err and ended(r) == 10 and len(r["sessions"]) == 11 and r["ended_omitted"] == 30 and "all:true" in r["hint"]
             and any(x["session_id"] == "old39" for x in r["sessions"]) and "truncated" not in r,
             (len(r.get("sessions", [])), {k: v for k, v in r.items() if k != "sessions"}))
        err, r = m.tool("pcsx2_sessions", limit=3)
        T.ok("pcsx2_sessions limit:3", not err and ended(r) == 3 and r["ended_omitted"] == 37,
             {k: v for k, v in r.items() if k != "sessions"})
        err, r = m.tool("pcsx2_sessions", all=True)
        T.ok("pcsx2_sessions all:true lists every session", not err and ended(r) == 40
             and "ended_omitted" not in r, {k: v for k, v in r.items() if k != "sessions"})
    finally:
        code = m.close()
    T.ok("the server exits cleanly when stdin closes", code == 0, code)
    T.ok("the failed launch left no lock", not (tmp / "mcp.lock").exists())


class FakeDebugServer:
    """The few replies an ATTACHED instance needs, on a real TCP port in this
    process: `hello` (with the write root this instance reports) and
    `symbols_load`.  Everything else is an error reply."""

    def __init__(self, root: str, version: str, game: dict | None = None):
        self.root, self.version, self.requests, self.game = root, version, [], game
        self.srv = socket.socket()
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(4)
        self.port = self.srv.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                conn, _ = self.srv.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        buf = b""
        with conn:
            while True:
                try:
                    chunk = conn.recv(65536)
                except OSError:
                    return
                if not chunk:
                    return
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    req = json.loads(line)
                    self.requests.append(req)
                    if req.get("cmd") == "hello":
                        rep = {"ok": True, "server": "pcsx2-agentdebug", "server_version": self.version, "protocol": 2,
                               "emulator": {}, "instance": {"pid": os.getpid(), "port": self.port, "root": self.root},
                               "vm": True, "commands": ["hello", "symbols_load", "set_tick_pc"]}
                        if self.game is not None:
                            rep["game"] = self.game
                    elif req.get("cmd") == "symbols_load":
                        rep = {"ok": True, "tag": req.get("tag"), "count": 2}
                    elif req.get("cmd") == "set_tick_pc":
                        rep = {"ok": True, "tick_pc": req.get("pc"), "tick": 0}
                    else:
                        rep = {"ok": False, "error": f"Unknown command: {req.get('cmd')}"}
                    conn.sendall(json.dumps(rep).encode() + b"\n")

    def close(self):
        self.srv.close()


def write_table(path: Path, rows: int = 5):
    """A watch table with one 4-byte span (agent/docs/FORMATS.md, section 2)."""
    row_size = 24 + 4
    head = bytearray(256)
    head[0:8] = b"PXTBL001"
    struct.pack_into("<IIIIII", head, 8, 1, row_size, 1, 0, 0, 1)
    body = b"".join(struct.pack("<IIIIQ", i, 100 + i, 50 + i, 0, 1000 * i) + struct.pack("<I", 7 * i) for i in range(rows))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(head) + body)
    Path(str(path) + ".json").write_text(json.dumps({"spans": [{"name": "value", "offset": 24, "len": 4}]}))


def write_tap(path: Path, vsyncs: int = 6, per: int = 800):
    """An audio tap: 48 kHz s16 stereo WAV + .marks; vsyncs 0..1 silent, then a tone."""
    pcm = bytearray()
    for v in range(vsyncs):
        for i in range(per):
            x = 0 if v < 2 else (3000 if (i // 24) % 2 else -3000)
            pcm += struct.pack("<hh", x, x // 2)
    head = (b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 2, 48000, 192000, 4, 16)
            + b"data" + struct.pack("<I", len(pcm)))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(head + bytes(pcm))
    marks = bytearray(32)
    for v in range(vsyncs):
        marks += struct.pack("<IIQQQ", 500 + v, 40 + v, 0, 0, v * per)
    Path(str(path) + ".marks").write_bytes(bytes(marks))


def attached_checks(T: Checks, tmp: Path):
    """The bridge's own file tools on an attached instance, and without one."""
    root = tmp / "attached-root"
    write_table(root / "tables/t.tbl")
    write_tap(root / "audio/tap.wav")
    (tmp / "syms.txt").write_text("alpha = 0x00100000;\nbeta = 0x00100040;\n")
    other_game = {"running": True, "has_disc": True, "serial": "SLUS-99999", "crc": "0x0badf00d", "title": "another"}
    with_root, no_root = FakeDebugServer(str(root), pcsx2dbg.__version__, other_game), FakeDebugServer("", "0.5.0")
    example = str(AGENT / "profiles/example.json")       # serial SLUS-00000
    env = {k: v for k, v in os.environ.items() if not k.startswith("PCSX2_AGENT_")}
    env.update(PCSX2_AGENT_SCRATCH=str(tmp / "mcp-scratch2"), PCSX2_AGENT_LOCK=str(tmp / "mcp2.lock"))
    m = MCP(env)
    try:
        m.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}})
        # ---- no instance at all
        err, r = m.tool("pcsx2_table", action="read", path="tables/t.tbl")
        T.ok("no instance: a relative table path is refused with what to pass (not a TypeError)",
             err and "absolute" in str(r) and "TypeError" not in str(r), r)
        err, r = m.tool("pcsx2_audio", action="analyze", path="audio/tap.wav")
        T.ok("no instance: a relative audio path is refused with what to pass (not a TypeError)",
             err and "absolute" in str(r) and "TypeError" not in str(r), r)
        err, r = m.tool("pcsx2_table", action="read", path=str(root / "tables/t.tbl"))
        T.ok("no instance: an absolute table path reads", not err and r["rows_total"] == 5, r)
        err, r = m.tool("pcsx2_symbols", action="build", sources=[str(tmp / "syms.txt")], out=str(tmp / "built.sym"))
        T.ok("no instance: pcsx2_symbols build writes the file and says it was NOT loaded",
             not err and r["count"] == 2 and r["loaded"] is None and "NOT loaded" in r.get("note", ""), r)
        # ---- an attached instance that reports its write root
        err, r = m.tool("pcsx2_attach", port=with_root.port, name="att")
        T.ok("pcsx2_attach reports the version pair", not err and r["versions"]["same"] and r["versions"]["compatible"], r)
        err, r = m.tool("pcsx2_table", action="read", path="tables/t.tbl", max=2)
        T.ok("attached: pcsx2_table read resolves a relative path against the instance's own root",
             not err and r["rows_total"] == 5 and len(r["rows"]) == 2 and r["rows"][1]["value"] == "07000000", r)
        err, r = m.tool("pcsx2_table", action="columns", path="tables/t.tbl")
        T.ok("attached: pcsx2_table columns with a relative path",
             not err and r["rows"] == 5 and (root / "tables/t.tbl.columns/value.bin").stat().st_size == 20, r)
        err, r = m.tool("pcsx2_audio", action="analyze", path="audio/tap.wav", start=1, max=3)
        csv_path = root / "audio/tap.wav.vsync.csv"
        lines = csv_path.read_text().splitlines() if csv_path.exists() else []
        T.ok("attached: pcsx2_audio analyze with a relative path: the summary",
             not err and r["vsyncs"] == 6 and r["silent_vsyncs"] == 2 and r["first_sound_vsync"] == 502
             and r["last_sound_vsync"] == 505 and r["onsets_vsync"] == [502] and r["peak"] == 3000, r)
        T.ok("pcsx2_audio analyze writes one CSV row per vsync and returns the rows asked for",
             not err and r["per_vsync"]["rows"] == 6 and lines[0] == "vsync,tick,start,samples,rms_l,rms_r,peak"
             and lines[1] == "500,40,0,800,0.0,0.0,0" and lines[3] == "502,42,1600,800,3000.0,1500.0,3000"
             and [x["vsync"] for x in r["rows"]] == [501, 502, 503], (r, lines[:4]))
        err, r = m.tool("pcsx2_symbols", action="build", sources=[str(tmp / "syms.txt")], tag="t")
        T.ok("attached: pcsx2_symbols build loads the set into the instance",
             not err and r["loaded"] == {"ok": True, "tag": "t", "count": 2} and "note" not in r
             and Path(r["path"]) == root / "symbols/t.sym"
             and any(q.get("cmd") == "symbols_load" for q in with_root.requests), r)
        # ---- the profile is checked against the game that runs
        err, r = m.tool("pcsx2_profile", action="load", path=example)
        T.ok("pcsx2_profile load on an instance that runs another game: refused, naming both serials and the override",
             err and "SLUS-00000" in str(r) and "SLUS-99999" in str(r) and "allow_profile_mismatch" in str(r)
             and not any(q.get("cmd") == "set_tick_pc" for q in with_root.requests), r)
        err, r = m.tool("pcsx2_profile", action="show")
        T.ok("the refused profile is not kept as the loaded profile", not err and r.get("profile") is None, r)
        err, r = m.tool("pcsx2_profile", action="load", path=example, allow_profile_mismatch=True, symbols=False)
        T.ok("allow_profile_mismatch applies it and says so",
             not err and r["applied"]["game"]["match"] is False and "warning" in r["applied"]["game"]
             and any(q.get("cmd") == "set_tick_pc" for q in with_root.requests), r)
        err, r = m.tool("pcsx2_profile", action="check")
        T.ok("pcsx2_profile check reports the comparison", not err and r["checked"] and r["match"] is False
             and r["running"]["serial"] == "SLUS-99999", r)
        # ---- an attached instance without a write root, and an older engine
        err, r = m.tool("pcsx2_attach", port=no_root.port, name="bare")
        T.ok("pcsx2_attach to an older engine: compatible, with a note that says what is missing",
             not err and r["versions"]["compatible"] and not r["versions"]["same"] and "older" in r["versions"]["note"], r)
        err, r = m.tool("pcsx2_profile", action="check")
        T.ok("an engine that does not report the game: the profile check says it could not check",
             not err and r["checked"] is False and r["match"] is None and "0.6.0" in r["why"], r)
        err, r = m.tool("pcsx2_table", action="read", path="tables/t.tbl")
        T.ok("attached without a write root: a relative path is refused with the reason",
             err and "reports no write root" in str(r) and "absolute" in str(r), r)
        err, r = m.tool("pcsx2_audio", action="analyze", path=str(root / "audio/tap.wav"), per_vsync=False)
        T.ok("attached without a write root: absolute paths work", not err and r["vsyncs"] == 6 and "per_vsync" not in r, r)
    finally:
        code = m.close()
        with_root.close()
        no_root.close()
    T.ok("the server exits cleanly after attached-instance calls", code == 0, code)


def timing_checks(T: Checks, tmp: Path):
    """0.8.0: what a recording says about its timing, and how a replay selects it
    (no emulator: files written here, and a stand-in for the client)."""
    import struct
    from pcsx2dbg import inputs as input_logs
    from pcsx2dbg.profile import Profile, ProfileError

    def write_log(name: str, timing: bytes) -> Path:
        path = tmp / name
        rec = struct.pack("<IIHBBBBBB", 100, 7, 0x4000, 0x7f, 0x7f, 0x7f, 0x7f, 0, 1).ljust(28, b"\0") + struct.pack("<I", 0xFFFFFFFF)
        path.write_bytes(rec)
        head = (b"PXPADS01" + struct.pack("<IIII", 1, 64, 80, 8) + timing).ljust(64, b"\0")
        ports = struct.pack("<IIIBB", 100, 7, 0xFFFFFFFF, 1, 0).ljust(16, b"\0") + struct.pack("<HBBBBBB", 0x4000, 0x7f, 0x7f, 0x7f, 0x7f, 1, 1)
        Path(str(path) + ".ports").write_bytes(head + ports.ljust(80, b"\0"))
        return path

    new = input_logs.read_log(write_log("new.inputs", struct.pack("<IIIIIIQ", 3, (0 << 16) | (8 << 8) | 0, 0x00100000, 0, 1, 0, 0x1234)))
    old = input_logs.read_log(write_log("old.inputs", b""))
    T.ok("input log header: timing model, engine, tick PC and stop-probe set are read (0.8.0)",
         new.timing == {"timing_model": 3, "engine": "0.8.0", "tick_pc": 0x00100000, "tick_cpu": "ee", "stop_probes": 1,
                        "stop_probes_hash": "0x0000000000001234"} and new.timing_model == 3, new.timing)
    T.ok("a log written before 0.8.0 has no timing and counts as model 2 (split probe blocks)",
         old.timing is None and old.timing_model == 2 and old.records == new.records)

    class Stand:
        """Answers hello / jit_reset / state like an engine with the given emulator keys."""
        def __init__(self, **emu):
            self.emu, self.calls = emu, []

        def call(self, cmd, **kw):
            self.calls.append((cmd, kw))
            if cmd == "hello":
                return {"server_version": "0.8.0", "emulator": dict(self.emu)}
            if cmd == "jit_reset":
                self.emu["probe_blocks"] = kw["probe_blocks"]
                return {"probe_blocks": kw["probe_blocks"], "changed": True}
            raise AssertionError(cmd)

    st = Stand(canonical_blocks=True, probe_blocks="whole", timing_model=3)
    r = input_logs.select_timing(st, 2)
    T.ok("select_timing: a model-2 recording switches a whole-blocks instance to split",
         r == {"model": 2, "probe_blocks": "split", "changed": True} and ("jit_reset", {"cpu": "ee", "probe_blocks": "split"}) in st.calls, r)
    r = input_logs.select_timing(st, 2)
    T.ok("select_timing: nothing to do when the instance already has the recording's shape",
         r["changed"] is False and "warning" not in r and sum(c[0] == "jit_reset" for c in st.calls) == 1, r)
    r = input_logs.select_timing(Stand(canonical_blocks=True), 3)
    T.ok("select_timing: an engine before 0.8.0 cannot make whole blocks: a warning, no call",
         r["changed"] is False and "warning" in r, r)
    r = input_logs.select_timing(Stand(canonical_blocks=True, probe_blocks="whole"), 1)
    T.ok("select_timing: upstream blocks against canonical ones is a warning (a launch option)",
         r["changed"] is False and "upstream" in r.get("warning", ""), r)

    base = {"schema": "pcsx2-agent-profile/1", "tick": {"pc": "0x00100000"}}
    T.ok("profile timing.probe_blocks is read; absent means the engine's default",
         Profile({**base, "timing": {"probe_blocks": "split"}}).probe_blocks == "split" and Profile(base).probe_blocks is None)
    try:
        Profile({**base, "timing": {"probe_blocks": "half"}})
        T.ok("profile timing.probe_blocks: another value is refused", False)
    except ProfileError as e:
        T.ok("profile timing.probe_blocks: another value is refused", "probe_blocks" in str(e), str(e))
    wrong = []
    for bad in ([], "split", 3, False):
        try:
            Profile({**base, "timing": bad})
        except ProfileError as e:
            wrong.append("timing: an object" in str(e))
    T.ok("profile timing of the wrong type (a list, a string, a number, false) is refused, naming the key; null is absent",
         wrong == [True] * 4 and Profile({**base, "timing": None}).probe_blocks is None, wrong)
    ex = Profile.load(AGENT / "profiles/example.json")
    T.ok("the example profile shows crc and timing, and loads", ex.crc == 0x12345678 and ex.probe_blocks == "whole", ex.summary())


def discover_checks(T: Checks, tmp: Path):
    """profile discover without an emulator: everything that is a pure function of evidence."""
    import struct
    from pcsx2dbg import discover as D
    base = D.RAM_LO
    # A page of code: main with `top: jal f; nop; j top; nop`, a `while` loop whose
    # test is at the bottom, a do-while, and f ending in `jr ra`.
    words = [0] * 1024

    def put(addr, w):
        words[(addr - base) // 4] = w

    def br(op, rs, rt, at, to):
        return (op << 26) | (rs << 21) | (rt << 16) | (((to - at - 4) >> 2) & 0xFFFF)

    put(base + 0x10, (3 << 26) | ((base + 0x200) >> 2))            # top: jal f
    put(base + 0x18, (2 << 26) | ((base + 0x10) >> 2))             # j top (unconditional back edge)
    put(base + 0x40, br(5, 4, 0, base + 0x40, base + 0x30))        # bne a0, zero, 0x30 (conditional back edge)
    put(base + 0x60, br(4, 0, 0, base + 0x60, base + 0x50))        # beq zero, zero, 0x50 (`b`: unconditional)
    put(base + 0x70, br(4, 4, 5, base + 0x70, base + 0x90))        # a forward branch: not a loop head
    put(base + 0x204, 0x03E00008)                                  # f: ... jr ra
    ram = struct.pack("<1024I", *words) + bytes(3 * 4096) + struct.pack("<1024I", *([0x0C000000 | ((base + 0x200) >> 2)] * 1024))
    sc = D.scan_code(ram, base)
    T.ok("discover scan: loop heads with their back edges (conditional or not), function entries, code pages only",
         sc["heads"] == {base + 0x10: [(base + 0x18, False)], base + 0x30: [(base + 0x40, True)],
                         base + 0x50: [(base + 0x60, False)]}
         and sc["entries"] == {base + 0x200} and sc["code_pages"] == 1 and sc["ranges"] == [[f"0x{base:08x}", f"0x{base + 4096:08x}"]],
         {k: sc[k] for k in ("heads", "entries", "code_pages", "ranges")})
    T.ok("discover scan wide: every page that is not empty counts as code", D.scan_code(ram, base, wide=True)["code_pages"] == 2)
    # Groups: 30 PCs once per frame at 30 fps (30 and 60 hits in 60 and 120 vsyncs), 5 once per vsync, a hot one.
    h1 = {0x1000 + 4 * i: 30 for i in range(30)} | {0x2000 + 4 * i: 60 for i in range(5)} | {0x3000: 5000, 0x3004: 31}
    h2 = {0x1000 + 4 * i: 60 for i in range(30)} | {0x2000 + 4 * i: 120 for i in range(5)} | {0x3000: 9000, 0x3004: 59}
    g = D.frame_groups(h1, h2, 60, 120)
    T.ok("discover groups: the largest group of equally frequent code first, within one hit, whatever the frame rate",
         [(x["hits"], x["pcs"], x["per_vsync"]) for x in g] == [([30, 60], 31, 0.5), ([60, 120], 5, 1.0)], g)
    T.ok("discover groups: nothing at a steady rate gives no group", D.frame_groups({1: 5000}, {1: 9000}, 60, 120) == [])
    # Ranking: the loop that never leaves and has the most once-per-frame code under it wins.
    mk = lambda pc, **kw: {"pc": pc, "kind": "loop", "group": 0, "sp_constant": True, "hits_detail": 24, "back_taken": 24,  # noqa: E731
                           "entered_by_back_edge": True, "never_left": True, "left": 0, **kw}
    cands = [mk(0x100, stack_mates=40, sp=0x1F00000), mk(0x200, stack_mates=170, sp=0x1FFF000),
             mk(0x300, stack_mates=400, sp=0x1FFF000, never_left=False, left=24),
             {"pc": 0x400, "kind": "function", "group": 0, "sp_constant": True, "stack_mates": 175, "sp": 0x1FFF000}]
    r = D.rank_tick_candidates(cands)
    T.ok("discover ranking: a never-leaving loop over a one-pass `while`, more code underneath over less, a "
         "function entry last; every candidate says why",
         [x["pc"] for x in r] == [0x200, 0x100, 0x300, 0x400] and all(x["why"] for x in r)
         and "never left" in r[0]["why"][1] and "left again 24 times" in r[2]["why"][1], [(x["pc"], x["score"]) for x in r])
    x = [1]
    for _ in range(6):
        x.append((x[-1] * 1664525 + 1013904223) & 0xFFFFFFFF)
    T.ok("discover lcg: the multiplier and increment are solved from consecutive values or (old, new) writes; a "
         "counter, noise and too few values are not a generator",
         D.lcg_fit(x) == (1664525, 1013904223) and D.lcg_fit_pairs(list(zip(x, x[1:]))) == (1664525, 1013904223)
         and D.lcg_fit([5, 6, 7, 8, 9]) is None and D.lcg_fit([3, 99, 7, 1234, 5]) is None and D.lcg_fit(x[:3]) is None)
    role = lambda p, r: D._role({"clean": True, "press": [bool(int(c)) for c in p], "release": [bool(int(c)) for c in r]})  # noqa: E731
    T.ok("discover pad roles: held (with its latency), pressed edge, released edge, and noise is none",
         role("01111111", "10000000") == ("held", 2) and role("00111111", "11000000") == ("held", 3)
         and role("01000000", "00000000") == ("pressed", 2) and role("00000000", "01000000") == ("released", 2)
         and role("01011010", "00000000") is None and role("01111111", "11111111") is None
         and role("00000000", "00000000") is None)
    # Counters: exact over every tick or rejected; the kind by counting where a run lagged, else by the writer.
    run = lambda vals, dv, state="current": D.counter_run(vals, dv, state)  # noqa: E731
    even = run(list(range(100, 141)), [1] * 40)
    lag = [1, 2] * 20
    vs_vals = [500]
    for v in lag:
        vs_vals.append(vs_vals[-1] + v)
    mkc = lambda addr, runs, **kw: {"addr": addr, "value": 1000, "runs": runs, **kw}  # noqa: E731
    decoy = list(range(40))
    decoy[20:] = [v - 1 for v in decoy[20:]]
    rows = [mkc(0x10, [even], stack="main", writes_per_tick=1, depth_below_loop=16),
            mkc(0x14, [even], stack="main", writes_per_tick=1, depth_below_loop=0),
            mkc(0x20, [even], stack="kernel", writes_per_tick=1),
            mkc(0x30, [even], stack="other", writes_per_tick=1),
            mkc(0x34, [even], stack=None),
            mkc(0x40, [run(decoy, [1] * 39)], stack="main", writes_per_tick=1),
            mkc(0x44, [even], stack="main", writes_per_tick=1, free_run={"ticks": 37, "vsyncs": 37, "step": 36})]
    lp, vc, rj, note = D.classify_counters(rows)
    T.ok("discover counters, every tick one vsync: the main loop's stack makes a loop counter (the one written "
         "closest to the loop first), the kernel's a vsync counter, another thread's or no writer both at confidence "
         "low; a word that missed one tick of 39, or the free run by one, is rejected with the count",
         [(r["addr"], r["confidence"]) for r in lp] == [(0x14, "high"), (0x10, "high"), (0x30, "low"), (0x34, "low")]
         and [(r["addr"], r["confidence"]) for r in vc] == [(0x20, "high"), (0x30, "low"), (0x34, "low")]
         and [r["addr"] for r in rj] == [0x40, 0x44] and "+1 on 38 of 39 ticks" in rj[0]["why"]
         and "+36 over a free run of 37 ticks" in rj[1]["why"] and "count alike" in note
         and all(r.get("either") for r in lp[2:]) and "+1 on 40 of 40 ticks" in lp[0]["why"][0], [lp, vc, rj, note])
    rows = [mkc(0x10, [even, run(list(range(7, 48)), lag, "loading.p2s")], stack="other", writes_per_tick=1),
            mkc(0x20, [even, run(vs_vals, lag, "loading.p2s")], stack="other", writes_per_tick=1),
            mkc(0x30, [even, run([5] * 41, lag, "loading.p2s")], stack="main", writes_per_tick=1)]
    lp, vc, rj, note = D.classify_counters(rows)
    T.ok("discover counters, a state that lags: counting decides (the writer's stack no longer matters), and a word "
         "that stands still there is rejected",
         [(r["addr"], r["counts"], r["confidence"]) for r in lp] == [(0x10, "ticks", "high")]
         and [(r["addr"], r["counts"], r["confidence"]) for r in vc] == [(0x20, "vsyncs", "high")]
         and [r["addr"] for r in rj] == [0x30] and "loading.p2s" in rj[0]["why"] and note is None, [lp, vc, rj])
    # The pad chain: prediction, links, the word to name.
    A, B = 0x0100, 0x0200
    sched = D.pad_schedule([A, B])
    pw = lambda role, lat, forms=(1, 2), pulse=(1, 1): {"role": role, "latency_ticks": [lat, lat], "forms": list(forms),  # noqa: E731
                                                        "pulse": list(pulse)}
    T.ok("discover pad prediction: a held word shows the pad of latency - 1 ticks earlier, an edge word the tick a "
         "button went down or up; the schedule presses on odd and even ticks and overlaps",
         sched == [A, A, A, A | B, A | B, B, B]
         and D.predict_pad_word(pw("held", 1), [A, B], sched, 9) == [1, 1, 1, 3, 3, 2, 2, 0, 0]
         and D.predict_pad_word(pw("held", 3), [A, B], sched, 11) == [0, 0, 1, 1, 1, 3, 3, 2, 2, 0, 0]
         and D.predict_pad_word(pw("pressed", 2), [A, B], sched, 9) == [0, 1, 0, 0, 2, 0, 0, 0, 0]
         and D.predict_pad_word(pw("pressed", 1, pulse=(2, 2)), [A, B], sched, 9) == [1, 1, 0, 2, 2, 0, 0, 0, 0]
         and D.predict_pad_word(pw("released", 1), [A, B], sched, 9) == [0, 0, 0, 0, 0, 1, 0, 2, 0])
    mkw = lambda addr, kind, lat, **kw: {"addr_int": addr, "addr": hex(addr), "kind": kind, "latency_ticks": [lat, lat],  # noqa: E731
                                         "role": "held" if kind != "edge" else "pressed", "form": "byteswapped",
                                         "verified": True, **kw}
    words = [mkw(0x100, "raw", 2, form="direct"), mkw(0x104, "raw", 3, form="direct", verified=False),
             mkw(0x200, "game", 3), mkw(0x202, "game", 4), mkw(0x210, "edge", 3)]
    best, conf, note = D.choose_pad_word(words)
    T.ok("discover pad chain: links by latency with their raw, game and edge words; the word to name is the first "
         "held word in the game's own form, not the raw one that shows a button earlier and not its later copy",
         D.pad_chain(words) == [{"link": 1, "latency_ticks": 2, "raw_words": 1, "game_words": 0, "edge_words": 0},
                                {"link": 2, "latency_ticks": 3, "raw_words": 1, "game_words": 1, "edge_words": 1},
                                {"link": 3, "latency_ticks": 4, "raw_words": 0, "game_words": 1, "edge_words": 0}]
         and best["addr_int"] == 0x200 and conf == "high" and note is None, [best, conf, note])
    raw_only = [w for w in words if w["kind"] != "game"]
    best, conf, note = D.choose_pad_word(raw_only)
    b2, c2, n2 = D.choose_pad_word([dict(words[2], verified=False), words[3]])
    T.ok("discover pad chain: with raw words only the proposal is a raw word at confidence medium and says it is not "
         "the game's own (the edge words tell when the game looks); a game word that failed the second run is not "
         "preferred; edge words alone give no proposal",
         best["addr_int"] == 0x100 and conf == "medium" and "NOT the word the game's logic reads" in note
         and "after 3 tick(s)" in note and b2["addr_int"] == 0x202 and c2 == "high"
         and D.choose_pad_word([words[4]]) == (None, "low", None), [best, conf, note])
    T.ok("discover pad: neutral means no button and centred sticks",
         D.pad_is_neutral({"buttons": "0x00000000", "lx": 127, "ly": 128, "rx": 127, "ry": 127}) and D.pad_is_neutral(None)
         and not D.pad_is_neutral({"buttons": "0x00000000", "lx": 127, "ly": 0, "rx": 127, "ry": 127})
         and not D.pad_is_neutral({"buttons": "0x00004000", "lx": 127, "ly": 127, "rx": 127, "ry": 127}))
    T.ok("discover buttons: names and one-bit masks; anything else says what is allowed",
         D.button_mask("L2") == 0x0100 and D.button_mask("0x4000") == 0x4000 and D.button_mask(8) == 8
         and _raises(lambda: D.button_mask("fire"), D.DiscoverError, "one-bit libpad mask")
         and _raises(lambda: D.button_mask(0x4100), D.DiscoverError, "one-bit libpad mask"))
    ev = {"version": "9.9.9", "game": {"kind": "disc", "serial": "SLUS-00000", "crc": "0x12345678"},
          "tick": {"chosen": {"pc": "0x00100010", "confidence": "high"}},
          "memory": {"loop_counter": [{"addr": "0x00200000", "confidence": "high", "why": ["+1 on 64 of 64 ticks"]},
                                      {"addr": "0x00200040", "confidence": "low"}],
                     "vsync_counter": [], "exact_ticks": 64, "rejected_count": 3,
                     "rng": {"candidates": [{"addr": "0x00200020", "confidence": "low", "evidence": "e"}]}},
          "pad": {"found": True, "port": 0, "latency_ticks": 3, "confidence": "high", "link": 2, "link_kind": "game",
                  "first_shown_after_ticks": 2, "verified": True, "chain": [{"link": 1}, {"link": 2}],
                  "latency_note": "both are true, of different links",
                  "words": [{"addr": "0x00200010", "role": "held", "form": "byteswapped", "polarity": "active_high",
                             "kind": "game"}]}}
    d = D.build_draft(ev)
    (tmp / "draft.json").write_text(json.dumps(d))
    pr = Profile.load(tmp / "draft.json")
    T.ok("discover draft: a valid profile marked as a draft, with the game's serial and crc, only what was found, "
         "and the confidence of every value",
         pr.tick_pc == 0x00100010 and pr.serial == "SLUS-00000" and pr.crc == 0x12345678 and list(pr.memory) == ["loop_counter", "pad", "rng"]
         and pr.pad == {"port": 0, "latency_ticks": 3, "memory": "pad"} and pr.extra["draft"] is True
         and pr.extra["discover"]["confidence"] == {"tick.pc": "high", "memory.loop_counter": "high", "memory.pad": "high",
                                                    "pad.latency_ticks": "high", "memory.rng": "low"}
         and "DRAFT" in pr.name and pr.summary().get("draft") is True
         and "the game's own button word" in pr.memory["pad"]["note"] and "link 2 of 2" in pr.memory["pad"]["note"]
         and "after 2 tick(s)" in pr.memory["pad"]["note"] and "0 of them with the same confidence" in pr.memory["loop_counter"]["note"], d)
    T.ok("discover draft: no verified tick PC, no draft; an ELF booted directly gets the crc alone",
         D.build_draft({"tick": {"chosen": None}}) is None
         and "serial" not in D.build_draft({"game": {"kind": "elf", "serial": "tp", "crc": "0xa342189b"},
                                            "tick": {"chosen": {"pc": "0x0010008c", "confidence": "medium"}}}))
    sm = D.summarize(ev)
    T.ok("discover summary: the short form names each proposal or says it was not found",
         sm["tick"]["pc"] == "0x00100010" and sm["loop_counter"] == {"addr": "0x00200000", "confidence": "high", "candidates": 2,
                                                                   "with_that_confidence": 1, "why": ["+1 on 64 of 64 ticks"]}
         and sm["vsync_counter"]["found"] is False and "every one of 64 ticks" in sm["vsync_counter"]["note"]
         and "3 did so on some" in sm["vsync_counter"]["note"]
         and sm["pad"]["latency_ticks"] == 3 and sm["pad"]["link_kind"] == "game" and sm["pad"]["first_shown_after_ticks"] == 2
         and "both are true" in sm["pad"]["latency_note"] and sm["rng"]["addr"] == "0x00200020", sm)


def synth_take(dirpath: Path, name: str, n: int = 40, start_vsync: int = 0, start_tick: int = 0, shift_from: int | None = None,
               word_from: int | None = None, pads: dict | None = None, root: dict | None = None, ticks: bool = True,
               hash_from: int | None = None) -> None:
    """A take as the recorder writes it, n vsyncs long with one tick per vsync:
    cycle counts shifted from tick `shift_from`, the word `rng` changed from
    tick `word_from`, the root hash changed from vsync `hash_from`.  `pads`:
    {vsync offset: (port, buttons)} for the one-port input log."""
    from pcsx2dbg import recording as R
    d = dirpath / name
    d.mkdir(parents=True)
    held = (0, 0)
    log = b""
    for i in range(n):
        held = (pads or {}).get(i, held)
        log += struct.pack("<IIHBBBBBB", start_vsync + 1 + i, start_tick + i, held[1], 127, 127, 127, 127, held[0], 2)
        log += b"\0" * 12 + struct.pack("<I", 0xFFFFFFFF)
    (d / "inputs.bin").write_bytes(log)
    vs = R.VSYNC_MAGIC + struct.pack("<IIII", 1, R.VSYNC_HEADER, 32 + 16, 2)
    vs = vs.ljust(R.VSYNC_HEADER, b"\0")
    rows = b""
    for i in range(n):
        sh = 3 if shift_from is not None and i >= shift_from else 0
        hx = 1 if (hash_from is not None and i >= hash_from) or (word_from is not None and i >= word_from) else 0
        vs += struct.pack("<IIQQQQQ", start_vsync + 1 + i, start_tick + i, 1000 * i + sh, 125 * i + sh,
                          0xABC000 + i + hx * 77, 0x111 + i + hx, 0x222 + i)
        w = 0x1234 * (i + 1) + (5 if word_from is not None and i >= word_from else 0)
        rows += struct.pack("<IIIIQII", i, start_vsync + 1 + i, start_tick + i + 1, 0, 1000 * i + 400 + sh, i + 1, w)
    (d / "vsyncs.bin").write_bytes(vs)
    def snap(i, sh=0):
        g = start_vsync + i                 # cycle counts and hashes continue from take to take
        return {"vsync": g, "tick": start_tick + i, "ee_cycle": 1000 * g + sh, "iop_cycle": 125 * g + sh,
                "root_hash": f"{0xABC000 + g:016x}", "regions": {}, "words": {"loop_counter": f"{g:08x}"},
                "kind": "vsync"}

    take = {"name": name, "root": root or {"kind": "boot"}, "start": snap(0, 3 if shift_from == 0 else 0),
            "end": snap(n, 3 if shift_from is not None else 0),
            "states": [{"name": "s", "file": "states/s.p2s", "kind": "vsync", "vsync": start_vsync + 10, "tick": start_tick + 10,
                        "ee_cycle": 10000, "iop_cycle": 1250, "save_version": "0x9a590000"}],
            "final": True, "inputs": {"file": "inputs.bin", "every_slot": False, "format": 1, "records": n},
            "ticks": None, "vsyncs": {"file": "vsyncs.bin", "rows": n, "regions": ["ee_ram", "iop_ram"]}}
    if ticks:
        schema = {"spans": [{"name": "loop_counter", "src": "ee", "addr": 0x1000, "len": 4, "offset": 24},
                            {"name": "rng", "src": "ee", "addr": 0x1008, "len": 4, "offset": 28}]}
        head = b"PXTBL001" + struct.pack("<IIIIII", 1, 32, 2, 0, 1, 1) + struct.pack("<QIIQ", 0, 0x100000, 0, n)
        (d / "ticks.tbl").write_bytes(head.ljust(256, b"\0") + rows)
        (d / "ticks.tbl.json").write_text(json.dumps(schema))
        take["ticks"] = {"file": "ticks.tbl", "words": ["loop_counter", "rng"], "rows": n}
    (d / "take.json").write_text(json.dumps(take))


def synth_recording(path: Path, takes: list[dict], root: str = "boot", bios: Path | None = None) -> Path:
    from pcsx2dbg import recording as R
    path.mkdir(parents=True)
    v = t = 0
    for k, kw in enumerate(takes):
        kw = dict(kw)
        n = kw.setdefault("n", 40)
        synth_take(path, kw.pop("name", f"take{k:03d}"), start_vsync=v, start_tick=t,
                   root={"kind": "boot"} if k == 0 else {"kind": "take", "previous": f"take{k - 1:03d}"}, **kw)
        v, t = v + n, t + n
    cfg = R.boot_config(LaunchConfig(app=None, bios_dir=bios, bios_only=True, pads=2))
    m = {"format": R.FORMAT, "final": True, "root": {"kind": root, "vsync": 0, "ee_cycle": 0, "iop_cycle": 0},
         "engine": {"server_version": "0.5.0", "emulator": {"rev": "v2.9.114", "renderer": 13}, "timing_model": 2,
                    "fingerprint": {}},
         "launch": R.launch_fingerprint(cfg), "game": {"kind": "bios", "serial": "x", "crc": "0x00000000"},
         "profile": None, "cards": {}, "takes": [f"take{k:03d}" for k in range(len(takes))]}
    (path / "recording.json").write_text(json.dumps(m))
    return path


def recording_checks(T: Checks, tmp: Path):
    """Boot-rooted recordings: the reader, the per-vsync table, the comparison's
    verdicts and what it reports, and the refusals of regenerate (no emulator)."""
    from pcsx2dbg import recording as R
    base = tmp / "recordings"
    bios = base / "bios"
    bios.mkdir(parents=True)
    (bios / "rom.bin").write_bytes(b"not a bios")
    a = synth_recording(base / "a", [{}, {"pads": {5: (0, 0x4000), 9: (0, 0)}}], bios=bios)
    same = synth_recording(base / "same", [{}, {"pads": {5: (0, 0x4000), 9: (0, 0)}}], bios=bios)
    ra = R.Recording(a)
    su = ra.summary()
    T.ok("recording: the reader lists takes, states with their save version, and the root",
         su["root"] == "boot" and [t["name"] for t in su["takes"]] == ["take000", "take001"]
         and su["takes"][0]["states"][0]["save_version"] == "0x9a590000" and su["timing_model"] == 2, su)
    c = R.compare(a, same)
    T.ok("compare: equal recordings are `identical`, take by take, and each take starts where the previous replay ended",
         c["verdict"] == "identical" and [t["verdict"] for t in c["takes"]] == ["identical"] * 2
         and c["boundaries"] == [{"after": "take000", "next": "take001", "equal": True, "differs": []}]
         and c["takes"][1]["inputs"]["equal"], c)
    timing = synth_recording(base / "timing", [{"shift_from": 17}, {"shift_from": 0}], bios=bios)
    c = R.compare(a, timing)
    t0 = c["takes"][0]
    fd, ft = t0["per_vsync"].get("first_difference") or {}, t0["per_tick"].get("first_timing_difference") or {}
    T.ok("compare: cycle counts that move while every tick's words stay equal are `timing-only`, with the first row, "
         "both sides' EE and IOP cycles and the delta",
         c["verdict"] == "timing-only" and t0["per_vsync"]["equal"] == 17 and fd.get("row") == 17
         and fd.get("differs") == ["ee_cycle", "iop_cycle"] and fd.get("last_equal_row") == 16
         and fd["recorded"]["ee_cycle"] == 17000 and fd["replayed"]["iop_cycle"] == 125 * 17 + 3
         and fd.get("cycle_delta") == {"ee": 3, "iop": 3} and fd.get("first_hash_difference_row") is None
         and t0["per_tick"]["words_equal"] == 40 and t0["per_tick"]["timing_equal"] == 17
         and ft.get("ee_cycle_delta") == 3 and c["boundaries"][0]["differs"] == ["ee_cycle", "iop_cycle"], t0)
    words = synth_recording(base / "words", [{"word_from": 23}, {}], bios=bios)
    c = R.compare(a, words)
    fw = c["takes"][0]["per_tick"].get("first_word_difference") or {}
    T.ok("compare: a tick whose words differ is `game-visible`: the tick, the last equal tick, the word by name with "
         "both values, and the cycle counts on both sides",
         c["verdict"] == "game-visible" and c["takes"][1]["verdict"] == "identical" and fw.get("tick_in_take") == 24
         and fw.get("last_equal_tick_in_take") == 23 and list(fw.get("words", {})) == ["rng"]
         and fw["words"]["rng"]["recorded"] != fw["words"]["rng"]["replayed"]
         and fw["recorded"]["ee_cycle"] == 23400 and "iop_cycle_at_vsync_start" in fw["recorded"]
         and c["takes"][0]["per_vsync"]["first_difference"]["regions"] == ["ee_ram"], c["takes"][0])
    plain_a = synth_recording(base / "plain_a", [{"ticks": False}], bios=bios)
    plain_b = synth_recording(base / "plain_b", [{"ticks": False, "hash_from": 30}], bios=bios)
    c = R.compare(plain_a, plain_b)
    T.ok("compare: without per-tick words a hash difference is `differs` (timing cannot be told from values), and a "
         "shorter replay is not identical",
         c["verdict"] == "differs" and c["takes"][0]["per_vsync"]["equal"] == 30
         and R.compare(a, synth_recording(base / "short", [{}, {"n": 30, "pads": {5: (0, 0x4000), 9: (0, 0)}}],
                                          bios=bios))["verdict"] != "identical", c)
    other = synth_recording(base / "otherpad", [{}, {"pads": {6: (0, 0x4000), 9: (0, 0)}}], bios=bios)
    ci = R.compare(a, other)["takes"][1]["inputs"]
    T.ok("compare: inputs applied at another vsync are reported with the slot and both entries",
         ci["equal"] is False and ci["first_difference"]["at"] == 5 and ci["first_difference"]["slot"] == 0
         and ci["first_difference"]["replayed"][0] == 6, ci)
    recs = [{"vsync": 10 + i, "tick": 100 + i // 2, "port": 0 if i < 6 else 1,
             "pads": {0 if i < 6 else 1: {"buttons": b, "lx": 127, "ly": 127, "rx": 127, "ry": 127}}}
            for i, b in enumerate([0, 0, 0x10, 0x10, 0x40, 0x40, 0, 0x20, 0x20, 0])]
    tv, tt = R._tracks(recs, "vsync", 0), R._tracks(recs, "tick", 100)
    T.ok("input tracks: a one-port log that changes slot releases the slot it left; by tick, several vsyncs in one "
         "tick keep the last pad",
         tv[0] == [[0, 0, 127, 127, 127, 127], [2, 0x10, 127, 127, 127, 127], [4, 0x40, 127, 127, 127, 127],
                   [6, 0, 127, 127, 127, 127]]
         and tv[1] == [[6, 0, 127, 127, 127, 127], [7, 0x20, 127, 127, 127, 127], [9, 0, 127, 127, 127, 127]]
         and tt[0] == [[0, 0, 127, 127, 127, 127], [1, 0x10, 127, 127, 127, 127], [2, 0x40, 127, 127, 127, 127],
                       [3, 0, 127, 127, 127, 127]]
         and R._steps(recs, "vsync", 0)[1] == [[7, 0x20, 127, 127, 127, 127], [9, 0, 127, 127, 127, 127]], (tv, tt))
    load = [{"vsync": 10 + i, "tick": t, "port": 0, "pads": {0: {"buttons": b, "lx": 127, "ly": 127, "rx": 127, "ry": 127}}}
            for i, (t, b) in enumerate([(0, 0), (0, 8), (0, 0), (1, 0), (2, 16), (2, 16), (2, 0), (3, 0)])]
    T.ok("tick alignment: a pad change keeps its place inside a tick that lasts several vsyncs (tick T, j vsyncs later)",
         R._tick_groups(load) == [{"tick": 0, "vsync": 10, "ports": {"0": [[1, 8, 127, 127, 127, 127], [2, 0, 127, 127, 127, 127]]}},
                                  {"tick": 2, "vsync": 14, "ports": {"0": [[0, 16, 127, 127, 127, 127], [2, 0, 127, 127, 127, 127]]}}],
         R._tick_groups(load))
    # the per-vsync table condensed from a hash-only frame store
    store = base / "store"
    (store / "regions" / "ee_ram").mkdir(parents=True)
    (store / "regions" / "iop_ram").mkdir(parents=True)
    (store / "run.json").write_text(json.dumps({"regions": [{"id": 8, "name": "iop_ram"}, {"id": 0, "name": "ee_ram"}]}))
    idx = b"PXFSIDX1".ljust(64, b"\0")
    reg = {"ee_ram": b"PXRGIDX1".ljust(32, b"\0"), "iop_ram": b"PXRGIDX1".ljust(32, b"\0")}
    for i in range(5):
        idx += struct.pack("<IIIIQQQ", i, 7 + i, 3 + i, 8 if i == 2 else 0, 500 + i, 60 + i, 0xF00 + i).ljust(64, b"\0")
        reg["ee_ram"] += struct.pack("<IHHIIQQ", i, 0, 0, 0, 0, 0, 0xE0 + i)
        reg["iop_ram"] += struct.pack("<IHHIIQQ", i, 0, 0, 0, 0, 0, 0x10 + i)
    (store / "index.bin").write_bytes(idx)
    for nm, raw in reg.items():
        (store / "regions" / nm / "index.bin").write_bytes(raw)
    info = R.write_vsync_table(store, base / "vsyncs.bin")
    rows = R.read_vsync_table(base / "vsyncs.bin")
    T.ok("per-vsync table: one fixed record per vsync with the cycle counts, the root hash and each region's hash in "
         "region-id order; external writes are counted",
         info == {"rows": 5, "regions": ["ee_ram", "iop_ram"], "external_writes": 1}
         and rows[3] == (10, 6, 503, 63, 0xF03, (0xE3, 0x13)) and (base / "vsyncs.bin").stat().st_size == 64 + 5 * 48, rows)
    # refusals and the launch a replay needs
    cfg0 = LaunchConfig(app=None, bios_dir=bios, bios_only=True)
    cfg1 = R.boot_config(cfg0)
    T.ok("boot_config: the VM is created paused, the clock is fixed, and the caller's config is not changed",
         cfg1.ini_overrides["UI"]["StartPaused"] == "true" and cfg1.rtc == R.DEFAULT_RTC and cfg0.rtc is None
         and not cfg0.ini_overrides, cfg1)
    cfg, diffs = R.launch_config_for(ra, app=tmp / "none.app", bios_dir=bios)
    (base / "bios2").mkdir()
    (base / "bios2" / "rom.bin").write_bytes(b"another bios")
    _, diffs2 = R.launch_config_for(ra, app=tmp / "none.app", bios_dir=base / "bios2")
    T.ok("regenerate: the launch follows the recording (timing model 2 selects split probe blocks; pads, clock, "
         "renderer), and another BIOS is named by file",
         cfg.split_probe_blocks and not cfg.upstream_blocks and cfg.pads == 2 and cfg.rtc == R.DEFAULT_RTC
         and cfg.bios_only and diffs == [] and [d["what"] for d in diffs2] == ["bios file rom.bin"], (diffs, diffs2))
    stateroot = synth_recording(base / "stateroot", [{}], root="state", bios=bios)
    T.ok("regenerate refuses, before anything starts: a state-rooted recording; an output folder inside the "
         "recording; an unknown alignment; another BIOS with strict",
         _raises(lambda: R.regenerate(stateroot, base / "o1"), R.RecordingError, "only a boot-rooted recording")
         and _raises(lambda: R.regenerate(a, a / "regen"), R.RecordingError, "outside the original")
         and _raises(lambda: R.regenerate(a, base / "o2", alignment="frame"), R.RecordingError, "alignment")
         and _raises(lambda: R.regenerate(a, base / "o3", alignment="tick"), R.RecordingError, "profile")
         and _raises(lambda: R.regenerate(a, base / "o4", bios_dir=base / "bios2", strict=True), R.RecordingError,
                     "not the recording's inputs")
         and not any((base / n).exists() for n in ("o1", "o2", "o3", "o4")))
    (base / "future").mkdir()
    (base / "future" / "recording.json").write_text(json.dumps({"format": "pcsx2-agent-recording/9"}))
    T.ok("the reader refuses a format it does not know and a folder that is no recording",
         _raises(lambda: R.Recording(base / "future"), R.RecordingError, "this reader knows")
         and _raises(lambda: R.Recording(base), R.RecordingError, "recording.json is missing"))
    rep = {"alignment": "vsync", "original": {"engine": "0.5.0", "pcsx2": "v2.9.114", "timing_model": 2,
                                              "save_versions": ["0x9a590000"]},
           "build": {"engine": "0.9.0", "pcsx2": "2.9.217", "timing_model": 2, "save_version": "0x9a5d0000"},
           "verdict": "game-visible", "meaning": R.VERDICTS["game-visible"], "warnings": [], "input_differences": [],
           "fingerprint_differences": [], "comparison": R.compare(a, words), "seconds": 1.0, "regenerated": "x",
           "states": [{"take": "take000", "name": "s", "file": "recording/take000/states/s.p2s",
                       "save_version": "0x9a5d0000", "recorded_save_version": "0x9a590000", "kind": "vsync",
                       "tick_in_take": [10, 10], "vsync_in_take": [10, 10], "cycles_equal": True}]}
    text = R.report_text(rep)
    T.ok("the readable report names the verdict, the first differing tick with the word, and each re-saved state "
         "with both save versions",
         "game-visible" in text and "words first differ at tick 24" in text and "rng " in text
         and "0x9a5d0000; recorded with 0x9a590000" in text and "take take001 starts where" in text, text)
    env = {**os.environ, "PYTHONPATH": str(AGENT / "python")}
    r1 = subprocess.run([sys.executable, "-m", "pcsx2dbg.recording", "info", str(a)], capture_output=True, text=True, env=env)
    r2 = subprocess.run([sys.executable, "-m", "pcsx2dbg.recording", "compare", str(a), str(words)], capture_output=True,
                        text=True, env=env)
    r3 = subprocess.run([sys.executable, "-m", "pcsx2dbg.recording", "compare", str(a), str(same), "--alignment", "tick"],
                        capture_output=True, text=True, env=env)
    T.ok("command line: info prints the summary; compare exits 0 for identical recordings and 1 otherwise",
         r1.returncode == 0 and json.loads(r1.stdout)["root"] == "boot" and r2.returncode == 1
         and json.loads(r2.stdout)["verdict"] == "game-visible" and r3.returncode == 0, (r1.stderr, r2.stderr, r3.stderr))


def _raises(fn, exc, text: str) -> bool:
    try:
        fn()
    except exc as e:
        return text in str(e)
    return False


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scratch", type=Path, help="a new private folder (default: a temporary one)")
    a = ap.parse_args()
    # The default folder's name must not look like a scratch base (pcsx2-agent*):
    # `sessions list` scans those and would report this test's folders as unowned.
    own = a.scratch is None
    tmp = Path(os.path.realpath(a.scratch or tempfile.mkdtemp(prefix="pcsx2agent-offline-")))
    tmp.mkdir(parents=True, exist_ok=True)
    T = Checks()
    try:
        for fn in (profile_checks, symbol_checks, version_checks, launcher_checks, mcp_checks, attached_checks,
                   timing_checks, discover_checks,
                   recording_checks):
            try:
                fn(T, tmp)
            except Exception as e:  # noqa: BLE001
                import traceback
                T.ok(f"{fn.__name__}: no exception", False, f"{type(e).__name__}: {e}\n{traceback.format_exc()}")
        listed = owner_sessions.list_sessions()
        T.ok("this test's folders are not reported by `sessions list` (no unowned folder, no record)",
             not [f for f in listed["unowned_folders"] if str(tmp) in f]
             and not [x for x in listed["sessions"] if str(tmp) in str(x.get("dir"))],
             [f for f in listed["unowned_folders"] if str(tmp) in f])
    finally:
        if own:
            shutil.rmtree(tmp, ignore_errors=True)
    T.ok("the temporary folder is removed" if own else "the caller's --scratch folder is kept", tmp.exists() != own)
    print(f"{sum(r['ok'] for r in T.results)}/{len(T.results)} checks passed "
          f"(scratch: {'a temporary folder, removed' if own else tmp})")
    return 0 if T.passed else 1


if __name__ == "__main__":
    sys.exit(main())
