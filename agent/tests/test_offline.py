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
    profile tool without an instance, and a clear error for a tool that needs one.

    python3 agent/tests/test_offline.py --scratch "$TMPDIR/pcsx2-agent-offline"
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
AGENT = HERE.parent
sys.path.insert(0, str(AGENT / "python"))
sys.path.insert(0, str(HERE))

from pcsx2dbg import symbols  # noqa: E402
from pcsx2dbg.launcher import LaunchConfig, LaunchError, Session  # noqa: E402
from pcsx2dbg.profile import SCHEMA, Profile, ProfileError  # noqa: E402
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

    def tool(self, name, **args):
        r = self.rpc("tools/call", {"name": name, "arguments": args})["result"]
        text = r["content"][0]["text"]
        return r["isError"], (json.loads(text) if text.startswith(("{", "[")) else text)

    def close(self):
        self.p.stdin.close()
        return self.p.wait(60)


def mcp_checks(T: Checks, tmp: Path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("PCSX2_AGENT_")}
    env.update(PCSX2_AGENT_SCRATCH=str(tmp / "mcp-scratch"), PCSX2_AGENT_LOCK=str(tmp / "mcp.lock"))
    m = MCP(env)
    try:
        init = m.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                    "clientInfo": {"name": "test_offline", "version": "0"}})["result"]
        T.ok("initialize: server info and instructions", init["serverInfo"]["name"] == "pcsx2-agentdebug"
             and "profile" in init["instructions"].lower(), init["serverInfo"])
        tools = [t["name"] for t in m.rpc("tools/list")["result"]["tools"]]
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
    finally:
        code = m.close()
    T.ok("the server exits cleanly when stdin closes", code == 0, code)
    T.ok("the failed launch left no lock", not (tmp / "mcp.lock").exists())


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scratch", type=Path, help="a new private folder (default: a temporary one)")
    a = ap.parse_args()
    tmp = Path(os.path.realpath(a.scratch or tempfile.mkdtemp(prefix="pcsx2-agent-offline-")))
    tmp.mkdir(parents=True, exist_ok=True)
    T = Checks()
    for fn in (profile_checks, symbol_checks, launcher_checks, mcp_checks):
        try:
            fn(T, tmp)
        except Exception as e:  # noqa: BLE001
            import traceback
            T.ok(f"{fn.__name__}: no exception", False, f"{type(e).__name__}: {e}\n{traceback.format_exc()}")
    print(f"{sum(r['ok'] for r in T.results)}/{len(T.results)} checks passed (scratch: {tmp})")
    return 0 if T.passed else 1


if __name__ == "__main__":
    sys.exit(main())
