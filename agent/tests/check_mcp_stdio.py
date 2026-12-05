#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: MIT
"""The MCP server's stdio handshake, as a client performs it (no emulator).

Starts agent/mcp-server/pcsx2_agent_mcp.py with the interpreter that runs this
script, sends `initialize`, the `notifications/initialized` notification and
`tools/list`, and checks the replies: protocol version echoed, server info,
instructions present, every tool named `pcsx2_*` with a description and an
object input schema. The server must exit with status 0 when its input closes.

    python3 agent/tests/check_mcp_stdio.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

SERVER = Path(__file__).resolve().parents[1] / "mcp-server" / "pcsx2_agent_mcp.py"
PROTOCOL = "2025-06-18"


def main() -> int:
    failures: list[str] = []

    def ok(name: str, cond: bool, detail=None) -> None:
        print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f"  {detail}" if not cond and detail is not None else ""))
        if not cond:
            failures.append(name)

    with tempfile.TemporaryDirectory(prefix="pcsx2-agent-mcp-") as tmp:
        env = {k: v for k, v in os.environ.items() if not k.startswith("PCSX2_AGENT_")}
        env.update(PCSX2_AGENT_SCRATCH=str(Path(tmp) / "scratch"), PCSX2_AGENT_LOCK=str(Path(tmp) / "run.lock"))
        p = subprocess.Popen([sys.executable, str(SERVER)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             env=env, encoding="utf-8")

        def send(msg: dict) -> None:
            p.stdin.write(json.dumps(msg) + "\n")
            p.stdin.flush()

        def request(ident: int, method: str, params: dict | None = None) -> dict:
            send({"jsonrpc": "2.0", "id": ident, "method": method, "params": params or {}})
            reply = json.loads(p.stdout.readline())
            ok(f"{method}: a result for request {ident}", reply.get("id") == ident and "result" in reply, reply)
            return reply.get("result") or {}

        try:
            init = request(1, "initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
                                             "clientInfo": {"name": "check_mcp_stdio", "version": "0"}})
            ok("initialize: protocol version, server name and instructions",
               init.get("protocolVersion") == PROTOCOL and bool(init.get("serverInfo", {}).get("name"))
               and bool(init.get("instructions")) and "tools" in init.get("capabilities", {}),
               {k: init.get(k) for k in ("protocolVersion", "serverInfo", "capabilities")})
            send({"jsonrpc": "2.0", "method": "notifications/initialized"})    # a notification: no reply
            tools = request(2, "tools/list").get("tools", [])
            bad = [t.get("name") for t in tools
                   if not str(t.get("name", "")).startswith("pcsx2_") or not t.get("description")
                   or t.get("inputSchema", {}).get("type") != "object"]
            ok(f"tools/list: {len(tools)} tools, each with a name, a description and an object schema",
               len(tools) > 0 and not bad and len({t["name"] for t in tools}) == len(tools), bad[:5])
        finally:
            p.stdin.close()
            code = p.wait(60)
            p.stdout.close()
        ok("the server exits with status 0 when its input closes", code == 0, code)
        ok("nothing was started: no run lock left", not (Path(tmp) / "run.lock").exists())
    print(f"{'FAILED: ' + ', '.join(failures) if failures else 'MCP stdio handshake ok'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
