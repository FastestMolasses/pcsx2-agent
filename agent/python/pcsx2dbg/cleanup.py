# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: MIT
"""What a session leaves on disk, what of it may be deleted, and the only code
that deletes it (agent/docs/SAFETY.md, section 6).

Rule: recordings are never deleted by a tool.  A session writes two trees:

    <scratch base>/<session id>/     DISPOSABLE: the emulator's data folder
                                     (generated ini, BIOS copies, caches, blank
                                     memory cards), instance.json, disc clones
    <keep root>/<session id>/        KEEPERS: every instance's write root (what
                                     the emulator wrote because somebody asked),
                                     its log, session.json

Everything here classifies first and deletes second:

  * inspect_scratch / inspect_keep sort every entry into disposable, keeper or
    context (a log: kept with its keepers, dropped without).  Anything that is
    not recognised is a keeper;
  * retire_scratch / retire_keep delete the disposable entries of one ended
    session and report the keepers they left.  Keepers go only with
    delete_keepers (the command line's --delete-keepers, which prints the list
    first);
  * every deletion is checked against the real path of the root it belongs to
    (_Deleter): never outside it, never through a symbolic link, never in a
    protected folder;
  * clean() does this for every leftover on the machine: closed and dead
    sessions, and folders without an owner record that nothing uses.

Sessions made before 0.7.0 kept the write root inside scratch
(<session id>/<instance>/root/, emulator.log next to it): its contents are
keepers found in scratch, and they stay where they are.
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import time
from pathlib import Path

from . import sessions as S

KEEP_DIRNAME = "keep"            # the default keep root: <scratch base>/keep
KEEP_MARKER = "session.json"     # in every <keep root>/<session id>/: proof that this fork made the folder
KEEP_MARKER_KIND = "pcsx2-agent-keep/1"
MIN_AGE_S = 60.0                 # a folder without a record is left alone while it is this fresh

# The emulator's own output folders inside its data folder: a file there was
# made on purpose (through the emulator's menus or hotkeys in a visible run).
DATA_OUTPUT_DIRS = {"sstates": "save state", "snaps": "screenshot", "videos": "video",
                    "textures": "texture dump"}
BIOS_KIND = "BIOS copies"


class CleanupRefused(RuntimeError):
    """A deletion that the rules do not allow (outside its root, through a
    link, in a protected folder, of a live session, or of keepers without the
    explicit flag)."""


# ---------------------------------------------------------------- reading the tree

def _is_link(p) -> bool:
    """A symbolic link or (Windows) a junction: never followed, never entered."""
    return os.path.islink(p) or bool(getattr(os.path, "isjunction", lambda _p: False)(p))


def _is_real_dir(p) -> bool:
    try:
        return stat.S_ISDIR(os.lstat(p).st_mode) and not _is_link(p)
    except OSError:
        return False


def _is_real_file(p) -> bool:
    try:
        return stat.S_ISREG(os.lstat(p).st_mode)
    except OSError:
        return False


def _entries(d) -> list[os.DirEntry]:
    try:
        with os.scandir(d) as it:
            return sorted(it, key=lambda e: e.name)
    except OSError:
        return []


def tree_size(p) -> tuple[int, int]:
    """(bytes, files) of a file, a link or a folder.  Links count as links; no
    link is followed.  Sizes are the files' lengths (a copy-on-write clone
    counts in full although it shares its blocks)."""
    try:
        st = os.lstat(p)
    except OSError:
        return 0, 0
    if not stat.S_ISDIR(st.st_mode) or _is_link(p):
        return st.st_size, 1
    total = files = 0
    stack = [p]
    while stack:
        for e in _entries(stack.pop()):
            if _is_real_dir(e.path):
                stack.append(e.path)
            else:
                try:
                    total += os.lstat(e.path).st_size
                except OSError:
                    pass
                files += 1
    return total, files


def has_files(p) -> bool:
    """Whether a folder holds anything but empty folders."""
    stack = [p]
    while stack:
        for e in _entries(stack.pop()):
            if _is_real_dir(e.path):
                stack.append(e.path)
            else:
                return True
    return False


def blank_card(p) -> bool:
    """A memory-card file nothing was ever written to: every byte is 0xFF, as
    the emulator creates it.  A formatted card or one with a save is not blank."""
    if not _is_real_file(p):
        return False
    try:
        with open(p, "rb") as f:
            while True:
                chunk = f.read(1 << 20)
                if not chunk:
                    return True
                if chunk.count(0xFF) != len(chunk):
                    return False
    except OSError:
        return False


_KINDS = {".p2s": "save state", ".png": "picture", ".bmp": "picture", ".wav": "audio", ".marks": "audio",
          ".csv": "table", ".tbl": "table", ".columns": "table", ".log": "log", ".ports": "input log",
          ".inputs": "input log", ".sym": "symbols", ".gs": "GS dump", ".zst": "GS dump", ".xz": "GS dump",
          ".bin": "memory or GS data", ".json": "report", ".ps2": "memory card"}


def keeper_kind(p) -> str:
    """A short name for what a file or folder in a write root is."""
    if _is_link(p):
        return "symbolic link (never followed)"
    if _is_real_dir(p):
        if _is_real_file(os.path.join(p, "run.json")):
            return "frame store"
        return "folder"
    return _KINDS.get(os.path.splitext(p)[1].lower(), "file")


def _item(p, kind: str) -> dict:
    b, n = tree_size(p)
    return {"path": str(p), "bytes": b, "files": n, "kind": kind}


def _keepers_in(folder, out: list, kind: str | None = None) -> None:
    """Every entry of `folder` that holds a file is a keeper (empty folders are not)."""
    for e in _entries(folder):
        if _is_real_dir(e.path) and not has_files(e.path):
            continue
        out.append(_item(e.path, kind or keeper_kind(e.path)))


def _inspect_data(data: Path, out: dict) -> None:
    """The emulator's -datapath folder: disposable, except what its own output
    folders hold and a memory card with data."""
    for e in _entries(data):
        if e.name != "PCSX2" or not _is_real_dir(e.path):
            out["disposable"].append(_item(e.path, "emulator data"))
            continue
        for s in _entries(e.path):
            if not _is_real_dir(s.path):
                out["disposable"].append(_item(s.path, "emulator data"))
            elif s.name == "bios":
                out["disposable"].insert(0, _item(s.path, BIOS_KIND))
            elif s.name == "memcards":
                for c in _entries(s.path):
                    if blank_card(c.path):
                        out["disposable"].append(_item(c.path, "blank memory card"))
                    elif _is_real_dir(c.path) and not has_files(c.path):
                        continue
                    else:
                        out["keepers"].append(_item(c.path, "memory card with data"))
            elif s.name in DATA_OUTPUT_DIRS:
                _keepers_in(s.path, out["keepers"], DATA_OUTPUT_DIRS[s.name])
            else:
                out["disposable"].append(_item(s.path, "emulator data"))


def inspect_instance(d: Path, copies=()) -> dict:
    """One <session id>/<instance>/ folder: {disposable, keepers, context,
    recognised}.  `copies`: paths the launcher recorded as its own copies of a
    statefile or ELF."""
    d = Path(d)
    out = {"dir": str(d), "disposable": [], "keepers": [], "context": [], "recognised": True}
    entries = _entries(d)
    names = {e.name for e in entries}
    if entries and not ({"data", "root", "instance.json"} & names):
        out["recognised"] = False
        out["keepers"].append(_item(d, "unrecognised folder"))
        return out
    copies = {str(c) for c in copies}
    for e in entries:
        p = Path(e.path)
        if e.name == "data" and _is_real_dir(p):
            _inspect_data(p, out)
        elif e.name == "root" and _is_real_dir(p):           # the write root before 0.7.0
            _keepers_in(p, out["keepers"])
        elif e.name in ("emulator.log", "instance.json") and _is_real_file(p):
            out["context"].append(_item(p, "log" if e.name.endswith(".log") else "instance record"))
        elif _is_real_file(p) and str(p) in copies:
            out["disposable"].append(_item(p, "copy of a statefile or ELF"))
        elif _is_real_dir(p) and not has_files(p):
            continue                                          # an empty folder: pruned
        else:
            out["keepers"].append(_item(p, "symbolic link (never followed)" if _is_link(p)
                                        else "unrecognised file or folder"))
    return out


def inspect_scratch(session_dir: Path, copies=()) -> dict:
    """A <scratch base>/<session id>/ folder: {instances: {name: inspect_instance},
    disposable (disc clones), keepers (other files), recognised}."""
    session_dir = Path(session_dir)
    out = {"dir": str(session_dir), "instances": {}, "disposable": [], "keepers": [], "recognised": True}
    for e in _entries(session_dir):
        p = Path(e.path)
        if _is_link(p):
            out["keepers"].append(_item(p, "symbolic link (never followed)"))
        elif _is_real_dir(p):
            inst = inspect_instance(p, copies)
            out["instances"][e.name] = inst
            out["recognised"] = out["recognised"] and inst["recognised"]
        elif e.name.startswith("iso-") and _is_real_file(p):
            out["disposable"].append(_item(p, "disc image clone"))
        else:
            out["keepers"].append(_item(p, keeper_kind(p)))
    return out


def read_marker(keep_dir: Path) -> dict | None:
    """The session.json of a keep folder, when it is this fork's and names that folder."""
    p = Path(keep_dir) / KEEP_MARKER
    if not _is_real_file(p):
        return None
    d = S._read_json(p)
    if not d or d.get("marker") != KEEP_MARKER_KIND or d.get("session_id") != Path(keep_dir).name:
        return None
    return d


