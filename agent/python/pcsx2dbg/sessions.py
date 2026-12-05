# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: MIT
"""Session ownership: who started each emulator, and who may stop it.

Rule: never stop what you did not start.  Several agents may share one machine,
the run lock and the scratch folders, and a PID picked from a process listing
may be another agent's emulator.  So:

  * every launcher Session writes an owner record next to its scratch folder,
    ``<scratch base>/<session id>.session.json``, at open, updates it at every
    launch and removes it at close.  It names the creating process (PID, its
    start time, parent PID, a caller label, the command line), a hash of the
    session's secret token, the run lock it holds and every emulator it started
    (PID, start time, DebugServer port, PINE slot).  A pointer to the record is
    kept in ``<temp dir>/pcsx2-sessions-registry`` so ``list`` finds sessions in
    any scratch base;
  * the run lock (a directory, taken with mkdir) carries ``owner.json`` with the
    holder's PID, start time, label and token hash.  Only the holder may remove
    it (``RunLock.release`` refuses otherwise); an old-style empty lock can no
    longer be removed by a stray ``rmdir`` of somebody else once it is owned,
    because a directory with a file in it does not rmdir;
  * every stop path checks ownership by session id: the caller must be the
    creating process (same PID and start time), a descendant of it, or present
    the session's token.  Targets are the PIDs recorded at launch, re-checked by
    start time (no PID reuse) and, before the shutdown command, by the PID the
    DebugServer itself reports.  Nothing is ever chosen from a process listing;
  * the reaper removes only sessions whose owner process is dead AND whose
    emulators are all gone.  An orphaned emulator (owner dead, emulator alive)
    is left alone: its lease ends it by itself.

Command line (no game, no emulator needed):

    python3 -m pcsx2dbg.sessions list          (after `pip install -e agent/python`)
    ... -m pcsx2dbg.sessions reap [--dry-run] [--locks]
    ... -m pcsx2dbg.sessions stop <session id> [--token T] [--rm-scratch]
    ... -m pcsx2dbg.sessions lock
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

try:                                # optional; required on Windows (no `ps`)
    import psutil
except ImportError:                 # pragma: no cover
    psutil = None

IS_WIN = os.name == "nt"

RECORD_SUFFIX = ".session.json"
LOCK_OWNER = "owner.json"
RECORD_VERSION = 1


class OwnershipError(RuntimeError):
    """The caller does not own the session or lock it tried to stop or remove."""


# ---------------------------------------------------------------- locations

def _tmpdir() -> Path:
    """The per-user temp folder ($TMPDIR on macOS/Linux, %TEMP% on Windows), real path."""
    # Read the environment each time (tempfile caches its first answer), so a
    # caller that points TMPDIR at a private folder is followed.
    v = os.environ.get("TMPDIR") or (os.environ.get("TEMP") if IS_WIN else None) or tempfile.gettempdir()
    return Path(os.path.realpath(v))


def default_scratch() -> Path:
    """$PCSX2_AGENT_SCRATCH, else <temp dir>/pcsx2-agent."""
    v = os.environ.get("PCSX2_AGENT_SCRATCH")
    return Path(os.path.realpath(os.path.expanduser(v))) if v else _tmpdir() / "pcsx2-agent"


def default_lock() -> Path:
    """$PCSX2_AGENT_LOCK, else <temp dir>/pcsx2-agent.lock: one run lock for every
    agent of this user on this machine. A project that wants its own lock (for
    example inside its build folder) sets the variable for all of its tools."""
    v = os.environ.get("PCSX2_AGENT_LOCK")
    return Path(os.path.expanduser(v)) if v else _tmpdir() / "pcsx2-agent.lock"


def registry_dir() -> Path:
    v = os.environ.get("PCSX2_SESSIONS_REGISTRY")
    return Path(os.path.realpath(v)) if v else _tmpdir() / "pcsx2-sessions-registry"


def known_bases(extra: list[Path] | None = None) -> list[Path]:
    """Scratch bases to scan: the given ones, $PCSX2_AGENT_SCRATCH, every
    <temp dir>/pcsx2-agent* folder and $PCSX2_AGENT_SCRATCH_BASES (os.pathsep
    separated)."""
    out: list[Path] = []
    cands = list(extra or []) + [default_scratch()]
    cands += sorted(p for p in _tmpdir().glob("pcsx2-agent*") if p.is_dir() and p.suffix != ".lock")
    cands += [Path(x) for x in os.environ.get("PCSX2_AGENT_SCRATCH_BASES", "").split(os.pathsep) if x]
    for p in cands:
        rp = Path(os.path.realpath(p))
        if rp not in out:
            out.append(rp)
    return out


# ---------------------------------------------------------------- processes

def _need_psutil():
    if psutil is None:
        raise RuntimeError("process checks on Windows need the psutil package: pip install psutil "
                           "(or pip install -e 'agent/python[windows]')")
    return psutil


def proc_start(pid: int | None) -> str | None:
    """The process's start time (None = no such process, or a zombie).  PID plus
    start time identifies a process; a PID alone can be reused.  POSIX: as `ps`
    prints it; Windows: psutil's creation time (UNVERIFIED on Windows)."""
    if not pid or pid <= 0:
        return None
    if IS_WIN:
        ps = _need_psutil()
        try:
            return f"{ps.Process(int(pid)).create_time():.3f}"
        except ps.Error:
            return None
    try:
        r = subprocess.run(["ps", "-o", "stat=", "-o", "lstart=", "-p", str(int(pid))], capture_output=True,
                           text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    f = r.stdout.split()
    if not f or f[0].startswith("Z"):
        return None              # no such process, or a zombie (exited, not yet reaped)
    return " ".join(f[1:]) or None


def proc_ppid(pid: int) -> int | None:
    if IS_WIN:
        ps = _need_psutil()
        try:
            return ps.Process(int(pid)).ppid()
        except ps.Error:
            return None
    try:
        r = subprocess.run(["ps", "-o", "ppid=", "-p", str(int(pid))], capture_output=True, text=True, timeout=10)
        return int(r.stdout.strip()) if r.stdout.strip() else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def proc_alive(pid: int | None, start: str | None = None) -> bool:
    """The process `pid` exists (and, with `start`, is the same process that
    was recorded: a reused PID has another start time)."""
    if not pid or pid <= 0:
        return False
    if IS_WIN:                   # os.kill(pid, 0) is not an existence test on Windows
        if not _need_psutil().pid_exists(int(pid)):
            return False
    else:
        try:
            os.kill(int(pid), 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass                     # exists, other user
        except OSError:
            return False
    if start is None:
        return True
    return proc_start(pid) == start


def ancestors(pid: int | None = None, limit: int = 64) -> list[int]:
    """Parent, grandparent, ... of `pid` (default: this process)."""
    out, p = [], pid or os.getpid()
    for _ in range(limit):
        q = os.getppid() if p == os.getpid() else proc_ppid(p)
        if not q or q <= 1 or q in out:
            break
        out.append(q)
        p = q
    return out


def terminate_pid(pid: int, start: str | None, grace: float = 10.0) -> str:
    """SIGTERM, then SIGKILL after `grace`, to the RECORDED process only: each
    signal is sent only while `pid` still has the recorded start time.  (On
    Windows both are TerminateProcess.)"""
    if not proc_alive(pid, start):
        return "gone"
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return "gone"
    t0 = time.monotonic()
    while time.monotonic() - t0 < grace:
        if not proc_alive(pid, start):
            return "terminated"
        time.sleep(0.1)
    if proc_alive(pid, start):
        try:
            os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
        except OSError:
            pass
    for _ in range(50):
        if not proc_alive(pid, start):
            return "killed"
        time.sleep(0.1)
    return "still alive"


# ---------------------------------------------------------------- identity

def new_token() -> str:
    return secrets.token_hex(16)


def token_sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def default_label() -> str:
    v = os.environ.get("PCSX2_AGENT_OWNER_LABEL")
    if v:
        return v
    return Path(sys.argv[0]).name if sys.argv and sys.argv[0] else "python"


def owner_identity(label: str | None = None) -> dict:
    me = os.getpid()
    return {"pid": me, "start": proc_start(me), "ppid": os.getppid(), "label": label or default_label(),
            "cmd": " ".join(sys.argv)[:400], "cwd": os.getcwd()}


def caller_owns(owner: dict, token_hash: str | None, token: str | None = None) -> tuple[bool, str]:
    """Whether this process may stop / remove what `owner` started: by token,
    as the same process (PID + start time) or as a descendant of it."""
    if token is not None and token_hash and secrets.compare_digest(token_sha(token), token_hash):
        return True, "token"
    opid, ostart = owner.get("pid"), owner.get("start")
    if opid == os.getpid() and (ostart is None or ostart == proc_start(os.getpid())):
        return True, "same process"
    if opid in ancestors() and proc_alive(opid, ostart):
        return True, "descendant of the owner"
    return False, (f"owned by pid {opid} ({owner.get('label')!r}, started {ostart}); this process is "
                   f"pid {os.getpid()}. Never stop what you did not start: ask that owner (or the user), "
                   "or let the emulator's lease end it")


def _write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(3)}.tmp")
    tmp.write_text(json.dumps(data, indent=1) + "\n")
    os.replace(tmp, path)


def _read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


# ---------------------------------------------------------------- session records

class SessionRecord:
    """<scratch base>/<session id>.session.json (see the module docstring)."""

    def __init__(self, path: Path, data: dict):
        self.path, self.data = Path(path), data

    @property
    def id(self) -> str:
        return self.data["session_id"]

    @property
    def owner(self) -> dict:
        return self.data.get("owner", {})

    @property
    def dir(self) -> Path | None:
        d = self.data.get("dir")
        return Path(d) if d else None

    @staticmethod
    def path_for(base: Path, session_id: str) -> Path:
        return Path(os.path.realpath(base)) / (session_id + RECORD_SUFFIX)

    @classmethod
    def create(cls, base: Path, session_id: str, session_dir: Path | None, owner: dict, token_hash: str,
               lock: Path | None, lock_held_by: str | None = None, kind: str = "fork") -> "SessionRecord":
        base = Path(os.path.realpath(base))
        base.mkdir(parents=True, exist_ok=True)
        now = time.time()
        data = {"version": RECORD_VERSION, "kind": kind, "session_id": session_id,
                "dir": str(session_dir) if session_dir else None, "base": str(base),
                "created": now, "created_iso": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
                "owner": owner, "token_sha256": token_hash,
                "lock": str(lock) if lock else None, "lock_held_by": lock_held_by, "emulators": {}}
        rec = cls(cls.path_for(base, session_id), data)
        if rec.path.exists():
            raise FileExistsError(f"session record exists: {rec.path}")
        rec.save()
        try:
            reg = registry_dir()
            reg.mkdir(parents=True, exist_ok=True)
            _write_json(reg / (session_id + ".json"), {"record": str(rec.path)})
        except OSError:
            pass
        return rec

    @classmethod
    def load(cls, path: Path) -> "SessionRecord | None":
        d = _read_json(Path(path))
        if not d or "session_id" not in d:
            return None
        return cls(Path(path), d)

    def save(self) -> None:
        _write_json(self.path, self.data)

    def add_emulator(self, name: str, pid: int, start: str | None, port: int | None, pine_slot: int | None,
                     scratch: Path | None = None, lease_s: int | None = None) -> None:
        self.data["emulators"][name] = {"pid": pid, "start": start, "port": port, "pine_slot": pine_slot,
                                        "scratch": str(scratch) if scratch else None, "lease_s": lease_s,
                                        "launched": time.time()}
        self.save()

    def remove_emulator(self, name: str) -> None:
        if self.data["emulators"].pop(name, None) is not None and self.path.exists():
            self.save()

    def delete(self) -> None:
        for p in (self.path, registry_dir() / (self.id + ".json")):
            try:
                p.unlink()
            except FileNotFoundError:
                pass

    def check_owner(self, token: str | None = None) -> str:
        ok, why = caller_owns(self.owner, self.data.get("token_sha256"), token)
        if not ok:
            raise OwnershipError(f"session {self.id}: {why}")
        return why

    def status(self) -> dict:
        o = self.owner
        owner_alive = proc_alive(o.get("pid"), o.get("start"))
        emus = []
        for name, e in self.data.get("emulators", {}).items():
            emus.append({"name": name, "pid": e.get("pid"), "port": e.get("port"),
                         "pine_slot": e.get("pine_slot"), "alive": proc_alive(e.get("pid"), e.get("start")),
                         "lease_s": e.get("lease_s")})
        any_emu = any(e["alive"] for e in emus)
        state = "live" if owner_alive else ("orphan (owner dead, emulator alive: its lease ends it)" if any_emu
                                            else "stale (owner dead, emulators gone: reapable)")
        return {"session_id": self.id, "kind": self.data.get("kind", "fork"), "label": o.get("label"),
                "owner_pid": o.get("pid"), "owner_ppid": o.get("ppid"), "owner_alive": owner_alive,
                "age_s": round(time.time() - self.data.get("created", time.time())), "created": self.data.get("created_iso"),
                "emulators": emus, "lock": self.data.get("lock"), "dir": self.data.get("dir"),
                "record": str(self.path), "state": state}


def all_records(bases: list[Path] | None = None) -> list[SessionRecord]:
    seen: dict[str, SessionRecord] = {}
    paths: list[Path] = []
    for b in known_bases(bases):
        paths += sorted(b.glob("*" + RECORD_SUFFIX))
    reg = registry_dir()
    if reg.is_dir():
        for ptr in sorted(reg.glob("*.json")):
            d = _read_json(ptr)
            if d and d.get("record"):
                paths.append(Path(d["record"]))
    for p in paths:
        rp = os.path.realpath(p)
        if rp in seen or not os.path.exists(rp):
            continue
        r = SessionRecord.load(Path(rp))
        if r is not None:
            seen[rp] = r
    return sorted(seen.values(), key=lambda r: r.data.get("created", 0))


def find_record(session_id: str, bases: list[Path] | None = None) -> SessionRecord:
    hits = [r for r in all_records(bases) if r.id == session_id]
    if not hits:
        raise KeyError(f"no session record {session_id!r} (list them with: python3 -m pcsx2dbg.sessions list)")
    return hits[0]


def unowned_folders(bases: list[Path] | None = None) -> list[str]:
    """Session folders with no record (older launcher versions): reported only."""
    owned = {os.path.realpath(r.dir) for r in all_records(bases) if r.dir}
    out = []
    for b in known_bases(bases):
        for d in sorted(b.iterdir()) if b.is_dir() else []:
            if d.is_dir() and not d.is_symlink() and os.path.realpath(d) not in owned:
                out.append(str(d))
    return out


# ---------------------------------------------------------------- run lock

class RunLock:
    """The run lock: a directory (mkdir is atomic) holding owner.json."""

    def __init__(self, path: Path, label: str | None = None, token: str | None = None,
                 session_id: str | None = None):
        self.path = Path(path)
        self.label = label or default_label()
        self.token = token or new_token()
        self.session_id = session_id
        self.held = False

    def try_acquire(self) -> bool:
        try:
            self.path.mkdir()
        except FileExistsError:
            return False
        self.held = True
        owner = owner_identity(self.label)
        _write_json(self.path / LOCK_OWNER, {"owner": owner, "token_sha256": token_sha(self.token),
                                             "session_id": self.session_id, "taken": time.time(),
                                             "taken_iso": time.strftime("%Y-%m-%d %H:%M:%S")})
        return True

    def acquire(self, wait_s: float = 0.0, poll: float = 2.0) -> "RunLock":
        deadline = time.monotonic() + wait_s
        while not self.try_acquire():
            if time.monotonic() >= deadline:
                raise TimeoutError(f"run lock held: {self.path} (another emulator run is active; "
                                   f"holder: {describe_lock(self.path).get('owner_text')})")
            time.sleep(poll)
        return self

    def release(self) -> None:
        """Remove the lock if this object holds it.  Refuses (OwnershipError) when
        owner.json names another holder; never removes a lock it did not take."""
        if not self.held:
            raise OwnershipError(f"run lock {self.path}: not taken by this RunLock")
        rec = _read_json(self.path / LOCK_OWNER)
        if rec is not None and rec.get("token_sha256") != token_sha(self.token):
            self.held = False
            raise OwnershipError(f"run lock {self.path} now belongs to pid {rec.get('owner', {}).get('pid')}; "
                                 "not removed")
        try:
            (self.path / LOCK_OWNER).unlink()
        except FileNotFoundError:
            pass
        try:
            self.path.rmdir()
        except FileNotFoundError:
            pass
        self.held = False

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *exc):
        if self.held:
            self.release()


