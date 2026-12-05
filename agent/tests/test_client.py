#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: MIT
"""Busy or gone: what the client and the MCP bridge say when no reply comes.

No emulator, no BIOS, no game (about 15 s).  The "emulator" is a fake
DebugServer in a child process: one thread per connection like the real one,
commands that answer late, never, with a stalled blob or with garbage, and a
listener that can be closed while the process lives.  The real client code
(pcsx2dbg.client), a launcher Instance around the fake's PID, and the MCP
bridge over stdio run against it.

  * busy: a request that outlives its timeout while the process is alive
    raises EmulatorBusy (a TimeoutError) that names the command, how long it
    waited, the VM's state, and how to wait (`run_wait {run_seq}`) or
    interrupt (`halt`); a server that accepts but answers nothing, and a live
    process whose port is closed, are busy too, never gone;
  * gone: a dead process raises EmulatorGone (a ConnectionError) with its exit
    status, the cause (a signal; the lease, read from its last words) and the
    last log lines; a port nobody listens on says so;
  * no late reply is ever read as the answer to a newer request: after a
    timeout, a stalled blob, a garbage line or an interrupt, the next request
    gets its own answer;
  * an idle connection that the server dropped is reopened once, silently;
  * the MCP bridge turns both errors into a structured reply (`error: busy` /
    `error: gone`, `next`), not "timed out".

    python3 agent/tests/test_client.py
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
AGENT = HERE.parent
sys.path.insert(0, str(AGENT / "python"))

from pcsx2dbg.client import AgentDebugError, Client, EmulatorBusy, EmulatorGone  # noqa: E402
from pcsx2dbg.launcher import Instance, LaunchConfig  # noqa: E402

RESULTS: list[bool] = []


SKIPPED: list[str] = []


def skipped(name: str, why: str) -> None:
    """A check this system cannot make: printed with its reason, never counted as passed."""
    SKIPPED.append(name)
    print(f"[SKIP] {name}: {why}", flush=True)


def ok(name: str, cond, detail=None) -> bool:
    RESULTS.append(bool(cond))
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f"  {detail}" if detail is not None and not cond else ""),
          flush=True)
    return bool(cond)


FAKE = r'''
import json, os, socket, sys, threading, time
mode = sys.argv[1]
srv = socket.socket(); srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("127.0.0.1", 0)); srv.listen(16)
print(os.getpid(), srv.getsockname()[1], flush=True)
state = {"vm": True, "paused": False, "pc": "0x00100000", "vsync": 100, "tick": 5, "run_seq": 7, "last_stop_seq": 6}
seen = {"closed": 0}

def handle(c):
    f = c.makefile("rwb")
    try:
        for line in f:
            req = json.loads(line); cmd = req.get("cmd")
            if mode == "hung":
                time.sleep(3600)
            if cmd == "heartbeat":
                if not state["paused"]:
                    state["vsync"] += 1
                rep = {"ok": True, "lease_s": 900, "vsync": state["vsync"]}
            elif cmd == "state":
                rep = {"ok": True, **state}
            elif cmd == "hello":
                rep = {"ok": True, "server": "pcsx2-agentdebug", "server_version": sys.argv[2],
                       "emulator": {}, "instance": {"pid": os.getpid(), "root": None}}
            elif cmd == "set":
                state.update(req.get("values", {})); rep = {"ok": True}
            elif cmd == "seen":
                rep = {"ok": True, **seen}
            elif cmd in ("run", "step_ticks", "state_save", "slow"):
                time.sleep(req.get("delay", 1.0)); rep = {"ok": True, "late": req.get("tag", cmd)}
            elif cmd == "blob_stall":
                f.write(b'{"ok":true,"blob":1000}\n' + b"x" * 10); f.flush()
                time.sleep(req.get("delay", 1.0)); f.write(b"x" * 990); f.flush(); continue
            elif cmd == "garbage":
                f.write(b"this is not json\n{\"ok\":true,\"stale\":1}\n"); f.flush(); continue
            elif cmd == "close_after":
                f.write(b'{"ok":true,"echo":"closing"}\n'); f.flush(); c.close(); return
            elif cmd == "close_listener":
                # Linux keeps a listening socket accepting while a thread is blocked in
                # accept() on it; shutdown() ends that (macOS refuses it: not connected).
                try:
                    srv.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                srv.close(); rep = {"ok": True}
            elif cmd == "mem_read":
                rep = {"ok": False, "error": "unmapped"}
            else:
                rep = {"ok": True, "echo": req.get("tag")}
            f.write(json.dumps(rep).encode() + b"\n"); f.flush()
    except Exception:
        pass
    finally:
        seen["closed"] += 1

while True:
    try:
        c, _ = srv.accept()
    except OSError:
        time.sleep(3600)
    threading.Thread(target=handle, args=(c,), daemon=True).start()
'''


def start_fake(tmp: Path, mode: str = "normal", version: str | None = None) -> tuple[subprocess.Popen, int]:
    import pcsx2dbg
    script = tmp / "fake_debugserver.py"
    if not script.exists():
        script.write_text(FAKE)
    p = subprocess.Popen([sys.executable, str(script), mode, version or pcsx2dbg.__version__],
                         stdout=subprocess.PIPE, text=True)
    pid, port = (int(x) for x in p.stdout.readline().split())
    return p, port


def instance_for(tmp: Path, name: str, p: subprocess.Popen, port: int) -> Instance:
    """A launcher Instance around a fake: its process, a log and a stderr log."""
    d = tmp / name
    d.mkdir()
    inst = Instance(name, port, p.pid, d, LaunchConfig(lease_s=900), 28011, root=d / "root", log=d / f"{name}.log")
    inst.proc = p
    inst.log.write_text("".join(f"log line {i}\n" for i in range(30)))
    return inst


class MCP:
    def __init__(self, env: dict):
        self.p = subprocess.Popen([sys.executable, str(AGENT / "mcp-server" / "pcsx2_agent_mcp.py")],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env)
        self.id = 0
        self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                "clientInfo": {"name": "t", "version": "0"}})

    def rpc(self, method, params=None):
        self.id += 1
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.id, "method": method, "params": params or {}}) + "\n")
        self.p.stdin.flush()
        return json.loads(self.p.stdout.readline())

    def tool(self, _tool, **args):
        r = self.rpc("tools/call", {"name": _tool, "arguments": args})["result"]
        text = r["content"][0]["text"]
        return r["isError"], (json.loads(text) if text.startswith(("{", "[")) else text)

    def close(self):
        self.p.stdin.close()
        self.p.wait(30)


def main() -> int:
    tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="pcsx2agent-client-")))
    procs: list[subprocess.Popen] = []
    try:
        run(tmp, procs)
    finally:
        for p in procs:                      # this test's own children, by their Popen objects
            if p.poll() is None:
                p.kill()
            p.wait(10)
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"{sum(RESULTS)}/{len(RESULTS)} checks passed" + (f", {len(SKIPPED)} skipped (see [SKIP])" if SKIPPED else ""))
    return 0 if all(RESULTS) else 1


def run(tmp: Path, procs: list) -> None:
    p, port = start_fake(tmp)
    procs.append(p)
    inst = instance_for(tmp, "a", p, port)
    c = inst.client()
    ok("a normal request", c.call("echo", tag=1)["echo"] == 1)

    # ---- busy: a run that outlives the client's timeout
    t0 = time.monotonic()
    try:
        c.call("run", until={"vsyncs": 100000}, delay=1.2, tag="LATE-RUN", timeout=0.3)
        e = None
    except EmulatorBusy as ex:
        e = ex
    took = time.monotonic() - t0
    info = e.info if e else {}
    ok("a run that outlives its timeout raises EmulatorBusy, which is a TimeoutError, not gone",
       isinstance(e, TimeoutError) and info.get("error") == "busy", repr(e))
    ok("busy says what was asked and for how long",
       info.get("cmd", "").startswith("run ") and "vsyncs" in info["cmd"] and 0.2 < info.get("waited_s", 0) < 1.0
       and info.get("process") == {"pid": p.pid, "alive": True}, info)
    ok("busy reports the VM's state: running, advancing, the run in progress and its run_seq",
       info.get("responding") and info.get("state", {}).get("paused") is False and info.get("advancing") is True
       and info.get("run_in_progress") is True and info.get("run_seq") == 7, info)
    ok("busy says how to wait and how to interrupt",
       any("run_wait {run_seq: 7" in n for n in info.get("next", [])) and any("halt" in n for n in info["next"])
       and "late reply is discarded" in info.get("message", ""), info.get("next"))
    ok("the diagnosis itself is quick (under 2 s on top of the timeout)", took < 2.3, took)
    r = c.call("echo", tag=2)
    ok("the next request gets its own answer, not the late reply", r.get("echo") == 2 and "late" not in r, r)
    time.sleep(1.3)                          # the late reply has been sent by now, into the closed connection
    r3, r4 = c.call("echo", tag=3), c.call("state")
    ok("... and still does after the late reply was sent", r3.get("echo") == 3 and r4.get("run_seq") == 7, (r3, r4))
    ok("the server saw the timed-out connection closed", c.call("seen")["closed"] >= 1)

    # ---- busy: the run ended while nobody waited
    c.call("set", values={"paused": True, "last_stop_seq": 7})
    try:
        c.call("step_ticks", ticks=5, delay=0.8, timeout=0.2)
        info = {}
    except EmulatorBusy as ex:
        info = ex.info
    ok("a run that ended after the timeout: the VM is paused, run_wait returns its stop at once",
       info.get("run_in_progress") is False and "paused now" in info.get("message", "")
       and any("run_wait {run_seq: 7}" in n for n in info.get("next", [])), info)
    c.call("set", values={"paused": False, "last_stop_seq": 6})

    # ---- busy: a command that is not a run
    try:
        c.call("state_save", path="x.p2s", delay=0.8, timeout=0.2)
        info = {}
    except EmulatorBusy as ex:
        info = ex.info
    ok("a slow command that is not a run: it may still complete; check its effect before repeating",
       info.get("error") == "busy" and "run_in_progress" not in info and "may still be carried out" in info["message"]
       and any("before repeating" in n for n in info["next"]), info)
    ok("payloads never appear in the error (only the command and its small parameters)",
       "path" in info.get("cmd", "") and len(info.get("cmd", "")) <= 160, info.get("cmd"))

    # ---- no late reply after a stalled blob, garbage, or an interrupt
    try:
        c.call_blob("blob_stall", delay=0.8, timeout=0.2)
        stalled = False
    except EmulatorBusy:
        stalled = True
    r = c.call("echo", tag=4)
    ok("a blob that stalls mid-way raises busy, and the next request is not fed its remaining bytes",
       stalled and r.get("echo") == 4, r)
    try:
        c.call("garbage")
        bad = False
    except ValueError:
        bad = True
    r = c.call("echo", tag=5)
    ok("a reply that is not JSON raises, and the line that followed it is not read as the next answer",
       bad and r.get("echo") == 5 and "stale" not in r, r)

    class Interrupt(BaseException):
        pass

    def interrupting(signum, frame):
        raise Interrupt()
    name = "a request interrupted from outside (a signal) leaves no half-read reply for the next one"
    if hasattr(signal, "SIGALRM") and hasattr(signal, "setitimer"):
        old = signal.signal(signal.SIGALRM, interrupting)
        signal.setitimer(signal.ITIMER_REAL, 0.2)
        try:
            c.call("slow", delay=0.8, tag="INTERRUPTED", timeout=5)
            interrupted = False
        except Interrupt:
            interrupted = True
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, old)
        r = c.call("echo", tag=6)
        time.sleep(0.8)
        r2 = c.call("echo", tag=7)
        ok(name, interrupted and r.get("echo") == 6 and r2.get("echo") == 7, (r, r2))
    else:
        # Windows: no timer signal, and Python delivers no signal to a thread blocked
        # in a socket read there, so the test has no way to interrupt the request.
        skipped(name, "this system has no SIGALRM / setitimer to interrupt a blocked socket read with")

    # ---- an idle connection that was dropped is reopened once
    ok("a server error reply is still an AgentDebugError with the server's text",
       _raises(lambda: c.call("mem_read", addr=0), AgentDebugError, "unmapped"))
    c.call("close_after")
    r = c.call("echo", tag=8)
    ok("an idle connection the server dropped is reopened silently", r.get("echo") == 8, r)

    # ---- busy, not gone: a live process whose DebugServer does not answer
    hp, hport = start_fake(tmp, "hung")
    procs.append(hp)
    hinst = instance_for(tmp, "hung", hp, hport)
    try:
        hinst.client().call("state", timeout=0.3)
        info = {}
    except EmulatorBusy as ex:
        info = ex.info
    except EmulatorGone as ex:
        info = ex.info
    ok("a live process that accepts connections but answers nothing is busy (not gone), and says so",
       info.get("error") == "busy" and info.get("responding") is False
       and "does not answer either" in info.get("message", "") and info["process"]["alive"], info)
    c.call("close_listener")
    fresh = Client(port, process_report=inst.process_report, connect_timeout=1)
    try:
        fresh.call("state", timeout=0.5)
        info = {}
    except (EmulatorBusy, EmulatorGone) as ex:
        info = ex.info
    ok("a live process whose port no longer accepts connections is busy (not gone)",
       info.get("error") == "busy" and "process is alive" in info.get("message", ""), info)
    ok("... while the connection that was already open still works", c.call("echo", tag=9).get("echo") == 9)

    # ---- gone: killed
    inst.stderr_log.write_text("[DebugServer] Listening on 127.0.0.1:1\n")
    p.kill()
    p.wait(10)
    try:
        c.call("state")
        e = None
    except EmulatorGone as ex:
        e = ex
    info = e.info if e else {}
    proc = info.get("process", {})
    ok("a killed emulator raises EmulatorGone, which is a ConnectionError",
       isinstance(e, ConnectionError) and info.get("error") == "gone" and proc.get("alive") is False, repr(e))
    # Windows has no signals: a killed or terminated process ends with exit code 1.
    posix = os.name == "posix"
    ok("gone reports the exit status and the cause",
       ((proc.get("exit") == {"signal": "SIGKILL"} and "SIGKILL" in proc.get("cause", "")) if posix
        else (proc.get("exit") == {"code": 1} and "status 1" in proc.get("cause", "")))
       and "is gone" in info.get("message", ""), proc)
    ok("gone carries the last log lines and where the log is",
       proc.get("log") == str(inst.log) and "log line 29" in proc.get("log_tail", [])
       and any("[DebugServer]" in ln for ln in proc["log_tail"]) and len(proc["log_tail"]) <= 12, proc.get("log_tail"))
    ok("gone says what to do next", any("launch a new instance" in n for n in info.get("next", [])), info.get("next"))
    again = _raises(lambda: c.call("state"), EmulatorGone, "is gone")
    ok("every later request says gone again, at once", again)

    # ---- gone: the lease ran out (read from the emulator's own last words)
    lp, lport = start_fake(tmp)
    procs.append(lp)
    linst = instance_for(tmp, "lease", lp, lport)
    linst.stderr_log.write_text("[AgentDebug] lease expired (900.2 s without a client request): exiting\n"
                                "[AgentDebug] lease: VM shut down after 0.12 s\n")
    lp.terminate()
    lp.wait(10)
    try:
        linst.client().call("state")
        info = {}
    except EmulatorGone as ex:
        info = ex.info
    ok("an emulator whose lease ran out: gone, and the cause says lease, not crash",
       "lease ran out" in info.get("process", {}).get("cause", "") and "nothing crashed" in info["process"]["cause"]
       and "lease" in info.get("message", ""), info)
    sp, sport = start_fake(tmp)
    procs.append(sp)
    sinst = instance_for(tmp, "shut", sp, sport)
    sinst.stderr_log.write_text("[AgentDebug] shutdown: VM shut down after 0.10 s\n")
    sp.terminate()
    sp.wait(10)
    rep = sinst.process_report()
    ok("a shutdown command is named as the cause", rep["cause"] == "a shutdown command ended it"
       and rep["exit"] == ({"signal": "SIGTERM"} if posix else {"code": 1}), rep)
    res = sinst.shutdown()
    ok("shutting an instance down that is already gone returns at once and signals nobody",
       res.get("already_gone") and res["alive_after"] is False and "signal" not in res, res)

    # ---- gone: nothing ever listened
    try:
        Client(sport, connect_timeout=1).call("hello")
        info = {}
    except EmulatorGone as ex:
        info = ex.info
    ok("a port nobody listens on: gone, without process details, pointing at the session list",
       info.get("error") == "gone" and "process" not in info and "nothing answers" in info.get("message", "")
       and any("sessions" in n for n in info.get("next", [])), info)
    ok("wait_listening on a dead process says gone with the log's last lines",
       _raises(lambda: linst.client().wait_listening(5, alive=linst.alive), EmulatorGone, "before the DebugServer listened"))

    # ---- the MCP bridge
    mp, mport = start_fake(tmp)
    procs.append(mp)
    env = dict(os.environ, PCSX2_AGENT_REPLY_SLACK_S="0.3", PCSX2_AGENT_SCRATCH=str(tmp / "mcp-scratch"),
               PCSX2_AGENT_LOCK=str(tmp / "mcp.lock"))
    m = MCP(env)
    try:
        op, oport = start_fake(tmp, version="0.3.0")
        procs.append(op)
        err, r = m.tool("pcsx2_attach", port=oport, name="old")
        ok("bridge: an engine too old for this client is refused at attach, with the reason and the remedy",
           err and "not attached" in str(r) and "0.3.0" in str(r) and "rebuild" in str(r), r)
        err, r = m.tool("pcsx2_instances")
        ok("bridge: ... and is not kept as an instance", not err and r["instances"] == [], r)
        err, r = m.tool("pcsx2_attach", port=oport, name="old", allow_incompatible_engine=True)
        ok("bridge: allow_incompatible_engine attaches anyway and reports the versions",
           not err and r["versions"]["compatible"] is False, r)
        err, r = m.tool("pcsx2_attach", port=mport, name="fake")
        ok("bridge: attach to the fake", not err and r.get("attached") == "fake", r)
        err, r = m.tool("pcsx2_run", until={"vsyncs": 50}, timeout_s=0.2)
        ok("bridge: a run that outlives timeout_s + slack is a structured busy reply, not 'timed out'",
           err and isinstance(r, dict) and r.get("error") == "busy" and r.get("run_in_progress") is True
           and any("pcsx2_run_wait" in n for n in r.get("next", [])) and any("pcsx2_halt" in n for n in r["next"]), r)
        err, r = m.tool("pcsx2_state_info")
        ok("bridge: the next tool call gets its own answer", not err and r.get("run_seq") == 7 and "late" not in r, r)
        time.sleep(1.1)
        err, r = m.tool("pcsx2_state_info")
        ok("bridge: ... also after the late reply was sent", not err and r.get("run_seq") == 7, r)
        mp.kill()
        mp.wait(10)
        err, r = m.tool("pcsx2_state_info")
        ok("bridge: a dead emulator is a structured gone reply that says what to do",
           err and isinstance(r, dict) and r.get("error") == "gone" and any("pcsx2_launch" in n for n in r.get("next", []))
           and {"name": "fake", "attached": True} in r.get("bridge", {}).get("removed_instances", []), r)
        err, r = m.tool("pcsx2_state_info")
        ok("bridge: afterwards the dead instance is forgotten (no instance, launch or attach again)",
           err and "no instance" in str(r), r)
    finally:
        m.close()
    ok("the test's lock and scratch were never created by attach-only calls",
       not (tmp / "mcp.lock").exists(), list(tmp.iterdir()))


def _raises(fn, exc, text: str) -> bool:
    try:
        fn()
    except exc as e:
        return text in str(e)
    return False


if __name__ == "__main__":
    sys.exit(main())