def _bookkeeping_owner(filename: str, instances: set[str]) -> str | None:
    """The instance that <instance>.log, <instance>.stderr.log or
    <instance>.json belongs to (None: not such a file)."""
    for suffix in (".stderr.log", ".log", ".json"):
        if filename.endswith(suffix) and filename[:-len(suffix)] in instances:
            return filename[:-len(suffix)]
    return None


def inspect_keep(keep_dir: Path) -> dict:
    """A <keep root>/<session id>/ folder: {marker, instances: {name: {keepers,
    bookkeeping}}, keepers (other files), bookkeeping (session.json)}."""
    keep_dir = Path(keep_dir)
    out = {"dir": str(keep_dir), "marker": read_marker(keep_dir), "instances": {}, "keepers": [], "bookkeeping": []}
    entries = _entries(keep_dir)
    known = {e.name for e in entries if _is_real_dir(e.path)} | set((out["marker"] or {}).get("instances", []))
    for name in sorted(known):
        out["instances"][name] = {"keepers": [], "bookkeeping": []}
    for e in entries:
        p = Path(e.path)
        stem, ext = os.path.splitext(e.name)
        if e.name == KEEP_MARKER and out["marker"] is not None:
            out["bookkeeping"].append(_item(p, "session marker"))
        elif _is_real_dir(p):
            _keepers_in(p, out["instances"][e.name]["keepers"])
        elif _is_real_file(p) and _bookkeeping_owner(e.name, known):
            out["instances"][_bookkeeping_owner(e.name, known)]["bookkeeping"].append(
                _item(p, "log" if ext == ".log" else "instance record"))
        else:
            out["keepers"].append(_item(p, keeper_kind(p)))
    return out


