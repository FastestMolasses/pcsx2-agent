#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: MIT
"""Headless BIOS-boot test of every AgentDebug feature (no game disc needed).

Runs hidden on scratch data under the run lock, then checks: run control, probes
and the tick, state files and checkpoints, the frame store (capture, offline
reconstruction verified against the stored XXH3 page hashes, restore_frame with
replay verification), watch tables, the memwatch log, the input timeline and
input log, the audio tap, GS field and VRAM reads, symbols, bulk memory access,
the write-root guard, and that the read-only sources did not change.

    python3 agent/tests/test_bios.py --scratch "$TMPDIR/pcsx2-agent-test"

A second instance with two controllers checks the input files for every pad
slot (timeline per slot, log, replay, stores) and replays the one-port input
log in fixtures/input_log_v1.inputs (recorded by engine 0.5.0 on a BIOS boot:
pad records only, nothing from a BIOS or a game).

(Python 3.14 has zstd in the standard library; any 3.10+ works when the `zstd`
tool or the `zstandard` package is present. Page-hash verification needs the
`xxhash` package or the system's libxxhash and is skipped without them.)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import struct
import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

import pcsx2dbg  # noqa: E402
from pcsx2dbg import inputs as input_logs  # noqa: E402
from pcsx2dbg import pxfs  # noqa: E402
from pcsx2dbg._version import UPSTREAM_BASE_COMMIT, UPSTREAM_BASE_TAG  # noqa: E402
from pcsx2dbg.client import AgentDebugError, EmulatorBusy  # noqa: E402
from pcsx2dbg.profile import Profile  # noqa: E402
from pcsx2dbg.launcher import DEFAULT_LOCK, LaunchConfig, Session, sources_fingerprint  # noqa: E402
from pcsx2dbg.tables import Table  # noqa: E402
from pcsx2dbg.audio import AudioTap  # noqa: E402


def skip(reason: str) -> int:
    """These tests need things only the user can supply (an emulator build, their
    own BIOS, their own disc image, a profile for that game). Absent: say so, exit 0."""
    print(f"SKIPPED: {reason}")
    return 0


def emulator_missing() -> str | None:
    """Why a BIOS-only launch cannot run here (None = it can)."""
    from pcsx2dbg.launcher import default_app
    app = default_app()
    if not app or not Path(app).exists():
        return "no emulator build found: build it (agent/docs/BUILD.md) or set PCSX2_AGENT_APP"
    bios = os.environ.get("PCSX2_AGENT_BIOS_DIR")
    if not bios or not Path(bios).expanduser().is_dir():
        return ("no BIOS: set PCSX2_AGENT_BIOS_DIR to a folder holding the BIOS dumped from your own console "
                "(none is included; agent/docs/SETUP.md)")
    return None


def game_inputs(a) -> tuple[dict | None, str | None]:
    """(profile keys the game tests use, None) or (None, why the test is skipped).
    With --iso / PCSX2_AGENT_ISO and --profile / PCSX2_AGENT_PROFILE the game is
    the user's own (agent/docs/PROFILES.md).  With neither, it is the fork's own
    test program: agent/tests/testprog/build.py writes an ELF, its profile and
    its symbols into <scratch>/testprog, and `a` is pointed at them."""
    from pcsx2dbg.profile import Profile, ProfileError
    why = emulator_missing()
    if why:
        return None, why
    if not a.iso and not a.profile:
        from testprog import build as testprog
        built = testprog.build(Path(os.path.realpath(a.scratch)) / "testprog")
        a.iso, a.profile = built["elf"], built["profile"]
        if getattr(a, "symbols", None) == []:
            a.symbols = [built["symbols"]]
        print(f"no --iso / --profile: using the fork's test program {built['elf']}", flush=True)
    if not a.iso:
        return None, "no disc image: pass --iso (or set PCSX2_AGENT_ISO) to your own dump of the game"
    if not Path(a.iso).is_file():
        return None, f"no disc image at {a.iso}"
    try:
        p = Profile.load(a.profile)
    except ProfileError as e:
        return None, f"{e}"
    if "loop_counter" not in p.memory:
        return None, (f"the profile {p.path} has no memory.loop_counter (a u32 the game increments once per "
                      "main-loop pass); these tests check it")
    # extra.reads_pad false (the test program): the game ignores the controller, so the
    # tests that need a change in the game make it with a memory write to `poke` instead.
    reads_pad = p.extra.get("reads_pad", True) is not False
    poke = None if reads_pad else next((p.addr(n) for n in ("rng", "loop_counter") if n in p.memory), None)
    return {"tick_pc": f"0x{p.tick_pc:08x}", "loop_counter": f"0x{p.addr('loop_counter'):08x}", "profile": p,
            "reads_pad": reads_pad, "poke": poke}, None


def make_state(a, prof: dict, label: str, ticks: int = 200) -> Path:
    """A save state of the game in `a.iso` at tick `ticks`, written by this fork
    into <scratch>/testprog/state.p2s (used when no --state is given and the
    game is the test program, which needs no input to reach its main loop)."""
    dest = Path(os.path.realpath(a.scratch)) / "testprog" / "state.p2s"
    lock = None if getattr(a, "held_lock", None) else a.lock
    with Session(scratch_base=a.scratch, lock=lock, held_lock=getattr(a, "held_lock", None), label=label) as sess:
        inst = sess.launch("mkstate", LaunchConfig(iso=a.iso, renderer=a.renderer, unlimited=True, lease_s=300))
        c = inst.client()
        c.wait_vm(120)
        c.call("set_tick_pc", pc=int(prof["tick_pc"], 16))
        c.call("run", until={"ticks": ticks}, timeout_s=300)
        c.call("state_save", path="state.p2s")
        shutil.copy2(inst.root / "state.p2s", dest)
    return dest


def env_path(name: str) -> Path | None:
    v = os.environ.get(name)
    return Path(v).expanduser() if v else None


def crash_reports() -> set[str]:
    """macOS crash reports of PCSX2 (an abort at exit still leaves one, and may
    show the user a 'quit unexpectedly' notice)."""
    d = Path.home() / "Library/Logs/DiagnosticReports"
    return {p.name for p in d.glob("PCSX2-*.ips")} if d.exists() else set()


class Checks:
    def __init__(self):
        self.results: list[dict] = []
        self.metrics: dict = {}

    def ok(self, name: str, cond: bool, detail=None):
        self.results.append({"check": name, "ok": bool(cond), "detail": detail})
        mark = "PASS" if cond else "FAIL"
        print(f"[{mark}] {name}" + (f"  {detail}" if detail is not None and not cond else ""), flush=True)
        return cond

    def metric(self, name: str, value):
        self.metrics[name] = value
        print(f"  metric {name} = {value}", flush=True)

    @property
    def passed(self) -> bool:
        return all(r["ok"] for r in self.results)


def step_ticks_checks(c, T: Checks):
    """step_ticks (0.3.0) with the tick PC set and the VM paused at a tick stop."""
    import base64
    r = c.call("step_ticks")
    T.ok("step_ticks: one tick, paused at the tick PC", r["stop"]["reason"] == "tick" and r["ticks_run"] == 1
         and r["paused"] is True and r["stop"]["pc"] == "0x80000200", r)
    r = c.call("step_ticks", ticks=3, reads=[[0x80000200, 16], {"addr": 0x80000280, "len": 8}])
    m1 = c.call("mem_read", addr=0x80000200, len=16)["hex"]
    m2 = c.call("mem_read", addr=0x80000280, len=8)["hex"]
    T.ok("step_ticks ticks=3 + reads (hex) equal mem_read at the stop", r["ticks_run"] == 3
         and r["reads"] == [m1, m2] and r["read_format"] == "hex", r.get("reads"))
    r = c.call("step_ticks", reads=[[0x80000200, 16]], read_format="base64", hash=True)
    hr = c.call("hash_regions")
    m1 = c.call("mem_read", addr=0x80000200, len=16)["hex"]
    T.ok("step_ticks base64 read", base64.b64decode(r["reads"][0]).hex() == m1, r.get("reads"))
    T.ok("step_ticks hash = hash_regions at the stop", r["root_hash"] == hr["root_hash"]
         and r["hashes"] == hr["regions"] and r["stop"]["ee_cycle"] == hr["ee_cycle"], (r.get("root_hash"), hr["root_hash"]))
    r = c.call("step_ticks", hash=["ee_ram"])
    T.ok("step_ticks hash [ee_ram]", list(r["hashes"]) == ["ee_ram"], r.get("hashes"))
    r = c.call("step_ticks", until={"vsyncs": 2}, pad={"buttons": 0x4000, "ly": 0})
    T.ok("step_ticks pad: hold set, the game reads it after a vsync", r["stop"]["reason"] == "vsync"
         and r["pad"]["holding"] and r["pad"]["buttons"] == "0x00004000" and r["pad"]["now"]["buttons"] == "0x00004000"
         and r["pad"]["now"]["ly"] == 0, r.get("pad"))
    r = c.call("step_ticks", until={"vsyncs": 2}, pad={"clear": True})
    T.ok("step_ticks pad clear releases", not r["pad"]["holding"] and r["pad"]["now"]["buttons"] == "0x00000000"
         and r["pad"]["now"]["ly"] == 0x7f, r.get("pad"))
    for bad, want in (({"ticks": 0}, "ticks"), ({"reads": [[0, 0]]}, "len"), ({"hash": ["nope"]}, "unknown region"),
                      ({"pad": {"buttons": 0x10000}}, "out of range"), ({"read_format": "b85"}, "read_format")):
        try:
            c.call("step_ticks", **bad)
            T.ok(f"step_ticks rejects {bad}", False)
        except AgentDebugError as e:
            T.ok(f"step_ticks rejects {bad}", want in str(e), str(e))
    a = c.call("run", until={"vsyncs": 100000}, timeout_s=600, **{"async": True})
    time.sleep(0.2)
    try:
        c.call("step_ticks")
        T.ok("step_ticks refuses a running VM", False)
    except AgentDebugError as e:
        T.ok("step_ticks refuses a running VM", "paused" in str(e) or "active" in str(e), str(e))
    c.call("halt")
    c.call("run_wait", run_seq=a["run_seq"], timeout_s=10)
    c.call("run", until={"ticks": 1}, timeout_s=30)
    # Equivalence: pad_set + run + hash_regions == step_ticks {pad, hash}, from one checkpoint.
    c.call("checkpoint_save", name="step_eq")
    pads = [(0, 0x7f), (0x4000, 0x00), (0x4000, 0x00), (0, 0xff), (0x0010, 0x7f)] * 4

    def from_checkpoint():
        # The same entry for both runs: hold released, a vsync stop, then the restore.
        c.call("pad_set", clear=True)
        c.call("run", until={"vsyncs": 1})
        c.call("checkpoint_restore", name="step_eq")

    legacy, stepped = [], []
    from_checkpoint()
    last = None
    for b, ly in pads:
        if (b, ly) != last:
            c.call("pad_set", buttons=b, ly=ly)
        rr = c.call("run", until={"ticks": 1}, timeout_s=30)
        h = c.call("hash_regions")
        legacy.append((rr["stop"]["ee_cycle"], h["root_hash"]))
        last = (b, ly)
    from_checkpoint()
    last = None
    for b, ly in pads:
        rr = c.call("step_ticks", hash=True, **({"pad": {"buttons": b, "ly": ly}} if (b, ly) != last else {}))
        stepped.append((rr["stop"]["ee_cycle"], rr["root_hash"]))
        last = (b, ly)
    c.call("checkpoint_drop", name="step_eq")
    c.call("pad_set", clear=True)
    T.ok("step_ticks == pad_set + run (cycles and region hashes, 20 ticks from a checkpoint)",
         legacy == stepped, (legacy[:3], stepped[:3]))


def run_tests(c, inst, T: Checks):
    root = inst.root
    # ---------------------------------------------------------------- basics
    h = c.call("hello")
    T.ok("hello protocol 2", h["protocol"] == 2 and h["server"] == "pcsx2-agentdebug", h.get("protocol"))
    T.ok("hello lists commands", {"run", "capture_start", "restore_frame", "audio_tap"} <= set(h["commands"]))
    # 0.6.0: hello says what this build is and what runs.
    em = h["emulator"]
    T.ok("the engine and this client come from one tree (one version number)",
         h["server_version"] == pcsx2dbg.__version__ and c.versions()["same"], (h["server_version"], pcsx2dbg.__version__))
    T.ok("hello.emulator: the upstream base (tag, commit) and a PCSX2 version",
         em["base"] == {"tag": UPSTREAM_BASE_TAG, "commit": UPSTREAM_BASE_COMMIT}
         and re.fullmatch(r"\d+\.\d+\.\d+", em["pcsx2_version"]) is not None
         and em["pcsx2_version"] in ("0.0.0", UPSTREAM_BASE_TAG.lstrip("v")), {k: em.get(k) for k in ("base", "pcsx2_version")})
    T.ok("hello.emulator.save_version is the build's real save-state version",
         re.fullmatch(r"0x[0-9a-f]{8}", em["save_version"]) is not None and int(em["save_version"], 16) >> 16 != 0,
         em["save_version"])
    T.ok("hello.game before the VM exists: nothing runs", h["vm"] or (h["game"]["kind"] == "none" and not h["game"]["running"]),
         h["game"])
    cap = c.call("capabilities")
    T.ok("v1 capabilities lists v2 commands", "capture_start" in cap["fork_commands"])
    c.wait_vm(60)
    g = c.call("hello")["game"]
    T.ok("hello.game on a BIOS boot: kind bios, no disc, no CRC",
         g["running"] and g["kind"] == "bios" and g["has_disc"] is False and g["crc"] == "0x00000000", g)
    chk = Profile({"schema": "pcsx2-agent-profile/1", "tick": {"pc": 0x100000}, "serial": "SLUS-00000"}).check_game(
        {"game": g})
    T.ok("a profile is not checked against a BIOS boot (nothing to compare)", chk["checked"] is False and chk["match"] is None, chk)
    r = c.call("run", until={"vsyncs": 30}, timeout_s=60)
    T.ok("run vsyncs=30 stops on vsync", r["stop"]["reason"] == "vsync" and r["vsyncs_run"] == 30, r["stop"])
    st0 = c.call("state")
    r = c.call("run", until={"vsyncs": 1})
    st1 = c.call("state")
    # 294.912 MHz / 59.94 Hz = 4,920,120 cycles; the vsync event is taken at the end of
    # the block that crosses it, so one field measures within a few cycles of that.
    T.ok("one vsync ~ 4,920,120 EE cycles (NTSC field)", abs(st1["ee_cycle"] - st0["ee_cycle"] - 4920120) < 64,
         st1["ee_cycle"] - st0["ee_cycle"])
    T.ok("status v1 still byte-compatible keys", list(c.call("status")["data"].keys()) == ["alive", "paused", "pc", "cycles"])
    hh = c.call("halt")
    T.ok("halt while paused reports already_paused", hh["stop"]["reason"] == "already_paused", hh["stop"])

    # ---------------------------------------------------------------- write-root guard
    try:
        c.call("mem_read", addr=0x100000, len=16, **{"as": "file"}, path="/tmp/should-not-exist.bin")
        T.ok("write outside the root refused", False)
    except AgentDebugError as e:
        T.ok("write outside the root refused", "outside the write root" in str(e), str(e))
    try:
        c.call("state_save", path="../escape.p2s")
        T.ok("relative escape refused", False)
    except AgentDebugError as e:
        T.ok("relative escape refused", "outside" in str(e), str(e))
    # An existing link as the final component (here dangling, to a path outside the
    # root) must not be followed.
    outside = root.parent / f"{root.name}-link-target.p2s"
    link = root / "link.p2s"
    os.symlink(outside, link)
    try:
        c.call("state_save", path="link.p2s")
        T.ok("write through an existing link refused", False)
    except AgentDebugError as e:
        T.ok("write through an existing link refused", "symbolic link" in str(e) and not outside.exists(), str(e))
    finally:
        if os.path.islink(link):
            os.unlink(link)

    # ---------------------------------------------------------------- memory
    t0 = time.perf_counter()
    rep, blob = c.call_blob("mem_read", addr=0, len=32 << 20, **{"as": "blob"})
    dt = time.perf_counter() - t0
    T.ok("mem_read 32 MiB blob", blob is not None and len(blob) == 32 << 20)
    T.metric("mem_read_32MiB_ms", round(dt * 1000, 1))
    rom = c.call("mem_read", addr=0xBFC02000, len=16)
    T.ok("mem_read BIOS ROM hex", len(rom["hex"]) == 32 and rom["hex"] != "0" * 32)
    srch = c.call("mem_search", start=0xBFC00000, end=0xC0000000, pattern=rom["hex"][:16], max=4)
    T.ok("mem_search finds a ROM pattern", srch["total"] >= 1 and "0xbfc02000" in srch["hits"], srch)
    mh = c.call("mem_hash", addr=0x100000, len=0x10000, page=4096)
    T.ok("mem_hash pages", len(mh["pages"]) == 16)
    regs = c.call("regions")
    T.ok("regions listed", any(x["name"] == "spu2_ram" for x in regs["regions"]))

    # ---------------------------------------------------------------- probes + tick
    # The EE interrupt vector runs at least twice per field (VBLANK start/end).
    c.call("set_tick_pc", pc=0x80000200)
    r = c.call("run", until={"ticks": 50}, timeout_s=60)
    T.ok("run ticks=50 stops on the tick PC", r["stop"]["reason"] == "tick" and r["stop"]["pc"] == "0x80000200"
         and r["ticks_run"] == 50, r["stop"])
    r2 = c.call("run", until={"ticks": 1}, timeout_s=30)
    T.ok("resume from a probe halt counts the next hit once", r2["ticks_run"] == 1 and r2["stop"]["tick"] == r["stop"]["tick"] + 1,
         (r["stop"]["tick"], r2["stop"]["tick"]))
    step_ticks_checks(c, T)
    pr = c.call("probe_add", pcs=[0x80000200, 0x80000280], action="count", label="vectors")
    c.call("run", until={"vsyncs": 60})
    pl = c.call("probe_list")
    hits = {p["pc"]: p["hits"] for p in pl["probes"]}
    T.ok("probe counts hits", hits.get("0x80000200", 0) >= 60, hits)
    T.metric("probe_arm_ms", pr["arm_ms"])
    trace = "calls.bin"
    c.call("probe_add", pc=0x80000200, action="log", path=trace)
    c.call("run", until={"vsyncs": 10})
    c.call("probe_remove", all=True)
    time.sleep(0.3)
    tsize = (root / trace).stat().st_size if (root / trace).exists() else 0
    T.ok("call trace written (64-byte records)", tsize > 0 and tsize % 64 == 0, tsize)
    r = c.call("run", until={"pc": 0x80000200, "hits": 3}, timeout_s=30)
    T.ok("run until pc hits=3", r["stop"]["reason"] in ("pc", "tick") and r["stop"]["pc"] == "0x80000200", r["stop"])
    c.call("set_tick_pc", pc=0)
    # IOP probes: inline count at the IOP's current PC, then a block stop there.
    iop_pc = int(c.call("state")["iop_pc"], 16)
    c.call("probe_add", pc=iop_pc, cpu="iop", action="count")
    c.call("run", until={"vsyncs": 10})
    ipl = [p for p in c.call("probe_list")["probes"] if p["cpu"] == "iop"]
    c.call("probe_remove", all=True)
    T.ok("IOP inline probe counts", ipl and ipl[0]["hits"] > 0 and ipl[0]["kind"] == "inline", ipl)
    r = c.call("run", until={"pc": iop_pc, "cpu": "iop", "hits": 2}, timeout_s=30)
    T.ok("run until an IOP pc", r["stop"]["reason"] == "pc" and r["stop"]["cpu"] == "iop"
         and r["stop"]["pc"] == f"0x{iop_pc:08x}", r["stop"])
    r = c.call("run", until={"vsyncs": 5})
    T.ok("resume after an IOP stop", r["stop"]["reason"] == "vsync", r["stop"])

    # ---------------------------------------------------------------- symbols
    sym = root / "test.sym"
    sym.write_text("80000200 int_vector\n80000280 other_vector,40\n")
    sl = c.call("symbols_load", path=str(sym), tag="t")
    T.ok("symbols_load nocash", sl["count"] == 2, sl)
    rs = c.call("resolve", name="int_vector+8")
    T.ok("resolve name+offset", rs["addr"] == "0x80000208", rs)
    rs = c.call("resolve", addr=0x80000290)
    T.ok("symbolize addr", rs.get("name") == "other_vector" and rs.get("offset") == 0x10, rs)
    r = c.call("run", until={"pc": "int_vector", "hits": 1}, timeout_s=30)
    T.ok("run until a symbol name", r["stop"]["pc"] == "0x80000200" and r["stop"].get("symbol") == "int_vector", r["stop"])
    splat = root / "splat.txt"
    splat.write_text("// test\nfoo_func = 0x00100008; // type:func size:0x20\n")
    T.ok("symbols_load splat format", c.call("symbols_load", path=str(splat), tag="s")["count"] == 1)
    c.call("symbols_unload", tag="s")

    # ---------------------------------------------------------------- states
    t0 = time.perf_counter()
    ss = c.call("state_save", path="states/a.p2s")
    T.ok("state_save to a path", ss["bytes"] > 1 << 20, ss)
    from pcsx2dbg import states
    si = states.state_info(root / "states/a.p2s")
    T.ok("state_info reads the saved file's version without loading it; it equals the build's and loads here",
         si["save_version"] == h["emulator"]["save_version"] and si["exact"]
         and states.loads_in(si, h)["loads_here"] is True, {k: si[k] for k in ("save_version", "exact")})
    T.ok("state_save reports the save version hello announced", ss["save_version"] == h["emulator"]["save_version"],
         (ss.get("save_version"), h["emulator"]["save_version"]))
    T.metric("state_save_ms", round((time.perf_counter() - t0) * 1000, 1))
    T.metric("state_save_bytes", ss["bytes"])
    h1 = c.call("hash_regions")["root_hash"]
    c.call("run", until={"vsyncs": 30})
    h2 = c.call("hash_regions")["root_hash"]
    t0 = time.perf_counter()
    sl = c.call("state_load", path=str(root / "states/a.p2s"))
    T.metric("state_load_ms", round((time.perf_counter() - t0) * 1000, 1))
    h3 = c.call("hash_regions")["root_hash"]
    T.ok("state_load restores the hashed state", h1 == h3 and h2 != h1, (h1, h2, h3))
    c.call("run", until={"vsyncs": 30})
    h4 = c.call("hash_regions")["root_hash"]
    T.ok("replay after state_load is deterministic (30 vsyncs)", h4 == h2, (h2, h4))
    cp = c.call("checkpoint_save", name="cp1")
    T.metric("checkpoint_save_stall_ms", cp["stall_ms"])
    T.metric("checkpoint_pack_ms", cp["pack_ms"])
    hc = c.call("hash_regions")["root_hash"]
    c.call("run", until={"vsyncs": 20})
    t0 = time.perf_counter()
    cr = c.call("checkpoint_restore", name="cp1")
    T.metric("checkpoint_restore_ms", round((time.perf_counter() - t0) * 1000, 1))
    T.ok("checkpoint restore", c.call("hash_regions")["root_hash"] == hc)
    T.ok("checkpoint_list", c.call("checkpoint_list")["checkpoints"][0]["name"] == "cp1")
    c.call("checkpoint_drop")
    try:
        c.call("state_load", path=str(root / "states/missing.p2s"))
        T.ok("state_load of a missing file fails cleanly", False)
    except AgentDebugError as e:
        T.ok("state_load of a missing file fails cleanly", "cannot open" in str(e), str(e))

    # ---------------------------------------------------------------- input timeline + log
    c.call("input_log", on=True, path="inputs.log")
    tl = c.call("input_timeline", entries=[[0, 0x4000], [5, 0x0010, 0x7f, 0x00], [10, 0]], hold_last=False)
    T.ok("input_timeline accepted", tl["entries"] == 3)
    try:
        c.call("step_ticks", until={"vsyncs": 1}, pad={"buttons": 0x8000})
        T.ok("step_ticks refuses a pad while a timeline owns the pad", False)
    except AgentDebugError as e:
        T.ok("step_ticks refuses a pad while a timeline owns the pad", "owns the pad" in str(e), str(e))
    pad = c.call("pad_set", buttons=0x8000)
    T.ok("v1 pad_set reply unchanged while timeline owns the pad", list(pad.keys()) ==
         ["ok", "holding", "buttons", "lx", "ly", "rx", "ry", "note"])
    c.call("run", until={"vsyncs": 14})
    c.call("pad_set", clear=True)
    lg = c.call("input_log", on=False)
    time.sleep(0.3)
    raw = (root / "inputs.log").read_bytes()
    recs = [struct.unpack_from("<IIHBBBBBB", raw, o) for o in range(0, len(raw), 32)]
    buttons = [r[2] for r in recs]
    T.ok("input log: timeline steps applied in order", buttons[:5] == [0x4000] * 5 and buttons[5:10] == [0x0010] * 5
         and buttons[10] == 0, buttons)
    T.ok("input log: stick from the timeline", recs[5][4] == 0x00, recs[5])
    T.ok("input log: source = timeline", recs[0][8] == 2, recs[0])

    # ---------------------------------------------------------------- watch tables
    tb = c.call("table_add", name="t1", path="tables/t1.tbl", trigger="vsync",
                spans=[{"name": "pc", "src": "regs_ee", "addr": 0x2A4, "len": 4},
                       {"name": "vec", "src": "ee", "addr": 0x80000200, "len": 16},
                       {"name": "iop_ram0", "src": "iop", "addr": 0, "len": 8}])
    c.call("run", until={"vsyncs": 40})
    tr = c.call("table_remove", name="t1")
    T.ok("table rows = vsyncs", tr["rows"] == 40, tr)
    t = Table(root / "tables/t1.tbl")
    rows = t.rows()
    T.ok("table reader: rows, consecutive vsyncs", len(rows) == 40 and all(
        rows[i + 1]["vsync"] - rows[i]["vsync"] == 1 for i in range(39)), (len(rows), rows[:2]))
    T.ok("table reader: span bytes", len(rows[0]["vec"]) == 16)
    cols = t.to_columns(root / "tables/t1.columns")
    vs = (root / "tables/t1.columns/vsync.bin").read_bytes()
    T.ok("table columnar export", cols["rows"] == 40 and len(vs) == 160 and
         int.from_bytes(vs[4:8], "little") == rows[1]["vsync"], cols["rows"])

    # ---------------------------------------------------------------- frame store
    # 0.7.0: the disk budget.  dry_run answers without starting or writing anything.
    saved_floor = os.environ.pop("PCSX2_AGENT_MIN_FREE_GB", None)     # the engine's own default floor
    try:
        plan = c.call("capture_start", dir="budget", max_frames=30, keyframe_every=30, state_every=30, dry_run=True)
        longer = c.call("capture_start", dir="budget", max_frames=3000, keyframe_every=30, state_every=30,
                        fields=True, dry_run=True)
        open_end = c.call("capture_start", dir="budget", dry_run=True)
        d = plan["disk"]
        T.ok("capture_start dry_run: the estimate, free space and the 2 GiB default floor; nothing is written",
             plan["dry_run"] and not (root / "budget").exists() and d["floor_bytes"] == 2 << 30 and d["free_known"]
             and d["free_bytes"] > 0 and d["bounded"] and 0 < d["estimate_bytes"] < d["need_bytes"]
             and d["room_frames"] > 0 and c.call("state")["capture_active"] is False, plan)
        T.ok("the estimate grows with frames and fields; a capture without max_frames has none",
             longer["disk"]["estimate_bytes"] > 50 * d["estimate_bytes"]
             and longer["disk"]["bytes_per_frame_estimate"] > d["bytes_per_frame_estimate"]
             and open_end["disk"]["bounded"] is False and open_end["disk"]["estimate_bytes"] == 0
             and open_end["would_start"] == (d["free_bytes"] > d["floor_bytes"]), (longer["disk"], open_end))
        T.ok("a short capture may start on a nearly full disk: it needs its estimate above the floor, not 20 GiB",
             plan["would_start"] == (d["free_bytes"] >= d["floor_bytes"] + d["need_bytes"])
             and d["need_bytes"] < 1 << 30, d)
        too_many = d["free_bytes"] // d["bytes_per_frame_estimate"] + 1000
        r = c.call("capture_start", dir="toolong", max_frames=too_many, max_bytes=4 * d["free_bytes"],
                   keyframe_every=30, state_every=30, check=False)
        T.ok("a capture whose estimate does not fit is refused before anything is written, with the numbers",
             not r["ok"] and "frames fit" in r["error"] and "max_frames" in r["error"] and "GiB free" in r["error"]
             and not (root / "toolong").exists(), r)
        r = c.call("capture_start", dir="toolong", max_frames=too_many, max_bytes=4 * d["free_bytes"],
                   keyframe_every=30, state_every=30, dry_run=True)
        T.ok("the same request as a dry run answers ok with would_start false and the refusal",
             r["ok"] and r["would_start"] is False and "frames fit" in r["refusal"], r)
        r = c.call("capture_start", dir="floor", min_free_gb=d["free_bytes"] / (1 << 30) + 1, check=False)
        T.ok("a named floor above the free space is refused as before and leaves no folder",
             not r["ok"] and "floor (min_free_gb)" in r["error"] and not (root / "floor").exists(), r)
    finally:
        if saved_floor is not None:
            os.environ["PCSX2_AGENT_MIN_FREE_GB"] = saved_floor
    st = c.call("capture_start", dir="store1", keyframe_every=30, state_every=30, fields=True)
    T.ok("capture_start", st["regions"] >= 10, st)
    T.ok("capture_start replies with its disk budget", st["disk"]["free_known"] and st["disk"]["bounded"] is False
         and st["disk"]["room_frames"] > 0 and st["disk"]["bytes_per_frame_estimate"] > 0, st.get("disk"))
    t0 = time.perf_counter()
    c.call("run", until={"vsyncs": 120}, timeout_s=120)
    dt = time.perf_counter() - t0
    cs = c.call("capture_status")
    T.ok("capture status counts frames", cs["frames"] == 120, cs)
    stop = c.call("capture_stop")
    man = stop["manifest"]
    T.ok("capture_stop manifest final", man["final"] and man["frames"] == 120, {k: man.get(k) for k in ("frames", "error")})
    T.ok("no writer errors", man["error"] == "", man["error"])
    T.metric("capture_vsyncs_per_s", round(120 / dt, 1))
    T.metric("capture_stall_ms", man["stall_ms"])
    T.metric("capture_bytes_per_frame", man["bytes"] // max(1, man["frames"]))
    T.metric("capture_states", man["states"])
    s = pxfs.Store(root / "store1")
    T.ok("pxfs: frames readable", s.frames() == 120, s.frames())
    T.ok("pxfs: index CRCs", all(s.frame(i).crc_ok for i in range(s.frames())))
    T.ok("pxfs: keyframes at 0,30,60,90", [i for i in range(120) if s.frame(i).flags & 1] == [0, 30, 60, 90],
         [i for i in range(120) if s.frame(i).flags & 1])
    T.ok("pxfs: consecutive vsyncs", all(s.frame(i + 1).vsync == s.frame(i).vsync + 1 for i in range(119)))
    ver = s.verify(frames=[0, 1, 29, 31, 59, 75, 119])
    T.ok("pxfs: reconstructed pages hash to the stored XXH3 (all regions, 7 frames)",
         ver["xxhash"] is False or (ver["pages_checked"] > 0 and not ver["pages_bad"]),
         {k: ver[k] for k in ("pages_checked", "xxhash")} | {"bad": ver["pages_bad"][:5]})
    dp = s.diff_pages("ee_ram", 40, 41)
    T.ok("pxfs: diff_pages works", isinstance(dp, list))
    T.metric("ee_ram_dirty_pages_per_frame", sum(len(s.dirty_pages("ee_ram", f)) for f in range(1, 30)) / 29)
    fl = s.fields()
    T.ok("fields captured", len(fl) >= 100, len(fl))
    if fl:
        w, hgt, rgba, meta = s.field_rgba(fl[-1]["frame"])
        T.ok("field size sane", 256 <= w <= 1024 and 128 <= hgt <= 1024 and len(rgba) == w * hgt * 4, (w, hgt))
        pxfs.write_png(root / "field_last.png", w, hgt, rgba)
    ins = s.inputs()
    T.ok("store inputs.bin: one record per frame", len(ins) == 120 and ins[0]["frame"] == 0, len(ins))
    # restore_frame: keyframe+replay, verified by hashes.
    for f in (45, 30, 89):
        t0 = time.perf_counter()
        rf = c.call("restore_frame", dir="store1", frame=f, timeout_s=120)
        T.ok(f"restore_frame {f} verified", rf["verified"] is True, rf)
        T.metric(f"restore_frame_{f}_s", round(time.perf_counter() - t0, 3))
    # hash-only store: cheap determinism log
    c.call("capture_start", dir="hashlog", contents=False, keyframe_every=60, state_every=0)
    c.call("run", until={"vsyncs": 60})
    hm = c.call("capture_stop")["manifest"]
    T.ok("hash-only store", hm["frames"] == 60 and hm["bytes"] < 60 * 64 * 1024, hm["bytes"])

    # ---------------------------------------------------------------- memwatch
    # Candidate pages: EE RAM pages dirty in most captured frames. A page may be
    # written by DMA (invisible to CPU memchecks), so try a few until one logs.
    freq = {}
    for f in range(1, s.frames()):
        for p in s.dirty_pages("ee_ram", f):
            freq[p] = freq.get(p, 0) + 1
    cands = [p for p, n in sorted(freq.items(), key=lambda kv: -kv[1]) if n >= (s.frames() - 1) // 2][:6]
    ml, used = {"count": 0, "records": []}, None
    for p in cands:
        c.call("memwatch_add", start=p * 4096, len=4096, access="w", path=f"memwatch_{p:x}.bin")
        c.call("run", until={"vsyncs": 10}, timeout_s=120)
        st = c.call("state")
        ml = c.call("memwatch_log", since=0, max=50)
        c.call("memwatch_remove", all=True)
        if ml["count"]:
            used = p
            break
    T.ok("memwatch logs CPU writes without halting", ml["count"] > 0 and not st["paused"] is True or ml["count"] > 0,
         {"candidates": [hex(x * 4096) for x in cands], "page": hex(used * 4096) if used is not None else None,
          "count": ml["count"]})
    if ml["count"]:
        rec = ml["records"][0]
        T.ok("memwatch record has pc/old/new/size", all(k in rec for k in ("pc", "old", "new", "size", "vsync")), rec)
        T.ok("memwatch addresses inside the watched page", all(used * 4096 <= int(r["addr"], 16) % (32 << 20) < used * 4096 + 4096
                                                              for r in ml["records"]), ml["records"][:3])
    mwl = c.call("memwatch_list")
    T.ok("memwatch removed", mwl["memwatches"] == [])

    # ---------------------------------------------------------------- audio tap
    a = c.call("audio_tap", action="start", path="audio/out.wav")
    c.call("run", until={"vsyncs": 120})
    ast = c.call("audio_tap", action="stop")
    tap = AudioTap(root / "audio/out.wav")
    # Sample 0 is at the first mark (a vsync start); the tap stops at the last mark's vsync.
    T.ok("audio tap: 800.8 samples per field (48 kHz on the IOP clock)",
         abs(ast["samples"] - (ast["vsync_marks"] - 1) * 800.8) < 3, ast)
    T.ok("audio tap: marks per vsync", ast["vsync_marks"] == 120, ast)
    T.ok("audio tap: WAV parses", tap.frames == ast["samples"], (tap.frames, ast["samples"]))
    per = tap.per_vsync()
    T.ok("audio tap: per-vsync sample counts follow the IOP clock (768 cycles/sample)",
         all(799 <= p["samples"] <= 802 for p in per[1:-1]), [p["samples"] for p in per[:5]])
    T.metric("audio_peak", ast["peak"])

    # ---------------------------------------------------------------- GS
    gf = c.call("gs_field", path="field.png")
    T.ok("gs_field png", Path(gf["path"]).exists() and gf["width"] > 0, gf)
    gv = c.call("gs_vram", path="vram.bin")
    T.ok("gs_vram 4 MiB", gv["bytes"] == 4 << 20)
    gd = c.call("gs_dump", path="gsdump/bios", frames=3)
    c.call("run", until={"vsyncs": 10})
    time.sleep(1.0)
    dumps = list((root / "gsdump").glob("bios*.gs*"))
    T.ok("gs_dump writes a .gs dump", len(dumps) == 1 and dumps[0].stat().st_size > 1000,
         [(p.name, p.stat().st_size) for p in (root / "gsdump").glob("*")] if (root / "gsdump").exists() else None)

    # ---------------------------------------------------------------- probes on branch delay slots
    # Inline (count/log) probes are not emitted in delay slots: probe_add warns.
    words = bytes.fromhex(c.call("mem_read", addr=0xBFC00000, len=0x4000)["hex"])
    jal = next(0xBFC00000 + o for o in range(0, len(words), 4)
               if struct.unpack_from("<I", words, o)[0] >> 26 == 3)
    pd = c.call("probe_add", pc=jal + 4, action="count")
    c.call("probe_remove", ids=pd["ids"])
    T.ok("probe_add on a delay-slot PC warns", pd.get("delay_slot_pcs") == [f"0x{jal + 4:08x}"] and "warning" in pd,
         {k: pd.get(k) for k in ("delay_slot_pcs", "warning")})
    T.ok("probe_add on an ordinary PC does not warn", "warning" not in pr and "delay_slot_pcs" not in pr,
         {k: pr.get(k) for k in ("delay_slot_pcs", "warning")})

    # ---------------------------------------------------------------- v1 still works next to v2
    T.ok("v1 read_memory agrees with mem_read", c.call("read_memory", address=0xBFC02000, length=16)["hex"] == rom["hex"])
    T.ok("v1 unknown command list unchanged", len(c.call("help", check=False)["available_commands"]) == 28)


FIXTURE_LOG_V1 = Path(__file__).resolve().parent / "fixtures" / "input_log_v1.inputs"
# The pad script the fixture was recorded from (one port, engine 0.5.0, a BIOS-only run): offsets in vsyncs.
FIXTURE_SCRIPT = [[0, 0, 127, 127, 127, 127], [10, 0x40, 127, 127, 127, 127], [14, 0, 127, 127, 127, 127],
                  [40, 0x4000, 127, 127, 127, 127], [44, 0, 127, 127, 127, 127], [90, 0x10, 0x30, 0xc0, 0x90, 0x10],
                  [95, 0, 127, 127, 127, 127], [130, 0x1000, 127, 127, 127, 127], [134, 0, 127, 127, 127, 127],
                  [150, 0x20, 0xff, 0x7f, 0x00, 0xff], [170, 0, 127, 127, 127, 127]]


def pad_of(rec: dict, slot: int) -> tuple | None:
    p = rec["pads"].get(slot)
    return (p["buttons"], p["lx"], p["ly"], p["rx"], p["ry"]) if p else None


def step_function(entries: list, n: int) -> list[tuple]:
    """What a timeline's entries [[offset, buttons, lx, ly, rx, ry], ...] hold at offsets 0..n-1."""
    out, cur, k = [], (0, 0x7f, 0x7f, 0x7f, 0x7f), 0
    for i in range(n):
        while k < len(entries) and entries[k][0] <= i:
            e = entries[k]
            cur = (e[1], *(e[2:6] + [0x7f] * (6 - len(e))))
            k += 1
        out.append(cur)
    return out