def describe_lock(path: Path | None = None) -> dict:
    path = Path(path or default_lock())
    if not path.is_dir():
        return {"lock": str(path), "held": False, "owner_text": None}
    rec = _read_json(path / LOCK_OWNER)
    if rec is None:
        return {"lock": str(path), "held": True, "owner": None,
                "owner_text": "unknown (an old-style lock without owner.json)"}
    o = rec.get("owner", {})
    alive = proc_alive(o.get("pid"), o.get("start"))
    return {"lock": str(path), "held": True, "owner": o, "owner_alive": alive, "session_id": rec.get("session_id"),
            "taken": rec.get("taken_iso"), "age_s": round(time.time() - rec.get("taken", time.time())),
            "owner_text": f"pid {o.get('pid')} {o.get('label')!r} ({'alive' if alive else 'DEAD'})"}


def lock_held_by_ancestor(path: Path) -> bool:
    """For lanes: the lock exists and its holder is this process or an ancestor
    (an old-style lock without owner.json counts, for compatibility)."""
    path = Path(path)
    if not path.is_dir():
        return False
    rec = _read_json(path / LOCK_OWNER)
    if rec is None:
        return True
    o = rec.get("owner", {})
    return (o.get("pid") == os.getpid() or o.get("pid") in ancestors()) and proc_alive(o.get("pid"), o.get("start"))


