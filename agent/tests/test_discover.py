#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: MIT
"""profile discover and profile verify (pcsx2dbg.discover) against a program whose answers are known.

Without --iso / --profile the game is the discovery variant of the fork's own
test program (agent/tests/testprog, `build(out, discover=True)`): its main-loop
top, its counters (one in main memory, one reached through $gp, one in the
scratchpad, written after the vertical blank), its vsync counter, a decoy that
counts on 31 passes of 32, its random generator and a pad chain are known.  The
program has no pad code: the chain's first word is written by the test
(testprog.SimulatedPad stands in for the pad library), everything after it is
the program's own code.  The test boots it, saves a second state, runs
discovery with both states and checks that

  * the proposed tick PC is the true loop top, verified in both states, with
    confidence high;
  * the three true counters of passes are the loop-counter proposals, each
    exact over every tick measured and written on the main loop's stack; the
    decoy is rejected with the count that shows it; the vsync counter is the
    first of its kind (written in interrupt context); the generator is a
    linear congruential step with the program's constants;
  * the pad chain is found link by link (raw words, the program's own word one
    tick later, its copy and its edge word), the proposal is the program's own
    word with its latency, and every word's history in a second run with
    another pad schedule is the predicted one; with a controller that was not
    neutral when discovery started the result is the same; without the
    stand-in the pad experiment reports "no pad block found" with the reasons;
  * profile verify passes every field of the program's own profile, and fails
    the right field of a wrong one (the decoy as loop counter, a wrong pad
    latency, an edge word as pad word);
  * the draft profile loads, equals the program's own profile where they
    overlap, and drives the game (loop_counter +1 per tick);
  * nothing was applied: the tick PC, the probes, the memwatches, the
    checkpoints and the machine state (region hashes) are as before;
  * a state that cannot be discovered in says what to do.

With --iso and --profile (your own game and its hand-made profile) it runs
discovery from --state (or after --settle-vsyncs from a cold boot), compares
the proposals with the profile and runs profile verify on the profile.  It then
prints ranks, counts and classes only, no addresses: "the profile's tick PC is
candidate 1 of 37", "loop_counter: in the scratchpad, rank 2 of 3".  Several
words of a game can be true counters of passes, so for the counters the check
is that the profile's word is among the proposals that share the first one's
confidence; the rank is a metric.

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
from test_bios import Checks, crash_reports, emulator_missing, env_path, game_inputs, skip  # noqa: E402


def rank(rows: list, addr: int, key: str = "addr") -> int | None:
    for i, r in enumerate(rows):
        if int(str(r[key]), 16) == addr:
            return i + 1
    return None


def region(addr: int) -> str:
    return ("the kernel's memory" if addr < 0x100000 else "main memory" if addr < 0x2000000 else
            "the scratchpad" if 0x70000000 <= addr < 0x70004000 else "elsewhere")


def brief(row: dict) -> dict:
    """A counter row without its addresses."""
    keep = ("counts", "confidence", "stack", "writes_per_tick", "writers", "changes", "either", "depth_below_loop", "region")
    out = {k: row[k] for k in keep if k in row}
    out["runs"] = [{k: m[k] for k in ("ticks", "plus_one", "plus_vsyncs", "lagged")} for m in row.get("runs", [])]
    return out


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
    built = None
    if not own_game and not emulator_missing():
        # The discovery variant of the test program (a second ELF; the plain one keeps its bytes).
        import os
        from testprog import build as testprog
        built = testprog.build(Path(os.path.realpath(a.scratch)) / "testprog-discover", discover=True)
        a.iso, a.profile = built["elf"], built["profile"]
        print(f"no --iso / --profile: using the discovery variant of the fork's test program {built['elf']}", flush=True)
    prof, why = game_inputs(a)
    if why:
        return skip(why)
    T = Checks()
    crashes0 = crash_reports()
    src0 = sources_fingerprint(LaunchConfig())
    p: Profile = prof["profile"]
    buttons = tuple(a.buttons.split(","))
    t0 = time.time()
    log = lambda m: print(f"  {m} [{time.time() - t0:.0f} s]", flush=True)   # noqa: E731
    try:
        with Session(scratch_base=a.scratch, lock=a.lock, label="test_discover") as sess:
            inst = sess.launch("disc", LaunchConfig(iso=a.iso, statefile=a.state, unlimited=True, lease_s=600,
                                                    rtc="2026-01-01 00:00:00"))
            raw_client = inst.client()
            c = raw_client
            if built:
                # The program has no pad code: this proxy writes its pad_raw word whenever a pad
                # state is set, as a pad library's buffer would be filled.
                from testprog.build import SimulatedPad
                c = SimulatedPad(raw_client, built["memory"]["pad_raw"])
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
            r = discover.discover(c, inst.root, states=states, buttons=buttons, log=log)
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
            T.metric("counter_candidates", {k: mem.get(k) for k in ("plus_one_per_tick", "plus_vsyncs_per_tick", "exact",
                                                                    "rejected_count", "exact_ticks", "free_run_ticks")})
            for name in ("loop_counter", "vsync_counter"):
                if name not in p.memory:
                    continue
                rows = mem.get(name) or []
                rk = rank(rows, p.addr(name))
                top = sum(x["confidence"] == rows[0]["confidence"] for x in rows) if rows else 0
                T.metric(f"{name}_rank", (f"{rk} of {len(rows)}" if rk else f"not among {len(rows)}")
                         + (f" ({top} share the first one's confidence, {rows[0]['confidence']})" if rows else ""))
                T.metric(f"{name}_where", "the profile's word is in " + region(p.addr(name)))
                if rk:
                    T.metric(f"{name}_row", brief(rows[rk - 1]))
                else:
                    rej = rank(mem.get("rejected") or [], p.addr(name))
                    T.metric(f"{name}_row", {"rejected": (mem["rejected"][rej - 1].get("why") if rej else None),
                                             "in_other_list": rank(mem.get("vsync_counter" if name == "loop_counter"
                                                                           else "loop_counter") or [], p.addr(name))})
                T.ok(f"{name}: the profile's word is a proposal with the first proposal's confidence",
                     rk is not None and rk <= top, {"rank": rk, "candidates": len(rows), "with_first_confidence": top})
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
                T.metric("pad_chain", pad.get("chain"))
                T.metric("pad_words", [(x["kind"], x["role"], x["form"], x["latency_ticks"], "as predicted" if x.get("verified")
                                        else "NOT as predicted", "in the profile's pad memory" if lo <= int(x["addr"], 16) < hi else "")
                                       for x in words])
                T.metric("pad_proposal", {k: pad.get(k) for k in ("found", "link", "link_kind", "latency_ticks", "confidence",
                                                                  "first_shown_after_ticks", "verified", "verification",
                                                                  "pad_before", "note", "latency_note")})
                T.ok("pad: a word of the profile's pad memory followed both buttons", rk is not None,
                     {"found": pad.get("found"), "words": len(words)})
                T.ok("pad: the proposed word is in the profile's pad memory", rk == 1,
                     {"rank": rk, "link_kind": pad.get("link_kind")})
                if p.pad.get("latency_ticks") is not None:
                    T.ok("pad: the proposed word's latency is the profile's pad.latency_ticks",
                         pad.get("latency_ticks") == p.pad["latency_ticks"],
                         {"measured": pad.get("latency_ticks"), "profile": p.pad["latency_ticks"],
                          "first link": pad.get("first_shown_after_ticks")})
            if not own_game:
                M = built["memory"]
                T.ok("tick: confidence high with two states", chosen.get("confidence") == "high", chosen)
                g = (mem.get("rng") or {}).get("candidates") or [{}]
                T.ok("rng: a linear congruential step with the program's constants, confidence high",
                     g[0].get("kind") == "lcg" and g[0].get("multiplier") == 1664525
                     and g[0].get("increment") == 1013904223 and g[0].get("confidence") == "high", g[0])
                lc, vc = mem["loop_counter"], mem["vsync_counter"]
                T.ok("loop_counter and vsync_counter: confidence high, told apart by the writer's context",
                     lc[0]["confidence"] == "high" and vc[0]["confidence"] == "high"
                     and vc[0].get("interrupt_context") is True and lc[0].get("interrupt_context") is False
                     and int(vc[0]["addr"], 16) == M["vsync_counter"] and len(vc) == 1, [lc[0], vc[0]])
                true3 = {M["loop_counter"], M["gp_counter"], M["scratch_counter"]}
                T.ok("loop_counter: the three true counters of passes (main memory, through gp, the scratchpad) and "
                     "nothing else, each +1 on every tick in both states and over the free run, confidence high",
                     {int(x["addr"], 16) for x in lc} == true3 and all(
                         x["confidence"] == "high" and len(x["runs"]) == 2 and all(m["plus_one"] == m["ticks"] for m in x["runs"])
                         and x["free_run"]["step"] == x["free_run"]["ticks"] for x in lc), [brief(x) for x in lc])
                sc = next((x for x in lc if int(x["addr"], 16) == M["scratch_counter"]), {})
                T.ok("the scratchpad counter has a writer on the main loop's stack (a write watch works there), and "
                     "changing after the vsync start does not make it a vsync counter",
                     sc.get("stack") == "main" and sc.get("writes_per_tick") == 1 and sc.get("changes") == "after the vsync"
                     and sc.get("region") == "ee_scratch", brief(sc) if sc else None)
                rj = [x for x in mem.get("rejected", []) if int(x["addr"], 16) == M["decoy"]]
                T.ok("the decoy (+1 on 31 passes of 32) is rejected, with the count that shows it",
                     len(rj) == 1 and "not a counter" in rj[0]["why"] and rj[0]["runs"][0]["plus_one"] < rj[0]["runs"][0]["ticks"]
                     and not any(int(x["addr"], 16) == M["decoy"] for x in lc + vc), rj[0]["why"] if rj else None)
                # The pad chain.
                kinds = {int(x["addr"], 16): (x["kind"], x["role"], x["form"], x["polarity"], x["latency_ticks"], x.get("link"))
                         for x in pad.get("words", [])}
                want = {M["pad_raw"]: ("raw", "held", "direct", "active_low", [1, 1], 1),
                        M["pad_raw_copy"]: ("raw", "held", "direct", "active_low", [1, 1], 1),
                        M["pad"]: ("game", "held", "byteswapped", "active_high", [2, 2], 2),
                        M["pad_prev"]: ("game", "held", "byteswapped", "active_high", [3, 3], 3),
                        M["pad_pressed"]: ("edge", "pressed", "byteswapped", "active_high", [2, 2], 2)}
                T.ok("pad chain: every word of the chain with its kind, role, bit order, polarity, latency and link",
                     kinds == want, [kinds.get(k) for k in want])
                T.ok("pad chain: three links (1, 2 and 3 ticks) with their raw, game and edge words",
                     pad.get("chain") == [{"link": 1, "latency_ticks": 1, "raw_words": 2, "game_words": 0, "edge_words": 0},
                                          {"link": 2, "latency_ticks": 2, "raw_words": 0, "game_words": 1, "edge_words": 1},
                                          {"link": 3, "latency_ticks": 3, "raw_words": 0, "game_words": 1, "edge_words": 0}],
                     pad.get("chain"))
                T.ok("pad: the proposal is the program's own word (not the raw one that shows a button a tick earlier), "
                     "confidence high, and the reply says which link it is and why",
                     pad.get("found") and int(pad["chosen"], 16) == M["pad"] and pad["link_kind"] == "game" and pad["link"] == 2
                     and pad["latency_ticks"] == 2 and pad["first_shown_after_ticks"] == 1 and pad["confidence"] == "high"
                     and "both are true" in pad.get("latency_note", "") and "reads 1 for pressed" in pad["which_word"]
                     and r["pad"]["latency_ticks"] == 2, {k: pad.get(k) for k in ("chosen", "link", "link_kind", "confidence")})
                v = pad.get("verification") or {}
                T.ok("pad: in the second run (another schedule: one button, both, the other) every word's history is "
                     "the predicted one", v.get("words") == 5 and v.get("as_predicted") == 5
                     and all(x["verified"] for x in pad["words"]), v)
            # The draft.
            T.ok("a draft profile and the evidence were written under the instance root",
                 bool(r.get("draft")) and Path(r["draft"]).is_file() and Path(r["evidence"]).is_file()
                 and inst.root in Path(r["draft"]).parents, r.get("draft"))
            if r.get("draft"):
                d = Profile.load(r["draft"])
                T.ok("the draft loads as a profile, is marked as a draft and carries the running game's crc",
                     d.extra.get("draft") is True and d.crc == int(c.call("hello")["game"]["crc"], 16)
                     and "DRAFT" in d.name, d.summary())
                if not own_game:
                    same = d.tick_pc == p.tick_pc and all(d.addr(n) == p.addr(n) for n in ("vsync_counter", "rng", "pad"))
                    T.ok("the draft equals the program's own profile where they overlap (its loop counter is one of "
                         "the three true ones), with the pad word and its latency", same
                         and d.addr("loop_counter") in true3 and d.pad["latency_ticks"] == 2 and d.pad["memory"] == "pad",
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
            # profile verify: the profile itself, by experiment.
            v = discover.verify_profile(c, inst.root, p, buttons=buttons)
            st2, after2 = c.call("state"), c.call("hash_regions")
            for name, f in v["fields"].items():
                T.metric(f"verify {name}", {k: x for k, x in f.items() if k != "words"})
                for wd in f.get("words", []):
                    T.metric(f"verify {name} word +{wd['offset']}", wd["buttons"])
            T.ok("profile verify: every field of the profile passes its experiment (tick PC, counters, pad word and "
                 "latency)", v["ok"] and not v["failed"], {"passed": v["passed"], "failed": v["failed"]})
            T.ok("profile verify applies nothing: tick PC, checkpoints and the machine state are as before",
                 st2["tick_pc"] == st_before["tick_pc"] and after2["root_hash"] == before["root_hash"]
                 and st2["ee_cycle"] == st_before["ee_cycle"]
                 and not [x for x in c.call("checkpoint_list").get("checkpoints", []) if "verify" in str(x)], st2["tick_pc"])
            if not own_game:
                raw = json.loads(Path(a.profile).read_text())
                wrong = json.loads(json.dumps(raw))
                wrong["memory"]["loop_counter"] = raw["memory"]["decoy"]
                wrong["memory"]["vsync_counter"] = raw["memory"]["rng"]
                wrong["pad"]["latency_ticks"] = 3
                vw = discover.verify_profile(c, inst.root, Profile(wrong), buttons=buttons)["fields"]
                T.ok("profile verify fails what is wrong and says what it measured: the decoy as loop counter (+1 on "
                     "fewer ticks than measured), a word that is no counter, a pad latency of 3 where it is 2",
                     vw["tick.pc"]["ok"] and vw["memory.loop_counter"]["ok"] is False
                     and vw["memory.loop_counter"]["as_expected"] < vw["memory.loop_counter"]["ticks"]
                     and vw["memory.vsync_counter"]["ok"] is False and vw["pad"]["ok"] is False
                     and vw["pad"]["measured_latency_ticks"] == 2 and "profile says 3" in vw["pad"]["why"],
                     {k: {x: f.get(x) for x in ("ok", "as_expected", "ticks", "why")} for k, f in vw.items()})
                wrong = json.loads(json.dumps(raw))
                wrong["memory"]["pad"] = raw["memory"]["pad_pressed"]
                wrong["tick"]["pc"] = f"0x{p.tick_pc + 0x1000:08x}"
                vw = discover.verify_profile(c, inst.root, Profile(wrong), buttons=buttons)["fields"]
                T.ok("profile verify: a tick PC that is never passed fails within its time-out and the rest is "
                     "reported as not checked", vw["tick.pc"]["ok"] is False and "not passed" in vw["tick.pc"]["why"]
                     and vw["pad"]["ok"] is None and vw["memory.loop_counter"]["ok"] is None, vw)
                wrong["tick"]["pc"] = raw["tick"]["pc"]
                vw = discover.verify_profile(c, inst.root, Profile(wrong), buttons=buttons)["fields"]
                T.ok("profile verify: an edge word named as the pad word fails (it does not stay on while the button "
                     "is held)", vw["pad"]["ok"] is False and "followed both buttons" in vw["pad"]["why"], vw["pad"].get("why"))
                # A controller that is not neutral when discovery starts (a state saved in the middle of a
                # move): the pad word must still be found, the reply says what it saw.
                c.call("set_tick_pc", pc=p.tick_pc)
                c.step_ticks(4, pad={"buttons": 0x0010 | 0x4000, "port": 0})
                c.call("set_tick_pc", pc=0)
                r2 = discover.discover(c, inst.root, out="discover-held", skip=("counters", "rng"), verify_ticks=60,
                                       buttons=buttons, restore=False)
                e2 = json.loads(Path(r2["evidence"]).read_text())["pad"]
                T.ok("pad: started with buttons held, the same word and latency are found, and the reply says the "
                     "controller was not neutral", e2.get("found") and int(e2["chosen"], 16) == M["pad"]
                     and e2["latency_ticks"] == 2 and e2["confidence"] == "high" and "not neutral" in e2.get("pad_before_note", ""),
                     {k: e2.get(k) for k in ("found", "latency_ticks", "confidence", "pad_before")})
                # Without the stand-in nothing writes the chain's first word: no pad block.
                r3 = discover.discover(raw_client, inst.root, out="discover-nopad", skip=("counters", "rng"),
                                       verify_ticks=60, buttons=buttons)
                e3 = json.loads(Path(r3["evidence"]).read_text())["pad"]
                T.ok("pad: 'no pad block found', with what was searched and the reasons (nothing feeds the program's "
                     "pad chain here)", e3.get("found") is False and "no pad block found" in e3.get("note", "")
                     and "scratchpad" in e3["note"] and r3["pad"] == {"found": False, "note": e3["note"]}
                     and "pad" not in Profile.load(r3["draft"]).memory, e3.get("note"))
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