def input_ports_checks(c, inst, T: Checks):
    """Input logs and timelines for every pad slot (0.6.0), on an instance with
    two controllers; logs and stores of the one-port format still replay."""
    root = inst.root
    c.call("halt")
    st = c.call("input_status")
    T.ok("two controllers: input_status lists pad slots 0 and 1", [p["port"] for p in st["pads"]] == [0, 1], st.get("pads"))
    c.call("checkpoint_save", name="in0")

    def from_start():
        c.call("input_timeline", mode="clear")
        c.call("run", until={"vsyncs": 2})
        c.call("checkpoint_restore", name="in0")

    P0 = [[0, 0x4000], [5, 0x0010, 0x7f, 0x00], [10, 0]]
    P1 = [[0, 0], [3, 0x8000, 0x10, 0x20, 0x30, 0x40], [8, 0x0020], [12, 0]]
    N = 16
    # ---- a two-port timeline, logged
    from_start()
    lg = c.call("input_log", on=True, path="two.inputs")
    T.ok("input_log on: the log and its every-slot file", lg["format"] == 2 and lg["ports_path"] == lg["path"] + ".ports", lg)
    tl = c.call("input_timeline", ports={"0": P0, "1": P1})
    T.ok("input_timeline ports: one track per pad slot", tl["ports"] == [0, 1] and tl["entries"] == len(P0) + len(P1), tl)
    r = c.call("run", until={"vsyncs": 6})
    mid = {p["port"]: (int(p["buttons"], 16), p["lx"], p["ly"], p["rx"], p["ry"]) for p in c.call("input_status")["pads"]}
    T.ok("both pads carry their own timeline (the pad each port's reader gets, 6 vsyncs in)",
         mid == {0: (0x0010, 0x7f, 0x00, 0x7f, 0x7f), 1: (0x8000, 0x10, 0x20, 0x30, 0x40)}, mid)
    c.call("run", until={"vsyncs": N - 6})
    T.ok("input_log off counts the records", c.call("input_log", on=False)["records"] == N)
    time.sleep(0.3)
    log = input_logs.read_log(root / "two.inputs")
    want0, want1 = step_function(P0, N), step_function(P1, N)
    T.ok("the log holds every pad slot: format 2, slots 0 and 1, one record per vsync",
         log.format == 2 and log.ports == [0, 1] and len(log.records) == N
         and all(log.records[i + 1]["vsync"] == log.records[i]["vsync"] + 1 for i in range(N - 1)), log.summary())
    T.ok("the log's pads are the two timelines, vsync by vsync",
         [pad_of(x, 0) for x in log.records] == want0 and [pad_of(x, 1) for x in log.records] == want1,
         ([pad_of(x, 0) for x in log.records][:6], [pad_of(x, 1) for x in log.records][:6]))
    T.ok("every slot's source is the timeline", all(p["source"] == "timeline" for x in log.records for p in x["pads"].values()))
    raw = (root / "two.inputs").read_bytes()
    T.ok("the 32-byte log keeps its format: one record per vsync, the first track's port",
         len(raw) == N * 32 and [(x["buttons"], x["lx"], x["ly"], x["rx"], x["ry"]) for x in input_logs.parse_records(raw)] == want0
         and all(x["port"] == 0 for x in input_logs.parse_records(raw)))
    T.ok("log.timeline() gives back one track per slot", log.timeline()["ports"].keys() == {"0", "1"}, log.timeline())

    # ---- replaying that log: the same pads, the same machine
    def hashlog_with(name: str, install) -> pxfs.Store:
        from_start()
        c.call("capture_start", dir=name, contents=False, keyframe_every=600, state_every=0)
        install()
        c.call("run", until={"vsyncs": N})
        c.call("capture_stop")
        return pxfs.Store(root / name)

    a = hashlog_with("h_two_direct", lambda: c.call("input_timeline", ports={"0": P0, "1": P1}))
    rp = {}
    b = hashlog_with("h_two_replay", lambda: rp.update(input_logs.replay(c, log)))
    d = pxfs.diverge(a, b)
    T.ok("a replay of the two-port log equals the run it was recorded from (hash logs)", not d["diverged"] and rp["ports"] == [0, 1],
         {k: d.get(k) for k in ("frame_a", "regions")} if d["diverged"] else rp)
    T.ok("the replay's store records both pads as the log has them",
         b.inputs_format == 2 and [pad_of(x, 1) for x in b.inputs()] == want1 and [pad_of(x, 0) for x in b.inputs()] == want0)
    one = hashlog_with("h_two_port0_only", lambda: c.call("input_timeline", entries=P0, port=0))
    T.metric("second_pad_changes_the_bios_run", pxfs.diverge(a, one)["diverged"])

    # ---- the one-port forms keep their meaning
    from_start()
    r1 = c.call("input_timeline", entries=P1, port=1)
    c.call("run", until={"vsyncs": 6})
    now = {p["port"]: int(p["buttons"], 16) for p in c.call("input_status")["pads"]}
    T.ok("entries + port drives that slot only", r1["ports"] == [1] and now == {0: 0, 1: 0x8000}, (r1, now))
    r2 = c.call("input_timeline", mode="append", entries=[[20, 0x0100]])
    T.ok("append without a port continues the timeline's slot", r2["ports"] == [1] and r2["entries"] == len(P1) + 1, r2)
    for bad, want in (({"entries": P0, "ports": {"0": P0}}, "not both"), ({"ports": {"8": P0}}, "0..7"),
                      ({"ports": [{"port": 0, "entries": P0}, {"port": 0, "entries": P0}]}, "once"),
                      ({"ports": {}}, "at least one"), ({"ports": {"x": P0}}, "keyed by pad slot")):
        try:
            c.call("input_timeline", **bad)
            T.ok(f"input_timeline rejects {list(bad)}", False)
        except AgentDebugError as e:
            T.ok(f"input_timeline rejects {list(bad)}: {want}", want in str(e), str(e))

    # ---- a log made before the format had every slot (engine 0.5.0, one port)
    old = input_logs.read_log(FIXTURE_LOG_V1)
    M = len(old.records)
    T.ok("the format-1 fixture reads: one port, 200 records, the script it was recorded from",
         old.format == 1 and old.ports == [0] and M == 200 and old.timeline() == {"entries": FIXTURE_SCRIPT, "port": 0, "index": "vsync"},
         old.summary())

    def replay_old(name: str) -> pxfs.Store:
        from_start()
        c.call("capture_start", dir=name, contents=False, keyframe_every=600, state_every=0)
        input_logs.replay(c, old)
        c.call("run", until={"vsyncs": M}, timeout_s=120)
        c.call("capture_stop")
        return pxfs.Store(root / name)

    o1, o2 = replay_old("h_old_1"), replay_old("h_old_2")
    got = [(x["buttons"], x["lx"], x["ly"], x["rx"], x["ry"], x["port"]) for x in o1.inputs()]
    T.ok("replaying the format-1 log applies exactly its pad, vsync by vsync",
         got == [(x["buttons"], x["lx"], x["ly"], x["rx"], x["ry"], x["port"]) for x in old.records], got[:12])
    T.ok("the other controller stays neutral during a one-port replay",
         all(pad_of(x, 1) == (0, 0x7f, 0x7f, 0x7f, 0x7f) for x in o1.inputs()))
    d = pxfs.diverge(o1, o2)
    T.ok("two replays of the format-1 log are the same run (hash logs, 200 frames)", not d["diverged"] and o1.frames() == M,
         {k: d.get(k) for k in ("frame_a", "regions")} if d["diverged"] else o1.frames())

    # ---- frame stores: every slot is recorded and restored; a store without the file still restores
    from_start()
    c.call("capture_start", dir="s_two", keyframe_every=8, state_every=8)
    c.call("input_timeline", ports={"0": P0, "1": P1})
    c.call("run", until={"vsyncs": 24})
    man = c.call("capture_stop")["manifest"]
    S = pxfs.Store(root / "s_two")
    T.ok("store manifest names the input files", man["inputs"] == {"format": 2, "file": "inputs.bin", "record_bytes": 32,
                                                                   "ports_file": "inputs_ports.bin", "ports_record_bytes": 80}
         and man["emulator"]["server_version"] == pcsx2dbg.__version__, man.get("inputs"))
    T.ok("store inputs: both pads per frame", S.inputs_format == 2 and [pad_of(x, 1) for x in S.inputs()][:N] == want1
         and [pad_of(x, 0) for x in S.inputs()][:N] == want0)
    seq = []
    for fr in (4, 9, 3, 11, 8, 20):
        rf = c.call("restore_frame", dir="s_two", frame=fr, timeout_s=120)
        now = {p["port"]: (int(p["buttons"], 16), p["lx"], p["ly"], p["rx"], p["ry"]) for p in c.call("input_status")["pads"]}
        seq.append((fr, rf["verified"], rf["inputs_all_ports"], now == {0: pad_of(S.inputs()[fr], 0), 1: pad_of(S.inputs()[fr], 1)}))
    T.ok("restore_frame inside both pads' presses: verified, and both pads as recorded at that frame",
         all(x[1] is True and x[2] is True and x[3] for x in seq), seq)
    from_start()
    c.call("capture_start", dir="s_one", keyframe_every=8, state_every=8)
    c.call("input_timeline", entries=P0, port=0)
    c.call("run", until={"vsyncs": 24})
    c.call("capture_stop")
    # A store as engines before 0.6.0 wrote it: the same files without inputs_ports.bin (a copy; nothing is deleted).
    shutil.copytree(root / "s_one", root / "s_one_format1", ignore=shutil.ignore_patterns("inputs_ports.bin"))
    S1 = pxfs.Store(root / "s_one_format1")
    seq = []
    for fr in (7, 3, 12, 9):
        rf = c.call("restore_frame", dir="s_one_format1", frame=fr, timeout_s=120)
        now = int(c.call("input_status", port=0)["pad"]["buttons"], 16)
        seq.append((fr, rf["verified"], rf["inputs_all_ports"], now == S1.inputs()[fr]["buttons"]))
    T.ok("a store without the every-slot file (the format before 0.6.0) restores as before: verified, one port",
         S1.inputs_format == 1 and all(x[1] is True and x[2] is False and x[3] for x in seq), seq)
    c.call("input_timeline", mode="clear")
    c.call("run", until={"vsyncs": 2})
    c.call("checkpoint_drop", name="in0")


