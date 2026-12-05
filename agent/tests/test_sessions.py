#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: MIT
"""Session ownership test: never stop what you did not start.

Headless, no game, no emulator, no BIOS: each "emulator" is a tiny fake
DebugServer (it answers `hello` with its own PID and exits on `shutdown`), so
the real launcher code paths (Session, Instance.shutdown, the owner records,
the run lock, list / stop / reap) run against processes with real PIDs.
Everything lives in a private folder: TMPDIR, the scratch bases, the session
registry and the run lock all point inside --scratch, so the real run lock and
other agents' sessions are never read or touched.  About 10 s.

    python3 agent/tests/test_sessions.py --scratch "$TMPDIR/pcsx2dbg-sessions-test"

Checks:
  * two sessions in parallel (A holds the run lock, B runs as a lane without
    it); B taking the held lock fails fast; B stopping A by session id is
    refused, the CLI `stop` from an unrelated process is refused, a wrong
    token is refused, and A's emulator stays alive through all of it;
  * a stray RunLock.release() and an old-style rmdir cannot remove A's lock;
  * a forked child that inherited A's Session object cannot close it;
  * an Instance whose port is served by ANOTHER emulator never sends it the
    shutdown command (the DebugServer's PID must match the recorded one);
  * the reaper leaves live sessions alone, leaves an orphan (owner dead,
    emulator alive) alone, and removes it only once its emulator is gone;
  * `stop` with the session's token works from another process;
  * a run lock whose holder died is removed only by `reap --locks`, and a
    lock with a live holder is kept;
  * lanes: lock_held_by_ancestor is true in the holder's child, false elsewhere;
  * at the end no record, no lock and no fake emulator is left.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
PY = HERE.parent / "python"
sys.path.insert(0, str(PY))
IS_WIN = os.name == "nt"
_detached: list[subprocess.Popen] = []

FAKE_EMULATOR = r'''
import json, os, socket, sys, time
srv = socket.socket(); srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("127.0.0.1", 0)); srv.listen(8)
print(os.getpid(), srv.getsockname()[1], flush=True)
sys.stdout.close(); os.close(1)
deadline = time.time() + 120          # a lease: the fake exits by itself
srv.settimeout(1.0)
while time.time() < deadline:
    try:
        c, _ = srv.accept()
    except socket.timeout:
        continue
    f = c.makefile("rwb")
    for line in f:
        req = json.loads(line)
        if req.get("cmd") == "hello":
            rep = {"ok": True, "instance": {"pid": os.getpid()}}
        elif req.get("cmd") == "shutdown":
            f.write(b'{"ok":true,"note":"exit requested"}\n'); f.flush(); c.close(); sys.exit(0)
        else:
            rep = {"ok": True}
        f.write(json.dumps(rep).encode() + b"\n"); f.flush()
    c.close()
'''


def start_fake(root: Path) -> tuple[int, int]:
    """A fake emulator, started in the background by a shell that exits at once,
    so (like the real one launched through `open`) it is nobody's child here
    and outlives its owner.  Returns (pid, port)."""
    script = root / "fake_emulator.py"
    if not script.exists():
        script.write_text(FAKE_EMULATOR)
    if IS_WIN:
        # No shell to background it and no process sessions: a detached process in
        # its own group.  It stays this process's child by PID only (Windows does
        # not end children with their parent).  The PID it prints is its own, which
        # in a virtual environment is not Popen's (python.exe there is a launcher).
        p = subprocess.Popen([sys.executable, str(script)], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             text=True, creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)
        pid, port = (int(x) for x in p.stdout.readline().split())
        p.stdout.close()
        _detached.append(p)      # keep the handle: no "still running" warning, no wait
        return pid, port
    p = subprocess.Popen(["/bin/sh", "-c", 'exec 0</dev/null; "$0" "$1" &', sys.executable, str(script)],
                         stdout=subprocess.PIPE, text=True, start_new_session=True)
    pid, port = (int(x) for x in p.stdout.readline().split())
    p.stdout.close()
    p.wait(10)
    return pid, port


# ---------------------------------------------------------------- owner process

def owner_main(a) -> None:
    """A session owner: opens a launcher Session, 'launches' a fake emulator,
    reports, then obeys commands on stdin."""
    from pcsx2dbg import sessions
    from pcsx2dbg.launcher import Instance, LaunchConfig, LaunchError, Session
    root = Path(a.root)
    lock = Path(a.lock) if a.lock else None
    out = {"label": a.owner}
    if a.try_lock:
        try:
            Session(scratch_base=a.base, lock=Path(a.try_lock), label=a.owner + "-trylock").open()
            out["try_lock"] = "acquired"
        except LaunchError as e:
            out["try_lock"] = f"refused: {e}"
    s = Session(scratch_base=a.base, lock=lock, label=a.owner)
    s.open()
    pid, port = start_fake(root)
    inst = Instance("fake", port, pid, s.dir, LaunchConfig(), 28011)
    s.instances["fake"] = inst
    s.record.add_emulator("fake", pid, inst.start, port, 28011, s.dir, 120)
    out.update(session_id=s.id, token=s.token, emu_pid=pid, port=port, pid=os.getpid())
    print(json.dumps(out), flush=True)
    for line in sys.stdin:
        cmd = line.split()
        res: dict = {"cmd": cmd[0]}
        if cmd[0] == "stop":                       # try to stop another session by id
            try:
                res["result"] = sessions.stop_session(cmd[1])
            except sessions.OwnershipError as e:
                res["refused"] = str(e)
        elif cmd[0] == "stray-release":           # try to remove a lock we never took
            rl = sessions.RunLock(Path(cmd[1]))
            try:
                rl.release()
                res["result"] = "released"
            except sessions.OwnershipError as e:
                res["refused"] = str(e)
            try:
                os.rmdir(cmd[1])                  # the old-style release
                res["rmdir"] = "removed"
            except OSError as e:
                res["rmdir"] = f"failed: {e.strerror}"
        elif cmd[0] == "fork-close":              # a forked child must not close our session
            child = os.fork()
            if child == 0:
                try:
                    s.close()
                    os._exit(0)
                except sessions.OwnershipError:
                    os._exit(3)
                except BaseException:  # noqa: BLE001
                    os._exit(4)
            _, status = os.waitpid(child, 0)
            res["child_exit"] = os.waitstatus_to_exitcode(status)
        elif cmd[0] == "lane-check":              # a child of the lock holder
            r = subprocess.run([sys.executable, "-c",
                                "import sys; sys.path.insert(0, sys.argv[1]); from pcsx2dbg import sessions; "
                                "from pathlib import Path; print(sessions.lock_held_by_ancestor(Path(sys.argv[2])))",
                                str(PY), cmd[1]], capture_output=True, text=True)
            res["child_sees_lock_held"] = r.stdout.strip() == "True"
        elif cmd[0] == "close":
            res["result"] = s.close()
            print(json.dumps(res), flush=True)
            return
        elif cmd[0] == "crash":                   # die without closing anything
            os._exit(0)
        elif cmd[0] == "crash-all":               # our emulator dies too, then we die unclosed
            sessions.terminate_pid(pid, inst.start, grace=5)
            os._exit(0)
        elif cmd[0] == "take-lock-and-crash":
            sessions.RunLock(Path(cmd[1]), label=a.owner + "-lock").acquire()
            os._exit(0)
        print(json.dumps(res), flush=True)


class Owner:
    def __init__(self, label: str, root: Path, base: Path, lock: Path | None, try_lock: Path | None = None):
        args = [sys.executable, str(Path(__file__).resolve()), "--owner", label, "--root", str(root),
                "--base", str(base)]
        if lock:
            args += ["--lock", str(lock)]
        if try_lock:
            args += ["--try-lock", str(try_lock)]
        self.p = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        line = self.p.stdout.readline()
        if not line:
            raise RuntimeError(f"owner {label} did not start")
        self.info = json.loads(line)

    def cmd(self, text: str) -> dict:
        self.p.stdin.write(text + "\n")
        self.p.stdin.flush()
        line = self.p.stdout.readline()
        return json.loads(line) if line else {}

    def crash(self, text: str = "crash") -> None:
        self.p.stdin.write(text + "\n")
        self.p.stdin.flush()
        self.p.wait(30)


# ---------------------------------------------------------------- the test

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scratch", type=Path)
    ap.add_argument("--owner")
    ap.add_argument("--root")
    ap.add_argument("--base")
    ap.add_argument("--lock")
    ap.add_argument("--try-lock")
    a = ap.parse_args()
    if a.owner:
        owner_main(a)
        return 0
    if not a.scratch:
        ap.error("--scratch is required")
    root = Path(os.path.realpath(a.scratch))
    if root.exists():
        raise SystemExit(f"--scratch must not exist: {root}")
    if (Path.home() / "Documents").resolve() in root.parents:
        raise SystemExit("--scratch must be outside ~/Documents")
    tmp = root / "tmp"
    tmp.mkdir(parents=True)
    # Everything private: TMPDIR, scratch bases, registry, the run lock.
    for k in ("PCSX2_AGENT_SCRATCH", "PCSX2_SESSIONS_REGISTRY", "PCSX2_AGENT_SCRATCH_BASES", "PCSX2_AGENT_OWNER_LABEL"):
        os.environ.pop(k, None)
    os.environ["TMPDIR"] = str(tmp)
    lock = tmp / "run.lock"
    os.environ["PCSX2_AGENT_LOCK"] = str(lock)
    base = tmp / "pcsx2-agent"
    sys.path.insert(0, str(HERE))
    from test_bios import Checks  # noqa: E402
    from pcsx2dbg import sessions  # noqa: E402
    from pcsx2dbg.launcher import Instance, LaunchConfig  # noqa: E402
    T = Checks()
    t0 = time.monotonic()
    owners: list[Owner] = []
    fakes: list[tuple[int, str | None]] = []
    rc = 1
    try:
        # ---- two sessions in parallel
        A = Owner("owner-A", root, base, lock)
        owners.append(A)
        B = Owner("owner-B", root, base, None, try_lock=lock)
        owners.append(B)
        fakes += [(A.info["emu_pid"], sessions.proc_start(A.info["emu_pid"])),
                  (B.info["emu_pid"], sessions.proc_start(B.info["emu_pid"]))]
        T.ok("B cannot take the run lock A holds (fails fast)", B.info["try_lock"].startswith("refused: run lock held"),
             B.info["try_lock"])
        lk = sessions.describe_lock(lock)
        T.ok("the run lock records its owner PID and label",
             lk["held"] and lk["owner"]["pid"] == A.info["pid"] and lk["owner"]["label"] == "owner-A", lk)
        lst = {s["session_id"]: s for s in sessions.list_sessions()["sessions"]}
        a_rec = lst.get(A.info["session_id"], {})
        T.ok("list: both sessions with owner, emulator PID, alive",
             a_rec.get("owner_pid") == A.info["pid"] and a_rec.get("owner_alive")
             and a_rec["emulators"][0]["pid"] == A.info["emu_pid"] and a_rec["emulators"][0]["alive"]
             and B.info["session_id"] in lst, lst)

        r = B.cmd(f"stop {A.info['session_id']}")
        T.ok("B stopping A's session by id is refused", "refused" in r, r)
        T.ok("A's emulator is still alive after B's attempt", sessions.proc_alive(*fakes[0]))
        cli = subprocess.run([sys.executable, "-m", "pcsx2dbg.sessions", "stop", A.info["session_id"]],
                             cwd=str(PY), capture_output=True, text=True)
        T.ok("CLI stop from an unrelated process is refused (exit 2)",
             cli.returncode == 2 and "refused" in cli.stderr, (cli.returncode, cli.stderr[-300:]))
        cli = subprocess.run([sys.executable, "-m", "pcsx2dbg.sessions", "stop", A.info["session_id"],
                              "--token", B.info["token"]], cwd=str(PY), capture_output=True, text=True)
        T.ok("CLI stop with another session's token is refused", cli.returncode == 2, cli.stderr[-300:])
        T.ok("A's emulator is still alive after the refused stops", sessions.proc_alive(*fakes[0]))

        r = B.cmd(f"stray-release {lock}")
        T.ok("a stray RunLock.release() on A's lock is refused", "refused" in r, r)
        T.ok("an old-style rmdir cannot remove A's owned lock", r.get("rmdir", "").startswith("failed"), r)
        T.ok("the lock is still A's", sessions.describe_lock(lock).get("owner", {}).get("pid") == A.info["pid"])

        if hasattr(os, "fork"):
            r = A.cmd("fork-close")
            T.ok("a forked child cannot close A's session (OwnershipError)", r.get("child_exit") == 3, r)
            T.ok("A's emulator is still alive after the forked child's attempt", sessions.proc_alive(*fakes[0]))
        else:
            print("  (no os.fork on this system: the two forked-child checks do not apply)")

        # an Instance whose recorded PID is not the process serving its port
        sp = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        own_start = sessions.proc_start(sp.pid)
        bogus = Instance("bogus", A.info["port"], sp.pid, tmp, LaunchConfig(), 28011, start=own_start)
        res = bogus.shutdown(timeout=1)
        sp.wait(10)
        T.ok("Instance.shutdown never sends 'shutdown' to a port served by another PID",
             "shutdown_cmd_skipped" in res and sessions.proc_alive(*fakes[0]), res)

        r = A.cmd(f"lane-check {lock}")
        T.ok("lanes: a child of the lock holder sees the lock held", r.get("child_sees_lock_held") is True, r)
        T.ok("lanes: an unrelated process does not", sessions.lock_held_by_ancestor(lock) is False)

        rp = sessions.reap()
        kept = {k["session_id"] for k in rp["kept"]}
        T.ok("reaper leaves both live sessions alone",
             {A.info["session_id"], B.info["session_id"]} <= kept and not rp["removed"], rp)
        T.ok("both emulators alive after the reap", all(sessions.proc_alive(*f) for f in fakes[:2]))

        # ---- stop with the session's token (another process, deliberate)
        cli = subprocess.run([sys.executable, "-m", "pcsx2dbg.sessions", "stop", B.info["session_id"],
                              "--token", B.info["token"]], cwd=str(PY), capture_output=True, text=True)
        out = json.loads(cli.stdout) if cli.returncode == 0 else {}
        T.ok("stop with the session's own token works", cli.returncode == 0 and out.get("authorized_as") == "token"
             and out["emulators"][0].get("shutdown_cmd") is True, (cli.returncode, cli.stdout[-400:], cli.stderr[-300:]))
        T.ok("B's emulator exited through the shutdown command", not sessions.proc_alive(*fakes[1]))
        r = B.cmd("close")
        T.ok("B closes cleanly after the external stop", r.get("cmd") == "close", r)

        # ---- orphan: owner dies, emulator lives on
        C = Owner("owner-C", root, base, None)
        owners.append(C)
        fakes.append((C.info["emu_pid"], sessions.proc_start(C.info["emu_pid"])))
        C.crash()
        rp = sessions.reap()
        st = next((s for s in sessions.list_sessions()["sessions"] if s["session_id"] == C.info["session_id"]), {})
        T.ok("reaper keeps an orphan (owner dead, emulator alive)",
             C.info["session_id"] in {k["session_id"] for k in rp["kept"]} and sessions.proc_alive(*fakes[2]), rp)
        T.ok("list marks it as an orphan", str(st.get("state", "")).startswith("orphan"), st)
        try:
            sessions.stop_session(C.info["session_id"])
            T.ok("an orphan cannot be stopped without its token", False)
        except sessions.OwnershipError:
            T.ok("an orphan cannot be stopped without its token", True)
        res = sessions.stop_session(C.info["session_id"], token=C.info["token"])
        T.ok("the orphan's own token stops it", not sessions.proc_alive(*fakes[2]), res)
        # the record was removed by stop; recreate the 'emulator gone, owner dead' case for the reaper
        D = Owner("owner-D", root, base, None)
        owners.append(D)
        fakes.append((D.info["emu_pid"], sessions.proc_start(D.info["emu_pid"])))
        D.crash("crash-all")
        d_dir = next(s["dir"] for s in sessions.list_sessions()["sessions"] if s["session_id"] == D.info["session_id"])
        rp = sessions.reap()
        T.ok("reaper removes a session whose owner is dead and whose emulator is gone",
             D.info["session_id"] in {k["session_id"] for k in rp["removed"]} and not Path(d_dir).exists(), rp)
        T.ok("reaper still leaves A alone", A.info["session_id"] in {k["session_id"] for k in rp["kept"]}
             and sessions.proc_alive(*fakes[0]))

        # ---- the lock reaper
        rp = sessions.reap(locks=True, dry_run=True)
        T.ok("reap --locks keeps a lock whose holder is alive", "lock_removed" not in rp, rp)
        r = A.cmd("close")
        T.ok("A closes: its emulator exits", not sessions.proc_alive(*fakes[0]), r)
        T.ok("A's close released its lock", not lock.exists())
        E = Owner("owner-E", root, base, None)
        owners.append(E)
        fakes.append((E.info["emu_pid"], sessions.proc_start(E.info["emu_pid"])))
        E.crash(f"take-lock-and-crash {lock}")
        T.ok("a dead holder's lock stays without --locks",
             lock.exists() and "lock_removed" not in sessions.reap(), sessions.describe_lock(lock))
        rp = sessions.reap(locks=True)
        T.ok("reap --locks keeps a dead holder's lock while a recorded emulator lives",
             lock.exists() and "lock_removed" not in rp, rp)
        sessions.stop_session(E.info["session_id"], token=E.info["token"])
        rp = sessions.reap(locks=True)
        T.ok("reap --locks removes a dead holder's lock once no recorded emulator lives",
             rp.get("lock_removed") == str(lock) and not lock.exists(), rp)

        left = sessions.list_sessions()
        T.ok("nothing left: no records, no lock", not left["sessions"] and not left["lock"]["held"], left)
        T.ok("no fake emulator left", not any(sessions.proc_alive(*f) for f in fakes))
        rc = 0 if T.passed else 1
    finally:
        for o in owners:
            if o.p.poll() is None:
                try:
                    o.p.stdin.close()
                except OSError:
                    pass
                o.p.terminate()          # our own child processes
                o.p.wait(10)
        for pid, start in fakes:
            sessions.terminate_pid(pid, start, grace=2)   # only the fakes this test started
        T.metric("seconds", round(time.monotonic() - t0, 1))
        if root.is_dir() and not root.is_symlink():
            shutil.rmtree(root)
    print(f"{sum(r['ok'] for r in T.results)}/{len(T.results)} checks passed")
    return rc


if __name__ == "__main__":
    sys.exit(main())
