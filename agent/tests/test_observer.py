#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: MIT
"""Observer effects of probes, measured with cycle counts (0.8.0, whole probe blocks).

Until 0.7.x an armed stop probe (the tick PC) was compiled like an upstream
breakpoint: the PC became a block of one instruction, so the block that starts
there was split in two, its cycle rounding moved, and a run with the tick armed
was not cycle-identical to the same run without it (on the fork's test program:
4 EE cycles at the first vsync). Since 0.8.0 the EE block at an agent stop probe
keeps its extent and only the check is emitted in front of it.

One hidden instance from one fork state; every variant starts from the same
`checkpoint_restore` with all probes removed, then arms what it tests and runs
--vsyncs vsyncs, recording (ee_cycle, iop_cycle, root hash of the default
regions) at every vsync stop:

  * U   nothing armed (twice: the baseline repeats);
  * T   the tick PC armed, never halting                      -> equals U
  * TH  the tick PC armed, halting at every tick              -> every vsync record is one of U's
  * S   a `stop` probe at the tick PC, halting at every hit   -> likewise
  * I   inline `count` probes (the tick PC, and on the test program its labels) -> equals U
  * IOP a stop probe at the IOP's exception vector (a block start), not halting and halting -> equals U;
        at the vector + 0x10 (a PC the block runs through): the probe starts a block there, so
        halting or not the armed runs agree (0.7.x dropped cycles at such a halt); the
        difference against U is reported
  * split probe blocks (`jit_reset {probe_blocks:"split"}`, the 0.4.0-0.7.x shape):
        armed and halting equals armed and not halting (the old contract), the first
        difference against U is reported, and on the test program it must exist;
        back to "whole", T equals U again
  * test program only: a stop probe at a PC that one path runs through (mix_tail):
        the documented remaining effect is reported; halting or not makes no difference
  * what a recording says about its timing: run.json (emulator.timing_model,
        probe_blocks, stop_probes) and the input log's header
  * `restore_frame` on a store recorded with split probe blocks, and on the same
        store with the timing keys removed (a store made before 0.8.0), from an
        instance set to whole blocks: it switches to split and verifies

    python3 agent/tests/test_observer.py --scratch "$TMPDIR/pcsx2-agent-observer"            # the test program
    python3 agent/tests/test_observer.py --iso G.iso --profile P.json --state S.p2s --scratch ...
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

from pcsx2dbg import inputs as input_logs  # noqa: E402
from pcsx2dbg.launcher import DEFAULT_LOCK, LaunchConfig, Session, sources_fingerprint  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_bios import Checks, crash_reports, env_path, game_inputs, make_state, skip  # noqa: E402
from test_step import v1_new_connection  # noqa: E402

IOP_VECTOR = 0x80000080     # the IOP's general exception vector: the start of a block (a PS2 constant)


def first_diff(a: list, b: list):
    n = min(len(a), len(b))
    i = next((i for i in range(n) if a[i] != b[i]), None)
    if i is None:
        return None if len(a) == len(b) else {"lengths": [len(a), len(b)]}
    return {"vsync": i, "want": a[i], "got": b[i]}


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
    ap.add_argument("--report", type=Path)
    a = ap.parse_args()
    own_game = bool(a.iso or a.profile)
    prof, why = game_inputs(a)
    labels = {}
    if not why and not own_game:
        from testprog import build as testprog
        labels = testprog.build(Path(a.scratch).resolve() / "testprog")["labels"]
        if not a.state:
            a.state = make_state(a, prof, "test_observer")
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
    try:
        lock = None if a.held_lock else a.lock
        with Session(scratch_base=a.scratch, lock=lock, held_lock=a.held_lock, label="test_observer") as sess:
            cfg = LaunchConfig(iso=a.iso, elf=a.elf, statefile=a.state, renderer=a.renderer, unlimited=True,
                               lease_s=600, ini_overrides={"UI": {"StartPaused": "true"}})
            inst = sess.launch("obs", cfg)
            c = inst.client()
            c.wait_vm(120)
            c.call("halt")
            v1_new_connection(inst.port, {"cmd": "pad_set", "clear": True})
            emu = c.call("hello")["emulator"]
            T.ok("hello: canonical blocks, probe_blocks whole, timing_model 3",
                 emu.get("canonical_blocks") is True and emu.get("probe_blocks") == "whole"
                 and emu.get("timing_model") == 3, {k: emu.get(k) for k in ("canonical_blocks", "probe_blocks", "timing_model")})
            c.call("checkpoint_save", name="S")

            def reset(blocks: str = "whole"):
                c.call("checkpoint_restore", name="S")
                c.call("set_tick_pc", pc=0)
                c.call("probe_remove", all=True)
                r = c.call("jit_reset", cpu="ee", probe_blocks=blocks)
                assert r["probe_blocks"] == blocks, r

            def vsync_step():
                r = c.call("step_ticks", until={"vsyncs": 1}, hash=True, timeout_s=60)
                s = r["stop"]
                return s["reason"], [s["ee_cycle"], s["iop_cycle"], r["root_hash"]]

            def free(count: int = n) -> list:
                """`count` vsync records, nothing halting in between."""
                out = []
                while len(out) < count:
                    reason, rec = vsync_step()
                    if reason != "vsync":
                        raise RuntimeError(f"unexpected stop {reason}")
                    out.append(rec)
                return out

            def halting(base: list, stop_reasons: tuple) -> tuple[list, int]:
                """Halt at every probe hit; the vsync records passed on the way,
                up to the baseline's last one, and the number of halts."""
                out, halts = [], 0
                for _ in range(40 * n):
                    if "tick" in stop_reasons:      # the tick halts only a run that asks for ticks
                        r = c.call("run", until={"ticks": 1}, timeout_s=60)
                        if r["stop"]["reason"] != "tick":
                            raise RuntimeError(f"unexpected stop {r['stop']['reason']}")
                        halts += 1
                        if r["stop"]["ee_cycle"] > base[-1][0]:
                            break
                    reason, rec = vsync_step()
                    if reason in stop_reasons:
                        halts += 1
                        continue
                    if reason != "vsync":
                        raise RuntimeError(f"unexpected stop {reason}")
                    if rec[0] > base[-1][0]:
                        break
                    out.append(rec)
                return out, halts

            def within(sub: list, base: list) -> bool:
                keys = {tuple(r) for r in base}
                return bool(sub) and all(tuple(r) in keys for r in sub)

            # ---- the baseline, twice
            reset()
            U = free()
            reset()
            T.ok(f"nothing armed, twice from one checkpoint: identical over {n} vsyncs", free() == U)

            # ---- the tick PC
            reset()
            c.call("set_tick_pc", pc=tick)
            d = first_diff(U, free())
            T.ok("tick PC armed (never halting): every vsync's ee_cycle, iop_cycle and hash equal the unarmed run", d is None, d)
            ticks_seen = c.call("state")["tick"]
            T.ok("the armed tick counted passes", ticks_seen > 0, ticks_seen)
            reset()
            c.call("set_tick_pc", pc=tick)
            th, halts = halting(U, ("tick",))
            T.ok("tick PC armed, halting at every tick: every vsync record is one of the unarmed run's",
                 within(th, U) and halts > 0 and len(th) >= n // 4, {"records": len(th), "halts": halts, "first": first_diff(U, th)})
            T.metric("tick_halts", halts)

            # ---- a stop probe
            reset()
            c.call("probe_add", pc=tick, action="stop")
            sp, halts = halting(U, ("probe",))
            T.ok("stop probe at the tick PC, halting at every hit: every vsync record is one of the unarmed run's",
                 within(sp, U) and halts > 0, {"records": len(sp), "halts": halts})

            # ---- inline probes
            reset()
            pcs = sorted({tick} | {labels[k] for k in ("mix_whole", "mix_tail", "dma_wait", "vblank_wait", "vblank_handler")
                                  if k in labels})
            c.call("probe_add", pcs=pcs, action="count")
            d = first_diff(U, free())
            hits = {p["pc"]: p["hits"] for p in c.call("probe_list")["probes"]}
            T.ok(f"{len(pcs)} inline count probes: every vsync's cycles and hash equal the unarmed run", d is None, d)
            T.ok("the inline probes counted", all(v > 0 for v in hits.values()), hits)
            T.metric("inline_probe_hits", sum(hits.values()))

            # ---- the IOP
            reset()
            c.call("set_tick_pc", pc=IOP_VECTOR, cpu="iop")
            d = first_diff(U, free())
            iop_hits = c.call("state")["tick"]
            T.ok("IOP stop probe at a block start (the exception vector), not halting: equals the unarmed run",
                 d is None and iop_hits > 0, {"diff": d, "hits": iop_hits})
            reset()
            c.call("set_tick_pc", pc=IOP_VECTOR, cpu="iop")
            ih, halts = halting(U, ("tick",))
            T.ok("IOP stop probe at a block start, halting at every hit: every vsync record is one of the unarmed run's",
                 within(ih, U) and halts > 0, {"records": len(ih), "halts": halts})
            reset()
            c.call("set_tick_pc", pc=IOP_VECTOR + 0x10, cpu="iop")
            M = free()
            T.ok("IOP stop probe in the middle of a block: it counted", c.call("state")["tick"] > 0)
            T.metric("iop_midblock_first_difference_against_unarmed", first_diff(U, M) or "none in this window")
            reset()
            c.call("set_tick_pc", pc=IOP_VECTOR + 0x10, cpu="iop")
            im, halts = halting(M, ("tick",))
            T.ok("IOP stop probe in the middle of a block: halting or not, the armed runs agree (the probe starts a block)",
                 within(im, M) and halts > 0, {"records": len(im), "halts": halts})

            # ---- split probe blocks: the 0.4.0-0.7.x contract
            reset("split")
            T.ok("jit_reset {probe_blocks:split}: hello reports split, timing_model 2",
                 c.call("hello")["emulator"].get("probe_blocks") == "split" and c.call("hello")["emulator"].get("timing_model") == 2)
            c.call("set_tick_pc", pc=tick)
            Ts = free()
            reset("split")
            c.call("set_tick_pc", pc=tick)
            ths, halts = halting(Ts, ("tick",))
            T.ok("split probe blocks: armed and halting equals armed and not halting", within(ths, Ts) and halts > 0,
                 {"records": len(ths), "halts": halts})
            d = first_diff(U, Ts)
            T.metric("split_probe_blocks_first_difference_against_unarmed", d or "none in this window")
            if not own_game:
                T.ok("test program: split probe blocks time differently from the unarmed run (the 0.7.x observer effect)",
                     d is not None)
            reset("split")
            T.ok("split probe blocks, nothing armed: equals the unarmed run under whole blocks", free() == U)
            reset()
            c.call("set_tick_pc", pc=tick)
            T.ok("back to whole probe blocks: the armed tick equals the unarmed run again", free() == U)

            # ---- a PC that a path runs through still ends a block there (the test program has one)
            if "mix_tail" in labels:
                reset()
                c.call("set_tick_pc", pc=labels["mix_tail"])
                P = free()
                T.metric("fallthrough_pc_first_difference_against_unarmed", first_diff(U, P) or "none in this window")
                reset()
                c.call("set_tick_pc", pc=labels["mix_tail"])
                ph, halts = halting(P, ("tick",))
                T.ok("stop probe at a PC one path runs through: halting or not, the armed runs agree",
                     within(ph, P) and halts > 0, {"records": len(ph), "halts": halts})

            # ---- what a recording says about its timing
            reset()
            c.call("set_tick_pc", pc=tick)
            c.call("capture_start", dir="cap", contents=False, state_every=0)
            c.call("input_log", on=True, path="log.inputs")
            c.call("run", until={"vsyncs": 5}, timeout_s=60)
            c.call("input_log", on=False)
            c.call("capture_stop")
            man = json.loads((inst.root / "cap" / "run.json").read_text())
            em = man.get("emulator", {})
            want_probes = [{"cpu": "ee", "pc": f"0x{tick:08x}"}]
            T.ok("run.json: emulator.timing_model 3, probe_blocks whole, canonical_blocks; stop_probes = the tick PC",
                 em.get("timing_model") == 3 and em.get("probe_blocks") == "whole" and em.get("canonical_blocks") is True
                 and man.get("stop_probes") == want_probes, {"emulator": em, "stop_probes": man.get("stop_probes")})
            log = input_logs.read_log(inst.root / "log.inputs")
            tm = log.timing or {}
            T.ok("input log header: timing model 3, this engine, the tick PC, one stop probe",
                 tm.get("timing_model") == 3 and tm.get("tick_pc") == tick and tm.get("stop_probes") == 1
                 and tm.get("engine") == c.call("hello")["server_version"] and log.timing_model == 3, tm)
            st = input_logs.read_store_inputs(inst.root / "cap")
            T.ok("the store's input file carries the same header", (st.timing or {}).get("timing_model") == 3, st.timing)

            # ---- restore_frame selects the store's probe block shape
            reset("split")
            c.call("set_tick_pc", pc=tick)
            c.call("capture_start", dir="caps", state_every=20, regions=["ee_ram", "iop_ram"])
            for _ in range(50):
                c.call("run", until={"ticks": 1}, timeout_s=60)
            c.call("run", until={"vsyncs": 1}, timeout_s=60)
            stop = c.call("capture_stop")
            frames = (stop.get("manifest") or {}).get("frames", 0)
            man = json.loads((inst.root / "caps" / "run.json").read_text())
            T.ok("a store recorded with split probe blocks says timing_model 2", man["emulator"].get("timing_model") == 2,
                 man["emulator"])
            target = frames - 3

            def restore(label: str):
                r = c.call("jit_reset", cpu="ee", probe_blocks="whole")
                assert r["probe_blocks"] == "whole", r
                r = c.call("restore_frame", dir="caps", frame=target, timeout_s=120)
                T.ok(f"restore_frame on {label}, from whole blocks: switches to split and verifies frame {target}",
                     r.get("verified") is True and r.get("probe_blocks_changed") is True and r.get("probe_blocks") == "split"
                     and r.get("store_timing_model") == 2 and "timing_warning" not in r,
                     {k: r.get(k) for k in ("verified", "probe_blocks", "probe_blocks_changed", "store_timing_model",
                                            "timing_warning", "first_mismatch_frame")})

            restore("a store recorded with split probe blocks")
            for k in ("timing_model", "probe_blocks", "canonical_blocks"):   # as a store made before 0.8.0
                man["emulator"].pop(k, None)
            man.pop("stop_probes", None)
            (inst.root / "caps" / "run.json").write_text(json.dumps(man))
            restore("the same store without timing keys (made before 0.8.0)")
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        T.ok("no exception", False, repr(e))
    time.sleep(1.0)
    T.ok("no PCSX2 crash report", crash_reports() == crashes0, sorted(crash_reports() - crashes0))
    T.ok("read-only sources unchanged", sources_fingerprint(LaunchConfig()) == src0)
    T.ok("state file unchanged", hashlib.sha256(a.state.read_bytes()).hexdigest() == state_sha0)
    report = a.report or (a.scratch / "report-observer.json")
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps({"results": T.results, "metrics": T.metrics}, indent=1))
    print(f"{sum(r['ok'] for r in T.results)}/{len(T.results)} passed; report {report}")
    return 0 if T.passed else 1


if __name__ == "__main__":
    sys.exit(main())