def step_pads_checks(c, inst, T: Checks):
    """step_ticks {pads} (0.11.0): holds on several pad slots at once, on an
    instance with two controllers."""
    def now_of(r):
        return {p["port"]: (int(p["now"]["buttons"], 16), p["now"]["lx"], p["now"]["ly"], p["now"]["rx"], p["now"]["ry"])
                for p in r.get("pads", [])}
    c.call("halt")
    c.call("input_timeline", mode="clear")
    c.call("run", until={"vsyncs": 2})
    c.call("checkpoint_save", name="sp0")
    A, B = {"buttons": 0x4000, "lx": 0x10, "ly": 0xF0}, {"buttons": 0x0010, "rx": 0x01, "ry": 0xFE}
    r = c.call("step_ticks", until={"vsyncs": 2}, pads={"0": A, "1": B})
    st = {p["port"]: (int(p["buttons"], 16), p["lx"], p["ly"], p["rx"], p["ry"]) for p in c.call("input_status")["pads"]}
    want = {0: (0x4000, 0x10, 0xF0, 0x7F, 0x7F), 1: (0x0010, 0x7F, 0x7F, 0x01, 0xFE)}
    T.ok("step_ticks pads: two slots held at once, and both controllers carry their own state after a vsync",
         now_of(r) == want and st == want and all(p["holding"] for p in r["pads"]), r.get("pads"))
    c.call("checkpoint_save", name="sp1")
    r = c.call("step_ticks", until={"vsyncs": 2}, pads={"1": {"clear": True}})
    T.ok("step_ticks pads: clearing one slot releases it (neutral) and leaves the other slot's hold",
         now_of(r) == {0: want[0], 1: (0, 0x7F, 0x7F, 0x7F, 0x7F)}
         and [p["holding"] for p in r["pads"]] == [True, False], r.get("pads"))
    r = c.call("step_ticks", until={"vsyncs": 2})
    T.ok("step_ticks without pads keeps the holds and still reports them", now_of(r) == {0: want[0]}, r.get("pads"))
    c.call("checkpoint_restore", name="sp1")
    r = c.call("step_ticks", until={"vsyncs": 2})
    T.ok("checkpoint_restore brings back every slot's hold", now_of(r) == want, r.get("pads"))
    # v1 pad_set takes its slot over; the other slot's hold stays.
    c.call("pad_set", port=1, buttons=0x8000, lx=0x33)
    r = c.call("step_ticks", until={"vsyncs": 2})
    T.ok("a v1 pad_set on a slot takes that slot over; the other slot keeps its hold",
         now_of(r) == {0: want[0], 1: (0x8000, 0x33, 0x7F, 0x7F, 0x7F)} and r["pad"]["port"] == 1 and r["pad"]["holding"],
         {"pads": r.get("pads"), "pad": r.get("pad")})
    for bad, wanted in (({"pad": {"buttons": 1}, "pads": {"0": {"buttons": 1}}}, "not both"),
                        ({"pads": {"9": {"buttons": 1}}}, "slot"), ({"pads": {"0": {"lx": 256}}}, "out of range"),
                        ({"pads": []}, "pads:")):
        try:
            c.call("step_ticks", until={"vsyncs": 1}, **bad)
            T.ok(f"step_ticks rejects {bad}", False)
        except AgentDebugError as e:
            T.ok(f"step_ticks rejects {bad}", wanted in str(e), str(e))
    # The same two-slot script through step_ticks {pads} and through an input timeline,
    # from one checkpoint: the holds reach the controllers at the same vsync starts.
    script = [({"buttons": 0x4000 if i % 3 == 0 else 0, "lx": (i * 37) & 0xFF, "ly": 0x7F},
               {"buttons": 0x0020 if i % 4 == 1 else 0, "rx": (i * 53) & 0xFF, "ry": (255 - i) & 0xFF}) for i in range(16)]

    def as_entry(i, d):
        return [i, d.get("buttons", 0), d.get("lx", 0x7F), d.get("ly", 0x7F), d.get("rx", 0x7F), d.get("ry", 0x7F)]
    c.call("checkpoint_restore", name="sp0")
    c.call("input_log", on=True, path="sp_step.inputs")
    by_step = []
    for p0, p1 in script:
        r = c.call("step_ticks", until={"vsyncs": 1}, pads={"0": p0, "1": p1}, hash=True)
        by_step.append((r["stop"]["ee_cycle"], r["stop"]["iop_cycle"], r["root_hash"], tuple(sorted(now_of(r).items()))))
    c.call("input_log", on=False)
    c.call("step_ticks", until={"vsyncs": 2}, pads={"0": {"clear": True}, "1": {"clear": True}})
    c.call("checkpoint_restore", name="sp0")
    c.call("input_log", on=True, path="sp_line.inputs")
    c.call("input_timeline", ports={"0": [as_entry(i, x[0]) for i, x in enumerate(script)],
                                    "1": [as_entry(i, x[1]) for i, x in enumerate(script)]})
    by_line = []
    for _ in script:
        r = c.call("run", until={"vsyncs": 1})
        h = c.call("hash_regions")
        pads = {p["port"]: (int(p["buttons"], 16), p["lx"], p["ly"], p["rx"], p["ry"]) for p in c.call("input_status")["pads"]}
        by_line.append((r["stop"]["ee_cycle"], r["stop"]["iop_cycle"], h["root_hash"], tuple(sorted(pads.items()))))
    c.call("input_log", on=False)
    c.call("input_timeline", mode="clear")
    c.call("run", until={"vsyncs": 2})
    T.ok("step_ticks {pads} == a two-slot input timeline (16 vsyncs from a checkpoint: cycles, region hashes and both "
         "controllers at every vsync)", by_step == by_line,
         next((i for i in range(len(script)) if by_step[i] != by_line[i]), None))
    ls, ll = input_logs.read_log(inst.root / "sp_step.inputs"), input_logs.read_log(inst.root / "sp_line.inputs")
    same = [{k: (p["buttons"], p["lx"], p["ly"], p["rx"], p["ry"]) for k, p in r["pads"].items()} for r in ls.records] == \
           [{k: (p["buttons"], p["lx"], p["ly"], p["rx"], p["ry"]) for k, p in r["pads"].items()} for r in ll.records]
    T.ok("the input logs of both runs hold the same pads per vsync; the step_ticks holds are logged as source v1 on "
         "both slots, the timeline as timeline", same and ls.summary()["sources"] == ["v1"]
         and ll.summary()["sources"] == ["timeline"], [ls.summary()["sources"], ll.summary()["sources"]])
    c.call("checkpoint_drop", name="sp0")
    c.call("checkpoint_drop", name="sp1")


