#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: MIT
"""Boot-rooted recordings and their regeneration (pcsx2dbg.recording), on the
BIOS with two controllers and on the fork's own test program; optionally on
your own game.

Same build (the default; part of the regular suite):

  * a recording made from power-on replays on a fresh instance to the same
    cycle counts and hashes at every vsync and the same words at every tick,
    with either alignment; every state is saved again at its instant; the
    original is not touched;
  * the comparison is sensitive: another input, and another timing model, are
    each reported with the first row that differs;
  * a chain: two takes recorded in one process, a third recorded in another
    process from the second take's regenerated end state; the whole chain then
    regenerates from power-on in one pass.

Two builds (`--record-app OLD`): the recordings are made with OLD and
regenerated with the build under test (`--app`, default this checkout's) and,
as a control, with OLD itself.  This is the check to run across an upstream
update (agent/docs/UPSTREAM_SYNC.md): `--refs DIR` keeps the reference
recordings in DIR (made there on the first run, reused afterwards), and
`--record-only` stops after making them.

    python3 agent/tests/test_regen.py --scratch "$TMPDIR/pcsx2-agent-regen"
    python3 agent/tests/test_regen.py --scratch ... --record-app /old/build/PCSX2.app --refs /keep/refs
    python3 agent/tests/test_regen.py --scratch ... --iso GAME.iso --profile P.json --script steps.json

`--script`: the steps that play your game from power-on (a JSON list as
pcsx2dbg.recording.play_script takes: {"run": {"vsyncs": N}}, {"pads": {...}},
{"state": name}, {"take": name}); without it the game part is skipped.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

from pcsx2dbg import recording as R  # noqa: E402
from pcsx2dbg.launcher import DEFAULT_LOCK, LaunchConfig, Session, default_app, sources_fingerprint  # noqa: E402
from pcsx2dbg.profile import Profile  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_bios import Checks, crash_reports, emulator_missing, env_path, skip  # noqa: E402

N = [127, 127, 127, 127]
CROSS, TRIANGLE, DOWN, UP, RIGHT = 0x4000, 0x1000, 0x40, 0x10, 0x20


def bios_script(together: bool, other: bool = False) -> list[dict]:
    """The BIOS with two controllers: presses on both pad slots, a state in the
    middle.  `together`: both slots in one timeline (engine 0.6.0+), else one
    slot at a time.  `other`: the second press of slot 0 is another button."""
    second = UP if other else DOWN
    p0 = [[200, CROSS, *N], [206, 0, *N], [260, second, *N], [264, 0, *N]]
    p1 = [[20, TRIANGLE, *N], [25, 0, *N], [100, RIGHT, 200, 30, 127, 127], [120, 0, *N]]
    p0b = [[30, CROSS, *N], [36, 0, *N], [90, UP, *N], [94, 0, *N]]
    if together:
        return [{"pads": {"0": p0, "1": [[e[0] + 280, *e[1:]] for e in p1]}}, {"run": {"vsyncs": 420}},
                {"state": "mid"}, {"pads": {"0": p0b, "1": [[60, TRIANGLE, *N], [66, 0, *N]]}}, {"run": {"vsyncs": 380}}]
    return [{"pads": {"0": p0}}, {"run": {"vsyncs": 280}}, {"pads": {"1": p1}}, {"run": {"vsyncs": 140}},
            {"state": "mid"}, {"pads": {"0": p0b}}, {"run": {"vsyncs": 380}}]


TESTPROG_SCRIPT = [{"run": {"vsyncs": 300}}, {"state": "a"}, {"run": {"ticks": 500}}, {"state": "b"},
                   {"take": "second"}, {"pads": {"0": [[10, CROSS, *N], [20, 0, *N]]}}, {"run": {"vsyncs": 400}}]


def tree_digest(path: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(path.rglob("*")):
        if p.is_file():
            h.update(str(p.relative_to(path)).encode() + b"\0" + hashlib.sha256(p.read_bytes()).digest())
    return h.hexdigest()


def brief(rep: dict) -> dict:
    """What a regeneration found, in a few numbers per take."""
    out = {"verdict": rep["verdict"], "alignment": rep["alignment"], "build": rep["build"]["pcsx2"],
           "timing_model": rep["build"]["timing_model"], "takes": []}
    for t in rep["comparison"]["takes"]:
        pv, pt = t["per_vsync"], t["per_tick"]
        out["takes"].append({"take": t["take"], "verdict": t["verdict"], "vsyncs_equal": [pv["equal"], pv["compared"]],
                             "tick_words_equal": [pt["words_equal"], pt["compared"]],
                             "tick_timing_equal": pt["timing_equal"],
                             "first_vsync_difference": (pv.get("first_difference") or {}).get("differs"),
                             "cycle_delta": (pv.get("first_difference") or {}).get("cycle_delta"),
                             "first_word_difference": sorted(((pt.get("first_word_difference") or {}).get("words") or {}))})
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scratch", type=Path, required=True)
    ap.add_argument("--app", type=Path, default=default_app(), help="the build under test (default: this checkout's)")
    ap.add_argument("--record-app", type=Path, help="another build that makes the recordings (an earlier base)")
    ap.add_argument("--refs", type=Path, help="keep the reference recordings here (made on the first run, then reused)")
    ap.add_argument("--record-only", action="store_true", help="make the reference recordings in --refs and stop")
    ap.add_argument("--iso", type=Path, default=None, help="your own disc image, with --profile and --script")
    ap.add_argument("--profile", type=Path, default=None)
    ap.add_argument("--script", type=Path, help="JSON steps that play the game from power-on")
    ap.add_argument("--lock", type=Path, default=DEFAULT_LOCK)
    ap.add_argument("--report", type=Path)
    a = ap.parse_args()
    why = emulator_missing()
    if why:
        return skip(why)
    if a.record_only and not a.refs:
        ap.error("--record-only needs --refs")
    a.scratch = Path(os.path.realpath(a.scratch))
    work = a.scratch / f"regen-{time.strftime('%H%M%S')}-{os.getpid()}"
    work.mkdir(parents=True)
    refs = Path(os.path.realpath(a.refs)) if a.refs else work / "refs"
    refs.mkdir(parents=True, exist_ok=True)
    rec_app = a.record_app or a.app
    cross = a.record_app is not None
    kw = {"scratch": a.scratch, "lock": a.lock}
    from testprog import build as testprog
    tp = testprog.build(a.scratch / "testprog")
    T = Checks()
    crashes0 = crash_reports()
    src0 = sources_fingerprint(LaunchConfig())
    found: dict = {}

    def record(name: str, script: list[dict], **more) -> Path:
        dest = refs / name
        if (dest / "recording.json").is_file() and json.loads((dest / "recording.json").read_text()).get("final"):
            print(f"reference recording {name}: reusing {dest}", flush=True)
            return dest
        return R.record_script(dest, script, app=rec_app, **kw, **more)

    def regen(src: Path, name: str, app: Path, **more) -> dict:
        rep = R.regenerate(src, work / name, app=app, **kw, **more)
        found[name] = brief(rep)
        return rep

    try:
        # ------------------------------------------------ the references
        bios = record("bios", bios_script(together=not cross), pads=2)
        prog = record("testprog", TESTPROG_SCRIPT, iso=tp["elf"], profile=tp["profile"])
        game = None
        if a.iso and a.profile and a.script:
            game = record("game", json.loads(a.script.read_text()), iso=a.iso, profile=a.profile)
        sb, sp = R.Recording(bios).summary(), R.Recording(prog).summary()
        T.ok("BIOS recording: boot-rooted, every vsync logged, a state in the middle and at the end, two pad slots",
             sb["root"] == "boot" and sb["takes"][0]["vsyncs"] == 800
             and [s["name"] for s in sb["takes"][0]["states"]] == ["mid", "end"]
             and len(R._steps(R.Recording(bios).takes[0].log.records, "vsync", 0)) == 2, sb)
        T.ok("test-program recording: two takes, per-tick words, a state at a vsync boundary and one at a tick stop",
             [t["name"] for t in sp["takes"]] == ["take000", "second"] and sp["takes"][0]["ticks"] > 700
             and [s["kind"] for s in sp["takes"][0]["states"]][:2] == ["vsync", "tick"], sp)
        if a.record_only:
            print(f"reference recordings are in {refs}")
            return 0 if T.passed else 1
        digests = {p: tree_digest(p) for p in (bios, prog)}

        # ------------------------------------------------ regeneration on the build under test
        for label, src, more in (("bios", bios, {}), ("testprog", prog, {"iso": tp["elf"]})):
            rep = regen(src, f"{label}-vsync", a.app, **more)
            T.ok(f"{label}: regenerated on the build under test, the same vsync timeline: identical "
                 "(every vsync's cycle counts and hashes, every tick's words)",
                 rep["verdict"] == "identical", R.report_text(rep))
            T.ok(f"{label}: every state is saved again at its instant, by this build",
                 len(rep["states"]) >= 1 and all(s["tick_in_take"][0] == s["tick_in_take"][1]
                                                 and s["vsync_in_take"][0] == s["vsync_in_take"][1]
                                                 and s["save_version"] == rep["build"]["save_version"]
                                                 and (work / f"{label}-vsync" / s["file"]).is_file()
                                                 for s in rep["states"]), rep["states"])
            T.ok(f"{label}: the report is written (JSON and text) and each take starts where the previous replay ended",
                 (work / f"{label}-vsync" / "regeneration.json").is_file()
                 and "verdict" in (work / f"{label}-vsync" / "REPORT.txt").read_text()
                 and all(b["equal"] for b in rep["comparison"]["boundaries"]), rep["comparison"]["boundaries"])
        rep = regen(prog, "testprog-tick", a.app, alignment="tick", iso=tp["elf"])
        T.ok("testprog: regenerated with inputs keyed by tick: identical too", rep["verdict"] == "identical",
             R.report_text(rep))
        if cross:
            for label, src, more in (("bios", bios, {}), ("testprog", prog, {"iso": tp["elf"]}),
                                     *([("game", game, {"iso": a.iso})] if game is not None else [])):
                rep = regen(src, f"{label}-control", rec_app, **more)
                T.ok(f"{label}: control, regenerated on the build that recorded it: identical",
                     rep["verdict"] == "identical", R.report_text(rep))
        if game is not None:
            for al in R.ALIGNMENTS:
                rep = regen(game, f"game-{al}", a.app, alignment=al, iso=a.iso)
                T.ok(f"game: regenerated ({al} alignment): identical", rep["verdict"] == "identical", R.report_text(rep))
        T.ok("the original recordings were only read", all(tree_digest(p) == d for p, d in digests.items()))

        # ------------------------------------------------ the comparison is sensitive
        model = R.Recording(prog).timing_model
        new_engine = R.Recording(work / "testprog-vsync" / "recording").manifest["engine"]["emulator"]
        if "probe_blocks" in new_engine:
            rep = regen(prog, "testprog-other-model", a.app, iso=tp["elf"], timing_model=3 if model == 2 else 2)
            t0 = rep["comparison"]["takes"][0]
            T.ok("control: the test program under the other timing model is not identical, and the report gives the "
                 "first tick, the cycle delta and the word that differs",
                 rep["verdict"] != "identical" and t0["per_tick"]["timing_equal"] < 5
                 and "ee_cycle_delta" in t0["per_tick"].get("first_timing_difference", {})
                 and any("timing model" in w for w in rep["warnings"]), R.report_text(rep))
        if not cross:
            other = R.record_script(work / "bios-other", bios_script(True, other=True), app=a.app, pads=2, **kw)
            c = R.compare(bios, other)
            t0 = c["takes"][0]
            T.ok("control: another button at vsync 260 is seen within three vsyncs, and the inputs are reported as "
                 "different at that vsync",
                 c["verdict"] == "differs" and 260 <= t0["per_vsync"]["equal"] <= 263
                 and t0["inputs"]["first_difference"]["at"] == 260, t0)
            # -------------------------------------------- a take recorded in another process, from a regenerated state
            chain = work / "chain"
            shutil.copytree(work / "testprog-vsync" / "recording", chain)
            end_state = chain / "second" / "states" / "end.p2s"
            with Session(scratch_base=a.scratch, lock=a.lock, label="test_regen resume") as sess:
                cfg = LaunchConfig(app=a.app, iso=Path(tp["elf"]), statefile=end_state, unlimited=True, lease_s=300,
                                   ini_overrides={"UI": {"StartPaused": "true"}})
                inst = sess.launch("resume", cfg)
                inst.client().wait_vm(120)
                rec = R.Recorder.resume(inst, chain, profile=Profile.load(tp["profile"]))
                rec.run(ticks=150)
                rec.state("late")
                rec.run(vsyncs=50)
                rec.finish()
            sc = R.Recording(chain).summary()
            T.ok("chain: a third take recorded in another process, from the second take's regenerated end state",
                 [t["name"] for t in sc["takes"]] == ["take000", "second", "take002"] and sc["takes"][2]["root"] == "take"
                 and sc["takes"][2]["ticks"] >= 199, sc)
            rep = regen(chain, "chain-vsync", a.app, iso=tp["elf"])
            T.ok("chain: all three takes regenerate from power-on in one pass: identical, each take starting where the "
                 "previous replay ended",
                 rep["verdict"] == "identical" and len(rep["comparison"]["takes"]) == 3
                 and [b["equal"] for b in rep["comparison"]["boundaries"]] == [True, True], R.report_text(rep))
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        T.ok("no exception", False, repr(e))
    time.sleep(1.0)
    T.ok("no PCSX2 crash report", crash_reports() == crashes0, sorted(crash_reports() - crashes0))
    T.ok("read-only sources unchanged", sources_fingerprint(LaunchConfig()) == src0)
    report = a.report or (a.scratch / "report-regen.json")
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps({"results": [{k: (v if k != "detail" else str(v)[:2000]) for k, v in r.items()}
                                              for r in T.results], "found": found}, indent=1))
    for name, f in found.items():
        takes = "; ".join(f"{t['take']} {t['verdict']}: vsyncs {t['vsyncs_equal'][0]}/{t['vsyncs_equal'][1]}, tick words "
                          f"{t['tick_words_equal'][0]}/{t['tick_words_equal'][1]}, tick timing {t['tick_timing_equal']}"
                          + (f", cycle delta {t['cycle_delta']}" if t["cycle_delta"] else "")
                          + (f", words {t['first_word_difference']}" if t["first_word_difference"] else "")
                          for t in f["takes"])
        print(f"  {name} (PCSX2 {f['build']}, model {f['timing_model']}, by {f['alignment']}): {f['verdict']} [{takes}]")
    print(f"{sum(r['ok'] for r in T.results)}/{len(T.results)} passed; report {report}; regenerations in {work}")
    return 0 if T.passed else 1


if __name__ == "__main__":
    sys.exit(main())