# ---------------------------------------------------------------- stop / reap

def stop_emulator(entry: dict, timeout: float = 20.0) -> dict:
    """Stop ONE recorded emulator: shutdown command only if the DebugServer on
    the recorded port reports the recorded PID, then signals only to the
    recorded PID while its start time still matches."""
    pid, start, port = entry.get("pid"), entry.get("start"), entry.get("port")
    res = {"pid": pid, "port": port}
    if not proc_alive(pid, start):
        res["result"] = "already gone"
        return res
    if port:
        try:
            from .client import Client
            c = Client(int(port), timeout=10, connect_timeout=2)
            try:
                served = c.call("hello").get("instance", {}).get("pid")
                if served == pid:
                    c.call("shutdown", timeout=5)
                    res["shutdown_cmd"] = True
                else:
                    res["shutdown_cmd"] = f"skipped: port {port} serves pid {served}, not {pid}"
            finally:
                c.close()
        except Exception as e:  # noqa: BLE001
            res["shutdown_cmd"] = f"error: {e}"
    t0 = time.monotonic()
    while proc_alive(pid, start) and time.monotonic() - t0 < timeout:
        time.sleep(0.05)
    res["clean_exit"] = not proc_alive(pid, start)
    res["result"] = "exited" if res["clean_exit"] else terminate_pid(pid, start)
    return res