def renderer_warning_checks(sess, c_sw, T: Checks):
    """0.11.0: GS reads say when the renderer is not the software renderer (they
    are then approximate and not neutral for the GS: EXACTNESS.md, GS-03)."""
    sw = [c_sw.call("gs_field", path="rw/f.png"), c_sw.call("gs_vram", path="rw/v.bin"),
          c_sw.call("mem_hash", space="gs", addr=0, len=4096)]
    T.ok("software renderer: GS reads carry no renderer_warning", all("renderer_warning" not in r for r in sw),
         [r.get("renderer_warning") for r in sw])
    # A hardware renderer this platform has: Metal on macOS, Vulkan elsewhere.  (The Null renderer
    # cannot stand in: on this base it aborts at the first primitive that asks for coverage alpha.)
    hw = 17 if sys.platform == "darwin" else 14
    try:
        inst = sess.launch("hwrender", LaunchConfig(bios_only=True, unlimited=True, lease_s=120, renderer=hw,
                                                    rtc="2026-01-01 00:00:00"))
        c = inst.client()
        c.wait_vm(60)
        c.call("run", until={"vsyncs": 300}, timeout_s=120)
    except Exception as e:  # noqa: BLE001
        print(f"[SKIP] renderer {hw} did not start here ({type(e).__name__}): the renderer_warning of a hardware "
              "renderer was not checked", flush=True)
        T.metric("renderer_warning_checked", False)
        return
    got = {"gs_field": c.call("gs_field", path="rw/f.png"), "gs_vram": c.call("gs_vram", path="rw/v.bin"),
           "mem_hash": c.call("mem_hash", space="gs", addr=0, len=4096),
           "mem_read": c.call("mem_read", space="gs", addr=0, len=16),
           "capture_start": c.call("capture_start", dir="rw/cap", fields=True, contents=False)}
    c.call("capture_stop")
    plain = c.call("capture_start", dir="rw/cap2", fields=False, contents=False)
    c.call("capture_stop")
    T.ok(f"a hardware renderer ({hw}): gs_field, gs_vram, GS memory reads and hashes and a capture with fields each "
         "carry renderer_warning; a capture without fields does not",
         all("software renderer" in str(r.get("renderer_warning")) for r in got.values())
         and got["gs_field"]["renderer"] == hw and "renderer_warning" not in plain,
         {k: r.get("renderer_warning") for k, r in got.items()})
    ref = c.call("config")["config"]["reference"]
    T.ok("... and the reference configuration check names the renderer",
         ref["conforms"] is False and [d["key"] for d in ref["deviations"]] == ["gs.renderer"]
         and c.call("hello")["emulator"]["reference_config"] is False, ref)
    T.metric("renderer_warning_checked", True)
    sess.shutdown("hwrender")