def summarize(items: list[dict]) -> dict:
    """{kind: bytes} over a list of items."""
    out: dict[str, int] = {}
    for it in items:
        out[it["kind"]] = out.get(it["kind"], 0) + it["bytes"]
    return out


# ---------------------------------------------------------------- deleting

def check_root(root: Path) -> Path:
    """The real path of a scratch base or keep root, or CleanupRefused: never
    the file-system root, the home folder or one of its parents, or a protected
    folder."""
    real = Path(os.path.realpath(root))
    home = Path(os.path.realpath(Path.home()))
    if real == Path(real.anchor) or real == home or real in home.parents:
        raise CleanupRefused(f"{real}: not a folder the tools may delete in")
    for prot in S.protected_dirs():
        rp = Path(os.path.realpath(prot))
        if real == rp or rp in real.parents:
            raise CleanupRefused(f"{real}: inside the protected folder {rp}")
    return real


class _Deleter:
    """Deletes items below one root, and nothing else."""

    def __init__(self, root: Path, dry_run: bool = False):
        self.root = check_root(root)
        self.dry_run = dry_run
        self.removed: list[dict] = []
        self.bytes = 0

    def target(self, p) -> Path:
        """`p` with its folder resolved; refused unless strictly inside the
        root.  The last component is not resolved: a link is removed as a link."""
        p = Path(p)
        parent = Path(os.path.realpath(p.parent))
        t = parent / p.name
        if parent != self.root and self.root not in parent.parents:
            raise CleanupRefused(f"{p}: outside {self.root}")
        for prot in S.protected_dirs():
            rp = Path(os.path.realpath(prot))
            if t == rp or rp in t.parents:
                raise CleanupRefused(f"{p}: inside the protected folder {rp}")
        return t

    def remove(self, item: dict) -> None:
        t = self.target(item["path"])
        if not self.dry_run:
            if _is_real_dir(t):
                shutil.rmtree(t)                 # does not follow links inside the tree
            elif getattr(os.path, "isjunction", lambda _p: False)(t):
                os.rmdir(t)
            else:
                try:
                    os.unlink(t)
                except FileNotFoundError:
                    pass
        self.removed.append(item)
        self.bytes += item["bytes"]

    def prune(self, d) -> bool:
        """Remove the empty folders below `d`, then `d` itself if it is empty.
        True when `d` is gone."""
        if self.dry_run or not _is_real_dir(d):
            return not os.path.lexists(d)
        t = self.target(d)
        for e in _entries(t):
            if _is_real_dir(e.path):
                self.prune(e.path)
        try:
            os.rmdir(t)
            return True
        except OSError:
            return False


