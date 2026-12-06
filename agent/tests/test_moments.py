#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: MIT
"""Saves and restores at awkward moments, input replay with sticks and two pad
slots, long horizons, and states that cross processes.

The ledger is agent/docs/EXACTNESS.md.  test_exactness.py measures every
feature from one gameplay state over a short window; this test follows a whole
scripted run from power-on and asks what that one cannot:

  * does a state saved in the middle of a disc read, while the IPU decodes a
    movie, while a memory card is being addressed or while voices sound carry
    everything the machine needs (save, run N vsyncs, restore, run the same N:
    every vsync's cycle counts and all-region hashes, and the whole end state
    entry by entry, against the run that was never interrupted);
  * does a state saved by one emulator process continue identically in a
    fresh one, for thousands of vsyncs;
  * does an input recording with analog sticks and two pad slots replay from
    a state when an input lands on the first vsync after the load.

Four kinds of process, all from the same boot configuration and inputs:

  A  the scan: power-on to the end of the script, stopping at every vsync,
     with the input log on and `activity` asked at every stop.  Its records
     are the uninterrupted run U; its activity picks the moments.
  B  the reference: the same run with no `activity` and no input log, saving a
     state at every moment (at the vsync and at the first tick stop after it)
     and the end state N vsyncs after each.  B's records must equal A's: the
     saves, `activity` and the log changed nothing, and a cold boot repeats.
  C  restores inside one process: a free run to each moment, a save there (the
     same state B saved, entry by entry), then N vsyncs three times: straight
     on, after `state_load`, after `checkpoint_restore`.
  D  a fresh process per moment, booted from B's state file (the tick-stop one
     when there is one), driven by the slice of A's input log: N vsyncs, and
     for the earliest moment every vsync to the end of the script.

Controls that must fail: the inputs re-armed one vsync late after a load, one
stick value of the second pad changed on the vsync of the load, one flipped
bit after a load.

    python3 agent/tests/test_moments.py --scratch "$TMPDIR/pcsx2-agent-moments"     # the BIOS, two controllers
    python3 agent/tests/test_moments.py --scratch ... --iso G.iso --profile P.json --script steps.json

`--script`: the steps that play your game from power-on, as test_regen.py takes
them ({"pads": {slot: entries}}, {"run": {"vsyncs" | "ticks": N}}; state and
take steps are ignored, and a ticks step runs as that many vsyncs).  A second
controller with stick movement is added when the script drives one slot only.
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

from pcsx2dbg import inputs as input_logs  # noqa: E402
from pcsx2dbg import recording as R  # noqa: E402
from pcsx2dbg.client import AgentDebugError, version_tuple  # noqa: E402
from pcsx2dbg.launcher import DEFAULT_LOCK, LaunchConfig, Session, sources_fingerprint  # noqa: E402
from pcsx2dbg.profile import Profile  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_bios import Checks, crash_reports, emulator_missing, env_path, skip  # noqa: E402
from test_exactness import ALL_REGIONS, EndState, first_diff  # noqa: E402

NEUTRAL = [0, 0x7F, 0x7F, 0x7F, 0x7F]
CROSS, TRIANGLE, DOWN, UP, RIGHT, L3, R3 = 0x4000, 0x1000, 0x40, 0x10, 0x20, 0x0002, 0x0004
KINDS = ("disc", "ipu", "card", "sound", "busiest", "input")


def bios_script() -> list[dict]:
    """The BIOS with two controllers: into the browser (which addresses the
    memory cards) and back, the system configuration, with stick movement."""
    n = NEUTRAL[1:]
    p0 = [[420, CROSS, *n], [426, 0, *n], [700, TRIANGLE, *n], [706, 0, *n], [900, DOWN, *n], [906, 0, *n],
          [1000, CROSS, *n], [1006, 0, *n], [1300, DOWN, 0x40, 0xC0, 0x7F, 0x7F], [1306, 0, *n],
          [1500, TRIANGLE, *n], [1506, 0, *n], [1700, UP, *n], [1706, 0, *n], [1900, CROSS, *n], [1906, 0, *n],
          [2300, TRIANGLE, 0xFF, 0x00, 0x10, 0xE0], [2306, 0, *n]]
    return [{"pads": {"0": p0}}, {"run": {"vsyncs": 2800}}]


def flatten(script: list[dict]) -> tuple[dict[int, list], int]:
    """A script as one step function per pad slot with offsets from power-on
    (offset k applies at the start of vsync k + 1), and its length in vsyncs.
    A `pads` step replaces the timeline, as input_timeline does: its slots are
    neutral until their first entry, the other slots keep their last state."""
    tracks: dict[int, list] = {}
    pos = 0
    for step in script:
        if "run" in step:
            pos += int(step["run"].get("vsyncs") or step["run"].get("ticks") or 0)
        elif "pads" in step:
            if step.get("index", "vsync") != "vsync":
                raise ValueError("this test takes vsync-indexed pads steps only")
            for slot, entries in step["pads"].items():
                tr = [e for e in tracks.get(int(slot), []) if e[0] < pos]
                ents = sorted(([pos + int(e[0]), int(e[1]), *[int(x) for x in (list(e[2:6]) + NEUTRAL[1:])[:4]]]
                               for e in entries), key=lambda e: e[0])
                if not ents or ents[0][0] > pos:
                    tr.append([pos, *NEUTRAL])
                tracks[int(slot)] = tr + ents
        elif "state" not in step and "take" not in step:
            raise ValueError(f"unknown script step {step}")
    return tracks, pos


def second_pad(total: int, seed: int) -> list:
    """Stick movement and stick clicks for a second controller: analog values
    on every axis, changing every 23 to 97 vsyncs."""
    rnd = random.Random(seed)
    out, at = [], 5
    while at < total:
        out.append([at, rnd.choice((0, 0, L3, R3, L3 | R3)), *[rnd.randrange(256) for _ in range(4)]])
        at += rnd.randint(23, 97)
    return out


def state_at(track: list, m: int) -> list:
    """The pad state a track holds once the entries up to offset m applied."""
    st = list(NEUTRAL)
    for e in track:
        if e[0] > m:
            break
        st = list(e[1:6])
    return st


def shifted(tracks: dict[int, list], m: int, late: int = 0, alter=None) -> dict[str, list]:
    """The timeline to upload on a VM that stands between vsync m and m + 1:
    the state in force, then every later entry, offsets from there.  An entry
    with offset m lands on the first vsync after the upload (offset 0).
    `late`: every entry that many vsyncs late (a control).  `alter`: (slot,
    index into the state, delta): that value of that slot is off by delta from
    the upload on (a control)."""
    out = {}
    for slot, tr in tracks.items():
        if alter and alter[0] == slot:
            tr = [[e[0], *[(v + alter[2]) & 0xFF if i == alter[1] else v for i, v in enumerate(e[1:6])]] for e in tr]
            if not tr or tr[0][0] > 0:
                tr = [[0, *[(v + alter[2]) & 0xFF if i == alter[1] else v for i, v in enumerate(NEUTRAL)]]] + tr
        first = state_at(tr, m)
        ents = [[0, *first]] + [[e[0] - m, *e[1:6]] for e in tr if e[0] > m]
        if late:
            ents = [[0, *state_at(tr, m - 1)]] + [[e[0] + late, *e[1:]] for e in ents]
        out[str(slot)] = ents
    return out


def longest_run(flags: list[bool]) -> tuple[int, int] | None:
    """(first index, length) of the longest run of true values."""
    best, start = None, None
    for i, f in enumerate(flags + [False]):
        if f and start is None:
            start = i
        elif not f and start is not None:
            if best is None or i - start > best[1]:
                best = (start, i - start)
            start = None
    return best


def scan_flags(acts: list[dict]) -> dict[str, list[bool]]:
    """Per vsync stop (index 0 = vsync 1): what the devices were in the middle of."""
    def cards(a):
        return [(c["port"], c["slot"], c["command"], c["sector"], c["transfer_addr"]) for c in a["memcard"]["cards"]]
    out = {"disc": [], "ipu": [], "card": [], "sound": [], "card_write": []}
    prev = None
    for a in acts:
        out["disc"].append(bool(a["cdvd"]["reading"] or (int(a["dma"]["iop_busy"], 16) & 8)))
        ipu = a["ipu"]
        out["ipu"].append(bool(ipu["busy"] or ipu["command_busy"] or ipu["to_ipu_dma"] or ipu["from_ipu_dma"]))
        out["card"].append(prev is not None and cards(a) != prev)
        prev = cards(a)
        out["sound"].append(sum(a["spu2"]["voices_on"]) > 0)
        out["card_write"].append(bool(a["memcard"]["busy"]))
    return out


def pick_moments(acts: list[dict], tracks: dict[int, list], total: int, window: int, limit: int) -> list[dict]:
    """The vsyncs to save at, each with the kinds it stands for.  Every moment
    m leaves `window` vsyncs before the end of the script."""
    fl = scan_flags(acts)
    last = total - window - 1
    chosen: dict[int, set] = {}

    def add(m, kind):
        if m is not None and 2 <= m <= last:
            chosen.setdefault(m, set()).add(kind)

    for kind in ("disc", "ipu", "card"):
        run = longest_run(fl[kind][:last])
        if run:
            add(run[0] + 1 + run[1] // 2, kind)       # the middle of the longest stretch (vsync = index + 1)
    voices = [sum(a["spu2"]["voices_on"]) for a in acts[:last]]
    if voices and max(voices) > 0:
        add(voices.index(max(voices)) + 1, "sound")
    score = [sum(fl[k][i] for k in ("disc", "ipu", "card", "sound")) * 100 + voices[i] for i in range(len(voices))]
    if score and max(score) >= 200:
        add(score.index(max(score)) + 1, "busiest")
    # An input that lands on the vsync of a load: an entry with offset m is applied at vsync m + 1.
    best = None
    for m in sorted({e[0] for tr in tracks.values() for e in tr}):
        if not (2 <= m <= last):
            continue
        slots = [s for s, tr in tracks.items() if any(e[0] == m for e in tr)]
        analog = any(e[0] == m and e[2:6] != NEUTRAL[1:] for tr in tracks.values() for e in tr)
        key = (len(slots), analog, m)
        if best is None or key > best[0]:
            best = (key, m)
    if best:
        add(best[1], "input")
    out = [{"vsync": m, "kinds": sorted(k)} for m, k in sorted(chosen.items())]
    while len(out) > limit:           # keep one moment per kind, drop the ones whose kinds are covered elsewhere
        covered = next((x for x in out if all(any(k in y["kinds"] for y in out if y is not x) for k in x["kinds"])), out[-1])
        out.remove(covered)
    for x in out:
        a = acts[x["vsync"] - 1]
        x["activity"] = {"disc": fl["disc"][x["vsync"] - 1], "ipu": fl["ipu"][x["vsync"] - 1],
                         "card": fl["card"][x["vsync"] - 1], "voices": sum(a["spu2"]["voices_on"]),
                         "ee_dma": a["dma"]["ee_started"], "iop_dma": a["dma"]["iop_busy"],
                         "ee_events": a["events"]["ee_pending"], "iop_events": a["events"]["iop_pending"]}
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scratch", type=Path, required=True)
    ap.add_argument("--iso", type=Path, default=None,
                    help="your own disc image (or PCSX2_AGENT_ISO when --script is given), with --profile and --script")
    ap.add_argument("--elf", type=Path, default=None)
    ap.add_argument("--profile", type=Path, default=None,
                    help="the game's profile JSON (or PCSX2_AGENT_PROFILE with --script): its tick PC is armed")
    ap.add_argument("--script", type=Path, help="JSON steps that play the game from power-on")
    ap.add_argument("--window", type=int, default=240, help="vsyncs compared after each save and restore")
    ap.add_argument("--max-moments", type=int, default=6)
    ap.add_argument("--max-vsyncs", type=int, default=0, help="cut the script after this many vsyncs")
    ap.add_argument("--no-second-pad", action="store_true", help="do not add a second controller's input")
    ap.add_argument("--lock", type=Path, default=DEFAULT_LOCK)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--report", type=Path)
    a = ap.parse_args()
    if a.script:          # a game: the disc image and the profile may come from the environment, as in the other tests
        a.iso = a.iso or env_path("PCSX2_AGENT_ISO")
        a.profile = a.profile or env_path("PCSX2_AGENT_PROFILE")
    why = emulator_missing()
    if not why and (a.iso or a.script or a.profile) and not (a.iso and a.script):
        why = ("a game needs --script and a disc image (--iso or PCSX2_AGENT_ISO), and --profile for tick stops; "
               "with none of them the BIOS is used")
    if why:
        return skip(why)
    own_game = bool(a.iso)
    script = json.loads(a.script.read_text()) if own_game else bios_script()
    prof = Profile.load(a.profile) if a.profile else None
    tracks, total = flatten(script)
    if a.max_vsyncs:
        total = min(total, a.max_vsyncs)
    added_pad = False
    if len(tracks) < 2 and not a.no_second_pad:
        tracks[1 if 1 not in tracks else 0] = second_pad(total, a.seed)
        added_pad = True
    N = a.window
    T = Checks()
    crashes0 = crash_reports()
    src0 = sources_fingerprint(LaunchConfig())
    found: dict = {"vsyncs": total, "window": N, "slots": sorted(tracks),
                   "entries": {str(s): len(t) for s, t in tracks.items()},
                   "analog_entries": {str(s): sum(1 for e in t if e[2:6] != NEUTRAL[1:]) for s, t in tracks.items()},
                   "second_pad_added": added_pad}
    made: list[Path] = []          # state files this test wrote: removed at the end, one by one
    ES = EndState()

    def cfg_for(statefile: Path | None = None) -> LaunchConfig:
        return R.boot_config(LaunchConfig(iso=a.iso, elf=a.elf, bios_only=not own_game, statefile=statefile,
                                          pads=len(tracks), lease_s=1200))

    def rec_of(c, stop: dict) -> list:
        h = c.call("hash_regions", regions=ALL_REGIONS)
        return [stop["ee_cycle"], stop["iop_cycle"], h["root_hash"]]

    def step(c) -> list:
        r = c.call("run", until={"vsyncs": 1}, timeout_s=300)
        if r["stop"]["reason"] != "vsync":
            raise RuntimeError(f"unexpected stop {r['stop']}")
        return rec_of(c, r["stop"])

    def free(c, n: int) -> list:
        """n vsyncs with no stop inside (in chunks the engine's timeout allows); the record at the end."""
        r = None
        while n > 0:
            k = min(n, 3000)
            r = c.call("run", until={"vsyncs": k}, timeout_s=900, timeout=930)
            if r["stop"]["reason"] != "vsync":
                raise RuntimeError(f"unexpected stop {r['stop']}")
            n -= k
        return rec_of(c, r["stop"])

    def boot(sess, name: str):
        inst = sess.launch(name, cfg_for())
        c = inst.client()
        c.wait_vm(120)
        st = c.call("state")
        if not st.get("paused") or int(st.get("vsync") or 0) != 0:
            raise RuntimeError(f"{name} does not stand at power-on: {st}")
        if prof is not None:
            prof.apply(c, inst.root, allow_mismatch=True)      # nothing of the game runs yet
        c.call("input_timeline", ports={str(s): t for s, t in tracks.items()}, hold_last=True)
        return inst, c

    def save_twice(c, root: Path, name: str) -> tuple[dict, dict]:
        """A state file whose non-machine fields are settled (EXACTNESS.md), and its entry digests."""
        c.call("state_save", path=name, compression="deflate", timeout=180)
        r = c.call("state_save", path=name, compression="deflate", timeout=180)
        made.append(root / name)
        made.append(root / (name + ".json"))
        pc = c.call("state")["pc"]
        return r, ES.of_file(root / name, int(pc, 16) if isinstance(pc, str) else pc)

    def window_check(what: str, recs: list, end: dict, m: int, E_ref: dict, U: list) -> bool:
        d = first_diff(U[m:m + len(recs)], recs)
        ed = sorted(k for k in E_ref if E_ref[k] != end.get(k))
        T.ok(f"{what}: {len(recs)} vsyncs, every record (ee_cycle, iop_cycle, all-region hash) equals the "
             "uninterrupted run", d is None, d)
        T.ok(f"{what}: every save-state entry and GS local memory {len(recs)} vsyncs later equal the uninterrupted "
             "run's", not ed, ed)
        return d is None and not ed

    try:
        with Session(scratch_base=a.scratch, lock=a.lock, label="test_moments") as sess:
            # ------------------------------------------------------------ A: the scan
            t0 = time.time()
            inst, c = boot(sess, "scan")
            hello = c.call("hello")
            if version_tuple(hello.get("server_version"))[:2] < (0, 11):
                sess.shutdown("scan")
                return skip(f"this engine ({hello.get('server_version')}) has no `activity` command (0.11.0)")
            found["config_fingerprint"] = hello["emulator"].get("config_fingerprint")
            found["reference_config"] = hello["emulator"].get("reference_config")
            keys0 = c.call("config")["config"]["keys"]
            c.call("input_log", on=True, path="scan/inputs.bin")
            U, acts = [], []
            for _ in range(total):
                U.append(step(c))
                acts.append(c.call("activity"))
            c.call("input_log", on=False)
            E_A = ES.take(c, inst.root, "scan")
            log = input_logs.read_log(inst.root / "scan" / "inputs.bin")
            game = c.call("hello").get("game") or {}
            keys1 = c.call("config")["config"]["keys"]
            # PCSX2 applies a game's own fixes when its executable starts; while the BIOS runs another set is in force.
            T.metric("config_keys_changed_between_power_on_and_the_end",
                     sorted(k for k in set(keys0) | set(keys1) if keys0.get(k) != keys1.get(k)))
            if prof is not None:
                T.ok("the profile is for the game that ran", prof.check_game(c.call("hello")).get("match") is not False)
            sess.shutdown("scan")
            found["seconds_scan"] = round(time.time() - t0, 1)
            fl = scan_flags(acts)
            found["vsyncs_with"] = {k: sum(v) for k, v in fl.items()}
            found["max_voices"] = max(sum(x["spu2"]["voices_on"]) for x in acts)
            found["game_kind"] = game.get("kind")
            T.ok(f"the scan ran {total} vsyncs from power-on and the machine moved at every one",
                 len(U) == total and all(U[i] != U[i + 1] for i in range(total - 1)), len(U))
            T.ok("the input log holds one record per vsync and every pad slot",
                 len(log.records) == total and log.ports == sorted(tracks), log.summary())
            want_rows = [{str(s): state_at(t, i) for s, t in tracks.items()} for i in range(total)]
            got_rows = [{str(s): [p["buttons"], p["lx"], p["ly"], p["rx"], p["ry"]] for s, p in r["pads"].items()}
                        for r in log.records]
            bad = next((i for i in range(total) if want_rows[i] != got_rows[i]), None)
            T.ok("the log's applied pads are the script's, vsync for vsync, sticks included", bad is None,
                 {"vsync": bad + 1, "want": want_rows[bad], "got": got_rows[bad]} if bad is not None else None)
            moments = pick_moments(acts, tracks, total, N, a.max_moments)
            if not moments:
                moments = [{"vsync": total // 3, "kinds": ["plain"], "activity": {}}]
            if own_game and "disc" not in {k for m in moments for k in m["kinds"]}:
                T.metric("note", "no disc read was in flight at any vsync stop of this script")
            found["moments"] = moments
            for m in moments:
                print(f"  moment at vsync {m['vsync']}: {', '.join(m['kinds'])} {m['activity']}", flush=True)
            T.metric("moments", [m["kinds"] for m in moments])
            T.metric("vsyncs_with_activity", found["vsyncs_with"])
            if any(fl["card_write"]):
                T.metric("note_card_write", "the script writes to a memory card: a fresh process starts from another "
                         "card than the saving one had (a state does not carry the card image)")
            at = {m["vsync"]: m for m in moments}
            ends = {m["vsync"] + N for m in moments}

            # ------------------------------------------------------------ B: the reference with saves
            t0 = time.time()
            inst, c = boot(sess, "ref")
            rootB = inst.root
            T.ok("a second process boots into the same configuration",
                 c.call("hello")["emulator"].get("config_fingerprint") == found["config_fingerprint"])
            B, E_B, pending = [], {}, None
            v = 0
            while v < total:
                until = {"vsyncs": 1}
                if pending is not None:
                    until["ticks"] = 1
                r = c.call("run", until=until, timeout_s=300)
                reason = r["stop"]["reason"]
                if reason == "tick" and pending is not None:
                    sv, dig = save_twice(c, rootB, f"m{pending['vsync']}_tick.p2s")
                    pending["tick"] = {"file": rootB / f"m{pending['vsync']}_tick.p2s", "digest": dig, "after": v,
                                       "ee_cycle": sv["ee_cycle"], "iop_cycle": sv["iop_cycle"]}
                    pending = None
                    continue
                if reason != "vsync":
                    raise RuntimeError(f"unexpected stop {r['stop']}")
                v += 1
                B.append(rec_of(c, r["stop"]))
                if pending is not None and v - pending["vsync"] >= 30:
                    pending = None                      # the game passes no tick here: the vsync state stands
                if v in at:
                    at[v]["config_fingerprint"] = c.call("hello")["emulator"].get("config_fingerprint")
                    sv, dig = save_twice(c, rootB, f"m{v}_vsync.p2s")
                    at[v]["state"] = {"file": rootB / f"m{v}_vsync.p2s", "digest": dig, "after": v,
                                      "ee_cycle": sv["ee_cycle"], "iop_cycle": sv["iop_cycle"]}
                    if prof is not None:
                        pending = at[v]
                if v in ends:
                    E_B[v] = ES.take(c, rootB, f"ref{v}")
            E_BT = ES.take(c, rootB, "refT")
            sess.shutdown("ref")
            found["seconds_reference"] = round(time.time() - t0, 1)
            d = first_diff(U, B)
            T.ok(f"a second cold boot repeats the first for {total} vsyncs (cycles and all-region hashes at every "
                 f"vsync), although it saved {sum(1 + ('tick' in m) for m in moments)} states at the moments and "
                 f"{len(E_B)} end states, and the first asked `activity` at every stop and logged its inputs", d is None, d)
            ed = sorted(k for k in E_A if E_A[k] != E_BT.get(k))
            T.ok("... and at the end every save-state entry and GS local memory are equal", not ed, ed)
            T.metric("state_entries_compared", len(E_A))
            T.metric("tick_stop_states", sum(1 for m in moments if "tick" in m))

            # ------------------------------------------------------------ C: restores inside one process
            t0 = time.time()
            inst, c = boot(sess, "inproc")
            rootC = inst.root
            pos = 0
            poke = None
            if prof is not None and "loop_counter" in prof.memory:
                poke = prof.addr("loop_counter") + 0x100
            for i, m in enumerate(moments):
                mv, kinds = m["vsync"], "+".join(m["kinds"])
                rec = free(c, mv - pos)
                T.ok(f"[{kinds}] one run with no stop inside reaches the moment at the uninterrupted run's record",
                     rec == U[mv - 1], {"want": U[mv - 1], "got": rec})
                _, dig = save_twice(c, rootC, f"c{mv}.p2s")
                diff = sorted(k for k in m["state"]["digest"] if m["state"]["digest"][k] != dig.get(k))
                T.ok(f"[{kinds}] the state saved here equals the one the reference process saved here, entry by entry",
                     not diff, diff)
                c.call("checkpoint_save", name="moment")
                recs = [step(c) for _ in range(N)]
                window_check(f"[{kinds}] saved and run on", recs, ES.take(c, rootC, "c1"), mv, E_B[mv + N], U)
                c.call("state_load", path=str(rootC / f"c{mv}.p2s"))
                c.call("input_timeline", ports=shifted(tracks, mv), hold_last=True)
                recs = [step(c) for _ in range(N)]
                window_check(f"[{kinds}] state_load, then on", recs, ES.take(c, rootC, "c2"), mv, E_B[mv + N], U)
                c.call("checkpoint_restore", name="moment")
                c.call("input_timeline", ports=shifted(tracks, mv), hold_last=True)
                recs = [step(c) for _ in range(N)]
                window_check(f"[{kinds}] checkpoint_restore, then on", recs, ES.take(c, rootC, "c3"), mv, E_B[mv + N], U)
                if "input" in m["kinds"] or i == len(moments) - 1:
                    # control: the same inputs one vsync late after the load
                    c.call("state_load", path=str(rootC / f"c{mv}.p2s"))
                    c.call("input_timeline", ports=shifted(tracks, mv, late=1), hold_last=True)
                    recs = [step(c) for _ in range(N)]
                    d = first_diff(U[mv:mv + N], recs)
                    T.ok(f"[{kinds}] control: the inputs one vsync late after the load are seen in the records",
                         d is not None, None)
                    T.metric(f"late_input_first_difference_after_vsyncs_{kinds}", None if d is None else d.get("vsync", -1) + 1)
                    # control, per pad slot: its left stick one step off from the vsync of the load on.
                    # The end state always holds it (the controller's own state); the records
                    # hold it when the program reads that controller's stick (a metric).
                    for slot in sorted(tracks):
                        c.call("state_load", path=str(rootC / f"c{mv}.p2s"))
                        c.call("input_timeline", ports=shifted(tracks, mv, alter=(slot, 1, 1)), hold_last=True)
                        recs = [step(c) for _ in range(N)]
                        end = ES.take(c, rootC, "c4")
                        d = first_diff(U[mv:mv + N], recs)
                        ed = sorted(k for k in E_B[mv + N] if E_B[mv + N][k] != end.get(k))
                        T.ok(f"[{kinds}] control: pad slot {slot}'s left stick one step off from the vsync of the load "
                             "on is seen (in the records, or at least in the end state's controller entry)",
                             d is not None or bool(ed), None)
                        T.metric(f"stick_one_step_off_slot_{slot}", {
                            "seen_in_records_after_vsyncs": None if d is None else d.get("vsync", -1) + 1,
                            "end_entries_differing": ed})
                if i == 0 and poke is not None:
                    c.call("state_load", path=str(rootC / f"c{mv}.p2s"))
                    c.call("input_timeline", ports=shifted(tracks, mv), hold_last=True)
                    old = bytes.fromhex(c.call("mem_read", addr=poke, len=1)["hex"])
                    c.call("mem_write", addr=poke, hex=bytes([old[0] ^ 1]).hex())
                    recs = [step(c) for _ in range(min(N, 20))]
                    T.ok(f"[{kinds}] control: one flipped bit after the load is seen in the records",
                         first_diff(U[mv:mv + len(recs)], recs) is not None, None)
                c.call("state_load", path=str(rootC / f"c{mv}.p2s"))
                c.call("input_timeline", ports=shifted(tracks, mv), hold_last=True)
                c.call("checkpoint_drop", name="moment")
                pos = mv
            rec = free(c, total - pos)
            T.ok(f"after {len(moments)} moments with three restores each, one run of {total - pos} vsyncs to the end of "
                 "the script reaches the uninterrupted run's last record", rec == U[-1], {"want": U[-1], "got": rec})
            ed = sorted(k for k in E_A if E_A[k] != ES.take(c, rootC, "cT").get(k))
            T.ok("... and its end state, entry by entry", not ed, ed)
            T.metric("vsyncs_after_last_restore_in_process", total - pos)
            sess.shutdown("inproc")
            found["seconds_in_process"] = round(time.time() - t0, 1)

            # ------------------------------------------------------------ D: a fresh process per moment
            t0 = time.time()
            for i, m in enumerate(moments):
                mv, kinds = m["vsync"], "+".join(m["kinds"])
                src = m.get("tick") or m["state"]
                how = "a tick stop" if "tick" in m else "the vsync"
                inst = sess.launch(f"fresh{i}", cfg_for(statefile=src["file"]))
                c = inst.client()
                c.wait_vm(120)
                st = c.call("state")
                fp = c.call("hello")["emulator"].get("config_fingerprint")
                T.ok(f"[{kinds}] a fresh process booted from the state saved at {how} stands at the saved instant "
                     "(paused, the saved ee_cycle and iop_cycle) under the configuration the saving process had there",
                     bool(st.get("paused")) and st["ee_cycle"] == src["ee_cycle"] and st["iop_cycle"] == src["iop_cycle"]
                     and fp == m["config_fingerprint"],
                     {"state": [st.get("paused"), st["ee_cycle"], st["iop_cycle"]], "saved": [src["ee_cycle"], src["iop_cycle"]],
                      "fingerprints": [fp, m["config_fingerprint"]]})
                if prof is not None:
                    prof.apply(c, inst.root, reset=False)
                part = input_logs.InputLog(log.path, log.format, log.records[mv:], log.timing)
                rp = input_logs.replay(c, part)
                if i == 0:
                    # The log's own provenance is the configuration at its start, power-on: the keys the
                    # game's start changes show as differing here (a metric; the check above compares the
                    # configuration at the moment itself).
                    T.ok("the input log's slice replays as a timeline of every recorded slot, under the recording's "
                         "timing model", rp["ports"] == sorted(tracks) and "warning" not in (rp.get("timing") or {}),
                         {k: rp.get(k) for k in ("ports", "timing")})
                    T.metric("config_keys_differing_from_the_log_start",
                             sorted(d["key"] for d in (rp.get("config") or {}).get("differing", [])))
                long = i == 0
                n = (total - mv) if long else N
                recs = [step(c) for _ in range(n)]
                if long:
                    d = first_diff(U[mv:], recs)
                    T.ok(f"[{kinds}] long horizon: a fresh process from the saved state, inputs from the log, every "
                         f"one of {n} vsyncs to the end of the script equals the uninterrupted run", d is None, d)
                    ed = sorted(k for k in E_A if E_A[k] != ES.take(c, inst.root, "dT").get(k))
                    T.ok("[%s] long horizon: ... and the end state, entry by entry" % kinds, not ed, ed)
                    T.metric("long_horizon_vsyncs", n)
                else:
                    window_check(f"[{kinds}] a fresh process from the state saved at {how}, inputs from the log",
                                 recs, ES.take(c, inst.root, "d"), mv, E_B[mv + N], U)
                sess.shutdown(f"fresh{i}")
            found["seconds_fresh"] = round(time.time() - t0, 1)
            T.ok("the end-state instrument found cpuRegs.code next to the PC in every state it read",
                 ES.masked.get("cpuRegs.code", 0) == ES.masked.get("states", -1) > 0, ES.masked)
    except AgentDebugError as e:
        traceback.print_exc()
        T.ok("no engine error", False, repr(e))
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        T.ok("no exception", False, repr(e))
    finally:
        for p in made:                 # the states this test wrote (they hold BIOS and game memory)
            try:
                p.unlink()
            except OSError:
                pass
    time.sleep(1.0)
    T.ok("no PCSX2 crash report", crash_reports() == crashes0, sorted(crash_reports() - crashes0))
    T.ok("read-only sources unchanged", sources_fingerprint(LaunchConfig()) == src0)
    report = a.report or (a.scratch / "report-moments.json")
    report.parent.mkdir(parents=True, exist_ok=True)
    for m in found.get("moments", []):
        for k in ("state", "tick"):
            if k in m:
                m[k] = {x: m[k][x] for x in ("after", "ee_cycle", "iop_cycle")}
    report.write_text(json.dumps({"results": T.results, "metrics": T.metrics, "found": found}, indent=1, default=str))
    print(f"{sum(r['ok'] for r in T.results)}/{len(T.results)} passed; report {report}")
    return 0 if T.passed else 1


if __name__ == "__main__":
    sys.exit(main())