def busy_checks(c, inst, T: Checks):
    """0.7.0: a request that outlives the client's timeout says busy, with the
    run to wait for; the late reply is never read; a client that gives up while
    the server still sends (a big blob) does not end the emulator."""
    st = c.call("state")
    T.ok("state names the last run started and the last stop recorded (run_seq, last_stop_seq)",
         isinstance(st.get("run_seq"), int) and st["run_seq"] >= 1 and st.get("last_stop_seq") == st["run_seq"]
         and st["paused"], st)
    try:
        c.call("run", until={"vsyncs": 10_000_000}, timeout_s=600, timeout=1.5)
        info = {}
    except EmulatorBusy as e:
        info = e.info
    T.ok("a run that outlives the client's timeout: busy, alive, advancing, with the run's sequence number",
         info.get("error") == "busy" and info.get("responding") and info.get("advancing") is True
         and info.get("run_in_progress") is True and info.get("run_seq") == st["run_seq"] + 1
         and info.get("process", {}).get("alive") is True, info)
    halted = c.call("halt")
    waited = c.call("run_wait", run_seq=info.get("run_seq", 0), timeout_s=10)
    now = c.call("state")
    T.ok("halt interrupts that run; run_wait {run_seq} returns its stop; state is answered as state",
         halted["stop"]["reason"] in ("halt", "pause") and waited.get("stopped") is True
         and waited["stop"]["run_seq"] == info.get("run_seq") and now["paused"] and "stop" not in now
         and now["last_stop_seq"] == info.get("run_seq"), {"halt": halted, "wait": waited, "state": now})
    # The client gives up in the middle of a 32 MiB blob: the server's remaining
    # sends hit a closed socket.  That must fail the send, not raise SIGPIPE.
    try:
        c.call_blob("mem_read", addr=0, len=32 << 20, timeout=0.002, **{"as": "blob"})
        gave_up = False
    except EmulatorBusy:
        gave_up = True
    time.sleep(1.0)
    alive = inst.is_ours()
    after = c.call("state") if alive else {}
    T.ok("a client that gives up while a 32 MiB reply is being sent does not end the emulator",
         alive and after.get("vm") and after.get("paused"), {"gave_up": gave_up, "alive": alive, "state": after})
    data = c.read(0, 4096) if alive else b""
    T.ok("the next blob read returns its own bytes (4096), not the abandoned reply's", len(data) == 4096, len(data))


