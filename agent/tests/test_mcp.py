#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: MIT
"""Scripted MCP session against the bridge (stdio JSON-RPC), BIOS boot, no disc:
initialize, tools/resources listing, launch, run, capture, offline store queries,
restore_frame, audio, field, shutdown. Checks that no tool result exceeds about
32 KiB of text and that no emulator of this test is left running.

    python3 agent/tests/test_mcp.py --scratch "$TMPDIR/pcsx2-agent-test"
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SERVER = HERE.parent / "mcp-server" / "pcsx2_agent_mcp.py"
sys.path.insert(0, str(HERE))
from test_bios import Checks, crash_reports, emulator_missing, skip  # noqa: E402


class MCP:
    def __init__(self, scratch: Path):
        env = dict(__import__("os").environ, PCSX2_AGENT_SCRATCH=str(scratch))
        self.p = subprocess.Popen([sys.executable, str(SERVER)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  text=True, env=env)
        self.id = 0
        self.max_text = 0

    def rpc(self, method, params=None):
        self.id += 1
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.id, "method": method, "params": params or {}}) + "\n")
        self.p.stdin.flush()
        line = self.p.stdout.readline()
        return json.loads(line)

    def tool(self, _tool, **args):
        r = self.rpc("tools/call", {"name": _tool, "arguments": args})["result"]
        text = r["content"][0]["text"]
        self.max_text = max(self.max_text, len(text))
        return r["isError"], (json.loads(text) if text.startswith(("{", "[")) else text)

    def close(self):
        self.p.stdin.close()
        self.p.wait(60)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--scratch", type=Path, required=True)
    a = ap.parse_args()
    why = emulator_missing()
    if why:
        return skip(why)
    T = Checks()
    crashes_before = crash_reports()
    m = MCP(a.scratch)
    try:
        init = m.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}})
        T.ok("initialize: instructions present", "pcsx2_launch" in init["result"]["instructions"])
        m.p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        tools = m.rpc("tools/list")["result"]["tools"]
        names = {t["name"] for t in tools}
        T.ok("tools/list: v2 + v1 tools", {"pcsx2_launch", "pcsx2_run", "pcsx2_capture", "pcsx2_store", "pcsx2_status",
                                            "pcsx2_read_memory", "pcsx2_set_breakpoint", "pcsx2_step_ticks"} <= names, len(names))
        T.ok("every tool has a description and schema", all(t["description"] and t["inputSchema"]["type"] == "object"
                                                              for t in tools))
        res = m.rpc("resources/list")["result"]["resources"]
        T.ok("docs as resources", any(r["uri"] == "pcsx2://docs/agent-guide" for r in res), [r["uri"] for r in res])
        rd = m.rpc("resources/read", {"uri": "pcsx2://docs/agent-guide"})["result"]["contents"][0]["text"]
        T.ok("agent guide readable", "pcsx2_launch" in rd)
        err, r = m.tool("pcsx2_state", action="save", slot=1)
        T.ok("slot-based save refused", err and "slot" in str(r), r)
        err, r = m.tool("pcsx2_launch", name="b", bios_only=True)
        T.ok("launch (hidden, scratch)", not err, r)
        T.ok("launch reply: engine and client are one version; what runs (a BIOS); the build's save version",
             not err and r["versions"]["same"] and r["versions"]["compatible"] and r["game"]["kind"] == "bios"
             and r["emulator"]["save_version"].startswith("0x") and r["emulator"]["base"]["tag"].startswith("v"),
             {k: r.get(k) for k in ("versions", "game")} if not err else r)
        err, r = m.tool("pcsx2_run", until={"vsyncs": 60})
        T.ok("run 60 vsyncs", not err and r["stop"]["reason"] == "vsync", r)
        err, r = m.tool("pcsx2_profile", action="discover")
        T.ok("profile discover on a BIOS boot is refused and says what to do first", err
             and "no game is running" in str(r) and "pcsx2_run" in str(r), r)
        err, r = m.tool("pcsx2_profile", action="verify")
        T.ok("profile verify without a loaded profile says to load one", err and "pcsx2_profile" in str(r)
             and "load" in str(r), r)
        err, r = m.tool("pcsx2_tick", pc=0x80000200)
        err, r = m.tool("pcsx2_step_ticks", ticks=2, pad={"buttons": 0x4000}, reads=[[0x80000200, 4]],
                        read_format="base64", hash=["ee_ram"])
        T.ok("step_ticks (one request: pad, 2 ticks, read, hash)", not err and r["ticks_run"] == 2 and r["paused"]
             and len(r["reads"]) == 1 and "ee_ram" in r["hashes"], r)
        m.tool("pcsx2_step_ticks", until={"vsyncs": 1}, pad={"clear": True})
        err, r = m.tool("pcsx2_step_ticks", until={"vsyncs": 2}, pads={"0": {"buttons": 0x4000, "lx": 9}})
        T.ok("step_ticks pads (0.11.0): a hold per slot, reported with the controller's state", not err
             and [(x["port"], x["holding"], x["now"]["lx"]) for x in r.get("pads", [])] == [(0, True, 9)], r)
        m.tool("pcsx2_step_ticks", until={"vsyncs": 2}, pads={"0": {"clear": True}})
        err, r = m.tool("pcsx2_state_info", activity=True)
        T.ok("state_info activity (0.11.0): what the devices are doing, next to where the VM stands", not err
             and r["paused"] and {"cdvd", "ipu", "dma", "memcard", "spu2", "events"} <= set(r.get("activity", {})), r)
        m.tool("pcsx2_tick", pc=0)
        err, r = m.tool("pcsx2_capture", action="start", dir="s", keyframe_every=30, fields=True)
        T.ok("capture start", not err, r)
        err, r = m.tool("pcsx2_run", until={"vsyncs": 90})
        err, r = m.tool("pcsx2_capture", action="stop")
        T.ok("capture stop", not err and r["manifest"]["frames"] == 90, r)
        err, r = m.tool("pcsx2_store", action="info", store="s")
        T.ok("store info", not err and r["frames"] == 90, r if err else r["frames"])
        err, r = m.tool("pcsx2_store", action="diff", store="s", frame_a=10, frame_b=40, region="ee_ram", bytes=True)
        T.ok("store diff", not err and "changed_pages" in r, r)
        err, r = m.tool("pcsx2_store", action="field_png", store="s", frame=80)
        T.ok("store field png", not err and Path(r["path"]).exists(), r)
        err, r = m.tool("pcsx2_restore_frame", dir="s", frame=50)
        T.ok("restore_frame verified via MCP", not err and r["verified"] is True, r)
        err, r = m.tool("pcsx2_mem", action="read", addr="0xBFC02000", len=16)
        T.ok("mem read", not err and len(r["hex"]) == 32, r)
        err, r = m.tool("pcsx2_status")
        T.ok("v1 status tool", not err and "data" in r, r)
        err, r = m.tool("pcsx2_audio", action="start", path="a.wav")
        m.tool("pcsx2_run", until={"vsyncs": 30})
        err, r = m.tool("pcsx2_audio", action="stop")
        err2, an = m.tool("pcsx2_audio", action="analyze", path="a.wav")
        T.ok("audio via MCP", not err and not err2 and an["vsyncs"] == 30, an)
        # input log for every pad slot: record, describe, replay (0.6.0)
        m.tool("pcsx2_halt")
        err, r = m.tool("pcsx2_input", action="log_on", path="mcp.inputs")
        m.tool("pcsx2_input", action="timeline", entries=[[0, 0x4000], [4, 0]])
        m.tool("pcsx2_run", until={"vsyncs": 8})
        m.tool("pcsx2_input", action="log_off")
        m.tool("pcsx2_input", action="clear")
        m.tool("pcsx2_run", until={"vsyncs": 2})
        time.sleep(0.3)
        err2, info = m.tool("pcsx2_input", action="log_info", path="mcp.inputs")
        T.ok("pcsx2_input log_on / log_info: format 2, one record per vsync, the pad slots it holds",
             not err and not err2 and r["format"] == 2 and info["format"] == 2 and info["records"] == 8
             and info["ports"] == [0] and info["active_ports"] == [0], (r, info))
        err, rp = m.tool("pcsx2_input", action="replay", path="mcp.inputs")
        T.ok("pcsx2_input replay installs the log on the paused VM and says how far to run",
             not err and rp["vsyncs"] == 8 and rp["ports"] == [0] and rp["format"] == 2 and "vsyncs: 8" in rp["next"], rp)
        m.tool("pcsx2_input", action="clear")
        err, inst = m.tool("pcsx2_instances")
        err, r = m.tool("pcsx2_shutdown", all=True)
        T.ok("shutdown", not err and all(x.get("clean_exit") or not x.get("alive_after") for x in r["shutdown"]), r)
        # 0.7.0: the scratch folder (BIOS copies) goes with the shutdown; what the emulator wrote stays.
        kept = Path(r["shutdown"][0].get("cleanup", {}).get("kept_in") or "/nonexistent") if not err else Path("/nonexistent")
        T.ok("shutdown removes the session's scratch folder and reports where its recordings are kept",
             not err and not Path(inst["session_dir"]).exists() and (kept / "s" / "run.json").is_file()
             and kept.parent == Path(inst["keep_dir"]) and r["shutdown"][0]["cleanup"]["freed_bytes"] > 1 << 20,
             r)
        err, cl = m.tool("pcsx2_sessions", clean=True, dry_run=True, sessions=[Path(inst["keep_dir"]).name])
        T.ok("pcsx2_sessions clean (dry run) lists the kept capture as a keeper and would free nothing of it",
             not err and cl["dry_run"] and cl["freed_bytes"] == 0
             and any(k["kind"] == "frame store" for row in cl["keep"] for k in row.get("keepers", [])), cl)
        # 0.7.0: an emulator that ended by itself (its lease) is reported as gone,
        # with the cause, and the bridge lets go of it and of the run lock.
        err, r = m.tool("pcsx2_launch", name="g", bios_only=True, lease_s=4)
        T.ok("second launch (lease 4 s)", not err, r)
        gone_pid = r["instance"]["pid"] if not err else 0
        t0 = time.monotonic()
        while time.monotonic() - t0 < 40 and subprocess.run(["ps", "-p", str(gone_pid)], capture_output=True).returncode == 0:
            time.sleep(0.5)
        err, r = m.tool("pcsx2_state_info")
        T.ok("a tool call after the lease ended the emulator: a structured 'gone' with the cause and the next step",
             err and isinstance(r, dict) and r.get("error") == "gone" and "lease ran out" in r["process"]["cause"]
             and r["process"]["alive"] is False and any("pcsx2_launch" in n for n in r["next"]), r)
        T.ok("the bridge forgot the dead instance and released the run lock",
             err and isinstance(r, dict) and r.get("bridge", {}).get("run_lock_released") is True
             and [x["name"] for x in r["bridge"]["removed_instances"]] == ["g"], r.get("bridge") if isinstance(r, dict) else r)
        err, r = m.tool("pcsx2_instances")
        T.ok("no instance is left in the bridge", not err and r["instances"] == [] and r["current"] is None, r)
        T.ok("no inline payload over ~32 KiB", m.max_text < 4 * 8192 + 200, m.max_text)
    finally:
        m.close()
    # Only this test's emulators: every instance runs with -datapath under the scratch base.
    mine = "-datapath " + __import__("os").path.realpath(a.scratch)
    left = subprocess.run(["pgrep", "-f", "--", mine], capture_output=True, text=True).stdout
    T.ok("no emulator of this test left running", left.strip() == "", left)
    time.sleep(3)
    new_crashes = sorted(crash_reports() - crashes_before)
    T.ok("no emulator crash report", not new_crashes, new_crashes)
    print(f"{sum(r['ok'] for r in T.results)}/{len(T.results)} checks passed")
    return 0 if T.passed else 1


if __name__ == "__main__":
    sys.exit(main())