def _report() -> dict:
    return {"freed_bytes": 0, "removed": [], "keepers": [], "deleted_keepers": [], "left": False, "refused": []}


def _finish(rep: dict, d: _Deleter) -> dict:
    rep["freed_bytes"] = d.bytes
    rep["removed"] = d.removed
    return rep


def retire_scratch(session_dir: Path, base: Path, *, copies=(), instances=None, only_bios: bool = False,
                   delete_keepers: bool = False, dry_run: bool = False) -> dict:
    """Remove the disposable part of one ENDED session's scratch folder (the
    caller has made sure that its emulators are gone).

    instances: only these instance folders (a session that still runs others);
    None = the whole session, with its disc clones.  only_bios: just the BIOS
    copies and the disc clones (a caller that wants the rest for debugging).
    Returns {freed_bytes, removed: [items], keepers: [items left], left (the
    folder still exists), refused: [reasons]}."""
    rep = _report()
    session_dir, base = Path(session_dir), Path(base)
    if not os.path.lexists(session_dir):
        return rep
    rep["left"] = True
    try:
        d = _Deleter(base, dry_run)
        if not _is_real_dir(session_dir):
            raise CleanupRefused(f"{session_dir}: a link or not a folder; not touched")
        if Path(os.path.realpath(session_dir)) != d.root / session_dir.name:
            raise CleanupRefused(f"{session_dir}: not a folder directly in {d.root}")
    except CleanupRefused as e:
        rep["refused"].append(str(e))
        return rep
    plan = inspect_scratch(session_dir, copies)
    left_any = False
    try:
        for name, inst in plan["instances"].items():
            if instances is not None and name not in instances:
                left_any = True
                continue
            for it in inst["disposable"]:
                if only_bios and it["kind"] != BIOS_KIND:
                    left_any = True
                    continue
                d.remove(it)
            if delete_keepers:
                for it in inst["keepers"] + inst["context"]:
                    d.remove(it)
                    rep["deleted_keepers"].append(it)
            else:
                rep["keepers"] += inst["keepers"]
                if inst["keepers"] or only_bios:
                    left_any = left_any or bool(inst["keepers"] or inst["context"])
                else:
                    for it in inst["context"]:
                        d.remove(it)
            d.prune(Path(inst["dir"]))
        if instances is None:
            for it in plan["disposable"]:
                d.remove(it)
            if delete_keepers:
                for it in plan["keepers"]:
                    d.remove(it)
                    rep["deleted_keepers"].append(it)
            else:
                rep["keepers"] += plan["keepers"]
            gone = d.prune(session_dir)
            rep["left"] = (bool(rep["keepers"]) or left_any) if dry_run else not gone
    except (CleanupRefused, OSError) as e:
        rep["refused"].append(f"{type(e).__name__}: {e}")
    return _finish(rep, d)


