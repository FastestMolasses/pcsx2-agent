#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: MIT
"""Observer effects of every agent feature, measured in cycles and whole-machine state.

The ledger of what is proven is agent/docs/EXACTNESS.md; this test is where
most of its "observer effect" rows come from.  One hidden instance from one
fork state; every variant starts from the same `checkpoint_restore`, turns ONE
feature on, runs --vsyncs vsyncs and is compared with the run that used
nothing, in three instruments:

  REC  at every vsync stop: ee_cycle, iop_cycle, the root hash of ALL regions
       (the default 12 plus VU1 code and data) and the default root hash;
  END  at the end: every entry of a save state taken there (what PCSX2 itself
       freezes of the machine: CPU and COP0, both RAMs, hardware registers,
       timers and event tables, DMA/GIF/VIF/IPU, SPU2 with its voices, CDVD,
       SIO, pads, the GS with its local memory), entry by entry, plus the
       XXH3 of GS local memory;
  FREE one `run {vsyncs:N}` with no stop in between must end where the
       stepped baseline ends: the baseline's own halting and hashing is thereby
       measured too (no reference in the other tests is a free run).

Controls that must fail are part of the test: a memory write (one flipped bit)
must show in REC and END, and split probe blocks must show in cycles on the
test program.

    python3 agent/tests/test_exactness.py --scratch "$TMPDIR/pcsx2-agent-exact"           # the test program
    python3 agent/tests/test_exactness.py --iso G.iso --profile P.json --state S.p2s --scratch ...
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
import threading
import time
import traceback
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

from pcsx2dbg import pxfs  # noqa: E402
from pcsx2dbg.launcher import DEFAULT_LOCK, LaunchConfig, Session, sources_fingerprint  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_bios import Checks, crash_reports, env_path, game_inputs, make_state, skip  # noqa: E402
from test_step import v1_new_connection  # noqa: E402

ALL_REGIONS = ["ee_ram", "ee_scratch", "ee_hw", "gs_priv", "vu0_code", "vu0_data", "vu1_code", "vu1_data",
               "iop_ram", "iop_hw", "spu2_regs", "spu2_ram", "cpu_ee", "cpu_iop"]
# State entries that are not machine state.
SKIP_ENTRIES = {"Screenshot.png", "PCSX2 Savestate Version.id"}
INTERNALS = "PCSX2 Internal Structures.dat"
CODE_AFTER_TAG = 0x20 + 0x2AC      # cpuRegs.code: the 32-byte "cpuRegs" tag, then the struct (cpuRegs.pc is the 4 bytes before)


class EndState:
    """The END instrument (agent/docs/EXACTNESS.md): a digest of every entry of
    a save state, and of GS local memory.  `masked` counts the states read
    ("states") and those in which cpuRegs.code was found next to the PC and
    left out ("cpuRegs.code"): the two must be equal."""

    def __init__(self):
        self.masked: dict = {}

    def of_file(self, path: Path, pc: int) -> dict:
        """{entry name: digest} of the state file `path`, saved while the EE stood at `pc`."""
        out = {}
        self.masked["states"] = self.masked.get("states", 0) + 1
        with zipfile.ZipFile(path) as z:
            for i in z.infolist():
                if i.filename in SKIP_ENTRIES:
                    continue
                data = z.read(i.filename)
                if i.filename == INTERNALS:
                    # cpuRegs.code ("current instruction") follows cpuRegs.pc.  The recompiler uses it as
                    # a scratch variable while it compiles, so its value depends on when code was last
                    # compiled; nothing reads it before writing it.  Zeroed here, and only when the four
                    # bytes before it are the PC, so that a layout change cannot hide other bytes.
                    at = data.find(b"cpuRegs\0")
                    k = at + CODE_AFTER_TAG
                    if at >= 0 and int.from_bytes(data[k - 4:k], "little") == pc:
                        data = data[:k] + bytes(4) + data[k + 4:]
                        self.masked["cpuRegs.code"] = self.masked.get("cpuRegs.code", 0) + 1
                out[i.filename] = hashlib.sha1(data).hexdigest()[:16]
        return out

    def take(self, c, root: Path, tag: str) -> dict:
        """Digest of every entry of a save state made now, and of GS local memory."""
        name = f"end_{tag}.p2s"
        # Twice: a state carries each GIF path's `readAmount` (bytes the GS thread has still to
        # take from the host-side packet buffer), which a save itself changes and a load zeroes.
        # It is not machine state; after one save it is settled, so the second file is canonical.
        c.call("state_save", path=name, compression="store", timeout=120)
        c.call("state_save", path=name, compression="deflate", timeout=120)
        pc = c.call("state")["pc"]
        out = self.of_file(Path(root) / name, int(pc, 16) if isinstance(pc, str) else pc)
        (Path(root) / name).unlink()
        side = Path(root) / (name + ".json")
        if side.is_file():
            side.unlink()
        out["(gs local memory)"] = c.call("mem_hash", space="gs", addr=0, len=4 << 20)["xxh3"]
        return out


def first_diff(a: list, b: list):
    n = min(len(a), len(b))
    i = next((i for i in range(n) if a[i] != b[i]), None)
    if i is None:
        return None if len(a) == len(b) else {"lengths": [len(a), len(b)]}
    names = ("ee_cycle", "iop_cycle", "root_all", "root_default")
    return {"vsync": i, "fields": [names[k] for k in range(len(a[i])) if a[i][k] != b[i][k]],
            "want": a[i], "got": b[i]}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--iso", type=Path, default=env_path("PCSX2_AGENT_ISO"), help="your own disc image (or PCSX2_AGENT_ISO)")
    ap.add_argument("--state", type=Path, help="a state of that game saved by this fork (read only)")
    ap.add_argument("--elf", type=Path, help="-elf override for a state load (the disc's boot ELF)")
    ap.add_argument("--scratch", type=Path, required=True)
    ap.add_argument("--profile", type=Path, default=env_path("PCSX2_AGENT_PROFILE"),
                    help="the game's profile JSON (or PCSX2_AGENT_PROFILE); see agent/docs/PROFILES.md")
    ap.add_argument("--lock", type=Path, default=DEFAULT_LOCK)
    ap.add_argument("--held-lock", type=Path, help="the run lock is already held by the caller (this path)")
    ap.add_argument("--vsyncs", type=int, default=60)
    ap.add_argument("--renderer", type=int, default=13)
    ap.add_argument("--mtvu", choices=("on", "off"), default=None)
    ap.add_argument("--limited", action="store_true", help="run with the frame limiter (real-time speed)")
    ap.add_argument("--long-factor", type=int, default=0,
                    help="the polled free runs last --vsyncs times this many vsyncs")
    ap.add_argument("--set", action="append", default=[], metavar="SECTION.KEY=VALUE",
                    help="an ini override for this run, e.g. EmuCore/Speedhacks.WaitLoop=false (repeatable)")
    ap.add_argument("--load", type=int, default=0, help="run under this many `yes` processes (host CPU load)")
    ap.add_argument("--only", help="comma-separated variant names (controls always run)")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--report", type=Path)
    a = ap.parse_args()
    own_game = bool(a.iso or a.profile)
    prof, why = game_inputs(a)
    labels = {}
    if not why and not own_game:
        from testprog import build as testprog
        labels = testprog.build(Path(a.scratch).resolve() / "testprog")["labels"]
        if not a.state:
            a.state = make_state(a, prof, "test_exactness")
    if not why and not (a.state and a.state.is_file()):
        why = "no save state: pass --state, a state of that game saved by this fork (pcsx2_state save)"
    if why:
        return skip(why)
    T = Checks()
    crashes0 = crash_reports()
    src0 = sources_fingerprint(LaunchConfig())
    state_sha0 = hashlib.sha256(a.state.read_bytes()).hexdigest()
    tick = int(prof["tick_pc"], 16)
    n = a.vsyncs
    only = set(a.only.split(",")) if a.only else None
    rnd = random.Random(a.seed)
    findings: dict = {}
    try:
        lock = None if a.held_lock else a.lock
        with Session(scratch_base=a.scratch, lock=lock, held_lock=a.held_lock, label="test_exactness") as sess:
            over: dict = {"UI": {"StartPaused": "true"}}
            for item in a.set:
                key, _, val = item.partition("=")
                sec, _, k = key.rpartition(".")
                over.setdefault(sec, {})[k] = val
            findings["ini_overrides"] = a.set
            cfg = LaunchConfig(iso=a.iso, elf=a.elf, statefile=a.state, renderer=a.renderer, unlimited=not a.limited,
                               lease_s=900, ini_overrides=over,
                               **({"mtvu": a.mtvu == "on"} if a.mtvu else {}))
            inst = sess.launch("exact", cfg)
            import subprocess
            hogs = [subprocess.Popen(["yes"], stdout=subprocess.DEVNULL) for _ in range(a.load)]
            c = inst.client()
            c.wait_vm(120)
            c.call("halt")
            # A constant pad for every variant: the left stick pushed up, so a game that reads the pad does something.
            v1_new_connection(inst.port, {"cmd": "pad_set", "buttons": 0, "lx": 0x7F, "ly": 0x00})
            hello = c.call("hello")
            emu = hello["emulator"]
            findings["emulator"] = {k: emu.get(k) for k in ("renderer", "mtvu", "timing_model", "probe_blocks", "rev")}
            c.call("run", until={"vsyncs": 2}, timeout_s=60)       # the hold reaches the controller
            c.call("checkpoint_save", name="S")
            root = Path(inst.root)

            def reset(blocks: str = "whole"):
                c.call("checkpoint_restore", name="S")
                c.call("set_tick_pc", pc=0)
                c.call("probe_remove", all=True)
                r = c.call("jit_reset", cpu="all", probe_blocks=blocks)
                assert r["probe_blocks"] == blocks, r

            def record(stop: dict) -> list:
                h = c.call("hash_regions", regions=ALL_REGIONS)
                d = c.call("hash_regions")
                return [stop["ee_cycle"], stop["iop_cycle"], h["root_hash"], d["root_hash"]]

            def vsync_step() -> list:
                r = c.call("run", until={"vsyncs": 1}, timeout_s=120)
                if r["stop"]["reason"] != "vsync":
                    raise RuntimeError(f"unexpected stop {r['stop']}")
                return record(r["stop"])

            ES = EndState()
            masked = ES.masked

            def end_state(tag: str) -> dict:
                return ES.take(c, root, tag)

            def stepped(setup=None, each=None, teardown=None, tag="v", count: int = n):
                reset()
                if setup:
                    setup()
                recs = []
                for i in range(count):
                    recs.append(vsync_step())
                    if each:
                        each(i)
                if teardown:
                    teardown()
                return recs, end_state(tag)

            def freerun(setup=None, during=None, teardown=None, tag="f", chunks=(n,), blocking=True):
                """Runs with no stop inside each chunk; `during` runs on another thread, on its own
                connection, while the VM runs.  blocking False: the run is started `async` and awaited
                with `run_wait` in slices."""
                reset()
                if setup:
                    setup()
                stop_flag = threading.Event()
                th = None
                if during:
                    th = threading.Thread(target=during, args=(stop_flag,), daemon=True)
                    th.start()
                try:
                    for k in chunks:
                        if not during or blocking:
                            # One blocking `run`: the other client's requests are answered by the server
                            # thread of its own connection while this one waits for the stop.
                            r = c.call("run", until={"vsyncs": k}, timeout_s=600)
                            continue
                        seq = c.call("run", until={"vsyncs": k}, **{"async": True})["run_seq"]
                        while True:
                            r = c.call("run_wait", run_seq=seq, timeout_s=0.2)
                            if r.get("stopped"):
                                break
                finally:
                    stop_flag.set()
                    if th:
                        th.join(60)
                rec = record(r["stop"])
                if teardown:
                    teardown()
                return [rec], end_state(tag)

            # ---------------------------------------------------------------- controls
            U, U_end = stepped(tag="u")
            U2, U2_end = stepped(tag="u2")
            noisy = sorted(k for k in U_end if U_end[k] != U2_end.get(k))
            T.ok(f"baseline repeats: {n} vsync records (ee_cycle, iop_cycle, root of all regions) identical",
                 U == U2, first_diff(U, U2))
            T.ok("baseline repeats: every save-state entry and GS local memory identical at the end",
                 not noisy, noisy)
            T.ok("the machine moves: every vsync's record differs from the one before",
                 all(U[i][:3] != U[i + 1][:3] for i in range(n - 1)))
            findings["entries"] = sorted(U_end)
            findings["baseline_digest"] = hashlib.sha256(json.dumps(U).encode()).hexdigest()
            findings["baseline_end_digest"] = hashlib.sha256(json.dumps(U_end, sort_keys=True).encode()).hexdigest()
            T.metric("baseline_digest", findings["baseline_digest"][:16])
            # For comparing configurations across runs of this test: the cycles alone, and the hashes alone.
            findings["baseline_cycles_digest"] = hashlib.sha256(json.dumps([r[:2] for r in U]).encode()).hexdigest()[:16]
            findings["baseline_hashes_digest"] = hashlib.sha256(json.dumps([r[2:] for r in U]).encode()).hexdigest()[:16]
            findings["baseline_first"], findings["baseline_last"] = U[0], U[-1]
            T.metric("baseline_cycles_digest", findings["baseline_cycles_digest"])
            T.metric("baseline_hashes_digest", findings["baseline_hashes_digest"])
            T.metric("baseline_last_record", U[-1])
            T.metric("state_entries_compared", len(U_end))
            T.ok("the end-state instrument found cpuRegs.code next to the PC (the one field it leaves out)",
                 masked.get("cpuRegs.code", 0) == masked.get("states") >= 2, masked)
            U_set = {tuple(r) for r in U}

            def end_diff(end: dict) -> list:
                return sorted(k for k in U_end if k not in noisy and U_end[k] != end.get(k))

            results: dict = {}

            def compare(name: str, what: str, recs, end, expect: str = "equal", last_only: bool = False):
                """expect: equal (a required check) or report (a documented effect: a metric)."""
                if last_only:
                    d = None if recs[-1] == U[-1] else {"want": U[-1], "got": recs[-1]}
                else:
                    d = first_diff(U, recs)
                ed = end_diff(end)
                results[name] = {"records_equal": d is None, "first_diff": d, "end_entries_differing": ed}
                if expect == "equal":
                    T.ok(f"{what}: {'the end record' if last_only else 'every vsync record'} equals the run without it",
                         d is None, d)
                    T.ok(f"{what}: every save-state entry and GS local memory at the end equal the run without it",
                         not ed, ed)
                else:
                    T.metric(f"{name}_first_difference", d)
                    T.metric(f"{name}_end_entries_differing", ed)

            def want(name: str) -> bool:
                return only is None or name in only

            # The instrument can fail: one flipped bit in RAM shows in the records and in the end state.
            poke = prof.get("poke") or int(prof["loop_counter"], 16)
            if isinstance(poke, str):
                poke = int(poke, 16)

            def flip():
                old = bytes.fromhex(c.call("mem_read", addr=poke + 0x100, len=1)["hex"])
                c.call("mem_write", addr=poke + 0x100, hex=bytes([old[0] ^ 1]).hex())
            recs, end = stepped(setup=flip, tag="flip")
            T.ok("control: one flipped bit in RAM shows in the vsync records", recs != U, None)
            T.ok("control: ... and in the end state's entries", bool(end_diff(end)), end_diff(end))

            # ---------------------------------------------------------------- the free run
            if want("free"):
                recs, end = freerun(tag="free")
                compare("free", f"one run of {n} vsyncs with no stop inside (the baseline stops and hashes at each)",
                        recs, end, last_only=True)
                parts = []
                left = n
                while left:
                    k = min(left, rnd.randint(1, 9))
                    parts.append(k)
                    left -= k
                recs, end = freerun(tag="chunks", chunks=parts)
                compare("chunks", f"{len(parts)} runs of 1 to 9 vsyncs", recs, end, last_only=True)

            # ---------------------------------------------------------------- hot PCs, sampled
            hot_ee: dict = {}
            hot_iop: dict = {}
            # A second connection of its own.  (Before 0.11.0 this was `inst.client()`, which returns the
            # instance's one Client: the "second client" shared the first one's connection and lock, so its
            # requests ran between the first one's, never during them.)
            from pcsx2dbg.client import Client
            c2 = Client(inst.port)
            T.ok("the second client is a connection of its own", c2 is not c, None)

            def sampler(stop_flag):
                while not stop_flag.is_set():
                    try:
                        s = c2.call("state")
                    except Exception as e:      # noqa: BLE001
                        findings.setdefault("sampler_errors", []).append(str(e)[:200])
                        break
                    findings["state_keys"] = sorted(s)
                    if not s.get("paused"):
                        hot_ee[s["pc"]] = hot_ee.get(s["pc"], 0) + 1
                        hot_iop[s["iop_pc"]] = hot_iop.get(s["iop_pc"], 0) + 1
            long_n = n * (a.long_factor or (20 if own_game else 300))     # the test program runs about 1,500 vsyncs/s
            reset()
            r = c.call("run", until={"vsyncs": long_n}, timeout_s=600)
            L, L_end = [record(r["stop"])], end_state("long")

            def compare_long(name: str, what: str, recs, end):
                d = None if recs[-1] == L[-1] else {"want": L[-1], "got": recs[-1]}
                ed = sorted(k for k in L_end if k not in noisy and L_end[k] != end.get(k))
                results[name] = {"records_equal": d is None, "first_diff": d, "end_entries_differing": ed}
                T.ok(f"{what}: after {long_n} vsyncs the end record equals the run without it", d is None, d)
                T.ok(f"{what}: ... and every save-state entry and GS local memory", not ed, ed)
            recs, end = freerun(during=sampler, tag="poll_state", chunks=(long_n,))
            polls_blocking = sum(hot_ee.values())
            if want("poll_state"):
                compare_long("poll_state", "`state` polled from a second connection during one blocking `run`", recs, end)
                T.ok("a blocking `run` on one connection does not keep another connection's `state` waiting "
                     "(it was answered while the VM ran)", polls_blocking > 0, polls_blocking)
            T.metric("state_polls_during_blocking_run", polls_blocking)
            recs, end = freerun(during=sampler, tag="poll_state_async", chunks=(long_n,), blocking=False)
            if want("poll_state"):
                compare_long("poll_state_async", "`state` polled from a second connection during an `async` run "
                             "awaited with `run_wait`", recs, end)
            T.metric("state_polls_while_running", sum(hot_ee.values()))

            def as_int(v):
                return int(v, 16) if isinstance(v, str) else v
            ee_blocks = [as_int(p) for p, _ in sorted(hot_ee.items(), key=lambda kv: -kv[1])][:24]
            ee_blocks = sorted(set(ee_blocks) | {v for k, v in labels.items() if k != "_end"})
            iop_blocks = [as_int(p) for p, _ in sorted(hot_iop.items(), key=lambda kv: -kv[1])][:12]
            ee_pcs = sorted({p + o for p in ee_blocks for o in (0, 4, 8, 12)} | {tick, tick + 4, tick + 8})
            iop_pcs = sorted({p + o for p in iop_blocks for o in (0, 4, 8)})
            T.metric("sampled_ee_pcs", len(ee_blocks))
            T.metric("sampled_iop_pcs", len(iop_blocks))

            # ---------------------------------------------------------------- reads while running
            if want("poll_reads"):
                def reader(stop_flag):
                    k = 0
                    while not stop_flag.is_set():
                        try:
                            for space, addr, ln in (("ee", 0x10000000, 0x10000), ("iop", 0x1F800000, 0x10000),
                                                    ("iop", 0x1F900000, 0x10000), ("ee", 0x12000000, 0x2000),
                                                    ("ee", 0x70000000, 0x4000), ("spu2", 0, 0x1000),
                                                    ("ee", 0x11000000, 0x10000)):
                                c2.call("mem_read", space=space, addr=addr, len=ln, **{"as": "blob"})
                            c2.call("hash_regions", regions=ALL_REGIONS)
                            c2.call("mem_hash", space="gs", addr=0, len=4 << 20)
                            for cmd in ("card_status", "probe_list", "symbols_list", "input_status", "capture_status",
                                        "regions", "hello", "heartbeat", "checkpoint_list", "table_list", "memwatch_list"):
                                c2.call(cmd, check=False)
                            c2.call("mem_search", space="ee", start=0x100000, end=0x200000, value=0x12345678, max=4)
                            k += 1
                        except Exception as e:      # noqa: BLE001
                            findings.setdefault("reader_errors", []).append(str(e)[:200])
                            break
                    findings["reader_rounds"] = k
                recs, end = freerun(during=reader, tag="poll_reads", chunks=(long_n,))
                compare_long("poll_reads", "memory reads of hardware registers, hashes, GS memory and status queries "
                             "from a second client while running", recs, end)
                T.metric("poll_reads_rounds", findings.get("reader_rounds"))

            # ---------------------------------------------------------------- reads while paused, every vsync
            if want("paused_reads"):
                def reads(i):
                    c.call("gs_field", path=f"pr/field_{i % 4}.png")
                    c.call("gs_vram", path="pr/vram.bin")
                    for space, addr, ln in (("ee", 0x10000000, 0x10000), ("iop", 0x1F800000, 0x10000),
                                            ("iop", 0x1F900000, 0x10000), ("ee", 0x12000000, 0x2000)):
                        c.call("mem_read", space=space, addr=addr, len=ln, **{"as": "blob"})
                    c.call("card_status")
                    c.call("state")
                    c.call("input_status")
                recs, end = stepped(each=reads, tag="paused_reads")
                compare("paused_reads", "GS field and VRAM reads, hardware-register reads and card status at every vsync stop",
                        recs, end)

            # ---------------------------------------------------------------- captures
            cap_modes = (("capture_hash", "a hash-only capture", dict(contents=False, keyframe_every=600, state_every=0)),
                         ("capture_full", "a capture with contents and fields, keyframes every 8 frames",
                          dict(contents=True, fields=True, keyframe_every=8, state_every=0, regions="all")),
                         ("capture_states", "a capture with state keyframes every 8 frames",
                          dict(contents=True, fields=True, keyframe_every=8, state_every=8)))
            for name, what, kw in cap_modes:
                if not want(name):
                    continue
                recs, end = stepped(setup=lambda: c.call("capture_start", dir=f"cap_{name}", **kw),
                                    teardown=lambda: c.call("capture_stop", timeout=300), tag=name)
                compare(name, what, recs, end)
                st = pxfs.Store(root / f"cap_{name}")
                # What the store says per frame against what the stops said.  A frame record is taken inside
                # the vsync start, before the emulator raises that vsync's interrupt bits; a stop is after.
                rows = [[st.frame(i).ee_cycle, st.frame(i).iop_cycle] for i in range(st.frames())]
                T.ok(f"{what}: the store has one frame per vsync and its ee_cycle and iop_cycle are the stops' own",
                     rows == [r[:2] for r in U] and len(rows) == n,
                     {"frames": len(rows), "first": next((i for i, (x, y) in enumerate(zip(rows, U)) if x != y[:2]), None)})
                if name == "capture_states":
                    live = c.call("hash_regions")["regions"]
                    last = st.frames() - 1
                    differing = sorted(r for r, reg in st.regions.items()
                                       if reg.recs[last].region_hash != int(str(live[r]), 16))
                    T.ok("a frame record against the stop at the same vsync: RAM, scratchpad, VU and SPU2 regions equal; "
                         "only hardware registers and CPU registers may differ (the vsync's interrupt bits)",
                         set(differing) <= {"ee_hw", "iop_hw", "cpu_ee", "cpu_iop", "gs_priv"}, differing)
                    T.metric("frame_record_vs_stop_regions_differing", differing)
                recs, end = freerun(setup=lambda: c.call("capture_start", dir=f"capf_{name}", **kw),
                                    teardown=lambda: c.call("capture_stop", timeout=300), tag=name + "_free")
                compare(name + "_free", what + ", free running", recs, end, last_only=True)

            # ---------------------------------------------------------------- tables
            if want("tables"):
                def tables():
                    spans = [{"name": "ram", "src": "ee", "addr": 0x100000, "len": 256},
                             {"name": "iop", "src": "iop", "addr": 0x1000, "len": 64},
                             {"name": "hw", "src": "ee", "addr": 0x10000000, "len": 0x40},
                             {"name": "regs", "src": "regs_ee", "addr": 0, "len": 64},
                             {"name": "iregs", "src": "regs_iop", "addr": 0, "len": 64}]
                    c.call("set_tick_pc", pc=tick)
                    c.call("table_add", name="tv", path="tb/v.tbl", trigger="vsync", spans=spans)
                    c.call("table_add", name="tt", path="tb/t.tbl", trigger="tick", spans=spans)
                    c.call("table_add", name="tp", path="tb/p.tbl", trigger={"pc": ee_pcs[1], "cpu": "ee"}, spans=spans,
                           max_rows=200000)
                recs, end = stepped(setup=tables, teardown=lambda: c.call("table_remove", all=True), tag="tables")
                compare("tables", "watch tables on the vsync, the tick and a PC", recs, end)

            # ---------------------------------------------------------------- inline probes
            if want("probes_count"):
                recs, end = stepped(setup=lambda: (c.call("probe_add", pcs=ee_pcs, action="count"),
                                                   iop_pcs and c.call("probe_add", pcs=iop_pcs, cpu="iop", action="count")),
                                    tag="probes_count")
                hits = sum(p["hits"] for p in c.call("probe_list")["probes"])
                compare("probes_count", f"{len(ee_pcs)} EE and {len(iop_pcs)} IOP inline count probes on sampled hot PCs "
                        f"and the instructions after them ({hits} hits)", recs, end)
                T.ok("the inline probes were hit", hits > n, hits)
            if want("probes_log"):
                recs, end = stepped(setup=lambda: c.call("probe_add", pcs=ee_pcs[:8], action="log", path="trace/calls.bin"),
                                    tag="probes_log")
                compare("probes_log", "8 inline log probes with a call trace", recs, end)

            # ---------------------------------------------------------------- stop probes, armed and disarmed mid-run
            if want("arm_midrun"):
                ids = {}

                def arm(i):
                    if i == n // 3:
                        c.call("set_tick_pc", pc=tick)
                    if i == 2 * n // 3:
                        c.call("set_tick_pc", pc=0)
                recs, end = stepped(each=arm, tag="arm_midrun")
                compare("arm_midrun", "the tick PC armed at one third of the run and disarmed at two thirds", recs, end)
                del ids

            # ---------------------------------------------------------------- taps
            if want("audio"):
                recs, end = stepped(setup=lambda: c.call("audio_tap", action="start", path="audio/a.wav"),
                                    teardown=lambda: c.call("audio_tap", action="stop"), tag="audio")
                compare("audio", "the audio tap", recs, end)
            if want("gs_dump"):
                recs, end = stepped(setup=lambda: c.call("gs_dump", path="gsd/d", frames=max(2, n // 2)), tag="gs_dump")
                compare("gs_dump", f"a GS dump of {max(2, n // 2)} frames", recs, end)
            if want("symbols"):
                sym = root / "hot.sym"
                sym.write_text("".join(f"{p:08X} hot_{p:08x}\n" for p in ee_blocks), encoding="utf-8")
                recs, end = stepped(setup=lambda: c.call("symbols_load", path=str(sym), tag="hot", debugger=True),
                                    teardown=lambda: c.call("symbols_unload", tag="hot"), tag="symbols")
                compare("symbols", "a symbol set loaded into the engine and the emulator's symbol database", recs, end)
            if want("present"):
                recs, end = stepped(setup=lambda: c.call("display", present=True),
                                    teardown=lambda: c.call("display", present=False), tag="present")
                compare("present", "presentation on (frames copied to the hidden window)", recs, end)

            # ---------------------------------------------------------------- saves that are never restored
            if want("saves"):
                def saves(i):
                    if i == n // 4:
                        c.call("checkpoint_save", name="other")
                    if i == n // 2:
                        c.call("state_save", path="mid_inexact.p2s", exact=False)
                    if i == 3 * n // 4:
                        c.call("state_save", path="mid_exact.p2s")
                recs, end = stepped(each=saves, teardown=lambda: c.call("checkpoint_drop", name="other"), tag="saves")
                compare("saves", "a checkpoint, an exact:false state and an exact state saved mid-run, none restored",
                        recs, end)

            # ---------------------------------------------------------------- halts at host-chosen times
            for name, what, do_halt, do_resume in (
                    ("halt", "`halt` sent at random host times to a running VM", lambda: c2.call("halt", check=False), None),
                    ("v1_pause", "v1 `pause` sent at random host times to a running VM",
                     lambda: v1_new_connection(inst.port, {"cmd": "pause"}), None)):
                if not want(name):
                    continue
                reset()
                seen, bad = [], []
                for _ in range(6):
                    r = c.call("run", until={"vsyncs": 100000}, **{"async": True})
                    time.sleep(rnd.uniform(0.01, 0.12))
                    do_halt()
                    for _w in range(200):
                        s = c.call("state")
                        if s.get("paused"):
                            break
                        time.sleep(0.02)
                    rec = record(s)
                    seen.append(rec)
                    if tuple(rec) not in U_set and rec[0] <= U[-1][0]:
                        bad.append(rec)
                # then on to the baseline's last vsync, one vsync at a time
                tail = []
                for _ in range(n + 4):
                    if seen[-1][0] >= U[-1][0] or (tail and tail[-1][0] >= U[-1][0]):
                        break
                    tail.append(vsync_step())
                inside = [r for r in seen if r[0] <= U[-1][0]]
                T.ok(f"{what}: every stop inside the window is one of the baseline's vsync records, cycles and hashes",
                     not bad, {"bad": bad[:2], "stops": len(seen), "inside": len(inside)})
                if tail:
                    T.ok(f"{what}: stepping on reaches the baseline's last record", tail[-1] == U[-1],
                         {"want": U[-1], "got": tail[-1]})
                T.metric(f"{name}_stops_inside_window", len(inside))

            # ---------------------------------------------------------------- restore_frame, then on
            if want("restore_frame"):
                reset()
                c.call("capture_start", dir="rf", keyframe_every=8, state_every=8)
                for _ in range(n // 2):
                    vsync_step()
                c.call("capture_stop", timeout=300)
                target = n // 2 - 5
                rf = c.call("restore_frame", dir="rf", frame=target, timeout_s=300)
                here = record(c.call("state"))
                T.ok(f"restore_frame {target}: verified, and cycles and hashes are the baseline's at that vsync",
                     rf.get("verified") is True and here == U[target], {"want": U[target], "got": here, "rf": rf.get("verified")})
                recs = [vsync_step() for _ in range(n - 1 - target)]
                T.ok("restore_frame, then on: every later vsync record equals the run that never restored",
                     recs == U[target + 1:], first_diff(U[target + 1:], recs))
                ed = end_diff(end_state("rf"))
                T.ok("restore_frame, then on: the end state's entries equal the run that never restored", not ed, ed)

            # ---------------------------------------------------------------- documented effects, measured
            if want("memwatch"):
                recs, end = stepped(setup=lambda: c.call("memwatch_add", start=0x01F00000, len=16, access="w", stop=False),
                                    teardown=lambda: c.call("memwatch_remove", all=True), tag="memwatch")
                compare("memwatch", "a log-only memwatch on 16 bytes", recs, end, expect="report")
            if want("breakpoint") and ee_blocks:
                reset()
                v1_new_connection(inst.port, {"cmd": "set_breakpoint", "address": f"0x{ee_blocks[0] + 0x4000:08x}"})
                recs = [vsync_step() for _ in range(n)]
                v1_new_connection(inst.port, {"cmd": "clear_breakpoints"})
                compare("breakpoint", "a v1 breakpoint at a PC that is not executed", recs, end_state("bp"), expect="report")
            if want("split") and labels:
                reset("split")
                c.call("set_tick_pc", pc=tick)
                recs = [vsync_step() for _ in range(n)]
                T.ok("control (test program): split probe blocks with the tick armed differ from the baseline in cycles",
                     first_diff(U, recs) is not None, None)
                reset()

            # ---------------------------------------------------------------- stop probe at a PC a path runs through
            if want("tick_through"):
                through = next((pc for pc in ee_pcs if pc != tick and
                                c.call("set_tick_pc", pc=pc).get("path_may_run_through")), None)
                c.call("set_tick_pc", pc=0)
                at_tick = c.call("set_tick_pc", pc=tick)
                c.call("set_tick_pc", pc=0)
                if labels:
                    T.ok("test program: the tick PC (reached only by jumps) is not flagged; a PC inside a block is",
                         at_tick.get("path_may_run_through") is False and through is not None,
                         {"tick": at_tick.get("path_may_run_through"), "through": through})
                T.metric("tick_pc_path_may_run_through", at_tick.get("path_may_run_through"))
                if through is not None:
                    recs, end = stepped(setup=lambda: c.call("set_tick_pc", pc=through), tag="through")
                    compare("tick_through", "a stop probe (never halting) at a hot PC that a path runs through",
                            recs, end, expect="report")
                    T.metric("tick_through_ee_cycles_off_at_last_vsync", recs[-1][0] - U[-1][0])
                    T.metric("tick_through_iop_cycles_off_at_last_vsync", recs[-1][1] - U[-1][1])
                    recs2, _ = stepped(setup=lambda: c.call("set_tick_pc", pc=through), tag="through2")
                    T.ok("a stop probe at a PC a path runs through: two armed runs agree with each other",
                         recs == recs2, first_diff(recs, recs2))

            # ---------------------------------------------------------------- configuration provenance (0.10.0)
            from pcsx2dbg import provenance
            reset()
            cf = c.call("config")
            cf2 = c.call("config")
            keys = cf["config"]["keys"]
            T.ok("config: the fingerprint repeats, equals hello's, and the keys cover speed hacks, clamping, rounding, "
                 "game fixes, patches, renderer, timing model and the BIOS identity",
                 cf["config"]["fingerprint"] == cf2["config"]["fingerprint"] == c.call("hello")["emulator"]["config_fingerprint"]
                 and all(k in keys for k in ("speedhack.wait_loop", "speedhack.ee_cycle_rate", "clamp.fpu_overflow",
                                             "fp.fpu_fpcr", "gamefixes", "core.patches", "gs.renderer", "timing.model",
                                             "bios.checksum", "bios.rom_xxh3", "rtc.manual")), sorted(keys))
            findings["config"] = cf["config"]
            dev = cf["config"]["reference"]["deviations"]
            plain = not a.set and a.renderer == 13 and a.mtvu != "on"
            if plain:
                T.ok("config: the launcher's generated ini is the reference configuration (no deviation)",
                     cf["config"]["reference"]["conforms"] is True and not dev, dev)
            else:
                T.ok("config: this run's overrides show as deviations from the reference configuration, or change the fingerprint",
                     bool(dev) or bool(a.set), dev)
            T.metric("config_fingerprint", cf["config"]["fingerprint"])
            T.metric("config_reference_deviations", [d["key"] for d in dev])
            c.call("capture_start", dir="prov", keyframe_every=4, state_every=4)
            for _ in range(8):
                vsync_step()
            c.call("capture_stop", timeout=300)
            rec = provenance.recorded(root / "prov")
            chk = provenance.check(c, rec)
            T.ok("a frame store records the configuration and the game; provenance.check against the instance: same",
                 rec is not None and rec["config"]["fingerprint"] == cf["config"]["fingerprint"] and chk["same"] is True
                 and bool((rec.get("game") or {}).get("crc")), chk)
            rf = c.call("restore_frame", dir="prov", frame=6, timeout_s=300)
            T.ok("restore_frame: verified now includes the cycle counts, and reports the configuration check",
                 rf.get("verified") is True and rf.get("cycles_verified") is True
                 and (rf.get("config_check") or {}).get("config_recorded") is True
                 and "config_differing" not in (rf.get("config_check") or {}), {k: rf.get(k) for k in ("verified", "cycles_verified", "config_check")})
            # control: a store whose recorded cycle count is off by one must not verify
            import struct
            import zlib
            idx = bytearray((root / "prov" / "index.bin").read_bytes())
            at = 64 + 6 * 64
            struct.pack_into("<Q", idx, at + 16, struct.unpack_from("<Q", idx, at + 16)[0] + 1)
            struct.pack_into("<I", idx, at + 60, zlib.crc32(bytes(idx[at:at + 60])) & 0xFFFFFFFF)
            (root / "prov" / "index.bin").write_bytes(bytes(idx))
            rf = c.call("restore_frame", dir="prov", frame=6, timeout_s=300, check=False)
            T.ok("control: a store whose recorded ee_cycle is off by one does not verify (0.8.0 verified it)",
                 rf.get("verified") is False and rf.get("cycles_verified") is False
                 and rf.get("first_cycle_mismatch_frame") == 6, {k: rf.get(k) for k in ("ok", "error", "verified", "cycles_verified",
                                                                                    "first_cycle_mismatch_frame")})
            # control: a recording made under another configuration is named key by key
            man = json.loads((root / "prov" / "run.json").read_text())
            man["config"]["keys"]["speedhack.ee_cycle_rate"] = "-1"
            man["config"]["keys"]["clamp.fpu_full_mode"] = "true" if keys["clamp.fpu_full_mode"] == "false" else "false"
            (root / "prov" / "run.json").write_text(json.dumps(man))
            chk = provenance.check(c, provenance.recorded(root / "prov"))
            rf = c.call("restore_frame", dir="prov", frame=5, timeout_s=300, check=False)
            named = sorted(d["key"] for d in (rf.get("config_check") or {}).get("config_differing", []))
            T.ok("control: a store recorded under another configuration: provenance.check and restore_frame name the keys",
                 chk["same"] is False and sorted(d["key"] for d in chk["differing"]) == ["clamp.fpu_full_mode", "speedhack.ee_cycle_rate"]
                 and named == ["clamp.fpu_full_mode", "speedhack.ee_cycle_rate"]
                 and "config_warning" in (rf.get("config_check") or {}), {"check": chk, "restore_frame": named})
            reset()
            sv = c.call("state_save", path="prov_state.p2s")
            side = provenance.recorded(root / "prov_state.p2s")
            ld = c.call("state_load", path=str(root / "prov_state.p2s"))
            T.ok("state_save writes the state's provenance next to it; state_load finds it and reports no difference",
                 side is not None and sv.get("provenance") and ld.get("config_recorded") is True
                 and "config_differing" not in ld and ld.get("config_fingerprint") == cf["config"]["fingerprint"],
                 {k: ld.get(k) for k in ("config_recorded", "config_fingerprint", "config_differing")})
            before = c.call("config")["external_writes"]
            c.call("mem_write", addr=poke + 0x100, hex="00")
            T.ok("an agent write to the machine is counted (external_writes), so a later recording says it was altered",
                 c.call("config")["external_writes"] == before + 1, before)

            # ---------------------------------------------------------------- reported numbers
            reset()
            s0 = c.call("state")
            r = c.call("run", until={"vsyncs": 1}, timeout_s=60)
            s1 = c.call("state")
            h1 = c.call("hash_regions")
            T.ok("numbers: stop, `state` and `hash_regions` report the same ee_cycle at a stop; `state` the same iop_cycle",
                 r["stop"]["ee_cycle"] == s1["ee_cycle"] == h1["ee_cycle"] and r["stop"]["iop_cycle"] == s1["iop_cycle"],
                 {"stop": r["stop"]["ee_cycle"], "state": s1["ee_cycle"], "hash": h1.get("ee_cycle")})
            T.ok("numbers: the vsync counter is +1 per vsync stop and is not rewound by checkpoint_restore",
                 s1["vsync"] == s0["vsync"] + 1 and r["stop"]["vsync"] == s1["vsync"], [s0["vsync"], s1["vsync"]])
            T.ok("numbers: ee_cycle and iop_cycle rewind with the checkpoint (they are the machine's)",
                 [s0["ee_cycle"], s0["iop_cycle"]] != [s1["ee_cycle"], s1["iop_cycle"]] and s1["ee_cycle"] == U[0][0], None)

            # ---------------------------------------------------------------- addresses
            reset()
            base = poke & 0x01FFFFF0

            def rd(addr, ln=16, space="ee"):
                return c.call("mem_read", space=space, addr=addr, len=ln, check=False)
            ref = rd(base)
            mirrors = {hex(m): rd(m | base) for m in (0x20000000, 0x30000000, 0x80000000, 0xA0000000)}
            T.ok("addresses: one RAM word reads the same through the 0x2, 0x3, 0x8 and 0xA segment spellings, all mapped",
                 all(m.get("hex") == ref["hex"] and m.get("all_mapped") for m in mirrors.values()) and ref["all_mapped"],
                 {k: (v.get("hex"), v.get("all_mapped"), v.get("error")) for k, v in mirrors.items()})
            un = [rd(base + k, 7)["hex"] for k in range(4)]
            T.ok("addresses: unaligned and partial reads are the same bytes", all(un[k] == ref["hex"][2 * k:2 * k + 14] for k in range(4)), un)
            edge = rd(0x02000000 - 8, 16)
            T.ok("addresses: a read across the end of EE RAM says so (all_mapped false) and keeps the mapped bytes",
                 edge.get("all_mapped") is False and edge["hex"][:16] == rd(0x02000000 - 8, 8)["hex"], edge)
            hole = rd(0x04000000, 16)
            T.ok("addresses: unmapped memory reads as zeros with all_mapped false",
                 hole.get("all_mapped") is False and set(hole.get("hex", "x")) <= {"0"}, hole)
            T.ok("after all of the above the checkpoint still restores to the baseline's first record",
                 (reset(), vsync_step())[1] == U[0], None)
            T.metric("results", {k: v for k, v in results.items() if not v["records_equal"] or v["end_entries_differing"]})
            findings["results"] = results
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        T.ok("no exception", False, repr(e))
    finally:
        for h in locals().get("hogs", []):      # only the processes this test started
            h.kill()
            h.wait()
    time.sleep(1.0)
    T.ok("no PCSX2 crash report", crash_reports() == crashes0, sorted(crash_reports() - crashes0))
    T.ok("read-only sources unchanged", sources_fingerprint(LaunchConfig()) == src0)
    T.ok("state file unchanged", hashlib.sha256(a.state.read_bytes()).hexdigest() == state_sha0)
    report = a.report or (a.scratch / "report-exactness.json")
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps({"results": T.results, "metrics": T.metrics, "findings": findings}, indent=1, default=str))
    print(f"{sum(r['ok'] for r in T.results)}/{len(T.results)} passed; report {report}")
    return 0 if T.passed else 1


if __name__ == "__main__":
    sys.exit(main())
