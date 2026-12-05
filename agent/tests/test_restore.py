#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: MIT
"""Restore-then-run equals the straight run (0.4.0, canonical block shapes).

A search restores a checkpoint, tries candidate inputs and keeps the best; the take
then plays the chosen inputs straight through with no restore. Before 0.4.0 the
two disagreed: every save, load, checkpoint and jit_reset clears the code caches,
and upstream ends a new block early wherever the next PC already has compiled
code, so the block shapes (and with them the per-block cycle rounding, the
event-test points and the idle-loop fast-forward) depended on the cache's
history. Measured on one game with 0.3.0: `checkpoint_save` (or a bare
`jit_reset` of the EE) at tick 100 moved ee_cycle by 1 at tick 105 and the IOP
then drifted, so a script replayed after a restore no longer matched the same
script run straight.

This test launches fresh hidden instances from one fork state (StartPaused,
aligned to the tick PC as a tick-stepping driver does) and plays one pad script with
`step_ticks {hash:true}`:

  * straight: one instance, the script for --ticks ticks, nothing else;
  * per position t (--positions; one where the pad is held across t, one where it
    changes at t): run to t, then one of
      - checkpoint: `checkpoint_save`, --detour ticks of a different pad,
        `checkpoint_restore`;
      - file: `state_save` to the root, --detour ticks, `state_load`;
      - jit: `jit_reset {cpu:all}`;
    then the script on from t;
  * the checkpoint variant again under --load-procs `yes > /dev/null` processes
    (killed by their own PIDs).

Pass: every per-tick record (stop reason, tick, ee_cycle, iop_cycle, root hash
of the default regions, ee_ram hash) after t equals the straight run's. The
`vsync` field is the session's own counter (not part of a state) and is left out.

A control on an instance launched with upstream block shapes
(PCSX2_AGENTDBG_UPSTREAM_BLOCKS=1) reports where the checkpoint variant diverges
there (a metric, not a check).

    python3 agent/tests/test_restore.py --iso /path/game.iso --profile /path/profile.json --state /path/state.p2s \\
        --elf /path/BOOT.ELF --scratch "$TMPDIR/pcsx2-agent-restore" [--held-lock PATH]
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

from pcsx2dbg.launcher import DEFAULT_LOCK, LaunchConfig, Session, sources_fingerprint  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_bios import Checks, crash_reports, env_path, game_inputs, make_state, skip  # noqa: E402
from test_step import Load, load_avg, pad_at, v1_new_connection  # noqa: E402


def detour_pad(i: int) -> tuple[int, int, int]:
    """A different pad for the discarded detour (CROSS/SQUARE, stick far right-down)."""
    return (0x4000 if i % 7 < 3 else 0x8000), 0xff, 0xff


class Inst:
    def __init__(self, sess: Session, name: str, a, prof: dict, upstream: bool = False):
        cfg = LaunchConfig(iso=a.iso, elf=a.elf, statefile=a.state, renderer=a.renderer, unlimited=True,
                           lease_s=600, ini_overrides={"UI": {"StartPaused": "true"}},
                           mtvu=None if a.mtvu == "ini" else a.mtvu == "on", upstream_blocks=upstream)
        self.inst = sess.launch(name, cfg)
        self.c = c = self.inst.client()
        c.wait_vm(120)
        self.canonical = c.call("hello")["emulator"].get("canonical_blocks")
        c.call("halt")
        v1_new_connection(self.inst.port, {"cmd": "pad_set", "clear": True})
        c.call("set_tick_pc", pc=int(prof["tick_pc"], 16))
        ee = c.call("state")["ee_cycle"]
        for _ in range(2):   # a state saved at the tick PC counts that tick at once without executing
            r = c.call("run", until={"ticks": 1}, timeout_s=60)
            if r["stop"]["ee_cycle"] != ee:
                break
        self.last = None
        self.hold_ok: list[bool] = []
        self.poke = prof.get("poke")     # a game that ignores the pad: detours also flip a bit here

    def play(self, lo: int, hi: int, padfn=pad_at) -> list:
        out = []
        for i in range(lo, hi):
            p = padfn(i)
            req = {"hash": True}
            if p != self.last:
                req["pad"] = {"buttons": p[0], "lx": p[1], "ly": p[2]}
                self.last = p
            r = self.c.call("step_ticks", timeout_s=60, **req)
            s = r["stop"]
            out.append([s["reason"], s["tick"], s["ee_cycle"], s["iop_cycle"], r["root_hash"],
                        r["hashes"]["ee_ram"]])
        return out

    def detour_play(self, t: int, m: int) -> None:
        """The discarded detour: another pad for m ticks and, for a game that does
        not read the pad, a flipped bit in its memory first, so that the detour
        really leaves the straight run's path before the restore."""
        if self.poke is not None:
            word = self.c.u32(self.poke) ^ 0x10
            self.c.call("mem_write", space="ee", addr=self.poke, hex=word.to_bytes(4, "little").hex())
        self.play(t, t + m, detour_pad)

    def detour(self, kind: str, t: int, m: int, tag: str) -> None:
        c = self.c
        if kind == "hold":
            # A client that rewinds its own pad bookkeeping with the checkpoint and so
            # does not resend the pad: the restore must bring back the v1 hold that was
            # in force at the save, not leave the detour's last pad held (0.4.0).
            before = self.last
            c.call("checkpoint_save", name=tag)
            self.detour_play(t, m)
            r = c.call("checkpoint_restore", name=tag)
            c.call("checkpoint_drop", name=tag)
            self.last = before
            h = r.get("pad_hold", {})
            self.hold_ok.append(before is None or (h.get("holding") is True and int(h["buttons"], 16) == before[0]
                                                   and (h["lx"], h["ly"]) == before[1:]))
            return
        if kind == "checkpoint":
            c.call("checkpoint_save", name=tag)
            self.detour_play(t, m)
            c.call("checkpoint_restore", name=tag)
            c.call("checkpoint_drop", name=tag)
        elif kind == "file":
            saved = c.call("state_save", path=f"{tag}.p2s")
            self.detour_play(t, m)
            c.call("state_load", path=f"{tag}.p2s", tick=saved["tick"])   # the tick counter is the session's
        elif kind == "jit":
            c.call("jit_reset", cpu="all")
        else:
            raise ValueError(kind)
        # The restored state carries the pad it was saved with; resend the script's.
        self.last = None


