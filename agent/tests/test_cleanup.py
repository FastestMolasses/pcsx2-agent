#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: MIT
"""Safe cleanup test: recordings are never deleted by a tool.

Part 1 (always; no emulator, no BIOS, no game; a few seconds).  Synthetic
scratch and keep trees in a private folder (TMPDIR, the session registry and
every scratch base point inside --scratch, so nothing real is read or
touched), run through the real code: cleanup.inspect_* / retire_* / clean,
sessions reap / stop / clean, the command line, and Session.open / close.

  * classification: BIOS copies, emulator data, a blank memory card, disc
    clones and the launcher's own copies are disposable; a memory card with
    data, files in the emulator's output folders, the write root of the layout
    before 0.7.0, and anything unrecognised are keepers;
  * every refuse / allow case: a live session, a fresh folder, a folder whose
    emulator still runs, a record that points elsewhere, a root that is the
    home folder or protected, a path outside its root, a session folder or
    data folder that is a symbolic link, a link among disposable files (removed
    as a link, its target untouched), a keep folder without this fork's
    session.json, keepers without --delete-keepers, --delete-keepers without a
    session or on a live session, dry runs;
  * the launcher: the write root is in the keep folder, a session that wrote
    nothing leaves nothing, keep_path, refused keep roots and names.

Part 2 (--emulator; needs a build and PCSX2_AGENT_BIOS_DIR; about 40 s).  A
BIOS boot records a short capture; the capture must still reconstruct after
`stop` (first session), and after a crash of the owner, `reap` and `clean`
(second session, whose owner process exits without closing), while the BIOS
copies of both sessions are gone.

    python3 agent/tests/test_cleanup.py [--scratch DIR] [--emulator]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
PY = HERE.parent / "python"
sys.path.insert(0, str(PY))

RESULTS: list[bool] = []


SKIPPED: list[str] = []


def skipped(name: str, why: str) -> None:
    """A check this system cannot make: printed with its reason, never counted as passed."""
    SKIPPED.append(name)
    print(f"[SKIP] {name}: {why}", flush=True)


def can_symlink(folder: Path) -> bool:
    """Windows lets a process create symbolic links only with a privilege
    (administrator or developer mode)."""
    probe = folder / "symlink-probe"
    try:
        os.symlink(folder, probe)
    except (OSError, NotImplementedError):
        return False
    os.unlink(probe)
    return True


def ok(name: str, cond, detail=None) -> bool:
    RESULTS.append(bool(cond))
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f"  {detail}" if detail is not None and not cond else ""),
          flush=True)
    return bool(cond)


def tree_hash(root: Path) -> str:
    """Names, link targets and file contents below `root` (links not followed)."""
    h = hashlib.sha256()
    for d, dirs, files in os.walk(root, followlinks=False):
        dirs.sort()
        for n in sorted(dirs + files):
            p = os.path.join(d, n)
            h.update(os.path.relpath(p, root).encode())
            if os.path.islink(p):
                h.update(b"->" + os.readlink(p).encode())
            elif os.path.isfile(p):
                h.update(Path(p).read_bytes())
    return h.hexdigest()


# ---------------------------------------------------------------- synthetic trees

def write(p: Path, data: bytes = b"x" * 100) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


def make_instance(session_dir: Path, name: str = "i0", *, card: bytes | None = b"\xff" * 4096,
                  legacy_root: dict | None = None, pid: int | None = None, pid_start: str | None = None) -> Path:
    """<session>/<name>/ as the launcher builds it: the data folder with BIOS
    copies, the generated ini, a cache file, memory cards; instance.json."""
    inst = session_dir / name
    data = inst / "data" / "PCSX2"
    write(data / "bios" / "bios.bin", b"B" * 5000)
    write(data / "bios" / "bios.nvm", b"N" * 64)
    write(data / "inis" / "PCSX2.ini", b"[UI]\nSettingsVersion = 1\n")
    write(data / "cache" / "shaders.bin", b"C" * 3000)
    for sub in ("sstates", "snaps", "videos", "textures", "logs", "memcards"):
        (data / sub).mkdir(parents=True, exist_ok=True)
    if card is not None:
        write(data / "memcards" / "Mcd001.ps2", card)
    write(inst / "instance.json", json.dumps({"name": name, "pid": pid or 0, "pid_start": pid_start,
                                              "label": "synthetic", "owner_pid": 0}).encode())
    if legacy_root is not None:                     # the layout before 0.7.0
        (inst / "root").mkdir()
        for rel, body in legacy_root.items():
            write(inst / "root" / rel, body)
        write(inst / "emulator.log", b"log line\n")
    return inst


def make_keep(keep_root: Path, sid: str, instances: dict[str, dict], marker: bool = True, owner: dict | None = None,
              closed: float | None = 1.0) -> Path:
    from pcsx2dbg import cleanup
    kd = keep_root / sid
    kd.mkdir(parents=True)
    for name, files in instances.items():
        (kd / name).mkdir()
        for rel, body in files.items():
            write(kd / name / rel, body)
        write(kd / f"{name}.log", b"log\n")
        write(kd / f"{name}.json", b"{}")
    if marker:
        write(kd / cleanup.KEEP_MARKER, json.dumps({
            "marker": cleanup.KEEP_MARKER_KIND, "session_id": sid, "label": "synthetic",
            "owner": owner or {"pid": 0, "start": None, "label": "synthetic"}, "instances": sorted(instances),
            "closed": closed}).encode())
    return kd


def dead_owner() -> dict:
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return {"pid": p.pid, "start": "Thu Jan  1 00:00:00 1970", "ppid": 1, "label": "dead-owner", "cmd": "", "cwd": ""}


def make_record(base: Path, sid: str, owner: dict, *, keep_root: Path | None = None, closed: bool = False,
                token: str = "t"):
    from pcsx2dbg import sessions as S
    rec = S.SessionRecord.create(base, sid, Path(os.path.realpath(base / sid)), owner, S.token_sha(token), None,
                                 keep_dir=(keep_root / sid) if keep_root else None, keep_base=keep_root)
    if closed:
        rec.mark_closed("test")
    return rec


CAPTURE = {"cap/run.json": b'{"final": true}', "cap/frames.bin": b"F" * 20000, "state.p2s": b"S" * 7000}


# ---------------------------------------------------------------- part 1

def offline(root: Path) -> None:
    from pcsx2dbg import cleanup, sessions as S
    from pcsx2dbg.launcher import LaunchError, Session

    base = root / "base"
    base.mkdir()
    outside = root / "outside"                     # must never change
    write(outside / "precious.bin", b"P" * 999)
    write(outside / "PCSX2" / "bios" / "real-bios.bin", b"R" * 999)
    outside_hash = tree_hash(outside)

    # ---- classification
    d = base / "s-plain"
    make_instance(d)
    write(d / "iso-game.iso", b"I" * 9000)
    plan = cleanup.inspect_scratch(d)
    inst = plan["instances"]["i0"]
    kinds = cleanup.summarize(inst["disposable"])
    ok("a plain instance is all disposable: BIOS copies, emulator data, a blank memory card",
       not inst["keepers"] and set(kinds) == {"BIOS copies", "emulator data", "blank memory card"}
       and kinds["BIOS copies"] == 5064, (kinds, inst["keepers"]))
    ok("BIOS copies are first in the list (removed first)", inst["disposable"][0]["kind"] == "BIOS copies")
    ok("a disc image clone is disposable", [i["kind"] for i in plan["disposable"]] == ["disc image clone"])
    before = tree_hash(d)
    rep = cleanup.retire_scratch(d, base, dry_run=True)
    ok("dry run: reports what would go, deletes nothing",
       rep["freed_bytes"] > 17000 and not rep["left"] and tree_hash(d) == before, rep)
    rep = cleanup.retire_scratch(d, base)
    ok("retire removes the whole folder of a session without keepers", not d.exists() and not rep["left"]
       and not rep["keepers"] and not rep["refused"], rep)

    d = base / "s-card"
    make_instance(d, card=b"\xff" * 2000 + b"Sony PS2 Memory Card Format" + b"\xff" * 2000)
    rep = cleanup.retire_scratch(d, base)
    card = d / "i0/data/PCSX2/memcards/Mcd001.ps2"
    ok("a memory card with data is a keeper: it stays, the BIOS copies go, the instance record stays with it",
       card.is_file() and not (d / "i0/data/PCSX2/bios").exists() and rep["left"]
       and [k["kind"] for k in rep["keepers"]] == ["memory card with data"] and (d / "i0/instance.json").is_file(),
       rep)
    ok("what is left of that folder is only the keeper and its record",
       sorted(p.relative_to(d).as_posix() for p in d.rglob("*") if p.is_file())
       == ["i0/data/PCSX2/memcards/Mcd001.ps2", "i0/instance.json"])

    d = base / "s-outputs"
    inst_dir = make_instance(d)
    for sub in ("sstates", "snaps", "videos", "textures"):
        write(inst_dir / "data/PCSX2" / sub / "made-by-hand.bin")
    write(inst_dir / "mystery.bin")
    write(inst_dir / "copied.p2s")
    rep = cleanup.retire_scratch(d, base, copies=[str(inst_dir / "copied.p2s")])
    ok("files in the emulator's own output folders and an unrecognised file are keepers; a recorded copy goes",
       sorted(k["kind"] for k in rep["keepers"]) == ["save state", "screenshot", "texture dump",
                                                     "unrecognised file or folder", "video"]
       and not (inst_dir / "copied.p2s").exists() and (inst_dir / "mystery.bin").is_file(), rep["keepers"])

    d = base / "s-legacy"
    make_instance(d, legacy_root=CAPTURE)
    write(d / "report-bios.json", b"{}")
    rep = cleanup.retire_scratch(d, base)
    ok("layout before 0.7.0: the write root's capture and state stay, with the log; the BIOS copies go",
       (d / "i0/root/cap/frames.bin").is_file() and (d / "i0/root/state.p2s").is_file()
       and (d / "i0/emulator.log").is_file() and not (d / "i0/data").exists()
       and sorted(k["kind"] for k in rep["keepers"]) == ["frame store", "report", "save state"], rep["keepers"])
    d = base / "s-legacy-empty"
    make_instance(d, legacy_root={})
    rep = cleanup.retire_scratch(d, base)
    ok("layout before 0.7.0 with an empty write root: everything goes, log included", not d.exists(), rep)

    d = base / "s-unknown"
    write(d / "notes" / "todo.txt")
    plan = cleanup.inspect_scratch(d)
    rep = cleanup.retire_scratch(d, base)
    ok("a folder that is not an instance is not recognised and nothing in it is removed",
       not plan["recognised"] and (d / "notes/todo.txt").is_file() and rep["left"]
       and rep["keepers"][0]["kind"] == "unrecognised folder", rep)

    # ---- symbolic links
    if can_symlink(base):
        d = base / "s-links"
        inst_dir = make_instance(d)
        os.symlink(outside, inst_dir / "data/PCSX2/cache/link-out")
        shutil.rmtree(inst_dir / "data/PCSX2/bios")
        os.symlink(outside / "PCSX2" / "bios", inst_dir / "data/PCSX2/bios")
        rep = cleanup.retire_scratch(d, base)
        ok("links among disposable files are removed as links; their targets are untouched",
           not d.exists() and tree_hash(outside) == outside_hash, rep)

        d = base / "s-datalink"
        (d / "i0").mkdir(parents=True)
        write(d / "i0/instance.json", b"{}")
        os.symlink(outside, d / "i0/data")
        rep = cleanup.retire_scratch(d, base)
        ok("a data folder that is a link is never followed: kept as a keeper, the target untouched",
           os.path.islink(d / "i0/data") and tree_hash(outside) == outside_hash
           and any("symbolic link" in k["kind"] for k in rep["keepers"]), rep)
        rep = cleanup.retire_scratch(d, base, delete_keepers=True)
        ok("even with delete_keepers the link goes as a link and the target stays",
           not d.exists() and tree_hash(outside) == outside_hash, rep)

        os.symlink(outside, base / "s-dirlink")
        rep = cleanup.retire_scratch(base / "s-dirlink", base, delete_keepers=True)
        ok("a session folder that is a link is refused",
           rep["refused"] and tree_hash(outside) == outside_hash and os.path.islink(base / "s-dirlink"), rep)
        os.unlink(base / "s-dirlink")
    else:
        for name in ('links among disposable files are removed as links; their targets are untouched',
                     'a data folder that is a link is never followed: kept as a keeper, the target untouched',
                     'even with delete_keepers the link goes as a link and the target stays',
                     'a session folder that is a link is refused'):
            skipped(name, "this process may not create symbolic links (Windows without the privilege)")

    # ---- roots and paths
    d = root / "elsewhere" / "s-x"
    make_instance(d)
    before = tree_hash(d)
    rep = cleanup.retire_scratch(d, base)
    ok("a folder that is not directly in the given base is refused", rep["refused"] and tree_hash(d) == before, rep)
    for bad, name in ((Path.home(), "the home folder"), (Path(Path.home().anchor), "the file-system root"),
                      (Path.home().parent, "a parent of the home folder")):
        try:
            cleanup.check_root(bad)
            ok(f"{name} is refused as a root", False)
        except cleanup.CleanupRefused:
            ok(f"{name} is refused as a root", True)
    prot = root / "protected"
    make_instance(prot / "s-p")
    before = tree_hash(prot)
    os.environ["PCSX2_AGENT_PROTECTED"] = str(prot)
    rep = cleanup.retire_scratch(prot / "s-p", prot, delete_keepers=True)
    ok("a folder under PCSX2_AGENT_PROTECTED is refused, even with delete_keepers",
       rep["refused"] and tree_hash(prot) == before, rep)
    for kw, what in (({"scratch_base": prot / "b"}, "scratch base"),
                     ({"scratch_base": base, "keep_base": prot / "k"}, "keep root")):
        try:
            Session(lock=None, **kw).open()
            ok(f"the launcher refuses a protected folder as {what}", False)
        except LaunchError as e:
            ok(f"the launcher refuses a protected folder as {what}", "protected" in str(e), e)
    del os.environ["PCSX2_AGENT_PROTECTED"]
    dl = cleanup._Deleter(base)
    try:
        dl.remove({"path": str(outside / "precious.bin"), "bytes": 1, "files": 1, "kind": "x"})
        ok("the deleter refuses a path outside its root", False)
    except cleanup.CleanupRefused:
        ok("the deleter refuses a path outside its root", (outside / "precious.bin").is_file())
    try:
        dl.remove({"path": str(base / ".." / "outside" / "precious.bin"), "bytes": 1, "files": 1, "kind": "x"})
        ok("the deleter refuses a path that leaves its root through '..'", False)
    except cleanup.CleanupRefused:
        ok("the deleter refuses a path that leaves its root through '..'", (outside / "precious.bin").is_file())

    # ---- keep folders
    keep = base / "keep"
    kd = make_keep(keep, "k-empty", {"i0": {}})
    rep = cleanup.retire_keep(kd, keep)
    ok("a keep folder nothing was written to goes (log, instance record, session.json)", not kd.exists(), rep)
    kd = make_keep(keep, "k-full", {"i0": CAPTURE, "i1": {}})
    before_cap = tree_hash(kd / "i0")
    rep = cleanup.retire_keep(kd, keep)
    ok("a keep folder with keepers stays: capture, state, their log; the instance that wrote nothing is tidied",
       tree_hash(kd / "i0") == before_cap and (kd / "i0.log").is_file() and (kd / "session.json").is_file()
       and not (kd / "i1").exists() and not (kd / "i1.log").exists()
       and sorted(k["kind"] for k in rep["keepers"]) == ["frame store", "save state"] and rep["left"], rep)
    kd2 = make_keep(keep, "k-nomarker", {"i0": {}}, marker=False)
    before = tree_hash(kd2)
    rep = cleanup.retire_keep(kd2, keep, delete_keepers=True)
    ok("a keep folder without this fork's session.json is never touched, even with delete_keepers",
       tree_hash(kd2) == before and rep["refused"], rep)
    kd3 = make_keep(keep, "k-wrongmarker", {"i0": {}})
    write(kd3 / "session.json", json.dumps({"marker": cleanup.KEEP_MARKER_KIND, "session_id": "other"}).encode())
    rep = cleanup.retire_keep(kd3, keep)
    ok("a session.json that names another session does not count", kd3.exists() and rep["refused"], rep)
    kd4 = make_keep(keep, "k-inst", {"a": {}, "b": {}})
    rep = cleanup.retire_keep(kd4, keep, instances=["a"])
    ok("retiring one instance leaves the others' files",
       not (kd4 / "a").exists() and not (kd4 / "a.log").exists() and (kd4 / "b.log").is_file(), rep)
    shutil.rmtree(kd2), shutil.rmtree(kd3), shutil.rmtree(kd4)

    # ---- clean(): records, folders without a record, keep folders
    S.ONLY_GIVEN = True
    me = S.owner_identity("test_cleanup")
    make_instance(base / "c-live", legacy_root=CAPTURE)
    make_record(base, "c-live", me)
    make_instance(base / "c-closed", legacy_root=CAPTURE)
    make_record(base, "c-closed", me, closed=True)
    make_instance(base / "c-stale")
    make_record(base, "c-stale", dead_owner(), keep_root=keep)
    make_keep(keep, "c-stale", {"i0": CAPTURE})
    make_instance(base / "c-untrusted")
    rec = make_record(base, "c-untrusted", dead_owner())
    rec.data["dir"] = str(outside)
    rec.save()
    make_instance(base / "c-norecord", legacy_root=CAPTURE)
    make_instance(base / "c-running", pid=os.getpid(), pid_start=S.proc_start(os.getpid()))
    for f in ("c-norecord", "c-running"):
        old = time.time() - 3600
        for p in [base / f, base / f / "i0", base / f / "i0" / "instance.json", base / f / "i0" / "data"]:
            os.utime(p, (old, old))
    make_instance(base / "c-fresh")
    before_all = tree_hash(base)
    dry = cleanup.clean([base], dry_run=True)
    ok("clean --dry-run changes nothing", tree_hash(base) == before_all)
    rows = {r["session_id"]: r for r in dry["scratch"]}
    ok("clean lists every leftover with owner, age, state and what it holds",
       {"c-live", "c-closed", "c-stale", "c-untrusted", "c-norecord", "c-running", "c-fresh", "s-card"} <= set(rows)
       and rows["c-closed"]["label"] == "test_cleanup" and rows["c-norecord"]["label"] == "synthetic"
       and "BIOS copies" in rows["c-stale"]["removed"] and rows["c-norecord"]["keeper_bytes"] > 27000,
       {k: (v.get("action"), v.get("label")) for k, v in rows.items()})
    res = cleanup.clean([base])
    rows = {r["session_id"]: r for r in res["scratch"]}
    ok("clean skips a live session entirely", "skipped" in rows["c-live"]["action"]
       and (base / "c-live/i0/data/PCSX2/bios/bios.bin").is_file(), rows["c-live"])
    ok("clean: a closed session loses its BIOS copies and keeps its capture and its record",
       not (base / "c-closed/i0/data").exists() and (base / "c-closed/i0/root/cap/frames.bin").is_file()
       and S.SessionRecord.path_for(base, "c-closed").is_file(), rows["c-closed"])
    ok("clean: a dead session without keepers in scratch goes with its record; its keep folder stays intact",
       not (base / "c-stale").exists() and not S.SessionRecord.path_for(base, "c-stale").exists()
       and (keep / "c-stale/i0/cap/frames.bin").is_file() and (keep / "c-stale/i0.log").is_file(), rows["c-stale"])
    ok("clean: a record that names a folder elsewhere is not followed",
       "skipped" in rows["c-untrusted"]["action"] and tree_hash(outside) == outside_hash
       and (base / "c-untrusted/i0/data/PCSX2/bios/bios.bin").is_file(), rows["c-untrusted"])
    ok("clean: a folder without a record that nothing uses loses its BIOS copies and keeps its capture",
       not (base / "c-norecord/i0/data").exists() and (base / "c-norecord/i0/root/state.p2s").is_file(),
       rows["c-norecord"])
    ok("clean: a folder whose emulator still runs is skipped",
       "still runs" in rows["c-running"]["action"] and (base / "c-running/i0/data/PCSX2/bios/bios.bin").is_file(),
       rows["c-running"])
    ok("clean: a folder that changed within the last minute is skipped",
       "session may be starting" in rows["c-fresh"]["action"]
       and (base / "c-fresh/i0/data/PCSX2/bios/bios.bin").is_file(), rows["c-fresh"])
    krows = {r["session_id"]: r for r in res["keep"]}
    ok("clean lists keep folders with what they hold and removes none that holds keepers",
       krows["c-stale"]["holds"].get("frame store", 0) > 20000 and "kept" in krows["c-stale"]["action"]
       and krows["k-full"]["keeper_bytes"] > 27000 and (keep / "k-full/i0/state.p2s").is_file(), krows)
    again = cleanup.clean([base])
    ok("clean is idempotent: a second run frees nothing and deletes no keeper",
       again["freed_bytes"] == 0 and (base / "c-closed/i0/root/cap/frames.bin").is_file(), again["freed_bytes"])

    # ---- keepers go only on request
    for kw, why in (({"delete_keepers": True}, "without a session"),
                    ({"delete_keepers": True, "sessions": ["c-live"]}, "on a live session"),
                    ({"delete_keepers": True, "sessions": ["c-running"]}, "on a folder whose emulator runs")):
        before = tree_hash(base)
        try:
            cleanup.clean([base], **kw)
            ok(f"delete_keepers {why} is refused", False)
        except cleanup.CleanupRefused:
            ok(f"delete_keepers {why} is refused and deletes nothing", tree_hash(base) == before)
    cli = [sys.executable, "-m", "pcsx2dbg.sessions", "--scratch", str(base), "--only"]
    env = dict(os.environ, PYTHONPATH=str(PY))
    before = tree_hash(base)
    r = subprocess.run(cli + ["clean", "--session", "c-closed", "--delete-keepers", "--dry-run"], env=env,
                       capture_output=True, text=True)
    cap_line = [ln for ln in r.stdout.splitlines() if "frame store" in ln and "c-closed" in ln]
    ok("command line: --delete-keepers --dry-run prints each keeper's path and size and deletes nothing",
       r.returncode == 0 and cap_line and "KiB" in cap_line[0] and tree_hash(base) == before
       and "would be deleted" in r.stdout, r.stdout + r.stderr)
    other = tree_hash(base / "c-norecord")
    r = subprocess.run(cli + ["clean", "--session", "c-closed", "--delete-keepers"], env=env,
                       capture_output=True, text=True)
    listed = r.stdout.find("frame store")
    ok("command line: --delete-keepers lists the keepers first, then deletes that one session's and no other's",
       r.returncode == 0 and 0 <= listed < r.stdout.find("scratch c-closed") and not (base / "c-closed").exists()
       and not S.SessionRecord.path_for(base, "c-closed").exists() and tree_hash(base / "c-norecord") == other
       and (keep / "k-full/i0/state.p2s").is_file(), r.stdout + r.stderr)
    r = subprocess.run(cli + ["clean", "--delete-keepers"], env=env, capture_output=True, text=True)
    ok("command line: --delete-keepers without --session exits 2", r.returncode == 2 and "refused" in r.stderr,
       r.stderr)
    r = subprocess.run(cli + ["clean", "--session", "k-full", "--delete-keepers"], env=env, capture_output=True,
                       text=True)
    ok("command line: --delete-keepers removes a keep folder's recordings when asked for that session",
       r.returncode == 0 and not (keep / "k-full").exists() and (keep / "c-stale/i0/cap/frames.bin").is_file(),
       r.stdout + r.stderr)
    r = subprocess.run(cli + ["clean", "--dry-run"], env=env, capture_output=True, text=True)
    ok("command line: clean --dry-run prints owner, age, sizes and keepers",
       r.returncode == 0 and "keeper" in r.stdout and "age" in r.stdout and "would free" in r.stdout, r.stdout)

    # ---- reap and stop
    make_instance(base / "r-keep", legacy_root=CAPTURE)
    make_record(base, "r-keep", dead_owner())
    make_instance(base / "r-plain")
    make_record(base, "r-plain", dead_owner())
    make_instance(base / "r-live", legacy_root=CAPTURE)
    make_record(base, "r-live", me)
    live_before = tree_hash(base / "r-live")
    dry = S.reap([base], dry_run=True)
    ok("reap --dry-run deletes nothing", (base / "r-plain/i0/data/PCSX2/bios/bios.bin").is_file()
       and {x["session_id"] for x in dry["removed"]} >= {"r-keep", "r-plain"}, dry)
    res = S.reap([base])
    by = {x["session_id"]: x for x in res["removed"] + res["kept"]}
    ok("reap: a dead session's capture survives; its BIOS copies go; its record stays, marked closed",
       (base / "r-keep/i0/root/cap/frames.bin").is_file() and not (base / "r-keep/i0/data").exists()
       and by["r-keep"]["scratch_removed"] is False and len(by["r-keep"]["keepers"]) == 2
       and S.find_record("r-keep", [base]).status()["closed"], by["r-keep"])
    ok("reap: a dead session without keepers goes entirely",
       not (base / "r-plain").exists() and by["r-plain"]["scratch_removed"] is True, by["r-plain"])
    ok("reap leaves a live session alone", tree_hash(base / "r-live") == live_before
       and "live" in by["r-live"]["state"], by["r-live"])
    res2 = S.reap([base])
    ok("a second reap keeps that capture too",
       (base / "r-keep/i0/root/cap/frames.bin").is_file()
       and any(x["session_id"] == "r-keep" for x in res2["kept"]), res2)
    make_instance(base / "st-keep", legacy_root=CAPTURE)
    make_record(base, "st-keep", dead_owner(), token="secret")
    r = subprocess.run(cli + ["stop", "st-keep", "--token", "secret", "--rm-scratch"], env=env,
                       capture_output=True, text=True)
    ok("command line: stop --rm-scratch exits 3 while keepers remain, removes the BIOS copies, keeps the capture",
       r.returncode == 3 and "keepers" in r.stderr and (base / "st-keep/i0/root/cap/frames.bin").is_file()
       and not (base / "st-keep/i0/data").exists(), r.stdout + r.stderr)
    make_instance(base / "st-plain")
    make_record(base, "st-plain", dead_owner(), token="secret")
    r = subprocess.run(cli + ["stop", "st-plain", "--token", "secret", "--rm-scratch"], env=env,
                       capture_output=True, text=True)
    ok("command line: stop --rm-scratch exits 0 when nothing but disposable files were there",
       r.returncode == 0 and not (base / "st-plain").exists(), r.stdout + r.stderr)
    ok("nothing outside the scratch base and keep root changed", tree_hash(outside) == outside_hash)

    # ---- the launcher (no emulator: open and close)
    b2 = root / "base2"
    s = Session(scratch_base=b2, lock=None, label="test_cleanup")
    s.open()
    marker = cleanup.read_marker(s.keep_dir)
    ok("Session.open: a keep folder under <scratch base>/keep with this fork's session.json",
       s.keep_dir == Path(os.path.realpath(b2)) / "keep" / s.id and marker and marker["label"] == "test_cleanup"
       and S.find_record(s.id, [b2]).keep_dir == s.keep_dir, marker)
    s.close()
    ok("a session that wrote nothing leaves nothing: no scratch folder, no keep folder, no record",
       not s.dir.exists() and not s.keep_dir.exists() and not (b2 / "keep").exists()
       and not list(b2.glob("*.session.json")), sorted(p.name for p in b2.iterdir()))
    rp = s.keep_path("report.json")
    rp.write_text("{}")
    ok("keep_path after close: the keep folder and its session.json exist again",
       rp.parent == s.keep_dir and cleanup.read_marker(s.keep_dir) is not None)
    res = cleanup.clean([b2])
    ok("clean keeps a report written through keep_path",
       rp.is_file() and res["keep"][0]["holds"] == {"report": 2}, res["keep"])
    s = Session(scratch_base=b2, lock=None, keep_base=root / "named-keep")
    s.open()
    write(s.keep_dir / "i0" / "shot.png", b"png")
    write(s.dir / "i0" / "data" / "PCSX2" / "bios" / "b.bin", b"B" * 10)
    write(s.dir / "i0" / "instance.json", b"{}")
    s.instances.clear()
    s.close()
    ok("a named keep root: the picture stays there after close, the BIOS copy and the scratch folder are gone",
       (root / "named-keep" / s.id / "i0" / "shot.png").is_file() and not s.dir.exists()
       and s.cleanup["kept_in"] == str(s.keep_dir) and cleanup.read_marker(s.keep_dir)["closed"], s.cleanup)
    ok("a named keep root is remembered for `clean`",
       Path(os.path.realpath(root / "named-keep")) in S.registered_keep_roots())
    s = Session(scratch_base=b2, lock=None, retain_scratch=True)
    s.open()
    write(s.dir / "i0" / "data" / "PCSX2" / "bios" / "b.bin", b"B" * 10)
    write(s.dir / "i0" / "data" / "PCSX2" / "cache" / "c.bin", b"C" * 10)
    write(s.dir / "i0" / "instance.json", b"{}")
    s.close()
    ok("retain_scratch: only the BIOS copies go at close; the record stays (closed) for `clean`",
       not (s.dir / "i0/data/PCSX2/bios").exists() and (s.dir / "i0/data/PCSX2/cache/c.bin").is_file()
       and S.find_record(s.id, [b2]).status()["closed"])
    for kw, what in (({"keep_base": b2}, "the scratch base as keep root"), ({"session_id": "keep"}, "the session id 'keep'"),
                     ({"session_id": "../x"}, "a session id with a path in it")):
        try:
            Session(scratch_base=b2, lock=None, **kw).open()
            ok(f"the launcher refuses {what}", False)
        except LaunchError:
            ok(f"the launcher refuses {what}", True)
    S.ONLY_GIVEN = False


# ---------------------------------------------------------------- part 2 (emulator)

def child_main(a) -> None:
    """An owner that crashes: launch, capture, exit without closing."""
    from pcsx2dbg.launcher import LaunchConfig, Session
    s = Session(scratch_base=a.scratch, lock=Path(a.lock) if a.lock else None, label="test_cleanup-crasher")
    s.open()
    inst = s.launch("crash", LaunchConfig(bios_only=True, unlimited=True, lease_s=8, rtc="2026-01-01 00:00:00"))
    c = inst.client()
    c.wait_vm(60)
    c.call("run", until={"vsyncs": 60}, timeout_s=120)
    c.call("capture_start", dir="cap", keyframe_every=10, state_every=0)
    c.call("run", until={"vsyncs": 20}, timeout_s=120)
    c.call("capture_stop", timeout=120)
    print(json.dumps({"session_id": s.id, "pid": inst.pid, "start": inst.start, "root": str(inst.root),
                      "data": str(inst.data)}), flush=True)
    os._exit(0)          # no close: the record, the lock and the emulator are left behind


def emulator_part(a) -> None:
    from pcsx2dbg import cleanup, pxfs, sessions as S
    from pcsx2dbg.launcher import LaunchConfig, Session
    base = Path(os.path.realpath(a.scratch)) / "emu"
    base.mkdir(parents=True, exist_ok=True)
    S.ONLY_GIVEN = True

    def frames(store: Path) -> int:
        st = pxfs.Store(store)
        v = st.verify()
        return st.frames() if not v["crc_bad"] and not v["pages_bad"] else -1

    # ---- session 1: stop by session id
    s = Session(scratch_base=base, lock=Path(a.lock) if a.lock else None, label="test_cleanup")
    s.open()
    try:
        inst = s.launch("one", LaunchConfig(bios_only=True, unlimited=True, lease_s=120, rtc="2026-01-01 00:00:00"))
        c = inst.client()
        c.wait_vm(60)
        c.call("run", until={"vsyncs": 60}, timeout_s=120)
        ok("the write root is in the keep folder, outside the scratch folder",
           inst.root == s.keep_dir / "one" and base / s.id not in inst.root.parents
           and c.call("hello")["instance"]["root"] == str(inst.root), inst.root)
        c.call("capture_start", dir="cap", keyframe_every=10, state_every=0)
        c.call("run", until={"vsyncs": 20}, timeout_s=120)
        c.call("capture_stop", timeout=120)
        c.call("gs_field", path="shot.png")
        bios_copy = inst.data / "PCSX2" / "bios"
        n_bios = len(list(bios_copy.iterdir()))
        foot = cleanup.inspect_scratch(s.dir)
        kinds = cleanup.summarize(foot["instances"]["one"]["disposable"])
        print("  metric scratch footprint while running (bytes): "
              + json.dumps({k: v for k, v in kinds.items()}), flush=True)
        print(f"  metric capture bytes (20 frames) = {cleanup.tree_size(inst.root / 'cap')[0]}", flush=True)
        ok("while it runs the scratch folder holds only disposable files (BIOS copies, emulator data)",
           n_bios > 0 and not foot["instances"]["one"]["keepers"] and "BIOS copies" in kinds, foot)
        live = cleanup.clean([base])
        ok("clean leaves a running session alone", bios_copy.is_dir() and (inst.root / "cap" / "run.json").is_file()
           and all("skipped" in r["action"] for r in live["scratch"] + live["keep"]), live)
        cap, shot, keep_dir, sdir, log = inst.root / "cap", inst.root / "shot.png", s.keep_dir, s.dir, inst.log
        res = S.stop_session(s.id, token=s.token, bases=[base])
    finally:
        s.close()
    ok("stop: the emulator exits cleanly", all(e.get("clean_exit") for e in res["emulators"]), res)
    ok("stop: the capture survives and still reconstructs", frames(cap) == 20 and shot.is_file(), res)
    ok("stop: the BIOS copies and the whole scratch folder are gone, and the record",
       not sdir.exists() and res.get("scratch_removed") and not list(base.glob("*.session.json")), res)
    ok("stop: the emulator's log stays with the capture", log.is_file() and log.stat().st_size > 0
       and res.get("kept_in") == str(keep_dir), res)

    # ---- session 2: the owner crashes; reap, then clean
    p = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--child", "--scratch", str(base)]
                       + (["--lock", str(a.lock)] if a.lock else []),
                       env=dict(os.environ, PYTHONPATH=str(PY)), capture_output=True, text=True, timeout=300)
    info = json.loads(p.stdout.strip().splitlines()[-1]) if p.stdout.strip() else {}
    if not ok("a second owner launched, captured and exited without closing", bool(info), p.stdout + p.stderr):
        return
    cap2, data2 = Path(info["root"]) / "cap", Path(info["data"])
    early = S.reap([base])
    ok("reap while the orphaned emulator still runs removes nothing",
       data2.is_dir() and any(x["session_id"] == info["session_id"] for x in early["kept"]), early)
    t0 = time.monotonic()
    while S.proc_alive(info["pid"], info["start"]) and time.monotonic() - t0 < 60:
        time.sleep(0.5)
    ok("the orphaned emulator ends by its lease", not S.proc_alive(info["pid"], info["start"]),
       f"{time.monotonic() - t0:.0f} s")
    res = S.reap([base], locks=bool(a.lock))
    ok("reap: the dead session's record and scratch folder (BIOS copies) are gone",
       not data2.exists() and not (base / info["session_id"]).exists()
       and any(x["session_id"] == info["session_id"] and x["scratch_removed"] for x in res["removed"]), res)
    ok("reap: the capture survives and still reconstructs", frames(cap2) == 20, res)
    if a.lock:
        ok("reap --locks released the dead owner's run lock", not Path(a.lock).exists(), res.get("lock_kept"))
    res = cleanup.clean([base])
    ok("clean: both captures survive and still reconstruct", frames(cap) == 20 and frames(cap2) == 20, res)
    rows = {r["session_id"]: r for r in res["keep"]}
    ok("clean lists both keep folders with their frame stores and frees nothing",
       res["freed_bytes"] == 0 and all(rows[i]["holds"].get("frame store", 0) > 0 for i in (keep_dir.name, info["session_id"])),
       rows)
    left = [str(q) for q in base.rglob("*") if q.name in ("bios", "data", "PCSX2.ini")]
    ok("no BIOS copy and no emulator data folder is left anywhere under the scratch base", not left, left)
    S.ONLY_GIVEN = False


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scratch", type=Path, help="work folder (default: a temporary one, removed afterwards)")
    ap.add_argument("--emulator", action="store_true", help="also part 2: a BIOS boot (PCSX2_AGENT_BIOS_DIR)")
    ap.add_argument("--lock", help="run lock for part 2 (default PCSX2_AGENT_LOCK, else the usual one)")
    ap.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    a = ap.parse_args()
    if a.child:
        child_main(a)
        return 0
    own = a.scratch is None
    root = Path(os.path.realpath(a.scratch or tempfile.mkdtemp(prefix="pcsx2agent-cleanup-")))
    root.mkdir(parents=True, exist_ok=True)
    priv = root / "offline"
    if priv.exists():
        print(f"{priv} exists: give a fresh --scratch")
        return 2
    priv.mkdir()
    # Part 1 runs on a private temp dir and registry: nothing real is scanned.
    saved = {k: os.environ.get(k) for k in ("TMPDIR", "PCSX2_SESSIONS_REGISTRY", "PCSX2_AGENT_SCRATCH",
                                             "PCSX2_AGENT_KEEP", "PCSX2_AGENT_PROTECTED",
                                             "PCSX2_AGENT_SCRATCH_BASES", "PCSX2_AGENT_RETAIN_SCRATCH")}
    (priv / "tmp").mkdir()
    os.environ.update(TMPDIR=str(priv / "tmp"), PCSX2_SESSIONS_REGISTRY=str(priv / "registry"))
    for k in ("PCSX2_AGENT_SCRATCH", "PCSX2_AGENT_KEEP", "PCSX2_AGENT_PROTECTED", "PCSX2_AGENT_SCRATCH_BASES",
              "PCSX2_AGENT_RETAIN_SCRATCH"):
        os.environ.pop(k, None)
    try:
        offline(priv)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    if a.emulator:
        sys.path.insert(0, str(HERE))
        from test_bios import emulator_missing
        why = emulator_missing()
        if why:
            print(f"SKIPPED part 2: {why}")
        else:
            if a.lock is None:
                from pcsx2dbg.launcher import DEFAULT_LOCK
                a.lock = str(DEFAULT_LOCK)
            os.environ["PCSX2_SESSIONS_REGISTRY"] = str(root / "emu-registry")
            # A keep root of its own, like the registry, and where the default layout
            # puts it (<scratch base>/keep, the root `clean --only <base>` lists).  With
            # the caller's PCSX2_AGENT_KEEP (a folder other sessions keep things in)
            # `clean` listed and tidied their folders too while this test's sessions
            # lived, the check "clean leaves a running session alone" failed on them,
            # and the last checks did not find this test's own keep folders.
            os.environ["PCSX2_AGENT_KEEP"] = str(root / "emu" / "keep")
            try:
                emulator_part(a)
            finally:
                for k in ("PCSX2_SESSIONS_REGISTRY", "PCSX2_AGENT_KEEP"):
                    if saved[k] is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = saved[k]
    if own:
        shutil.rmtree(root, ignore_errors=True)
    print(f"{sum(RESULTS)}/{len(RESULTS)} checks passed"
          + (f", {len(SKIPPED)} skipped (see [SKIP])" if SKIPPED else "")
          + (" (scratch: a temporary folder, removed)" if own else f" (scratch: {root})"))
    return 0 if all(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
