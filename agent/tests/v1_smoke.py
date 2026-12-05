#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: GPL-3.0+
"""Hidden BIOS-boot smoke + v1 structural conformance test for the DebugServer.

What it does (nothing outside --scratch is written):
  1. takes the run lock (mkdir + owner.json, pcsx2dbg.sessions; released only by
     this run) and writes an owner record next to --scratch,
  2. builds a scratch data directory (-datapath) from READ-ONLY sources:
     a copy of the BIOS files and a copy of a PCSX2.ini whose [Folders] are
     rewritten to point into the scratch directory,
     (and its [EmuCore/GS] Renderer set by --renderer, default 13 Software),
  3. launches the app hidden (open -g -j -n, then System Events hides it),
     booting the BIOS only (-bios, -nogui, -fastboot),
  4. connects to the DebugServer, runs status / version / capabilities and,
     with --full, every v1 command, checking reply key order and formats
     against the v1 contract (agent/docs/PROTOCOL_V1.md),
  5. quits ITS emulator (SIGTERM, then SIGKILL, to the recorded PID only;
     other sessions' processes are reported, never touched), checks none of its own is left,
     verifies the source files' SHA-256 did not change, and writes a JSON
     report into the scratch directory.

Runs on: macOS (arm64 host; the x86_64 app runs under Rosetta).
Python 3.10+, standard library only.

Scratch location: OUTSIDE ~/Documents (for example the agent session's
scratchpad or $TMPDIR). Each rebuild re-signs the app ad hoc, which gives it a
new identity, and macOS then asks before it may open files under ~/Documents;
with the app hidden, that prompt blocks the emulator's first file open.

Example:
  python3 -I agent/tests/v1_smoke.py \
      --app build-x64/pcsx2-qt/PCSX2.app \
      --bios-dir /path/to/portable-data/bios \
      --ini /path/to/inis/PCSX2.ini \
      --scratch "$TMPDIR/pcsx2-agent-smoke-$(date +%s)" \
      --lock /path/to/build/.pcsx2.lock --full
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "agent" / "python"))
from pcsx2dbg.sessions import (RunLock, SessionRecord, owner_identity, proc_start,  # noqa: E402
                               terminate_pid, token_sha)

V1_COMMANDS = [
    "status", "read_registers", "write_register", "set_pc",
    "read_memory", "write_memory", "read_string",
    "disassemble", "evaluate",
    "set_breakpoint", "remove_breakpoint", "list_breakpoints",
    "set_memcheck", "remove_memcheck", "list_memchecks",
    "pause", "resume", "step", "step_over",
    "get_threads", "get_modules",
    "is_valid_address", "clear_breakpoints",
    "pad_set", "pad_press",
    "watch_change", "watch_list", "watch_clear",
]
HEX32 = re.compile(r"^0x[0-9a-f]{8}$")
HEX128 = re.compile(r"^[0-9a-f]{32}$")


class Fail(Exception):
    pass


def sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


class Conn:
    """One persistent v1 connection (newline-delimited JSON)."""

    def __init__(self, port: int, timeout: float = 15.0):
        self.s = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        self.buf = b""
        self.last = None

    def raw(self, line: str) -> str:
        self.last = line
        self.s.sendall(line.encode() + b"\n")
        while b"\n" not in self.buf:
            chunk = self.s.recv(1 << 16)
            if not chunk:
                raise Fail("connection closed")
            self.buf += chunk
        out, self.buf = self.buf.split(b"\n", 1)
        return out.decode()

    def call(self, req: dict | str) -> dict:
        line = req if isinstance(req, str) else json.dumps(req, separators=(",", ":"))
        return json.loads(self.raw(line))

    def close(self):
        self.s.close()


def keys(d: dict) -> list[str]:
    return list(d.keys())


def expect_keys(name: str, reply: dict, want: list[str], results: list):
    got = keys(reply)
    ok = got == want
    results.append({"check": name, "ok": ok, "got": got, "want": want})
    if not ok:
        raise Fail(f"{name}: keys {got} != {want}")


def check(name: str, cond: bool, results: list, detail=None):
    results.append({"check": name, "ok": bool(cond), "detail": detail})
    if not cond:
        raise Fail(f"{name}: {detail}")


def build_scratch(scratch: Path, bios_dir: Path, ini: Path, renderer: int) -> Path:
    data = scratch / "data"
    root = data / "PCSX2"          # -datapath X  ->  DataRoot = X/PCSX2
    if data.exists():
        raise Fail(f"scratch data dir already exists: {data}")
    (root / "inis").mkdir(parents=True)
    (root / "bios").mkdir()
    for f in sorted(bios_dir.iterdir()):
        if f.is_file():
            shutil.copy2(f, root / "bios" / f.name)
    text = ini.read_text()
    folders = {
        "Bios": "bios", "Snapshots": "snaps", "Savestates": "sstates",
        "MemoryCards": "memcards", "Logs": "logs", "Cheats": "cheats",
        "Patches": "patches", "UserResources": "resources", "Cache": "cache",
        "Textures": "textures", "InputProfiles": "inputprofiles", "Videos": "videos",
        "DebuggerLayouts": "debuggerlayouts", "DebuggerSettings": "debuggersettings",
    }
    out, section = [], ""
    for line in text.splitlines():
        m = re.match(r"^\[(.+)\]\s*$", line)
        if m:
            section = m.group(1)
        k = line.split("=", 1)[0].strip()
        if section == "Folders" and k in folders:
            line = f"{k} = {root / folders[k]}"
        elif section == "EmuCore/GS" and k == "Renderer":
            line = f"Renderer = {renderer}"
        out.append(line)
    (root / "inis" / "PCSX2.ini").write_text("\n".join(out) + "\n")
    return data


def emulator_pids(binary: Path) -> list[int]:
    out = subprocess.run(["pgrep", "-f", "^" + str(binary)], capture_output=True, text=True).stdout
    return [int(x) for x in out.split()]


def own_pids(data: Path) -> list[int]:
    """The emulator(s) started on OUR scratch data path (unique per run)."""
    out = subprocess.run(["pgrep", "-f", "--", f"-datapath {data} "], capture_output=True, text=True).stdout
    return [int(x) for x in out.split() if int(x) != os.getpid()]


def hide(pid: int):
    subprocess.run(["osascript", "-e", 'tell application "System Events" to set visible of '
                    f"(first process whose unix id is {pid}) to false"], capture_output=True)


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def wait_listening(port: int, pid: int, timeout: float) -> float:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if not alive(pid):
            raise Fail("emulator exited before the DebugServer listened")
        hide(pid)
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
            return time.monotonic() - t0
        except OSError:
            time.sleep(0.1)
    raise Fail("DebugServer did not start listening")


def run_full(c: Conn, results: list):
    """Every v1 command once, checking reply structure against the contract."""
    # Legacy parser: bare hex numbers (not valid JSON) and string numbers.
    r = c.call('{"cmd":"read_memory","address":0xBFC00000,"length":16}')
    expect_keys("read_memory(bare hex)", r, ["ok", "address", "length", "hex"], results)
    check("read_memory.address fmt", r["address"] == "0xbfc00000", results, r["address"])
    check("read_memory.hex len", len(r["hex"]) == 32 and r["hex"] != "0" * 32, results, r["hex"])
    r2 = c.call({"cmd": "read_memory", "address": "0xBFC00000", "length": "16"})
    check("read_memory(string numbers) same bytes", r2["hex"] == r["hex"], results)

    r = c.call({"cmd": "pause"})
    expect_keys("pause", r, ["ok", "pc"], results)
    check("pause.pc fmt", bool(HEX32.match(r["pc"])), results, r["pc"])
    for _ in range(300):
        st = c.call({"cmd": "status"})
        if st["data"]["paused"]:
            break
        time.sleep(0.01)
    check("status.paused after pause", st["data"]["paused"] is True, results, st)
    time.sleep(0.1)
    st2 = c.call({"cmd": "status"})
    check("pc and cycles frozen while paused",
          (st2["data"]["pc"], st2["data"]["cycles"]) == (st["data"]["pc"], st["data"]["cycles"])
          and r["pc"] == st["data"]["pc"], results, [r["pc"], st["data"], st2["data"]])

    r = c.call({"cmd": "read_registers"})
    check("read_registers.ok", r.get("ok") is True, results)
    cats = [k for k in r["data"] if k not in ("pc", "hi", "lo")]
    check("read_registers tail keys", keys(r["data"])[-3:] == ["pc", "hi", "lo"], results, keys(r["data"]))
    check("read_registers categories", cats == ["GPR", "CP0", "FPR", "FCR", "VU0f", "VU0i", "GS"],
          results, cats)
    gpr = r["data"][cats[0]]
    expect_keys("read_registers.GPR", gpr, ["size", "count", "regs"], results)
    expect_keys("read_registers.reg", gpr["regs"][0], ["name", "value", "display"], results)
    check("reg value fmt", bool(HEX128.match(gpr["regs"][8]["value"])), results, gpr["regs"][8])
    check("hi fmt", bool(HEX128.match(r["data"]["hi"])), results)
    r1 = c.call({"cmd": "read_registers", "category": 0})
    check("read_registers(category 0) one category", keys(r1["data"]) == [cats[0], "pc", "hi", "lo"],
          results, keys(r1["data"]))

    # Idempotent register write: write back what was read.
    t0 = gpr["regs"][8]["value"]
    r = c.call({"cmd": "write_register", "category": 0, "index": 8, "value": t0})
    expect_keys("write_register", r, ["ok"], results)
    after = c.call({"cmd": "read_registers", "category": 0})["data"][cats[0]]["regs"][8]["value"]
    check("write_register round trip", after == t0, results, (t0, after))

    pc = c.call({"cmd": "status"})["data"]["pc"]
    r = c.call({"cmd": "set_pc", "value": pc})
    expect_keys("set_pc", r, ["ok", "pc"], results)
    check("set_pc same pc", r["pc"] == pc, results, (pc, r["pc"]))

    # Idempotent memory write in EE RAM (write back the bytes read).
    addr = 0x00100000
    m = c.call({"cmd": "read_memory", "address": addr, "length": 8})
    r = c.call({"cmd": "write_memory", "address": addr, "data": m["hex"]})
    expect_keys("write_memory", r, ["ok", "written"], results)
    check("write_memory.written", r["written"] == 8, results, r)

    r = c.call({"cmd": "read_string", "address": 0xBFC02000, "max_length": 32})
    expect_keys("read_string", r, ["ok", "string", "length"], results)

    r = c.call({"cmd": "disassemble", "address": int(pc, 16), "count": 2})
    expect_keys("disassemble", r, ["ok", "instructions"], results)
    if r["instructions"]:
        expect_keys("disassemble.insn", r["instructions"][0], ["address", "opcode", "disasm"], results)

    r = c.call({"cmd": "evaluate", "expression": "pc"})
    expect_keys("evaluate", r, ["ok", "result", "hex"], results)
    check("evaluate pc", r["result"] == int(pc, 16), results, (r, pc))
    r = c.call({"cmd": "evaluate", "expression": "nosuchsymbol_+"})
    expect_keys("evaluate(error)", r, ["ok", "error"], results)

    r = c.call({"cmd": "is_valid_address", "address": 0x00100000})
    expect_keys("is_valid_address", r, ["ok", "valid"], results)

    bp = 0x00123450
    r = c.call({"cmd": "set_breakpoint", "address": bp, "description": "smoke", "condition": "1"})
    expect_keys("set_breakpoint", r, ["ok", "address"], results)
    r = c.call({"cmd": "list_breakpoints"})
    expect_keys("list_breakpoints", r, ["ok", "breakpoints"], results)
    mine = [b for b in r["breakpoints"] if b["address"] == "0x00123450"]
    check("list_breakpoints has bp", len(mine) == 1, results, r)
    expect_keys("list_breakpoints.bp", mine[0],
                ["address", "enabled", "temporary", "stepping", "has_condition", "condition", "description"],
                results)
    r = c.call({"cmd": "remove_breakpoint", "address": bp})
    expect_keys("remove_breakpoint", r, ["ok"], results)

    r = c.call({"cmd": "set_memcheck", "address": 0x00200000, "end": 0x00200010, "type": "write",
                "action": "log", "description": "smoke"})
    expect_keys("set_memcheck", r, ["ok", "start", "end"], results)
    r = c.call({"cmd": "list_memchecks"})
    expect_keys("list_memchecks", r, ["ok", "memchecks"], results)
    check("list_memchecks has mc", len(r["memchecks"]) >= 1, results, r)
    expect_keys("list_memchecks.mc", r["memchecks"][0],
                ["start", "end", "hits", "last_pc", "last_addr", "description"], results)
    r = c.call({"cmd": "remove_memcheck", "address": 0x00200000, "end": 0x00200010})
    expect_keys("remove_memcheck", r, ["ok"], results)

    r = c.call({"cmd": "step"})
    expect_keys("step", r, ["ok", "old_pc", "new_pc", "disasm", "in_bios", "opcode"], results)
    results.append({"check": "step pcs (informational)", "ok": True,
                    "detail": [r["old_pc"], r["new_pc"]]})
    r = c.call({"cmd": "pause"})
    r = c.call({"cmd": "step_over"})
    expect_keys("step_over", r, ["ok", "old_pc", "new_pc", "disasm", "in_bios"], results)
    c.call({"cmd": "pause"})

    r = c.call({"cmd": "get_threads"})
    expect_keys("get_threads", r, ["ok", "threads"], results)
    r = c.call({"cmd": "get_modules", "cpu": "iop"})
    expect_keys("get_modules", r, ["ok", "modules"], results)
    r = c.call({"cmd": "get_backtrace", "max_frames": 4})
    expect_keys("get_backtrace", r, ["ok", "frame_count", "frames"], results)

    r = c.call({"cmd": "clear_breakpoints"})
    expect_keys("clear_breakpoints", r, ["ok"], results)
    r = c.call({"cmd": "list_breakpoints"})
    check("clear_breakpoints cleared", r["breakpoints"] == [], results, r)

    r = c.call({"cmd": "resume"})
    expect_keys("resume", r, ["ok"], results)

    # Memcheck "log" (fork semantics): counts hits, never halts. Watch the stack.
    c.call({"cmd": "pause"})
    for _ in range(300):
        if c.call({"cmd": "status"})["data"]["paused"]:
            break
        time.sleep(0.01)
    sp = int(c.call({"cmd": "read_registers", "category": 0})["data"]["GPR"]["regs"][29]["value"][-8:], 16)
    lo = max(sp - 0x400, 0) & ~0xF
    hi = lo + 0x800
    c.call({"cmd": "set_memcheck", "address": lo, "end": hi, "type": "write", "action": "log",
            "description": "smoke log"})
    c.call({"cmd": "resume"})
    time.sleep(1.0)
    st = c.call({"cmd": "status"})
    mcs = [m for m in c.call({"cmd": "list_memchecks"})["memchecks"] if m.get("description") == "smoke log"]
    check("memcheck log does not halt", st["data"]["paused"] is False, results, st)
    results.append({"check": "memcheck log hits (informational)", "ok": True,
                    "detail": {"range": [hex(lo), hex(hi)], "hits": mcs[0]["hits"] if mcs else None}})
    c.call({"cmd": "remove_memcheck", "address": lo, "end": hi})

    r = c.call({"cmd": "pad_set", "buttons": 0x0008})
    expect_keys("pad_set", r, ["ok", "holding", "buttons", "lx", "ly", "rx", "ry", "note"], results)
    check("pad_set.buttons fmt", r["buttons"] == "0x00000008", results, r)
    r = c.call({"cmd": "pad_set", "clear": True})
    expect_keys("pad_set(clear)", r, ["ok", "holding", "note"], results)
    r = c.call({"cmd": "pad_press", "buttons": 0x4000, "frames": 2})
    expect_keys("pad_press", r, ["ok", "buttons", "frames", "note"], results)

    r = c.call({"cmd": "watch_change", "address": 0x00100000, "size": 4, "interval_ms": 50,
                "description": "smoke"})
    expect_keys("watch_change", r, ["ok", "id", "address", "size", "interval_ms", "note"], results)
    wid = r["id"]
    r = c.call({"cmd": "watch_list"})
    expect_keys("watch_list", r, ["ok", "watches"], results)
    r = c.call({"cmd": "watch_clear", "id": wid})
    expect_keys("watch_clear", r, ["ok", "removed"], results)
    check("watch_clear removed 1", r["removed"] == 1, results, r)

    # Pipelining: many lines in one send, replies in order.
    lines = "".join(json.dumps({"cmd": "is_valid_address", "address": 0x00100000 + i}) + "\n"
                    for i in range(50))
    c.s.sendall(lines.encode())
    n = 0
    while n < 50:
        while b"\n" not in c.buf:
            c.buf += c.s.recv(1 << 16)
        line, c.buf = c.buf.split(b"\n", 1)
        if json.loads(line).get("ok") is True:
            n += 1
    check("pipelined 50 requests", n == 50, results)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--app", required=True, type=Path, help="PCSX2.app bundle to launch (not installed)")
    ap.add_argument("--bios-dir", required=True, type=Path, help="read-only source of the BIOS files")
    ap.add_argument("--ini", required=True, type=Path, help="read-only source PCSX2.ini")
    ap.add_argument("--scratch", required=True, type=Path,
                    help="new scratch directory (must not exist). Put it OUTSIDE ~/Documents: macOS asks "
                         "every rebuilt (newly ad-hoc-signed) app for Documents access, and while the app "
                         "is hidden that prompt blocks its file opens")
    ap.add_argument("--lock", required=True, type=Path, help="run lock directory (mkdir/rmdir)")
    ap.add_argument("--port", type=int, default=21512)
    ap.add_argument("--renderer", type=int, default=13,
                    help="[EmuCore/GS] Renderer in the scratch ini: 13 Software (default), 14 Vulkan, "
                         "17 Metal (needs the Metal shaders), 11 Null")
    ap.add_argument("--boot-seconds", type=float, default=8.0, help="let the BIOS run this long")
    ap.add_argument("--full", action="store_true", help="exercise every v1 command")
    a = ap.parse_args()

    app = a.app.resolve()
    binary = app / "Contents" / "MacOS" / "PCSX2"
    if not binary.exists():
        cands = list((app / "Contents" / "MacOS").glob("*"))
        if len(cands) != 1:
            raise SystemExit(f"cannot find the app binary in {app}")
        binary = cands[0]
    sources = [p for p in sorted(a.bios_dir.iterdir()) if p.is_file()] + [a.ini]
    before = {str(p): sha256(p) for p in sources}

    if a.scratch.exists():
        raise SystemExit(f"--scratch must not exist: {a.scratch}")
    a.scratch.mkdir(parents=True)
    report = {"app": str(app), "started": time.strftime("%Y-%m-%dT%H:%M:%S"), "results": []}
    results = report["results"]

    runlock = RunLock(a.lock, label="v1_smoke")
    if not runlock.try_acquire():
        raise SystemExit(f"lock held: {a.lock} (another emulator run is active)")
    # owner record (pcsx2dbg.sessions): `python3 -m pcsx2dbg.sessions list` shows this run
    try:
        record = SessionRecord.create(a.scratch.parent, a.scratch.name + "-v1smoke", a.scratch.resolve(),
                                      owner_identity("v1_smoke"), token_sha(runlock.token), a.lock)
    except BaseException:
        runlock.release()
        raise
    pid = None
    pid_start = None
    c = None
    rc = 1
    try:
        if emulator_pids(binary):
            raise Fail("an instance of this binary is already running")
        data = build_scratch(a.scratch, a.bios_dir, a.ini, a.renderer)
        log = a.scratch / "emulator.log"
        args = ["-datapath", str(data), "-nogui", "-fastboot", "-bios", "-logfile", str(log)]
        env = ["--env", f"PCSX2_MCP_PORT={a.port}"]
        t_launch = time.monotonic()
        subprocess.run(["open", "-g", "-j", "-n", *env, "-a", str(app), "--args", *args], check=True,
                       capture_output=True)
        deadline = time.monotonic() + 30
        while pid is None and time.monotonic() < deadline:
            p = own_pids(data)
            pid = max(p) if p else None
            time.sleep(0.05)
        if pid is None:
            raise Fail("process not found after launch")
        pid_start = proc_start(pid)
        record.add_emulator("smoke", pid, pid_start, a.port, None, a.scratch)
        hide(pid)
        report["listen_after_s"] = round(wait_listening(a.port, pid, 60) + 0, 3)
        c = Conn(a.port)
        # First call as early as possible: before the VM exists this shows the no-VM gate.
        early = c.call({"cmd": "read_memory", "address": 0xBFC00000, "length": 4})
        report["early_read_memory"] = early
        # Wait for the BIOS VM.
        t0 = time.monotonic()
        while time.monotonic() - t0 < 60:
            hide(pid)
            st = c.call({"cmd": "status"})
            if st["data"]["alive"]:
                break
            time.sleep(0.2)
        report["vm_alive_after_s"] = round(time.monotonic() - t_launch, 3)
        expect_keys("status", st, ["ok", "data"], results)
        expect_keys("status.data", st["data"], ["alive", "paused", "pc", "cycles"], results)
        check("status.alive", st["data"]["alive"] is True, results, st)
        check("status.pc fmt", bool(HEX32.match(st["data"]["pc"])), results, st)
        time.sleep(a.boot_seconds)
        hide(pid)
        st2 = c.call({"cmd": "status"})
        report["status"] = [st, st2]
        check("cycles advance", st2["data"]["cycles"] != st["data"]["cycles"], results,
              [st["data"]["cycles"], st2["data"]["cycles"]])

        v = c.call({"cmd": "version"})
        report["version"] = v
        expect_keys("version", v, ["ok", "server", "server_version", "protocol", "pcsx2_tag", "pcsx2_rev",
                                   "pcsx2_hash", "pcsx2_date", "arch", "build_type"], results)
        cap = c.call({"cmd": "capabilities"})
        report["capabilities"] = cap
        check("capabilities.ok", cap.get("ok") is True, results, cap)
        check("capabilities lists v1", all(x in cap["commands"] for x in V1_COMMANDS), results)

        h = c.call({"cmd": "help"})
        expect_keys("help (unknown command)", h, ["ok", "error", "available_commands"], results)
        check("available_commands == v1 list", h["available_commands"] == V1_COMMANDS, results,
              h["available_commands"])
        check("help error text", h["error"] == "Unknown command: help", results, h["error"])

        if a.full:
            run_full(c, results)
        c.close()
        rc = 0
    except Fail as e:
        report["error"] = str(e)
        if c is not None:
            report["last_request"] = c.last
    finally:
        # Only OUR emulator is ever signalled (recorded PID + start time); other
        # processes of the same binary belong to other sessions and are only reported.
        if pid is not None:
            terminate_pid(pid, pid_start)
            report["terminated"] = not alive(pid)
        report["processes_left"] = own_pids(data) if "data" in locals() else []
        others = [x for x in emulator_pids(binary) if x != pid]
        if others:
            report["other_sessions_processes"] = others
        record.delete()
        try:
            runlock.release()
        except Exception as e:  # noqa: BLE001
            report["lock_error"] = str(e)
        after = {str(p): sha256(p) for p in sources}
        report["sources_unchanged"] = before == after
        if before != after:
            rc = 2
        report["passed"] = rc == 0 and all(r["ok"] for r in results)
        (a.scratch / "smoke_report.json").write_text(json.dumps(report, indent=1))
        print(json.dumps({k: report.get(k) for k in ("passed", "error", "listen_after_s", "vm_alive_after_s",
                                                      "early_read_memory", "version", "terminated",
                                                      "processes_left", "sources_unchanged")}, indent=1))
        print(f"{sum(r['ok'] for r in results)}/{len(results)} checks passed; report: "
              f"{a.scratch / 'smoke_report.json'}")
    return 0 if report.get("passed") else 1


if __name__ == "__main__":
    sys.exit(main())