def retire_keep(keep_dir: Path, keep_base: Path, *, instances=None, delete_keepers: bool = False,
                dry_run: bool = False) -> dict:
    """Tidy one ENDED session's keep folder: an instance that wrote nothing
    loses its log and its empty folders; a folder with nothing left goes.
    Keepers stay unless delete_keepers.  A folder without this fork's
    session.json is never touched.  Returns the retire_scratch keys."""
    rep = _report()
    keep_dir, keep_base = Path(keep_dir), Path(keep_base)
    if not os.path.lexists(keep_dir):
        return rep
    rep["left"] = True
    try:
        d = _Deleter(keep_base, dry_run)
        if not _is_real_dir(keep_dir):
            raise CleanupRefused(f"{keep_dir}: a link or not a folder; not touched")
        if Path(os.path.realpath(keep_dir)) != d.root / keep_dir.name:
            raise CleanupRefused(f"{keep_dir}: not a folder directly in {d.root}")
    except CleanupRefused as e:
        rep["refused"].append(str(e))
        return rep
    plan = inspect_keep(keep_dir)
    if plan["marker"] is None:
        _keepers_in(keep_dir, rep["keepers"])
        rep["refused"].append(f"{keep_dir}: no {KEEP_MARKER} of this fork in it; never deleted by the tools")
        return rep
    try:
        for name, inst in plan["instances"].items():
            if instances is not None and name not in instances:
                continue
            if delete_keepers:
                for it in inst["keepers"]:
                    d.remove(it)
                    rep["deleted_keepers"].append(it)
            else:
                rep["keepers"] += inst["keepers"]
            if delete_keepers or not inst["keepers"]:
                for it in inst["bookkeeping"]:
                    d.remove(it)
                d.prune(keep_dir / name)
        if instances is None:
            if delete_keepers:
                for it in plan["keepers"]:
                    d.remove(it)
                    rep["deleted_keepers"].append(it)
            else:
                rep["keepers"] += plan["keepers"]
            if not rep["keepers"]:
                for it in plan["bookkeeping"]:
                    d.remove(it)
                gone = d.prune(keep_dir)
                rep["left"] = False if dry_run else not gone
    except (CleanupRefused, OSError) as e:
        rep["refused"].append(f"{type(e).__name__}: {e}")
    return _finish(rep, d)


# ---------------------------------------------------------------- the keep root

def default_keep(scratch_base: Path) -> Path:
    """$PCSX2_AGENT_KEEP, else <scratch base>/keep."""
    v = os.environ.get("PCSX2_AGENT_KEEP")
    return Path(os.path.realpath(os.path.expanduser(v))) if v else Path(os.path.realpath(scratch_base)) / KEEP_DIRNAME


def _keep_registry() -> Path:
    return S.registry_dir() / "keep-roots.json"


def remember_keep_root(root: Path) -> None:
    """Note a keep root in the session registry, so that `clean` lists it later."""
    try:
        root = str(Path(os.path.realpath(root)))
        reg = _keep_registry()
        roots = (S._read_json(reg) or {}).get("roots", [])
        if root not in roots:
            reg.parent.mkdir(parents=True, exist_ok=True)
            S._write_json(reg, {"roots": roots + [root]})
    except OSError:
        pass


