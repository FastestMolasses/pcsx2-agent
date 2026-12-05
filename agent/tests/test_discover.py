#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: MIT
"""profile discover (pcsx2dbg.discover) against a program whose answers are known.

Without --iso / --profile the game is the fork's own test program
(agent/tests/testprog): its main-loop top, loop counter, vsync counter and
random generator are known, and it has no pad code.  The test boots it, saves a
second state, runs discovery with both states and checks that

  * the proposed tick PC is the true loop top, verified in both states, with
    confidence high; the counters and the generator (a linear congruential step
    with the program's constants) are found; the pad experiment reports "no pad
    block found" with the reasons;
  * the draft profile loads, equals the program's own profile where they
    overlap, and drives the game (loop_counter +1 per tick);
  * nothing was applied: the tick PC, the probes, the memwatches, the
    checkpoints and the machine state (region hashes) are as before;
  * a state that cannot be discovered in says what to do.

With --iso and --profile (your own game and its hand-made profile) it runs
discovery from --state (or after --settle-vsyncs from a cold boot) and compares
the proposals with the profile.  It then prints ranks only, no addresses: "the
profile's tick PC is candidate 1 of 37".

    python3 agent/tests/test_discover.py --scratch "$TMPDIR/pcsx2-agent-test"
    python3 agent/tests/test_discover.py --iso game.iso --profile profile.json --state play.p2s \\
        [--also-state menu.p2s] --scratch "$TMPDIR/pcsx2-agent-test"
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

from pcsx2dbg import discover  # noqa: E402
from pcsx2dbg.launcher import DEFAULT_LOCK, LaunchConfig, Session, sources_fingerprint  # noqa: E402
from pcsx2dbg.profile import Profile  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_bios import Checks, crash_reports, env_path, game_inputs, skip  # noqa: E402


def rank(rows: list, addr: int, key: str = "addr") -> int | None:
    for i, r in enumerate(rows):
        if int(str(r[key]), 16) == addr:
            return i + 1
    return None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--iso", type=Path, default=env_path("PCSX2_AGENT_ISO"), help="your own disc image (or PCSX2_AGENT_ISO)")
    ap.add_argument("--profile", type=Path, default=env_path("PCSX2_AGENT_PROFILE"),
                    help="the game's hand-made profile to compare with (or PCSX2_AGENT_PROFILE)")
    ap.add_argument("--state", type=Path, help="your game: boot from this state (saved by this fork; read only)")
    ap.add_argument("--also-state", type=Path, action="append", default=[], help="your game: verify the tick here too")
    ap.add_argument("--settle-vsyncs", type=int, default=300, help="vsyncs to run after the boot, before discovery")
    ap.add_argument("--buttons", default="l2,r2")
    ap.add_argument("--keep-evidence", type=Path, help="copy evidence.json and the draft here (your game: keep it private)")
    ap.add_argument("--scratch", type=Path, required=True)
    ap.add_argument("--lock", type=Path, default=DEFAULT_LOCK)
    ap.add_argument("--report", type=Path)
    a = ap.parse_args()
    own_game = bool(a.iso or a.profile)
    prof, why = game_inputs(a)
    if why:
        return skip(why)
    T = Checks()
    crashes0 = crash_reports()
    src0 = sources_fingerprint(LaunchConfig())
    p: Profile = prof["profile"]
    t0 = time.time()
    try:
        with Session(scratch_base=a.scratch, lock=a.lock, label="test_discover") as sess:
            inst = sess.launch("disc", LaunchConfig(iso=a.iso, statefile=a.state, unlimited=True, lease_s=600,
                                                    rtc="2026-01-01 00:00:00"))
            c = inst.client()
            c.wait_vm(120)
            c.call("run", until={"vsyncs": a.settle_vsyncs}, timeout_s=300)
            states = [str(s) for s in a.also_state]
            if not own_game:
                c.call("state_save", path="second.p2s")
                states = [str(inst.root / "second.p2s")]
                c.call("run", until={"vsyncs": 137}, timeout_s=60)
            if not own_game:
                # The state file says which program it belongs to (read without loading it).
                from pcsx2dbg import states as state_files
                si = state_files.state_info(inst.root / "second.p2s")
                hello = c.call("hello")
                sg = state_files.same_game(si, hello)
                T.ok("state_info reads the program's crc from a state this build saved (a zstd entry), and same_game "
                     "says it belongs to the running program",
                     si["game"] is not None and si["game"]["crc"] == hello["game"]["crc"] and si["game"]["elf_executed"]
                     and sg["same_game"] is True, {"game": si.get("game"), "why": si.get("game_why"), "same": sg})
            # A refusal that says what to do.
            c.call("halt")
            w = c.call("memwatch_add", start=p.addr("loop_counter"), len=4, access="w")
            try:
                discover.discover(c, inst.root)
                T.ok("discover refuses while a memwatch is armed", False)
            except discover.DiscoverError as e:
                T.ok("discover refuses while a memwatch is armed, and says how to remove it",
                     "pcsx2_memwatch {action:'remove'" in str(e), str(e))
            c.call("memwatch_remove", id=w["id"])
            before = c.call("hash_regions")
            st_before = c.call("state")
            r = discover.discover(c, inst.root, states=states, buttons=tuple(a.buttons.split(",")),
                                  log=lambda m: print(f"  {m} [{time.time() - t0:.0f} s]", flush=True))
            T.metric("discover_seconds", round(time.time() - t0, 1))
            ev = json.loads(Path(r["evidence"]).read_text())
            if a.keep_evidence:
                a.keep_evidence.mkdir(parents=True, exist_ok=True)
                (a.keep_evidence / "evidence.json").write_text(json.dumps(ev, indent=1))
                if r.get("draft"):
                    (a.keep_evidence / "profile.draft.json").write_text(Path(r["draft"]).read_text())
            tick = ev["tick"]
            T.metric("code_pages", tick["scan"]["code_pages"])
            T.metric("loop_heads", tick["scan"]["loop_heads"])
            T.metric("function_entries", tick["scan"]["function_entries"])
            T.metric("frame_groups", [(g["per_vsync"], g["pcs"]) for g in tick["groups"]])
            loops = [x for x in tick["candidates"] if x["kind"] == "loop"]
            rk = rank(loops, p.tick_pc, "pc")
            T.metric("tick_rank", f"{rk} of {len(loops)} loop heads" if rk else f"not among {len(loops)} loop heads")
            chosen = tick.get("chosen") or {}
            T.ok("tick: the proposal is the profile's tick PC", bool(chosen) and int(chosen["pc"], 16) == p.tick_pc,
                 {"rank": rk, "confidence": chosen.get("confidence")})
            T.metric("tick_confidence", chosen.get("confidence"))
            ver = next((x.get("verify") for x in loops if int(x["pc"], 16) == p.tick_pc), None) or []
            T.ok(f"tick: verified by stepping in {1 + len(states)} state(s): exact, one stop per frame",
                 len(ver) == 1 + len(states) and all(v["ok"] and v["ticks"] == 300 for v in ver),
                 [{k: v.get(k) for k in ("ok", "ticks", "vsyncs_per_tick", "problems")} for v in ver])
            mem = ev.get("memory") or {}
            for name in ("loop_counter", "vsync_counter"):
                if name not in p.memory:
                    continue
                rows = mem.get(name) or []
                rk = rank(rows, p.addr(name))
                T.metric(f"{name}_rank", f"{rk} of {len(rows)}" if rk else f"not among {len(rows)}")
                T.ok(f"{name}: the profile's word is the first proposal", rk == 1, {"rank": rk, "candidates": len(rows)})
            if "rng" in p.memory:
                rows = (mem.get("rng") or {}).get("candidates") or []
                rk = rank(rows, p.addr("rng"))
                T.metric("rng_rank", f"{rk} of {len(rows)}" if rk else f"not among {len(rows)}")
                T.ok("rng: the profile's word is the first proposal", rk == 1,
                     {"rank": rk, "kinds": [x["kind"] for x in rows[:4]]})
            pad = ev.get("pad") or {}
            if "pad" in p.memory:
                lo, hi = p.addr("pad"), p.addr("pad") + p.memory["pad"]["len"]
                words = pad.get("words") or []
                rk = next((i + 1 for i, x in enumerate(words) if lo <= int(x["addr"], 16) < hi), None)
                T.metric("pad_rank", f"{rk} of {len(words)}" if rk else f"not among {len(words)}")
                T.ok("pad: a word of the profile's pad memory followed both buttons", rk is not None,
                     {"found": pad.get("found"), "words": len(words)})
                if p.pad.get("latency_ticks") is not None:
                    T.ok("pad: the measured latency is the profile's pad.latency_ticks",
                         pad.get("latency_ticks") == p.pad["latency_ticks"],
                         {"measured": pad.get("latency_ticks"), "profile": p.pad["latency_ticks"]})
            if not own_game:
                T.ok("tick: confidence high with two states", chosen.get("confidence") == "high", chosen)
                g = (mem.get("rng") or {}).get("candidates") or [{}]
                T.ok("rng: a linear congruential step with the program's constants, confidence high",
                     g[0].get("kind") == "lcg" and g[0].get("multiplier") == 1664525
                     and g[0].get("increment") == 1013904223 and g[0].get("confidence") == "high", g[0])
                T.ok("loop_counter and vsync_counter: confidence high, told apart by the writer's context",
                     mem["loop_counter"][0]["confidence"] == "high" and mem["vsync_counter"][0]["confidence"] == "high"
                     and mem["vsync_counter"][0].get("interrupt_context") is True
                     and mem["loop_counter"][0].get("interrupt_context") is False,
                     [mem["loop_counter"][0], mem["vsync_counter"][0]])
                T.ok("pad: 'no pad block found', with the reasons (the program has no pad code)",
                     pad.get("found") is False and "no pad block found" in pad.get("note", "")
                     and r["pad"] == {"found": False, "note": pad["note"]}, pad)
            # The draft.
            T.ok("a draft profile and the evidence were written under the instance root",
                 bool(r.get("draft")) and Path(r["draft"]).is_file() and Path(r["evidence"]).is_file()
                 and inst.root in Path(r["draft"]).parents, r.get("draft"))
            if r.get("draft"):
                d = Profile.load(r["draft"])
                same = d.tick_pc == p.tick_pc and all(d.addr(n) == p.addr(n) for n in d.memory if n in p.memory)
                T.ok("the draft loads as a profile, is marked as a draft and carries the running game's crc",
                     d.extra.get("draft") is True and d.crc == int(c.call("hello")["game"]["crc"], 16)
                     and "DRAFT" in d.name, d.summary())
                if not own_game:
                    T.ok("the draft equals the program's own profile where they overlap", same
                         and {"loop_counter", "vsync_counter", "rng"} <= set(d.memory) and "pad" not in d.memory,
                         d.summary())
            # Nothing applied.
            st = c.call("state")
            after = c.call("hash_regions")
            T.ok("nothing applied: the tick PC is as before, no probe, memwatch or checkpoint is left",
                 st["tick_pc"] == st_before["tick_pc"] and c.call("probe_list")["count"] == 0
                 and not c.call("memwatch_list")["memwatches"]
                 and not [x for x in c.call("checkpoint_list").get("checkpoints", []) if "discover" in str(x)],
                 {"tick_pc": st["tick_pc"], "probes": c.call("probe_list")["count"]})
            T.ok("the machine state is put back (equal region hashes before and after)",
                 after["root_hash"] == before["root_hash"] and st["ee_cycle"] == st_before["ee_cycle"],
                 {"before": before["root_hash"], "after": after["root_hash"]})
            if r.get("draft") and "loop_counter" in Profile.load(r["draft"]).memory:
                d = Profile.load(r["draft"])
                d.apply(c, inst.root)
                vals = [int.from_bytes(c.step_ticks(1, reads=d.reads(["loop_counter"]))["data"][0], "little")
                        for _ in range(20)]
                T.ok("the draft, once loaded, drives the game: loop_counter +1 on each of 20 ticks",
                     all(vals[i + 1] == vals[i] + 1 for i in range(19)), vals[:4])
                # A watch table is complete only once it is removed; reading it earlier says so.
                from pcsx2dbg.tables import Table
                c.call("table_add", name="t", path="t.tbl", trigger="tick", spans=d.table_spans(["loop_counter"]))
                c.step_ticks(3)
                try:
                    early = Table(inst.root / "t.tbl").count()
                except ValueError as e:
                    early = str(e)
                c.call("table_remove", name="t")
                T.ok("a watch table read while it is armed says to remove it first; afterwards it has its rows",
                     (early == 3 or "remove the table first" in str(early)) and Table(inst.root / "t.tbl").count() == 3, early)
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        T.ok("no exception", False, repr(e))
    time.sleep(1.0)
    T.ok("no PCSX2 crash report", crash_reports() == crashes0, sorted(crash_reports() - crashes0))
    T.ok("read-only sources unchanged", sources_fingerprint(LaunchConfig()) == src0)
    report = a.report or (a.scratch / "report-discover.json")
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps({"results": T.results, "metrics": T.metrics}, indent=1))
    print(f"{sum(r['ok'] for r in T.results)}/{len(T.results)} passed; report {report}")
    return 0 if T.passed else 1


if __name__ == "__main__":
    sys.exit(main())
