#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: MIT
"""Game test + performance measurement (the fork's test program, or the user's own disc image).

Boots the ISO cold (hidden, scratch data, fixed RTC, presentation off, unlimited
speed, software renderer) under the run lock, then measures and checks:

  * tick stepping: N consecutive `run {ticks:1}` stops land on the tick PC and the
    game's own loop counter advances by exactly 1 each time (closed-loop rate);
  * determinism / observer effects: hash logs from one checkpoint are identical
    for a free run, a tick-stepped run and a run with hundreds of probes armed;
  * frame store throughput: vsyncs/s free vs hash-only vs contents vs
    contents+fields, bytes per frame, stall percentiles, keyframe/state sizes;
  * restore_frame at random frames (verified by per-frame hashes), its time, and
    offline reconstruction time of one frame's EE RAM;
  * watch table on the tick, memwatch on the loop counter, the audio tap (at a
    point the caller names, for example an intro movie), the displayed field as PNG;
  * a second instance (parallel, other port/PINE slot/data dir) replaying the
    same state gives the same hash log; the divergence finder pinpoints a
    deliberately different input.
  * the pad across loads: restore_frame inside and after button presses verifies
    and leaves the recorded pad; state_load / checkpoint_restore restore the pad
    a fork state was saved with; the pad held before a load does not matter.

Game knowledge comes from a profile JSON (agent/docs/PROFILES.md; it must name
memory.loop_counter); the fork itself knows nothing about any game. Without
--iso and --profile the game is the fork's own test program
(agent/tests/testprog/build.py: generated into the scratch folder, no disc
needed; it ignores the pad, so the divergence check flips a bit in memory
instead of pressing a button). A BIOS and an emulator build are always needed;
without them the test prints SKIPPED and exits 0.

    python3 agent/tests/test_game.py --scratch "$TMPDIR/pcsx2-agent-test"            # the test program
    python3 agent/tests/test_game.py --iso /path/to/game.iso --profile /path/to/profile.json \\
        --scratch "$TMPDIR/pcsx2-agent-test" [--symbols symbols.txt ...] [--audio-after-vsyncs N --expect-sound]
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

from pcsx2dbg import pxfs, symbols  # noqa: E402
from pcsx2dbg.audio import AudioTap  # noqa: E402
from pcsx2dbg.launcher import DEFAULT_LOCK, LaunchConfig, Session, sources_fingerprint  # noqa: E402
from pcsx2dbg.tables import Table  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_bios import Checks, crash_reports, env_path, game_inputs, skip  # noqa: E402


def u32(c, addr):
    return c.u32(addr)


CAPTURE_OPTIONS: dict = {}      # --min-free-gb: passed to every capture_start


def capture_start(c, **kw):
    return c.call("capture_start", **{**CAPTURE_OPTIONS, **kw})


def hashlog(c, name: str, vsyncs: int, timeout=900) -> float:
    """Hash-only capture of `vsyncs` frames (no states, no contents); returns seconds."""
    capture_start(c, dir=name, contents=False, keyframe_every=600, state_every=0)
    t0 = time.perf_counter()
    c.call("run", until={"vsyncs": vsyncs}, timeout_s=timeout)
    dt = time.perf_counter() - t0
    c.call("capture_stop")
    return dt


def run_tests(c, inst, sess, cfg, prof, T: Checks, a):
    root = inst.root
    tick_pc, counter = int(prof["tick_pc"], 16), int(prof["loop_counter"], 16)
    c.wait_vm(120)
    # 0.6.0: hello names what runs; the profile is checked against it.
    h = c.call("hello")
    g = h["game"]
    # A disc has a serial and a CRC; a directly booted ELF (the test program) only a CRC.
    T.ok("hello.game: a disc runs, with a serial and a CRC (or a directly booted ELF, with a CRC)",
         g["running"] and int(g["crc"], 16) != 0
         and ((g["kind"] == "disc" and g["has_disc"] and bool(g["serial"])) or g["kind"] == "elf"),
         {k: g.get(k) for k in ("running", "kind", "has_disc", "crc")})
    chk = prof["profile"].check_game(h)
    T.ok("the profile's serial / crc match the running game (or it names neither)", chk["match"] is not False,
         {k: chk.get(k) for k in ("checked", "match")})
    T.metric("profile_checked_against_the_disc", chk["checked"])
    from pcsx2dbg.profile import Profile, ProfileMismatch
    other = Profile({"schema": "pcsx2-agent-profile/1", "tick": {"pc": tick_pc}, "serial": "SLUS-00000", "crc": 1})
    try:
        other.apply(c, symbols=False)
        T.ok("a profile for another game is refused, and its tick PC is not set", False)
    except ProfileMismatch:
        T.ok("a profile for another game is refused, and its tick PC is not set",
             c.call("state")["tick_pc"] in (0, "0x00000000"), c.call("state")["tick_pc"])
    c.call("set_tick_pc", pc=tick_pc)
    r = c.call("run", until={"ticks": 120}, timeout_s=300)
    T.ok("game reaches its main loop (tick probe)", r["stop"]["reason"] == "tick" and r["stop"]["pc"] == f"0x{tick_pc:08x}",
         r["stop"])
    T.metric("boot_vsyncs_to_tick_120", r["stop"]["vsync"])

    # ---------------------------------------------------------------- tick stepping
    n = a.step_ticks
    prev = u32(c, counter)
    bad, t0 = [], time.perf_counter()
    for i in range(n):
        s = c.call("run", until={"ticks": 1}, timeout_s=60)["stop"]
        v = u32(c, counter)
        if s["reason"] != "tick" or s["pc"] != f"0x{tick_pc:08x}" or v != prev + 1:
            bad.append((i, s["reason"], s["pc"], prev, v))
        prev = v
    dt = time.perf_counter() - t0
    T.ok(f"{n} single-tick runs: stop on the tick PC, loop counter +1 each", not bad, bad[:5])
    T.metric("closed_loop_ticks_per_s(run+u32 read)", round(n / dt, 1))
    t0 = time.perf_counter()
    for _ in range(100):
        c.call("run", until={"ticks": 1}, timeout_s=60)
    T.metric("closed_loop_ticks_per_s(run only)", round(100 / (time.perf_counter() - t0), 1))

    # ---------------------------------------------------------------- the project's symbol lists
    if a.symbols:
        res = symbols.convert(a.symbols, root / "symbols/main.sym")
        sl = c.call("symbols_load", path=res["path"], tag="main")
        T.ok("the project's symbols load (names + addresses only)", sl["count"] > 0, sl)
        rs = c.call("resolve", addr=tick_pc)
        T.ok("tick PC symbolizes", rs.get("name") is not None, rs)

    # ---------------------------------------------------------------- checkpoint C
    c.call("checkpoint_save", name="C")
    V = a.vsyncs

    def from_c():
        c.call("checkpoint_restore", name="C")

    # Free run, hash-only (reference), and speed with no capture.
    from_c()
    t0 = time.perf_counter()
    c.call("run", until={"vsyncs": V}, timeout_s=600)
    T.metric("vsyncs_per_s_free", round(V / (time.perf_counter() - t0), 1))
    from_c()
    dt = hashlog(c, "h_free", V)
    T.metric("vsyncs_per_s_hash_only", round(V / dt, 1))
    H_free = pxfs.Store(root / "h_free")
    T.ok("hash-only store complete", H_free.frames() == V, H_free.frames())

    # Same run again: determinism within the session.
    from_c()
    hashlog(c, "h_free2", V)
    d = pxfs.diverge(H_free, pxfs.Store(root / "h_free2"))
    T.ok("same checkpoint, same run: identical hash log", not d["diverged"], d)

    # Tick-stepped run.
    from_c()
    capture_start(c, dir="h_step", contents=False, keyframe_every=600, state_every=0)
    for _ in range(a.stepped):
        c.call("run", until={"ticks": 1}, timeout_s=60)
    c.call("capture_stop")
    Hs = pxfs.Store(root / "h_step")
    d = pxfs.diverge(H_free, Hs)
    T.ok(f"tick-stepped ({a.stepped} halts) equals the free run", not d["diverged"] and Hs.frames() > 10,
         {"frames": Hs.frames(), "diverge": d})

    # Probes armed (function entries = the symbols that carry a size, else the tick PC).
    funcs = []
    if a.symbols:
        funcs = [int(l.split()[0], 16) for l in (root / "symbols/main.sym").read_text().splitlines() if "," in l]
    if funcs:
        random.Random(1).shuffle(funcs)
        pcs = funcs[:a.probes]
    else:
        pcs = [tick_pc]
    from_c()
    pa = c.call("probe_add", pcs=pcs, action="count")
    T.metric("probe_arm_ms_for_%d" % len(pcs), pa["arm_ms"])
    t0 = time.perf_counter()
    hashlog(c, "h_probes", V)
    T.metric("vsyncs_per_s_with_%d_probes" % len(pcs), round(V / (time.perf_counter() - t0), 1))
    pl = c.call("probe_list", hit_only=True)
    c.call("probe_remove", all=True)
    T.ok("probes count function entries", pl["count"] > 0, pl["count"])
    T.metric("functions_hit", pl["count"])
    d = pxfs.diverge(H_free, pxfs.Store(root / "h_probes"))
    T.ok(f"{len(pcs)} inline probes armed: hash log equals the free run (no observer effect)", not d["diverged"],
         {k: d.get(k) for k in ("frame_a", "regions")} if d["diverged"] else None)

    # ---------------------------------------------------------------- frame store modes
    # observe: contents + fields, no state keyframes -> must equal the free run exactly.
    from_c()
    capture_start(c, dir="s_observe", keyframe_every=a.keyframe_every, state_every=0, fields=True)
    t0 = time.perf_counter()
    c.call("run", until={"vsyncs": V}, timeout_s=900)
    T.metric("vsyncs_per_s_observe(contents+fields, no states)", round(V / (time.perf_counter() - t0), 1))
    c.call("capture_stop")
    d = pxfs.diverge(H_free, pxfs.Store(root / "s_observe"))
    T.ok("capture without state keyframes (contents+fields) equals the free run", not d["diverged"],
         {k: d.get(k) for k in ("frame_a", "regions")} if d["diverged"] else None)
    stores = {}
    for mode, kw in (("contents", {"fields": False}), ("full", {"fields": True})):
        from_c()
        capture_start(c, dir=f"s_{mode}", keyframe_every=a.keyframe_every, state_every=a.keyframe_every, **kw)
        t0 = time.perf_counter()
        c.call("run", until={"vsyncs": V}, timeout_s=900)
        dt = time.perf_counter() - t0
        man = c.call("capture_stop")["manifest"]
        stores[mode] = pxfs.Store(root / f"s_{mode}")
        T.ok(f"capture {mode}: {V} frames, no errors", man["frames"] == V and man["error"] == "",
             {k: man.get(k) for k in ("frames", "error", "stop_reason")})
        T.metric(f"vsyncs_per_s_{mode}", round(V / dt, 1))
        T.metric(f"bytes_per_frame_{mode}", man["bytes"] // V)
        T.metric(f"stall_ms_{mode}", man["stall_ms"])
        info = stores[mode].info()
        T.metric(f"bytes_by_region_{mode}", info["bytes_by_region"])
        st = sorted((root / f"s_{mode}" / "states").glob("*.p2s"))
        T.metric(f"state_keyframe_bytes_{mode}", st[0].stat().st_size if st else None)
    S = stores["full"]
    # State keyframes clear the code caches (so loads replay exactly); that moves event
    # tests, so the recorded run may drift from a capture-free run after the first one.
    d = pxfs.diverge(H_free, S)
    T.metric("state_keyframed_capture_first_frame_differing_from_free_run", d.get("frame_a"))
    d2 = pxfs.diverge(stores["contents"], S)
    T.ok("two state-keyframed captures of the same run are identical (fields on/off)", not d2["diverged"],
         {k: d2.get(k) for k in ("frame_a", "regions")} if d2["diverged"] else None)
    ver = S.verify(frames=[0, 1, V // 3, V // 2, V - 1])
    T.ok("offline reconstruction matches stored page hashes", ver["xxhash"] is False or not ver["pages_bad"],
         {"checked": ver["pages_checked"], "bad": ver["pages_bad"][:5]})
    f = random.Random(2).randrange(V // 2, V)
    S._cache.clear()
    t0 = time.perf_counter()
    S.image("ee_ram", f)
    T.metric("pxfs_reconstruct_ee_ram_one_frame_ms(cold)", round((time.perf_counter() - t0) * 1000, 1))
    t0 = time.perf_counter()
    S.image("ee_ram", f + 1 if f + 1 < V else f)
    T.metric("pxfs_reconstruct_ee_ram_next_frame_ms(warm)", round((time.perf_counter() - t0) * 1000, 1))
    fl = S.fields()
    T.ok("one field per frame", len(fl) >= V, len(fl))
    if fl:
        w, h, rgba, meta = S.field_rgba(fl[-1]["frame"])
        pxfs.write_png(root / "game_field_last.png", w, h, rgba)
        T.ok("field has content", len(set(rgba[i:i + 4] for i in range(0, len(rgba), 4 * 97))) > 4, (w, h))
    times = []
    for fr in random.Random(3).sample(range(1, V), a.restores):
        t0 = time.perf_counter()
        rf = c.call("restore_frame", dir="s_full", frame=fr, timeout_s=300)
        times.append(round(time.perf_counter() - t0, 3))
        T.ok(f"restore_frame {fr} verified", rf["verified"] is True,
             {k: rf.get(k) for k in ("keyframe", "first_mismatch_frame", "mismatch_regions")})
    T.metric("restore_frame_seconds", times)

    # ---------------------------------------------------------------- table + memwatch on the tick
    from_c()
    c.call("table_add", name="loop", path="tables/loop.tbl", trigger="tick",
           spans=[{"name": "counter", "src": "ee", "addr": counter, "len": 4},
                  {"name": "pc", "src": "regs_ee", "addr": 0x2A4, "len": 4}])
    c.call("memwatch_add", start=counter, len=4, access="w")
    c.call("run", until={"ticks": 60}, timeout_s=120)
    ml = c.call("memwatch_log", since=0, max=200)
    c.call("memwatch_remove", all=True)
    tr = c.call("table_remove", name="loop")
    rows = Table(root / "tables/loop.tbl").rows()
    vals = [int.from_bytes(r["counter"], "little") for r in rows]
    T.ok("tick table: one row per tick, counter consecutive", len(rows) == 60 and all(
        vals[i + 1] == vals[i] + 1 for i in range(len(vals) - 1)), (len(rows), vals[:4]))
    writes = [x for x in ml["records"] if x["kind"] == "write"]
    olds = [int.from_bytes(bytes.fromhex(x["old"]), "little") for x in writes]
    news = [int.from_bytes(bytes.fromhex(x["new"]), "little") for x in writes]
    T.ok("memwatch on the loop counter: old -> new = +1 per write, writer PC logged",
         len(writes) >= 59 and all(n == o + 1 for o, n in zip(olds, news)), writes[:2])

    # A log-only memwatch on kernel RAM. The kernel reaches it through the kseg0
    # mirror (0x8000....); until 0.7.x such an access stopped the run with reason
    # "breakpoint" at a kernel PC and logged nothing.
    from_c()
    c.call("memwatch_add", start=0x00001000, len=0x1000, access="rw")
    kr = c.call("run", until={"ticks": 3}, timeout_s=120)
    kl = c.call("memwatch_log", since=0, max=5000)
    kw = c.call("memwatch_list")["memwatches"]
    c.call("memwatch_remove", all=True)
    mirrored = [x for x in kl["records"] if int(x["addr"], 16) >= 0x80000000]
    T.ok("log-only memwatch on kernel RAM: the run stops on the tick, not on a breakpoint",
         kr["stop"]["reason"] == "tick" and kr["ticks_run"] == 3, kr["stop"])
    T.ok("log-only memwatch on kernel RAM: accesses through the kernel's mirror are logged",
         len(mirrored) > 0 and kw[0]["logged"] == kw[0]["hits"] > 0,
         {"records": len(kl["records"]), "mirrored": len(mirrored), "watch": kw})

    # ---------------------------------------------------------------- audio tap + displayed field
    c.call("checkpoint_restore", name="C")
    if a.audio_after_vsyncs:
        c.call("run", until={"vsyncs": a.audio_after_vsyncs}, timeout_s=900)
    c.call("audio_tap", action="start", path="audio/tap.wav")
    c.call("run", until={"vsyncs": 300}, timeout_s=300)
    ast = c.call("audio_tap", action="stop")
    an = AudioTap(root / "audio/tap.wav").analyse()
    # 48 kHz: 800.8 samples per field at 59.94 Hz (NTSC), 960 at 50 Hz (PAL).
    T.ok("audio tap: 800.8 (NTSC) or 960 (PAL) samples per field" + (" and not silent" if a.expect_sound else ""),
         any(abs(ast["samples"] - (ast["vsync_marks"] - 1) * k) < 3 for k in (800.8, 960.0))
         and (an["peak"] > 0 or not a.expect_sound),
         {"samples": ast["samples"], "peak": an["peak"], "silent_vsyncs": an["silent_vsyncs"]})
    T.metric("tap_audio", {k: an[k] for k in ("peak", "silent_vsyncs", "onsets_vsync")})
    gf = c.call("gs_field", path="tap_field.png")
    T.ok("gs_field", gf["width"] > 0, {k: gf[k] for k in ("width", "height", "psm")})

    # ---------------------------------------------------------------- parallel instance
    # The second instance boots straight into the state (-statefile): a game state
    # loaded into a VM halted in the BIOS replays differently (state_load warns).
    c.call("checkpoint_restore", name="C")
    c.call("state_save", path="C.p2s")
    import dataclasses
    inst_b = sess.launch("b", dataclasses.replace(cfg, statefile=root / "C.p2s"))
    cb = inst_b.client()
    cb.wait_vm(120)
    T.ok("second instance: own port and PINE slot", inst_b.port != inst.port and inst_b.pine_slot != inst.pine_slot,
         (inst.port, inst_b.port, inst.pine_slot, inst_b.pine_slot))
    cb.call("halt")
    # The same stop probes in runs that are compared (DETERMINISM.md): the tick PC is
    # compiled as a block of its own, so arming it moves the EE cycle rounding of the
    # block that starts there (1 cycle per pass on the test program).
    cb.call("set_tick_pc", pc=tick_pc)
    lb = cb.call("state_load", path=str(root / "C.p2s"))  # reading another instance's root is allowed
    T.ok("state_load into a VM that booted the game: no warning", "warning" not in lb, lb.get("warning"))
    c.call("state_load", path=str(root / "C.p2s"))
    capture_start(cb, dir="h_par", contents=False, keyframe_every=600, state_every=0)
    capture_start(c, dir="h_par", contents=False, keyframe_every=600, state_every=0)
    # Run both at once.
    import threading
    th = threading.Thread(target=lambda: cb.call("run", until={"vsyncs": 300}, timeout_s=600))
    th.start()
    c.call("run", until={"vsyncs": 300}, timeout_s=600)
    th.join()
    c.call("capture_stop")
    cb.call("capture_stop")
    d = pxfs.diverge(pxfs.Store(root / "h_par"), pxfs.Store(inst_b.root / "h_par"))
    T.ok("two parallel instances, same state file: identical hash logs (300 frames)", not d["diverged"],
         {k: d.get(k) for k in ("frame_a", "regions")} if d["diverged"] else None)
    sess.shutdown("b")

    # ---------------------------------------------------------------- divergence finder
    c.call("state_load", path=str(root / "C.p2s"))
    capture_start(c, dir="h_in_a", contents=True, keyframe_every=600, state_every=0)
    c.call("run", until={"vsyncs": 120}, timeout_s=300)
    c.call("capture_stop")
    c.call("state_load", path=str(root / "C.p2s"))
    if prof["reads_pad"]:
        c.call("input_timeline", entries=[[0, 0], [30, a.diverge_buttons], [32, 0]], hold_last=False)  # a press at +30
        capture_start(c, dir="h_in_b", contents=True, keyframe_every=600, state_every=0)
        c.call("run", until={"vsyncs": 120}, timeout_s=300)
        what = "a different input"
    else:
        # The game ignores the pad (the test program): the deliberate difference is one
        # flipped bit in the profile's rng word, written while paused after 30 frames.
        capture_start(c, dir="h_in_b", contents=True, keyframe_every=600, state_every=0)
        c.call("run", until={"vsyncs": 30}, timeout_s=300)
        word = u32(c, prof["poke"]) ^ 0x10
        c.call("mem_write", space="ee", addr=prof["poke"], hex=word.to_bytes(4, "little").hex())
        c.call("run", until={"vsyncs": 90}, timeout_s=300)
        what = "a memory write"
    c.call("capture_stop")
    d = pxfs.diverge(pxfs.Store(root / "h_in_a"), pxfs.Store(root / "h_in_b"))
    T.ok(f"divergence finder: {what} diverges at or after its frame, down to bytes",
         d["diverged"] and d["frame_a"] >= 30 and any(r.get("bytes") for r in d["regions"]),
         {k: d.get(k) for k in ("frame_a",)} | {"regions": [(r["region"], r["n_pages"]) for r in d.get("regions", [])]})
    T.metric("input_divergence_first_frame", d.get("frame_a"))

    pad_across_loads(c, root, T)


UP, DOWN, CROSS = 0x0010, 0x0040, 0x4000


def pad_now(c) -> int:
    return int(c.call("input_status", port=0)["pad"]["buttons"], 16)


def pad_across_loads(c, root, T: Checks):
    """The pad is not part of an upstream save state. Regression checks for the
    fork's handling: restore_frame sets the keyframe's recorded input, and states
    / checkpoints saved by the fork restore the pad they were saved with."""
    # restore_frame across presses: the reviewer's sequence (DOWN at +20..25, UP at
    # +50..54, a state keyframe every 30 frames; restore inside the UP press, then
    # from a later keyframe).
    c.call("state_load", path=str(root / "C.p2s"))
    c.call("input_timeline", entries=[[0, 0], [20, DOWN], [26, 0], [50, UP], [55, 0]], hold_last=False)
    capture_start(c, dir="s_press", keyframe_every=30, state_every=30)
    c.call("run", until={"vsyncs": 150}, timeout_s=300)
    c.call("capture_stop")
    seq = []
    for fr in (53, 89, 89, 23, 60, 52, 119, 30, 100):
        rf = c.call("restore_frame", dir="s_press", frame=fr, timeout_s=300)
        seq.append((fr, rf["keyframe"], rf["verified"], rf.get("first_mismatch_frame"), pad_now(c)))
    rec = {r["frame"]: r["buttons"] for r in pxfs.Store(root / "s_press").inputs()}
    want_pad = {fr: rec.get(fr) for fr in (53, 89, 23, 60, 52, 119, 30, 100)}
    T.ok("the recorded inputs hold the presses (DOWN at 20..25, UP at 50..54)",
         [rec.get(f) for f in (19, 20, 25, 26, 49, 50, 54, 55)] == [0, DOWN, DOWN, 0, 0, UP, UP, 0],
         [rec.get(f) for f in (19, 20, 25, 26, 49, 50, 54, 55)])
    T.ok("restore_frame inside and after button presses: every restore verified",
         all(x[2] is True for x in seq), seq)
    T.ok("restore_frame leaves the pad as recorded at the restored frame",
         all(x[4] == want_pad[x[0]] for x in seq), seq)

    # state_load / checkpoint_restore: a state saved during a press restores it.
    c.call("state_load", path=str(root / "C.p2s"))
    c.call("input_timeline", entries=[[0, UP]], hold_last=True)
    c.call("run", until={"vsyncs": 10}, timeout_s=60)
    c.call("state_save", path="P_up.p2s")
    c.call("checkpoint_save", name="P_up")
    c.call("input_timeline", mode="clear")
    c.call("run", until={"vsyncs": 3}, timeout_s=60)
    before = pad_now(c)
    c.call("state_load", path=str(root / "P_up.p2s"))
    after_state = pad_now(c)
    c.call("run", until={"vsyncs": 2}, timeout_s=60)
    c.call("checkpoint_restore", name="P_up")
    after_cp = pad_now(c)
    T.ok("state_load / checkpoint_restore restore the pad saved with the state",
         before == 0 and after_state == UP and after_cp == UP,
         {"before": hex(before), "state_load": hex(after_state), "checkpoint_restore": hex(after_cp)})

    # Same input after the load, different pad before it: identical hash logs.
    logs = []
    for i, pre in enumerate((0, CROSS)):
        c.call("input_timeline", entries=[[0, pre]], hold_last=True)
        c.call("run", until={"vsyncs": 3}, timeout_s=60)
        c.call("state_load", path=str(root / "P_up.p2s"))
        c.call("input_timeline", entries=[[0, UP], [5, 0]], hold_last=False)
        capture_start(c, dir=f"h_pre{i}", contents=True, keyframe_every=600, state_every=0)
        c.call("run", until={"vsyncs": 60}, timeout_s=120)
        c.call("capture_stop")
        logs.append(pxfs.Store(root / f"h_pre{i}"))
    d = pxfs.diverge(logs[0], logs[1])
    T.ok("same input after a state load, different pad before it: identical runs", not d["diverged"],
         {k: d.get(k) for k in ("frame_a", "regions")} if d["diverged"] else None)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--iso", type=Path, default=env_path("PCSX2_AGENT_ISO"), help="your own disc image (or PCSX2_AGENT_ISO)")
    ap.add_argument("--scratch", type=Path, required=True)
    ap.add_argument("--profile", type=Path, default=env_path("PCSX2_AGENT_PROFILE"),
                    help="the game's profile JSON (or PCSX2_AGENT_PROFILE); see agent/docs/PROFILES.md")
    ap.add_argument("--symbols", type=Path, nargs="*", default=[],
                    help="the project's symbol lists (.sym, .csv, 'name = 0xADDR;'): function entries for probes")
    ap.add_argument("--lock", type=Path, default=DEFAULT_LOCK)
    ap.add_argument("--vsyncs", type=int, default=600)
    ap.add_argument("--step-ticks", type=int, default=200)
    ap.add_argument("--stepped", type=int, default=240)
    ap.add_argument("--probes", type=int, default=500)
    ap.add_argument("--restores", type=int, default=5)
    ap.add_argument("--keyframe-every", type=int, default=60)
    ap.add_argument("--audio-after-vsyncs", type=int, default=0,
                    help="vsyncs to run from the checkpoint before the audio tap starts (reach a point with sound)")
    ap.add_argument("--expect-sound", action="store_true", help="fail when the tapped audio is silent")
    ap.add_argument("--diverge-buttons", type=lambda x: int(x, 0), default=0x0008,
                    help="libpad mask of a press that changes this game's state at the checkpoint (default START)")
    ap.add_argument("--renderer", type=int, default=13)
    ap.add_argument("--min-free-gb", type=float,
                    help="free disk space a capture insists on (the engine's default is 20 GiB; the test "
                         "program's captures need well under 1 GiB)")
    a = ap.parse_args()
    if a.min_free_gb is not None:
        CAPTURE_OPTIONS["min_free_gb"] = a.min_free_gb
    prof, why = game_inputs(a)
    if why:
        return skip(why)
    cfg = LaunchConfig(iso=a.iso, lease_s=1800, rtc="2026-01-01 00:00:00", unlimited=True, renderer=a.renderer)
    before = sources_fingerprint(cfg)
    crashes_before = crash_reports()
    T = Checks()
    report = {"started": time.strftime("%Y-%m-%dT%H:%M:%S"), "args": {k: str(v) for k, v in vars(a).items()}}
    a.scratch.mkdir(parents=True, exist_ok=True)
    sess = Session(scratch_base=a.scratch, lock=a.lock)
    try:
        sess.open()
        inst = sess.launch("a", cfg)
        report["listen_s"] = round(inst.listen_s, 2)
        run_tests(inst.client(), inst, sess, cfg, prof, T, a)
    except Exception as e:  # noqa: BLE001
        T.ok("no exception", False, f"{type(e).__name__}: {e}\n{traceback.format_exc()}")
    finally:
        report["shutdown"] = sess.close()
    T.ok("read-only sources unchanged", before == sources_fingerprint(cfg))
    T.ok("no emulator left running", all(not x.get("alive_after") for x in report["shutdown"]), report["shutdown"])
    # After thousands of tick stops (each a pause and a resume) the shutdown command
    # used to wait behind the host's UI backlog until the launcher killed it at 20 s.
    T.ok("shutdown command ends every instance within 5 s",
         all(x.get("clean_exit") and x.get("exit_s", 99) < 5 for x in report["shutdown"]), report["shutdown"])
    time.sleep(3)
    new_crashes = sorted(crash_reports() - crashes_before)
    T.ok("no emulator crash report", not new_crashes, new_crashes)
    report.update(results=T.results, metrics=T.metrics, passed=T.passed,
                  checks=f"{sum(r['ok'] for r in T.results)}/{len(T.results)}")
    out = sess.keep_path("report-game.json")
    out.write_text(json.dumps(report, indent=1, default=str))
    print(f"{report['checks']} checks passed; report: {out}")
    return 0 if T.passed else 1


if __name__ == "__main__":
    sys.exit(main())