def first_diff(straight: list, got: list, t: int):
    for k, rec in enumerate(got):
        if rec != straight[t + k]:
            return {"tick_index": t + k, "straight": straight[t + k], "got": rec}
    return None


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
    ap.add_argument("--ticks", type=int, default=500)
    ap.add_argument("--positions", default="97,150,333", help="ticks t to detour at (the script changes the pad at 150)")
    ap.add_argument("--detour", type=int, default=40)
    ap.add_argument("--load-procs", type=int, default=10)
    ap.add_argument("--no-control", action="store_true", help="skip the upstream-blocks control instance")
    ap.add_argument("--renderer", type=int, default=13)
    ap.add_argument("--mtvu", choices=["ini", "on", "off"], default="ini")
    ap.add_argument("--report", type=Path)
    a = ap.parse_args()
    own_game = bool(a.iso or a.profile)
    prof, why = game_inputs(a)
    if not why and not own_game and not a.state:
        a.state = make_state(a, prof, "test_restore")    # the test program: make the state here
    if not why and not (a.state and a.state.is_file()):
        why = "no save state: pass --state, a state of that game saved by this fork (pcsx2_state save)"
    if why:
        return skip(why)
    positions = [int(x) for x in a.positions.split(",")]
    T = Checks()
    crashes0 = crash_reports()
    src0 = sources_fingerprint(LaunchConfig())
    state_sha0 = hashlib.sha256(a.state.read_bytes()).hexdigest()
    load = None
    try:
        lock = None if a.held_lock else a.lock
        with Session(scratch_base=a.scratch, lock=lock, held_lock=a.held_lock, label="test_restore") as sess:
            t0 = time.perf_counter()
            s = Inst(sess, "straight", a, prof)
            T.ok("hello reports canonical_blocks true", s.canonical is True, s.canonical)
            straight = s.play(0, a.ticks)
            sess.shutdown("straight")
            T.metric("straight_seconds", round(time.perf_counter() - t0, 1))
            T.ok("every straight tick stopped on the tick and executed",
                 all(r[0] == "tick" for r in straight)
                 and all(straight[i][2] != straight[i - 1][2] for i in range(1, len(straight))))

            def variant(name: str, kinds: list[str], upstream: bool = False, under_load: bool = False,
                        ref: list | None = None):
                nonlocal load
                base = straight if ref is None else ref
                r = Inst(sess, name, a, prof, upstream=upstream)
                diffs = {}
                pos = 0
                la = None
                try:
                    if under_load:
                        load = Load(a.load_procs)
                        time.sleep(1.0)
                        la = load_avg()
                    # one instance, positions in ascending order: the detours pile up
                    # (each is a cache clear and, for checkpoint/file, a load).
                    for t, kind in zip(positions, kinds):
                        got = r.play(pos, t)
                        d = first_diff(base, got, pos)
                        if d:
                            diffs[f"before {kind}@{t}"] = d
                            break
                        r.detour(kind, t, a.detour, f"c{t}")
                        pos = t
                    else:
                        got = r.play(pos, a.ticks)
                        d = first_diff(base, got, pos)
                        if d:
                            diffs[f"after {kinds[-1]}@{pos}"] = d
                finally:
                    if load is not None:
                        load.stop()
                        load = None
                hold_ok = r.hold_ok
                sess.shutdown(name)
                return diffs, la, hold_ok

            n = len(positions)
            for kind in ("checkpoint", "file", "jit"):
                diffs, _, _ = variant(f"v-{kind}", [kind] * n)
                T.ok(f"{kind} detours at {a.positions}: every later tick equals the straight run", not diffs, diffs)
            diffs, _, hold_ok = variant("v-hold", ["hold"] * n)
            T.ok("checkpoint_restore brings back the pad hold of the save (reply pad_hold)",
                 len(hold_ok) == n and all(hold_ok), hold_ok)
            T.ok(f"checkpoint detours without resending the pad at {a.positions}: every later tick equals the "
                 "straight run", not diffs, diffs)
            mixed = (["checkpoint", "file", "jit"] * n)[:n]
            diffs, la, _ = variant("v-load", mixed, under_load=True)
            T.ok(f"mixed detours {mixed} under {a.load_procs} `yes` processes equal the straight run",
                 not diffs, {"diffs": diffs, "loadavg": la})
            T.metric("loadavg_under_load", la)
            if not a.no_control:
                # upstream block shapes time differently from the start, so the control
                # compares against its own straight run
                u = Inst(sess, "control-straight", a, prof, upstream=True)
                ustraight = u.play(0, a.ticks)
                sess.shutdown("control-straight")
                diffs, _, _ = variant("control-upstream", ["checkpoint"] * n, upstream=True, ref=ustraight)
                T.metric("control_upstream_blocks_first_difference", diffs or "none in this window")
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        T.ok("no exception", False, repr(e))
    finally:
        if load is not None:
            load.stop()
    time.sleep(1.0)
    T.ok("no PCSX2 crash report", crash_reports() == crashes0, sorted(crash_reports() - crashes0))
    T.ok("read-only sources unchanged", sources_fingerprint(LaunchConfig()) == src0)
    T.ok("state file unchanged", hashlib.sha256(a.state.read_bytes()).hexdigest() == state_sha0)
    report = a.report or (a.scratch / "report-restore.json")
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps({"results": T.results, "metrics": T.metrics}, indent=1))
    print(f"{sum(r['ok'] for r in T.results)}/{len(T.results)} passed; report {report}")
    return 0 if T.passed else 1


if __name__ == "__main__":
    sys.exit(main())