def _remove_tree(d: Path, base: Path) -> bool:
    d = Path(d)
    if d.is_symlink() or not d.is_dir():
        return False
    rd, rb = Path(os.path.realpath(d)), Path(os.path.realpath(base))
    if rb not in rd.parents or rd == rb:
        return False
    shutil.rmtree(rd)
    return True


def stop_session(session_id: str, token: str | None = None, rm_scratch: bool = False,
                 bases: list[Path] | None = None) -> dict:
    """Stop a session's emulators, by session id, if the caller owns it (see
    caller_owns).  Removes its ISO clones and record; the scratch folder too
    with rm_scratch; the run lock if the record holds it with the same token
    and the owner process is dead (a live owner releases its own lock)."""
    rec = find_record(session_id, bases)
    how = rec.check_owner(token)
    out = {"session_id": session_id, "authorized_as": how, "emulators": []}
    for name, e in list(rec.data.get("emulators", {}).items()):
        r = stop_emulator(e)
        r["name"] = name
        out["emulators"].append(r)
    if rec.dir and rec.dir.is_dir():
        for clone in rec.dir.glob("iso-*"):
            if clone.is_file() and not clone.is_symlink():
                clone.unlink()
        if rm_scratch:
            out["scratch_removed"] = _remove_tree(rec.dir, Path(rec.data["base"]))
    lock = rec.data.get("lock")
    owner_alive = proc_alive(rec.owner.get("pid"), rec.owner.get("start"))
    if lock and not owner_alive:
        # a live owner keeps its lock and releases it itself at close; a lane's
        # parent lock carries another token and is never released here
        lrec = _read_json(Path(lock) / LOCK_OWNER)
        if lrec and lrec.get("token_sha256") == rec.data.get("token_sha256"):
            (Path(lock) / LOCK_OWNER).unlink()
            try:
                Path(lock).rmdir()
            except OSError:
                pass
            out["lock_released"] = lock
    rec.delete()
    return out


