#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: MIT
"""step_ticks exactness and speed on a game: the fork's own test program when no
--iso / --profile is given (agent/tests/testprog/build.py; the state is then made
here), else the user's disc image and a game state saved by this fork.

Each run launches a fresh hidden instance from the same state (StartPaused,
software renderer, unlimited), aligns to the tick PC exactly like a tick-stepping
driver, then plays one scripted pad sequence for --ticks ticks and records, per
tick: tick, vsync, ee_cycle, iop_cycle, the default regions' root hash and the
ee_ram hash.

  * legacy runs: v1 pad_set on a NEW TCP connection (only when the pad changes,
    sent while paused) + `run {until:{ticks:1}}` + `hash_regions`;
  * step runs: one `step_ticks {pad (on change), hash:true, reads}` per tick.

Pass: every run's per-tick record list is identical (step runs idle and under
artificial load: --load-procs `yes > /dev/null` processes, killed by PID).

Speed (no hashing): today's driver pattern (pad_set on a new connection, a PINE
read of the loop counter, run ticks:1, another counter read, two PINE sampler
reads) against one step_ticks with the pad and three reads, and a bare
`run {ticks:1}` loop (the ceiling).

    python3 agent/tests/test_step.py --iso /path/game.iso --profile /path/profile.json --state /path/state.p2s \\
        --elf /path/BOOT.ELF --scratch "$TMPDIR/pcsx2-agent-step" [--held-lock PATH]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import socket
import struct
import subprocess
import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

from pcsx2dbg.launcher import DEFAULT_LOCK, LaunchConfig, Session, sources_fingerprint  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_bios import Checks, crash_reports, env_path, game_inputs, make_state, skip  # noqa: E402


def pad_at(i: int) -> tuple[int, int, int]:
    """The scripted pad (buttons, lx, ly) for tick i: sticks, held and tapped buttons
    (no START/SELECT, so no menu opens)."""
    if i < 30:
        return 0, 0x7f, 0x7f
    if i < 150:
        return 0, 0x7f, 0x00                      # forward
    if i < 210:
        return 0, 0xff, 0x00                      # forward-right
    if i < 270:
        return (0x4000 if i % 20 < 3 else 0), 0x7f, 0x00   # CROSS taps while moving
    if i < 330:
        return 0, 0x00, 0x7f                      # left
    if i < 390:
        return 0x8000, 0x7f, 0x7f                 # SQUARE held
    if i < 450:
        return (0x2000 if i % 15 < 2 else 0), 0x7f, 0x7f   # CIRCLE taps
    return 0, 0x40, 0xff                          # back-left


class Pine:
    """Minimal PINE client: 32-bit and 64-bit reads (opcodes 2, 3)."""

    def __init__(self, path: Path, timeout: float = 60.0):
        self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.s.settimeout(timeout)
        self.s.connect(str(path))

    def _recv(self, n: int) -> bytes:
        b = b""
        while len(b) < n:
            v = self.s.recv(n - len(b))
            if not v:
                raise EOFError("PINE closed")
            b += v
        return b

    def read(self, op: int, addr: int) -> bytes:
        body = bytes([op]) + struct.pack("<I", addr)
        self.s.sendall(struct.pack("<I", len(body) + 4) + body)
        n = struct.unpack("<I", self._recv(4))[0]
        data = self._recv(n - 4)
        if data[0]:
            raise RuntimeError("PINE error")
        return data[1:]

    def u32(self, addr: int) -> int:
        return struct.unpack("<I", self.read(2, addr))[0]

    def close(self):
        self.s.close()


def v1_new_connection(port: int, cmd: dict) -> dict:
    """A plain v1 call: one new TCP connection per request."""
    with socket.create_connection(("127.0.0.1", port), timeout=30) as s:
        s.sendall((json.dumps(cmd) + "\n").encode())
        data = b""
        while b"\n" not in data:
            chunk = s.recv(65536)
            if not chunk:
                raise EOFError("closed")
            data += chunk
    r = json.loads(data.split(b"\n")[0])
    if not r.get("ok"):
        raise RuntimeError(r)
    return r


class Run:
    """One fresh instance from the state, aligned to the tick PC."""

    def __init__(self, sess: Session, name: str, a, prof: dict):
        self.cfg = LaunchConfig(iso=a.iso, elf=a.elf, statefile=a.state, renderer=a.renderer, unlimited=True,
                                lease_s=600, ini_overrides={"UI": {"StartPaused": "true"}},
                                mtvu=None if a.mtvu == "ini" else a.mtvu == "on")
        self.inst = sess.launch(name, self.cfg)
        self.c = c = self.inst.client()
        c.wait_vm(120)
        c.call("halt")
        v1_new_connection(self.inst.port, {"cmd": "pad_set", "clear": True})
        c.call("set_tick_pc", pc=int(prof["tick_pc"], 16))
        ee = c.call("state")["ee_cycle"]
        for _ in range(2):   # a state saved at the tick PC counts that tick at once without executing
            r = c.call("run", until={"ticks": 1}, timeout_s=60)
            if r["stop"]["ee_cycle"] != ee:
                break
        self.sess, self.name = sess, name


def record_legacy(run: Run, ticks: int) -> list:
    c, port, out, last = run.c, run.inst.port, [], None
    for i in range(ticks):
        p = pad_at(i)
        if p != last:
            st = c.call("state")
            assert st["paused"], st
            v1_new_connection(port, {"cmd": "pad_set", "buttons": p[0], "lx": p[1], "ly": p[2]})
            last = p
        r = c.call("run", until={"ticks": 1}, timeout_s=60)
        s = r["stop"]
        h = c.call("hash_regions")
        out.append([s["reason"], s["tick"], s["vsync"], s["ee_cycle"], s["iop_cycle"], h["root_hash"],
                    h["regions"]["ee_ram"]])
    return out


def record_step(run: Run, ticks: int, prof: dict) -> list:
    c, out, last = run.c, [], None
    counter = int(prof["loop_counter"], 16)
    for i in range(ticks):
        p = pad_at(i)
        req = {"hash": True, "reads": [[counter, 4]], "read_format": "base64"}
        if p != last:
            req["pad"] = {"buttons": p[0], "lx": p[1], "ly": p[2]}
            last = p
        r = c.call("step_ticks", timeout_s=60, **req)
        s = r["stop"]
        assert r["paused"], r
        out.append([s["reason"], s["tick"], s["vsync"], s["ee_cycle"], s["iop_cycle"], r["root_hash"],
                    r["hashes"]["ee_ram"]])
    return out


def speed_today(run: Run, ticks: int, prof: dict, pine: Pine, samplers: list[int]) -> float:
    c, port = run.c, run.inst.port
    counter = int(prof["loop_counter"], 16)
    t0 = time.perf_counter()
    for i in range(ticks):
        p = pad_at(i)
        v1_new_connection(port, {"cmd": "pad_set", "buttons": p[0], "lx": p[1], "ly": p[2]})
        pine.u32(counter)
        c.call("run", until={"ticks": 1}, timeout_s=60)
        pine.u32(counter)
        for a in samplers:
            pine.u32(a)
    return ticks / (time.perf_counter() - t0)


def speed_step(run: Run, ticks: int, prof: dict, samplers: list[int]) -> float:
    c = run.c
    counter = int(prof["loop_counter"], 16)
    reads = [[counter, 4]] + [[a, 4] for a in samplers]
    t0 = time.perf_counter()
    for i in range(ticks):
        p = pad_at(i)
        c.call("step_ticks", pad={"buttons": p[0], "lx": p[1], "ly": p[2]}, reads=reads, read_format="base64",
               timeout_s=60)
    return ticks / (time.perf_counter() - t0)


def speed_bare(run: Run, ticks: int) -> float:
    c = run.c
    t0 = time.perf_counter()
    for _ in range(ticks):
        c.call("run", until={"ticks": 1}, timeout_s=60)
    return ticks / (time.perf_counter() - t0)


class Load:
    """n `yes > /dev/null` processes; stopped by their own PIDs only."""

    def __init__(self, n: int):
        self.procs = [subprocess.Popen(["yes"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                      for _ in range(n)]
        self.pids = [p.pid for p in self.procs]

    def stop(self):
        for p in self.procs:
            if p.poll() is None:
                p.kill()
        for p in self.procs:
            p.wait(10)


def load_avg() -> str:
    return subprocess.run(["sysctl", "-n", "vm.loadavg"], capture_output=True, text=True).stdout.strip()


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
    ap.add_argument("--ticks", type=int, default=600)
    ap.add_argument("--idle-runs", type=int, default=3)
    ap.add_argument("--load-runs", type=int, default=3)
    ap.add_argument("--load-procs", type=int, default=10)
    ap.add_argument("--legacy-runs", type=int, default=2, help="pad_set + run runs (first idle, then under load)")
    ap.add_argument("--speed-ticks", type=int, default=600)
    ap.add_argument("--renderer", type=int, default=13)
    ap.add_argument("--mtvu", choices=["ini", "on", "off"], default="ini")
    ap.add_argument("--report", type=Path)
    a = ap.parse_args()
    own_game = bool(a.iso or a.profile)
    prof, why = game_inputs(a)
    if not why and not own_game and not a.state:
        a.state = make_state(a, prof, "test_step")       # the test program: make the state here
    if not why and not (a.state and a.state.is_file()):
        why = "no save state: pass --state, a state of that game saved by this fork (pcsx2_state save)"
    if why:
        return skip(why)
    T = Checks()
    crashes0 = crash_reports()
    src0 = sources_fingerprint(LaunchConfig())
    state_sha0 = hashlib.sha256(a.state.read_bytes()).hexdigest()
    runs: dict[str, dict] = {}
    load = None
    try:
        lock = None if a.held_lock else a.lock
        with Session(scratch_base=a.scratch, lock=lock, held_lock=a.held_lock, label="test_step") as sess:
            k = 0

            def one(kind: str, under_load: bool):
                nonlocal k, load
                k += 1
                name = f"r{k}"
                run = Run(sess, name, a, prof)
                if under_load:
                    load = Load(a.load_procs)
                    time.sleep(1.0)
                la = load_avg()
                t0 = time.perf_counter()
                try:
                    rec = record_legacy(run, a.ticks) if kind == "legacy" else record_step(run, a.ticks, prof)
                finally:
                    if load is not None:
                        load.stop()
                        load = None
                dt = time.perf_counter() - t0
                digest = hashlib.sha256(json.dumps(rec).encode()).hexdigest()
                runs[f"{name}-{kind}-{'load' if under_load else 'idle'}"] = {
                    "kind": kind, "load": under_load, "loadavg_at_start": la, "ticks": len(rec),
                    "seconds": round(dt, 3), "digest": digest, "first": rec[0], "last": rec[-1],
                    "executed_every_tick": all(rec[i][3] != rec[i - 1][3] for i in range(1, len(rec))),
                    "records": rec}
                print(f"  {name} {kind} load={under_load} {len(rec)} ticks {dt:.1f} s digest {digest[:16]} "
                      f"(loadavg {la})", flush=True)
                sess.shutdown(name)

            for _ in range(a.idle_runs):
                one("step", False)
            for _ in range(a.load_runs):
                one("step", True)
            for j in range(a.legacy_runs):
                one("legacy", j % 2 == 1)

            digests = {n: r["digest"] for n, r in runs.items()}
            step_d = [r["digest"] for r in runs.values() if r["kind"] == "step"]
            leg_d = [r["digest"] for r in runs.values() if r["kind"] == "legacy"]
            T.ok(f"{len(step_d)} step_ticks runs byte-identical (idle and under load)", len(set(step_d)) == 1, digests)
            T.ok("pad_set + run (legacy) runs equal the step_ticks runs", set(leg_d) <= set(step_d), digests)
            first = next(iter(runs.values()))
            T.ok("every tick executed (ee_cycle advanced) and stopped on the tick",
                 first["executed_every_tick"] and all(x[0] == "tick" for x in first["records"]))
            vary = len({x[6] for x in first["records"]})
            T.ok("the pad script changes the game (distinct ee_ram hashes)" if prof["reads_pad"] else
                 "the game's memory changes from tick to tick (distinct ee_ram hashes; this game ignores the pad)",
                 vary > a.ticks // 2, vary)
            if len(set(step_d)) != 1 or not set(leg_d) <= set(step_d):
                recs = [r["records"] for r in runs.values()]
                for i in range(a.ticks):
                    col = {json.dumps(r[i]) for r in recs}
                    if len(col) > 1:
                        T.metric("first_differing_tick", {"index": i, "values": sorted(col)})
                        break

            # ---------------------------------------------------------- speed
            # Two extra u32 reads per tick, as a driver that samples game state does: the
            # profile's other named EE memory, else the words after the loop counter.
            P = prof["profile"]
            samplers = [m["addr"] for n, m in P.memory.items() if n != "loop_counter" and m["space"] == "ee"][:2]
            while len(samplers) < 2:
                samplers.append(P.addr("loop_counter") + 4 * (len(samplers) + 1))
            # One instance, the two patterns in alternating chunks: a change in host
            # load during the measurement then hits both alike (on a game whose
            # ticks are cheap, such as the test program, two separate instances
            # measured the machine's load rather than the patterns).
            run = Run(sess, "speed1", a, prof)
            pine = Pine(run.inst.pine_socket)
            rounds, chunk = 6, max(1, a.speed_ticks // 6)
            t_today = t_step = 0.0
            for _ in range(rounds):
                t_today += chunk / speed_today(run, chunk, prof, pine, samplers)
                t_step += chunk / speed_step(run, chunk, prof, samplers)
            pine.close()
            today, step = rounds * chunk / t_today, rounds * chunk / t_step
            bare = speed_bare(run, a.speed_ticks)
            sess.shutdown("speed1")
            T.metric("ticks_per_s_today_pattern", round(today, 1))
            T.metric("ticks_per_s_step_ticks", round(step, 1))
            T.metric("ticks_per_s_bare_run", round(bare, 1))
            T.ok("step_ticks is faster than today's pattern", step > today, (today, step))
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
    report = a.report or (a.scratch / "report-step.json")
    report.parent.mkdir(parents=True, exist_ok=True)
    summary = {n: {k: v for k, v in r.items() if k != "records"} for n, r in runs.items()}
    report.write_text(json.dumps({"results": T.results, "metrics": T.metrics, "runs": summary}, indent=1))
    print(f"{sum(r['ok'] for r in T.results)}/{len(T.results)} passed; report {report}")
    return 0 if T.passed else 1


if __name__ == "__main__":
    sys.exit(main())