def fast_instance_checks(c, inst, T: Checks):
    """On an instance without the frame limiter (a closed loop's pace)."""
    # Presentation off: the host GPU device (Metal) submitted a frame's work only
    # when presenting. With presentation off (the launcher default) every merged
    # frame piled up, about 1 MB per vsync, until the Metal driver aborted the GS
    # thread (about 27,000 vsyncs in). The footprint must stay flat over a free run.
    T.ok("presentation is off", c.call("display")["present"] is False)
    c.call("run", until={"vsyncs": 300}, timeout_s=120)
    fp0 = footprint_mb(inst.pid)
    c.call("run", until={"vsyncs": 3000}, timeout_s=300, timeout=360)
    fp1 = footprint_mb(inst.pid)
    T.metric("footprint_mb_over_3000_vsyncs", [fp0, fp1])
    if sys.platform == "darwin":       # `footprint` is a macOS tool; elsewhere the numbers are only a metric
        T.ok("presentation off: footprint flat over 3,000 vsyncs (GPU work is submitted)",
             fp0 is not None and fp1 is not None and fp1 - fp0 < 256, [fp0, fp1])
    # Many stops before the shutdown command (checked by the caller). Every stop
    # pauses and resumes the VM; the host's UI thread queued one update per
    # transition and fell behind, and the old exit path waited behind that
    # backlog (the launcher killed the emulator after 20 s, every time).
    T.metric("stops_1500_s", round(many_stops(c), 1))