def reap(bases: list[Path] | None = None, dry_run: bool = False, locks: bool = False) -> dict:
    """Remove sessions whose owner process is dead AND whose emulators are all
    gone (record, scratch folder, registry pointer).  Live and orphaned sessions
    are left alone.  With `locks`: also remove the run lock when its owner.json
    names a dead holder and no recorded emulator anywhere is alive."""
    out = {"removed": [], "kept": [], "dry_run": dry_run}
    records = all_records(bases)
    for r in records:
        st = r.status()
        if st["owner_alive"] or any(e["alive"] for e in st["emulators"]):
            out["kept"].append({"session_id": r.id, "state": st["state"]})
            continue
        item = {"session_id": r.id, "label": st["label"], "dir": st["dir"]}
        if not dry_run:
            if r.dir:
                item["scratch_removed"] = _remove_tree(r.dir, Path(r.data["base"]))
            r.delete()
        out["removed"].append(item)
    # registry pointers whose record is gone
    reg = registry_dir()
    if reg.is_dir():
        for ptr in reg.glob("*.json"):
            d = _read_json(ptr)
            if not d or not os.path.exists(d.get("record", "")):
                if not dry_run:
                    ptr.unlink(missing_ok=True)
    if locks:
        lk = describe_lock()
        live_emus = any(e["alive"] for r in all_records(bases) for e in r.status()["emulators"])
        if lk["held"] and lk.get("owner") and not lk.get("owner_alive") and not live_emus:
            p = Path(lk["lock"])
            judged = _read_json(p / LOCK_OWNER) or {}
            if dry_run:
                out["lock_removed"] = lk["lock"]
            elif judged.get("owner") == lk["owner"]:     # still the dead holder's lock, not a new one
                (p / LOCK_OWNER).unlink(missing_ok=True)
                try:
                    p.rmdir()
                except OSError:
                    pass
                out["lock_removed"] = lk["lock"]
        elif lk["held"]:
            out["lock_kept"] = lk["owner_text"]
    out["unowned_folders"] = unowned_folders(bases)
    return out