def known_keep_roots(bases: list[Path] | None = None, extra: list[Path] | None = None) -> list[Path]:
    """Keep roots to list: the given ones, $PCSX2_AGENT_KEEP, <base>/keep of
    every known scratch base, and those the registry remembers."""
    cands = [Path(x) for x in (extra or [])]
    cands += [b / KEEP_DIRNAME for b in S.known_bases(bases)]
    if not (S.ONLY_GIVEN and bases):
        if os.environ.get("PCSX2_AGENT_KEEP"):
            cands.append(Path(os.path.expanduser(os.environ["PCSX2_AGENT_KEEP"])))
        cands += [Path(x) for x in (S._read_json(_keep_registry()) or {}).get("roots", [])]
    out: list[Path] = []
    for c in cands:
        rc = Path(os.path.realpath(c))
        if rc not in out and _is_real_dir(rc):
            out.append(rc)
    return out


# ---------------------------------------------------------------- is a folder in use?

def _procs_using(folder: Path) -> list[int] | None:
    """PIDs of processes started with a -datapath inside `folder` ([] = none),
    or None when that cannot be told on this system."""
    needle = f"-datapath {os.path.realpath(folder)}{os.sep}"
    if S.IS_WIN:
        if S.psutil is None:
            return None
        out = []
        for p in S.psutil.process_iter(["pid", "cmdline"]):
            try:
                if needle in " ".join(p.info.get("cmdline") or []):
                    out.append(p.info["pid"])
            except S.psutil.Error:
                continue
        return out
    pattern = "".join("\\" + ch if ch in r".[]()*+?^$|{}\\" else ch for ch in needle)
    try:
        r = subprocess.run(["pgrep", "-f", "--", pattern], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode not in (0, 1):
        return None
    return [int(x) for x in r.stdout.split() if x.isdigit() and int(x) != os.getpid()]


def folder_idle(session_dir: Path, min_age_s: float = MIN_AGE_S) -> tuple[bool, str | None]:
    """Whether a scratch folder WITHOUT an owner record is provably unused: the
    emulators its instance.json files name are gone (PID and start time), no
    process runs on a data folder in it, and nothing at its top changed for
    `min_age_s` seconds (a session that is just starting)."""
    session_dir = Path(session_dir)
    newest, unrecorded = 0.0, False
    paths = [session_dir]
    for e in _entries(session_dir):
        paths.append(Path(e.path))
        if _is_real_dir(e.path):
            j = S._read_json(Path(e.path) / "instance.json")
            paths += [Path(e.path) / "instance.json", Path(e.path) / "data"]
            if j is None:
                unrecorded = unrecorded or os.path.lexists(os.path.join(e.path, "data"))
            elif S.proc_alive(j.get("pid"), j.get("pid_start")):
                return False, f"emulator pid {j.get('pid')} of instance {e.name} still runs"
    for p in paths:
        try:
            newest = max(newest, os.lstat(p).st_mtime)
        except OSError:
            pass
    age = time.time() - newest
    if age < min_age_s:
        return False, f"changed {age:.0f} s ago (under {min_age_s:.0f} s: a session may be starting)"
    users = _procs_using(session_dir)
    if users:
        return False, f"in use by pid {', '.join(map(str, users))}"
    if users is None and unrecorded:
        return False, "cannot tell whether an emulator still uses it (no instance.json, no process list)"
    return True, None


def _folder_age(p: Path) -> int:
    try:
        return round(time.time() - os.lstat(p).st_mtime)
    except OSError:
        return 0


# ---------------------------------------------------------------- every leftover

def _entry(rep: dict) -> dict:
    return {"freed_bytes": rep["freed_bytes"], "removed": summarize(rep["removed"]),
            "keepers": rep["keepers"], "keeper_bytes": sum(k["bytes"] for k in rep["keepers"]),
            **({"refused": rep["refused"]} if rep["refused"] else {})}


def clean(bases: list[Path] | None = None, keeps: list[Path] | None = None, dry_run: bool = False,
          sessions: list[str] | None = None, delete_keepers: bool = False, min_age_s: float = MIN_AGE_S) -> dict:
    """Every leftover of ended sessions: remove what is provably disposable,
    list the rest.

    Looked at: sessions with a record that are closed, or whose owner is dead,
    and whose emulators are gone; scratch folders without a record that
    nothing uses (folder_idle); keep folders of ended sessions.  Live and
    orphaned sessions are listed and skipped.  `sessions`: only these ids.
    delete_keepers (needs `sessions`): also the keepers of those ended
    sessions, in scratch and in their keep folders.

    Returns {dry_run, scratch: [{session_id, state, label, owner_pid, age_s,
    dir, action, freed_bytes, removed {kind: bytes}, keepers [items],
    keeper_bytes}], keep: [the same for keep folders], freed_bytes,
    keeper_bytes, deleted_keepers: [items] (with delete_keepers)}."""
    if delete_keepers and not sessions:
        raise CleanupRefused("delete_keepers needs the session ids it applies to (--session ID): one ended "
                             "session at a time, never every leftover at once")
    wanted = set(sessions or [])
    out = {"dry_run": dry_run, "scratch": [], "keep": [], "freed_bytes": 0, "keeper_bytes": 0}
    if delete_keepers:
        out["deleted_keepers"] = []
    records = {r.id: r for r in S.all_records(bases)}
    states: dict[str, dict] = {}

    def account(entry: dict, rep: dict) -> None:
        entry.update(_entry(rep))
        out["freed_bytes"] += rep["freed_bytes"]
        out["keeper_bytes"] += entry["keeper_bytes"]
        if delete_keepers:
            out["deleted_keepers"] += rep["deleted_keepers"]

    # ---- sessions with a record
    for sid, r in records.items():
        st = states[sid] = r.status()
        if wanted and sid not in wanted:
            continue
        entry = {"session_id": sid, "state": st["state"], "label": st["label"], "owner_pid": st["owner_pid"],
                 "age_s": st["age_s"], "dir": st["dir"]}
        out["scratch"].append(entry)
        if not st["ended"]:
            entry["action"] = "skipped: the session is not over (its owner or an emulator is alive)"
            if delete_keepers:
                raise CleanupRefused(f"session {sid} is not over ({st['state']}): stop it first; nothing was deleted")
            continue
        ok, why = r.trusted()
        if not ok:
            entry["action"] = f"skipped: {why}"
            continue
        rep = retire_scratch(r.dir, r.path.parent, copies=r.data.get("copies", []),
                             delete_keepers=delete_keepers, dry_run=dry_run) if r.dir else _report()
        account(entry, rep)
        entry["action"] = ("would remove" if dry_run else "removed") + (
            " the disposable files; keepers stay" if rep["left"] else " the folder and the record")
        if not dry_run:
            if rep["left"]:
                r.mark_closed("clean")
            else:
                r.delete()

    # ---- scratch folders without a record
    for b in S.known_bases(bases):
        for folder in S.unowned_in(b, set(records.values())):
            p = Path(folder)
            if wanted and p.name not in wanted:
                continue
            entry = {"session_id": p.name, "state": "no owner record", "label": None, "owner_pid": None,
                     "age_s": _folder_age(p), "dir": folder}
            for e in _entries(p):
                j = S._read_json(Path(e.path) / "instance.json") if _is_real_dir(e.path) else None
                if j:
                    entry.update(label=j.get("label"), owner_pid=j.get("owner_pid"))
                    break
            out["scratch"].append(entry)
            plan = inspect_scratch(p)
            if not plan["instances"] or not plan["recognised"]:
                entry["action"] = "skipped: not recognised as a session folder; never removed by the tools"
                b_, n_ = tree_size(p)
                entry.update(freed_bytes=0, keeper_bytes=b_, keepers=[{"path": folder, "bytes": b_, "files": n_,
                                                                      "kind": "unrecognised folder"}])
                out["keeper_bytes"] += b_
                continue
            idle, why = folder_idle(p, min_age_s)
            if not idle:
                entry["action"] = f"skipped: {why}"
                if delete_keepers:
                    raise CleanupRefused(f"{folder}: {why}; nothing was deleted")
                continue
            rep = retire_scratch(p, b, delete_keepers=delete_keepers, dry_run=dry_run)
            account(entry, rep)
            entry["action"] = ("would remove" if dry_run else "removed") + (
                " the disposable files; keepers stay" if rep["left"] else " the folder")

    # ---- keep folders
    named = [Path(r.data["keep_base"]) for r in records.values() if r.data.get("keep_base")]
    for root in known_keep_roots(bases, list(keeps or []) + named):
        for e in _entries(root):
            p = Path(e.path)
            if not _is_real_dir(p) or (wanted and e.name not in wanted):
                continue
            marker = read_marker(p)
            st = states.get(e.name)
            owner = (marker or {}).get("owner", {})
            entry = {"session_id": e.name, "state": st["state"] if st else "no owner record",
                     "label": owner.get("label"), "owner_pid": owner.get("pid"), "age_s": _folder_age(p),
                     "dir": str(p)}
            out["keep"].append(entry)
            live = (st is not None and not st["ended"]) or (
                st is None and marker is not None and not marker.get("closed")
                and S.proc_alive(owner.get("pid"), owner.get("start")))
            if live:
                b_, n_ = tree_size(p)
                entry.update(action="skipped: the session is not over", bytes=b_, files=n_)
                if delete_keepers:
                    raise CleanupRefused(f"session {e.name} is not over: stop it first; nothing was deleted")
                continue
            rep = retire_keep(p, root, delete_keepers=delete_keepers, dry_run=dry_run)
            account(entry, rep)
            entry["holds"] = summarize(rep["keepers"])
            if rep["left"]:
                entry["action"] = "kept: " + ("it holds keepers" if marker is not None
                                              else f"no {KEEP_MARKER} of this fork; never removed by the tools")
            else:
                entry["action"] = ("would remove" if dry_run else "removed") + (
                    " (keepers deleted on request)" if delete_keepers else " (nothing was written there)")
    return out


def fmt_bytes(n: int) -> str:
    for unit, div in (("GiB", 1 << 30), ("MiB", 1 << 20), ("KiB", 1 << 10)):
        if n >= div:
            return f"{n / div:.1f} {unit}"
    return f"{n} B"


def print_clean(d: dict, file=None) -> None:
    """The human-readable form of clean()'s result."""
    import sys
    w = lambda s: print(s, file=file or sys.stdout)  # noqa: E731
    verb = "would free" if d["dry_run"] else "freed"
    for title, rows in (("scratch", d["scratch"]), ("keep", d["keep"])):
        if not rows:
            w(f"{title}: nothing left over")
        for s in rows:
            who = f"{s.get('label')!r} pid {s.get('owner_pid')}" if s.get("label") else "owner unknown"
            w(f"{title} {s['session_id']}  {who}  age {s['age_s']} s  [{s['state']}]")
            w(f"    {s['dir']}")
            w(f"    {s.get('action')}")
            if s.get("removed"):
                w("    " + verb + f" {fmt_bytes(s.get('freed_bytes', 0))}: "
                  + ", ".join(f"{k} {fmt_bytes(v)}" for k, v in s["removed"].items()))
            for k in s.get("keepers", []):
                w(f"    keeper  {fmt_bytes(k['bytes']):>10}  {k['kind']}: {k['path']}"
                  + (f" ({k['files']} files)" if k["files"] > 1 else ""))
            for r in s.get("refused", []):
                w(f"    refused: {r}")
    w(f"{verb} {fmt_bytes(d['freed_bytes'])}; keepers left: {fmt_bytes(d['keeper_bytes'])}")