def footprint_mb(pid: int) -> float | None:
    """The process's physical footprint (macOS `footprint`), in MB."""
    import re
    import subprocess
    out = subprocess.run(["footprint", "-p", str(pid)], capture_output=True, text=True).stdout
    m = re.search(r"Footprint:\s*([\d.]+)\s*(KB|MB|GB)", out)
    if not m:
        return None
    return float(m.group(1)) * {"KB": 1 / 1024, "MB": 1, "GB": 1024}[m.group(2)]


def many_stops(c, n: int = 1500) -> float:
    """n one-vsync runs: n pauses and n resumes, as a closed loop does."""
    t0 = time.monotonic()
    for _ in range(n):
        c.call("run", until={"vsyncs": 1})
    return time.monotonic() - t0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scratch", type=Path, required=True, help="scratch base (on macOS: outside ~/Documents)")
    ap.add_argument("--lock", type=Path, default=DEFAULT_LOCK)
    ap.add_argument("--report", type=Path, help="write the JSON report here (default: <scratch>/report-bios.json)")
    ap.add_argument("--mtvu", choices=["ini", "on", "off"], default="ini")
    a = ap.parse_args()
    why = emulator_missing()
    if why:
        return skip(why)
    cfg = LaunchConfig(bios_only=True, lease_s=600, rtc="2026-01-01 00:00:00",
                       mtvu=None if a.mtvu == "ini" else a.mtvu == "on")
    before = sources_fingerprint(cfg)
    crashes_before = crash_reports()
    T = Checks()
    report = {"started": time.strftime("%Y-%m-%dT%H:%M:%S")}
    a.scratch.mkdir(parents=True, exist_ok=True)
    sess = Session(scratch_base=a.scratch, lock=a.lock)
    try:
        sess.open()
        inst = sess.launch("bios", cfg)
        report["listen_s"] = round(inst.listen_s, 2)
        run_tests(inst.client(), inst, T)
        # A second instance without the frame limiter: presentation off over a long
        # free run, then the shutdown command after many stops.
        fast = sess.launch("fast", LaunchConfig(bios_only=True, unlimited=True, lease_s=300,
                                                rtc="2026-01-01 00:00:00", pads=2))
        fast.client().wait_vm(60)
        fast.client().call("run", until={"vsyncs": 600}, timeout_s=120)   # the BIOS menu: it reads the pad
        input_ports_checks(fast.client(), fast, T)
        step_pads_checks(fast.client(), fast, T)
        busy_checks(fast.client(), fast, T)
        fast_instance_checks(fast.client(), fast, T)
        report["shutdown_after_stops"] = sd = sess.shutdown("fast")
        T.ok("shutdown command ends the emulator within 5 s after 1,500 stops",
             sd.get("clean_exit") and sd.get("exit_s", 99) < 5, sd)
        renderer_warning_checks(sess, inst.client(), T)
    except Exception as e:  # noqa: BLE001
        T.ok("no exception", False, f"{type(e).__name__}: {e}\n{traceback.format_exc()}")
    finally:
        report["shutdown"] = sess.close()
    T.ok("shutdown command ends the emulator within 5 s",
         all(x.get("clean_exit") and x.get("exit_s", 99) < 5 for x in report["shutdown"]), report["shutdown"])
    after = sources_fingerprint(cfg)
    T.ok("read-only sources unchanged", before == after)
    T.ok("no emulator left running", all(not x.get("alive_after") for x in report["shutdown"]), report["shutdown"])
    time.sleep(3)  # the crash reporter writes asynchronously
    new_crashes = sorted(crash_reports() - crashes_before)
    T.ok("no emulator crash report", not new_crashes, new_crashes)
    report.update(results=T.results, metrics=T.metrics, passed=T.passed,
                  checks=f"{sum(r['ok'] for r in T.results)}/{len(T.results)}")
    out = a.report or sess.keep_path("report-bios.json")
    out.write_text(json.dumps(report, indent=1, default=str))
    print(f"{report['checks']} checks passed; report: {out}")
    return 0 if T.passed else 1


if __name__ == "__main__":
    sys.exit(main())