def list_sessions(bases: list[Path] | None = None) -> dict:
    return {"sessions": [r.status() for r in all_records(bases)], "lock": describe_lock(),
            "unowned_folders": unowned_folders(bases)}


# ---------------------------------------------------------------- CLI

def _print_table(d: dict) -> None:
    lk = d["lock"]
    print(f"run lock {lk['lock']}: " + (f"held by {lk['owner_text']}" if lk["held"] else "free"))
    if not d["sessions"]:
        print("no recorded sessions")
    for s in d["sessions"]:
        emus = ", ".join(f"{e['name']} pid {e['pid']} port {e['port']} {'alive' if e['alive'] else 'gone'}"
                         for e in s["emulators"]) or "no emulator"
        print(f"{s['session_id']}  owner pid {s['owner_pid']} {s['label']!r} "
              f"({'alive' if s['owner_alive'] else 'dead'})  age {s['age_s']} s  [{emus}]  {s['state']}")
    for f in d["unowned_folders"]:
        print(f"unowned folder (no record; never removed by the tools): {f}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m pcsx2dbg.sessions",
                                 description="List, stop (owner only) and reap emulator sessions.")
    ap.add_argument("--scratch", type=Path, action="append", default=[],
                    help="extra scratch base to scan (repeatable)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("list", help="every recorded session: owner, age, emulator PIDs, alive")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("reap", help="remove sessions whose owner is dead and whose emulators are gone")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--locks", action="store_true",
                   help="also remove the run lock if its holder is dead and no recorded emulator is alive")
    p = sub.add_parser("stop", help="stop a session you own (same process, a descendant, or --token)")
    p.add_argument("session_id")
    p.add_argument("--token")
    p.add_argument("--rm-scratch", action="store_true")
    sub.add_parser("lock", help="who holds the run lock")
    a = ap.parse_args(argv)
    bases = a.scratch or None
    if a.cmd == "list":
        d = list_sessions(bases)
        if a.json:
            print(json.dumps(d, indent=1))
        else:
            _print_table(d)
        return 0
    if a.cmd == "reap":
        print(json.dumps(reap(bases, a.dry_run, a.locks), indent=1))
        return 0
    if a.cmd == "lock":
        print(json.dumps(describe_lock(), indent=1))
        return 0
    try:
        print(json.dumps(stop_session(a.session_id, a.token, a.rm_scratch, bases), indent=1))
    except (OwnershipError, KeyError) as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
