# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: MIT
"""profile discover: propose a per-game profile for a running game, with evidence.

A new game has no profile, and the first hour on it used to be the manual
procedure of agent/docs/PROFILES.md.  This module runs that procedure against a
game that is in a steady state (a menu or gameplay) and proposes, each with its
evidence and a confidence, never silently:

  tick PC          the main-loop top: a loop head that runs once per game frame,
                   is entered through its own back edge on every pass, and is the
                   loop the most once-per-frame code runs under.  The winner is
                   verified by arming it: one exact stop per frame over a few
                   hundred frames, in every state the caller gives.
  loop_counter     RAM words that go up by exactly one per tick.
  vsync_counter    RAM words that go up by one per vsync (written in interrupt
                   context, or by the number of vsyncs a tick took).
  pad              words that follow a button in a controlled press / hold /
                   release experiment with two buttons, and the delay in ticks
                   between setting the pad and the first change (pad.latency_ticks).
  rng              a word updated by a linear congruential step (or, with low
                   confidence, one that changes every tick with no pattern).

The result is a DRAFT profile (schema pcsx2-agent-profile/1, serial and crc from
`hello`) and an evidence file beside it, both under the instance's root folder.
Nothing is applied: the tick PC that was set before, the caller's probes and the
machine state (a checkpoint taken first) are put back.  Review the draft, then
load it (`Profile.load`, `pcsx2_profile {action:"load"}`).

How candidates are found, in short: every loop head (the target of a backward
branch) and every function entry (the target of a `jal`) in the code that is in
EE RAM gets an inline count probe (no observer effect); the game runs two
windows of vsyncs; the PCs that share the most common hit count are the
once-per-frame code.  A second window logs the stack pointer at those PCs and
counts each loop's back edge.

    python3 -m pcsx2dbg.discover --port 21512                     # a running, paused or running instance
    python3 -m pcsx2dbg.discover --iso /path/game.iso --settle-vsyncs 1800 [--state menu.p2s --state play.p2s]

MCP: pcsx2_profile {action:"discover"}.  Standard library only.
"""
from __future__ import annotations

import argparse
import bisect
import json
import math
import struct
import sys
import time
from collections import Counter
from pathlib import Path

from ._version import __version__
from .profile import SCHEMA

RAM_LO, RAM_HI = 0x00100000, 0x02000000      # user memory of the EE (the kernel lies below)
SCRATCH_LO, SCRATCH_LEN = 0x70000000, 0x4000
PAGE = 4096
M32 = 0xFFFFFFFF
JR_RA = bytes.fromhex("0800e003")            # `jr ra`: every function has one
MAX_PROBES = 60000                           # per batch (the engine holds 65536)
BUTTONS = {"select": 0x0001, "l3": 0x0002, "r3": 0x0004, "start": 0x0008, "up": 0x0010, "right": 0x0020,
           "down": 0x0040, "left": 0x0080, "l2": 0x0100, "r2": 0x0200, "l1": 0x0400, "r1": 0x0800,
           "triangle": 0x1000, "circle": 0x2000, "cross": 0x4000, "square": 0x8000}


class DiscoverError(RuntimeError):
    """Discovery cannot run here; the message says what to do."""


def _hx(v: int) -> str:
    return f"0x{v:08x}"


def button_mask(b) -> int:
    """A button as a libpad mask: a name ("l2"), a number or a "0x..." string; exactly one bit."""
    if isinstance(b, str) and b.lower() in BUTTONS:
        return BUTTONS[b.lower()]
    try:
        m = int(b, 0) if isinstance(b, str) else int(b)
    except (TypeError, ValueError):
        m = 0
    if m <= 0 or m > 0xFFFF or m & (m - 1):
        raise DiscoverError(f"button {b!r}: one of {', '.join(BUTTONS)} or a one-bit libpad mask (0x4000 = cross)")
    return m


# ---------------------------------------------------------------- static scan


def scan_code(ram: bytes, base: int = RAM_LO, wide: bool = False) -> dict:
    """Loop heads and function entries in the code that is in `ram`.

    Code pages are the 4 KiB pages that hold a `jr ra`, the two pages before
    each, and gaps of up to 64 KiB between them (`wide`: every page that is not
    empty).  Returns {heads: {target: [(branch_pc, conditional)]}, entries:
    {jal targets}, code_pages, ranges}.  Words that only look like branches
    (data between functions) cost a probe that never fires and nothing else."""
    npages = len(ram) // PAGE
    code = bytearray(npages)
    if wide:
        zero = bytes(PAGE)
        for p in range(npages):
            if ram[p * PAGE:(p + 1) * PAGE] != zero:
                code[p] = 1
    else:
        marks = []
        pos = ram.find(JR_RA)
        while pos >= 0:
            if not pos & 3 and (not marks or marks[-1] != pos // PAGE):
                marks.append(pos // PAGE)
            pos = ram.find(JR_RA, pos + 1)
        for k, m in enumerate(marks):
            lo = max(m - 2, 0)
            if k and m - marks[k - 1] <= 16:
                lo = marks[k - 1]
            for p in range(lo, m + 1):
                code[p] = 1
    heads: dict[int, list] = {}
    entries: set[int] = set()
    end = base + len(ram)
    fmt = f"<{PAGE // 4}I"
    for p in range(npages):
        if not code[p]:
            continue
        a0 = base + p * PAGE
        for i, w in enumerate(struct.unpack_from(fmt, ram, p * PAGE)):
            op = w >> 26
            if op > 23 or op == 0 or 7 < op < 17 or 17 < op < 20:
                continue
            a = a0 + 4 * i
            if op == 2 or op == 3:
                t = ((a + 4) & 0xF0000000) | ((w & 0x03FFFFFF) << 2)
                if op == 3:
                    if base <= t < end:
                        entries.add(t)
                elif base <= t <= a:
                    heads.setdefault(t, []).append((a, False))
                continue
            rs, rt = (w >> 21) & 31, (w >> 16) & 31
            if op == 1:
                if rt > 3:
                    continue
                cond = not (rt == 1 and rs == 0)
            elif op == 17:
                if rs != 8:
                    continue
                cond = True
            else:
                cond = not ((op == 4 or op == 20) and rs == rt)
            off = w & 0xFFFF
            t = a + 4 + ((off - 0x10000 if off & 0x8000 else off) << 2)
            if base <= t <= a:
                heads.setdefault(t, []).append((a, cond))
    ranges, start = [], None
    for p in range(npages + 1):
        on = p < npages and code[p]
        if on and start is None:
            start = p
        elif not on and start is not None:
            ranges.append([_hx(base + start * PAGE), _hx(base + p * PAGE)])
            start = None
    return {"heads": heads, "entries": entries, "code_pages": sum(code), "ranges": ranges}


# ---------------------------------------------------------------- engine helpers


class _Ctx:
    """One discovery run: the client, the instance root, the output folder and
    what must be undone at the end."""

    def __init__(self, client, root: Path, out: str, log=None):
        self.c = client
        self.root = Path(root)
        self.out = out.strip("/") or "discover"
        self.dir = self.root / self.out
        self.dir.mkdir(parents=True, exist_ok=True)
        self.log = log or (lambda msg: None)
        self.probe_ids: list[int] = []
        self.watch_ids: list[int] = []
        self.seq = 0

    def rel(self, name: str) -> str:
        return f"{self.out}/{name}"

    # probes -----------------------------------------------------------
    def add_probes(self, pcs: list[int], action: str = "count", path: str | None = None) -> None:
        for i in range(0, len(pcs), MAX_PROBES):
            kw = {"path": path} if path else {}
            r = self.c.call("probe_add", pcs=pcs[i:i + MAX_PROBES], action=action, label="discover", **kw)
            self.probe_ids += r.get("ids", [])

    def remove_probes(self) -> None:
        for i in range(0, len(self.probe_ids), MAX_PROBES):
            self.c.call("probe_remove", ids=self.probe_ids[i:i + MAX_PROBES])
        self.probe_ids = []

    def hits(self) -> dict[int, int]:
        self.seq += 1
        name = self.rel(f"probes{self.seq}.json")
        self.c.call("probe_list", hit_only=True, symbols=False, path=name)
        f = self.root / name
        rows = json.loads(f.read_text() or "[]")
        f.unlink()
        return {int(r["pc"], 16): int(r["hits"]) for r in rows if r.get("cpu", "ee") == "ee"}

    def run_vsyncs(self, n: int) -> dict:
        # Thousands of inline probes slow a game down: allow for it.
        return self.c.call("run", until={"vsyncs": n}, timeout_s=900, timeout=960)["stop"]

    def step(self, **kw) -> dict:
        return self.c.step_ticks(timeout_s=kw.pop("timeout_s", 60), **kw)

    def to_vsync(self, reads: list) -> list[int]:
        """Run to the next vsync start and read u32s there."""
        r = self.c.call("step_ticks", until={"vsyncs": 1}, reads=reads, read_format="hex", timeout_s=60)
        return [int.from_bytes(bytes.fromhex(x), "little") for x in r["reads"]]

    # memory -----------------------------------------------------------
    def snapshot(self) -> list[tuple[int, bytes]]:
        return [(RAM_LO, self.c.read(RAM_LO, RAM_HI - RAM_LO)), (SCRATCH_LO, self.c.read(SCRATCH_LO, SCRATCH_LEN))]

    def watch_writes(self, addrs: list[int], ticks: int) -> dict[int, list[dict]]:
        """Every CPU write to each u32 at `addrs` (at most 16) over `ticks` ticks:
        {addr: [{seq, tick, pc, sp, size, old, new}]}."""
        self.seq += 1
        name = self.rel(f"memwatch{self.seq}.bin")
        addrs = addrs[:16]
        for a in addrs:
            self.watch_ids.append(self.c.call("memwatch_add", start=a, len=4, access="w", path=name)["id"])
        try:
            self.step(ticks=ticks, timeout_s=120)
        finally:
            self.remove_watches()
        out: dict[int, list[dict]] = {a: [] for a in addrs}
        f = self.root / name
        data = _read_records(f, 96)
        f.unlink(missing_ok=True)
        for o in range(0, len(data), 96):
            seq, _vs, tick, _w, size, flags, _cyc, pc, _ra, addr, sp, old, new = struct.unpack_from(
                "<IIIHBBQIIII16s16s", data, o)
            word = addr & 0x1FFFFFFC if addr < 0x70000000 or addr >= 0x80000000 else addr & ~3
            if not flags & 1 or word not in out:
                continue
            out[word].append({"seq": seq, "tick": tick, "pc": pc, "sp": sp, "size": size,
                              "old": int.from_bytes(old[:size], "little"), "new": int.from_bytes(new[:size], "little")})
        return out

    def remove_watches(self) -> None:
        for i in self.watch_ids:
            self.c.call("memwatch_remove", id=i, check=False)
        self.watch_ids = []


def _read_records(f: Path, size: int) -> bytes:
    """A record file the engine has just closed (its writer flushes in the background)."""
    last = -1
    for _ in range(50):
        n = f.stat().st_size if f.exists() else -1
        if n >= 0 and n == last and n % size == 0:
            break
        last = n
        time.sleep(0.05)
    data = f.read_bytes() if f.exists() else b""
    return data[:len(data) - len(data) % size]


def _changed_pages(a: bytes, b: bytes) -> list[int]:
    return [o for o in range(0, len(a) - len(a) % PAGE, PAGE) if a[o:o + PAGE] != b[o:o + PAGE]]


def word_series(snaps: list[list[tuple[int, bytes]]]):
    """(address, values) of every u32 that differs between each pair of consecutive snapshots."""
    fmt = f"<{PAGE // 4}I"
    for r in range(len(snaps[0])):
        base = snaps[0][r][0]
        bufs = [s[r][1] for s in snaps]
        pages = set(_changed_pages(bufs[0], bufs[1]))
        for k in range(1, len(bufs) - 1):
            pages &= set(_changed_pages(bufs[k], bufs[k + 1]))
        for o in sorted(pages):
            cols = [struct.unpack_from(fmt, b, o) for b in bufs]
            c0, c1 = cols[0], cols[1]
            for i in range(PAGE // 4):
                if c0[i] == c1[i]:
                    continue
                vals = [c[i] for c in cols]
                if all(vals[k] != vals[k + 1] for k in range(1, len(vals) - 1)):
                    yield base + o + 4 * i, vals


# ---------------------------------------------------------------- the tick PC


def frame_groups(h1: dict[int, int], h2: dict[int, int], w1: int, w2: int, top: int = 3) -> list[dict]:
    """The most common (hits in window 1, hits in window 2) pairs among PCs that
    ran between once per 8 vsyncs and once per vsync, each with the PCs within
    one hit of it.  Code that runs once per game frame shares one pair, whatever
    the game's frame rate is."""
    pairs = Counter()
    for pc, a in h1.items():
        b = h2.get(pc, 0)
        if w1 / 8 <= a <= w1 + 1 and w2 / 8 <= b <= w2 + 1:
            pairs[(a, b)] += 1
    groups: list[dict] = []
    used: set = set()
    while pairs and len(groups) < top:
        def near(center):
            return [p for p in pairs if abs(p[0] - center[0]) <= 1 and abs(p[1] - center[1]) <= 1 and p not in used]
        best = max((p for p in pairs if p not in used), key=lambda p: (sum(pairs[q] for q in near(p)), pairs[p]),
                   default=None)
        if best is None:
            break
        members = near(best)
        size = sum(pairs[q] for q in members)
        used.update(members)
        groups.append({"hits": list(best), "per_vsync": round((best[0] + best[1]) / (w1 + w2), 4), "pcs": size})
        if size < 2 and groups[:-1]:
            groups.pop()
            break
    return groups


def in_group(g: dict, a: int, b: int) -> bool:
    return abs(a - g["hits"][0]) <= 1 and abs(b - g["hits"][1]) <= 1


def rank_tick_candidates(cands: list[dict]) -> list[dict]:
    """Score and order tick-PC candidates (pure: the evidence is in each dict).

    A loop head scores for: being in the largest once-per-frame group; being
    entered through its back edge on every pass without ever falling out of it
    (the loop itself iterates once per frame; a `while` whose body runs once per
    frame is entered the same way but leaves each time); a constant stack
    pointer; and, most of all, the
    amount of once-per-frame code that runs deeper on the same stack
    (`stack_mates`): the main loop is the one everything else runs under.
    Function entries are fallbacks and rank below every loop head that iterates."""
    for c in cands:
        why = []
        s = 0.0
        if c.get("group") == 0:
            s += 4
            why.append("runs once per game frame (the largest group of equally frequent code)")
        elif c.get("group") is not None:
            s += 1
            why.append(f"runs at a steady rate, but in a smaller group of code (group {c['group']})")
        if c.get("kind") == "loop":
            if c.get("never_left"):
                s += 6
                why.append(f"entered through its back edge on {c.get('back_taken')} of {c.get('hits_detail')} passes "
                           "and never left: the loop iterates once per frame")
            elif c.get("entered_by_back_edge"):
                why.append(f"entered through its back edge, but left again {c.get('left')} times in "
                           f"{c.get('hits_detail')} passes: a loop that runs one pass per frame inside something else")
            elif c.get("hits_detail"):
                why.append(f"its back edge was taken on only {c.get('back_taken')} of {c.get('hits_detail')} passes")
        else:
            why.append("a function entry called once per frame (no loop head qualified better)")
        if c.get("sp_constant"):
            s += 2
            why.append("the stack pointer is the same on every pass")
        mates = c.get("stack_mates") or 0
        if mates:
            s += math.log2(1 + mates)
            why.append(f"{mates} once-per-frame PCs run deeper on the same stack")
        c["score"] = round(s, 2)
        c["why"] = why
    cands.sort(key=lambda c: (-c["score"], -(c.get("sp") or 0), c["pc"]))
    return cands


def find_tick_candidates(ctx: _Ctx, windows=(60, 120), detail_vsyncs: int = 24, wide: bool = False) -> dict:
    c = ctx.c
    ctx.log("scanning the code in EE RAM for loop heads and function entries")
    scan = scan_code(c.read(RAM_LO, RAM_HI - RAM_LO), RAM_LO, wide)
    heads, entries = scan["heads"], scan["entries"]
    pcs = sorted(set(heads) | entries)
    info = {"scan": {"code_pages": scan["code_pages"], "ranges": scan["ranges"][:32], "loop_heads": len(heads),
                     "function_entries": len(entries), "wide": wide},
            "windows": list(windows), "groups": [], "candidates": []}
    if not pcs:
        info["note"] = ("no code found in EE RAM 0x00100000-0x02000000 (no `jr ra`): is the game's executable "
                        "loaded yet? Run further, or pass wide:true")
        return info
    w1, w2 = windows
    first: dict[int, int] = {}
    executed = 0
    for i in range(0, len(pcs), MAX_PROBES):
        batch = pcs[i:i + MAX_PROBES]
        ctx.log(f"counting {len(batch)} PCs over {w1} vsyncs")
        ctx.add_probes(batch)
        b0 = ctx.hits()
        ctx.run_vsyncs(w1)
        b1 = ctx.hits()
        ctx.remove_probes()
        for pc in batch:
            n = b1.get(pc, 0) - b0.get(pc, 0)
            executed += n > 0
            if w1 / 8 - 1 <= n <= w1 + 1:
                first[pc] = n
    # The second window counts only what ran at a plausible rate in the first
    # (the hot inner loops no longer carry a probe, so it runs at full speed).
    kept = sorted(first)
    ctx.log(f"counting the {len(kept)} PCs that ran at most once per vsync over {w2} more vsyncs")
    h1: dict[int, int] = {}
    h2: dict[int, int] = {}
    if kept:
        ctx.add_probes(kept)
        b0 = ctx.hits()
        ctx.run_vsyncs(w2)
        b1 = ctx.hits()
        ctx.remove_probes()
        for pc in kept:
            h1[pc], h2[pc] = first[pc], b1.get(pc, 0) - b0.get(pc, 0)
    info["executed"] = executed
    groups = frame_groups(h1, h2, w1, w2)
    info["groups"] = groups
    if not groups:
        info["note"] = ("no code ran at a steady rate of at most once per vsync: the game may be loading or "
                        "playing a movie; bring it to a menu or gameplay and run discovery again")
        return info
    # Finalists: loop heads of the groups, and the function entries of the largest one.
    fin: dict[int, dict] = {}
    for gi, g in enumerate(groups):
        n = 0
        for pc in heads:
            if pc in h1 and pc not in fin and in_group(g, h1[pc], h2[pc]):
                fin[pc] = {"pc": pc, "kind": "loop", "group": gi, "hits": [h1[pc], h2[pc]]}
                n += 1
        g["loop_heads"] = n
    loops = sorted(fin)[:1500]
    funcs = sorted(pc for pc in entries if pc in h1 and pc not in fin and in_group(groups[0], h1[pc], h2[pc]))[:4000]
    for pc in funcs:
        fin[pc] = {"pc": pc, "kind": "function", "group": 0, "hits": [h1[pc], h2[pc]]}
    edge_pcs: set[int] = set()
    for pc in loops:
        for src, cond in heads[pc][:8]:
            edge_pcs.add(src)
            if cond:
                edge_pcs.add(src + 8)
    ctx.log(f"detail pass: {len(loops)} loop heads and {len(funcs)} function entries over {detail_vsyncs} vsyncs")
    trace = ctx.rel("calltrace.bin")
    ctx.add_probes(loops + funcs, "log", trace)
    ctx.add_probes(sorted(edge_pcs - set(loops) - set(funcs)))
    e0 = ctx.hits()
    ctx.run_vsyncs(detail_vsyncs)
    e1 = ctx.hits()
    ctx.remove_probes()
    data = _read_records(ctx.root / trace, 64)
    (ctx.root / trace).unlink(missing_ok=True)
    sps: dict[int, Counter] = {}
    for o in range(0, len(data), 64):
        pc, _ra, sp = struct.unpack_from("<III", data, o + 24)
        sps.setdefault(pc, Counter())[sp] += 1
    edge = {pc: e1.get(pc, 0) - e0.get(pc, 0) for pc in set(e1) | set(e0)}
    sp_of = {pc: cnt.most_common(1)[0][0] for pc, cnt in sps.items()}
    all_sps = sorted(sp_of.values())
    for pc, d in fin.items():
        if pc in sps:
            d["sp"] = sp_of[pc]
            d["sp_constant"] = len(sps[pc]) == 1
            d["stack_mates"] = bisect.bisect_right(all_sps, d["sp"]) - bisect.bisect_right(all_sps, d["sp"] - 0x10000) - 1
        if d["kind"] != "loop":
            continue
        d["hits_detail"] = edge.get(pc, 0)
        taken, eds = 0, []
        for src, cond in heads[pc][:8]:
            ex = edge.get(src, 0)
            ft = edge.get(src + 8, 0) if cond else 0
            taken += max(ex - ft, 0)
            eds.append({"branch": _hx(src), "conditional": cond, "executed": ex, "fell_through": ft})
        d["back_edges"] = eds
        d["back_taken"] = taken
        d["span"] = max(s for s, _ in heads[pc]) + 8 - pc
        d["entered_by_back_edge"] = bool(d["hits_detail"]) and taken >= d["hits_detail"] - 1
        # Leaving = the last back edge, when every back edge is conditional, falling through.
        last = max(heads[pc][:8])
        d["left"] = edge.get(last[0] + 8, 0) if all(cond for _, cond in heads[pc][:8]) else 0
        d["never_left"] = d["entered_by_back_edge"] and d["left"] == 0
    ranked = rank_tick_candidates([d for d in fin.values() if d["kind"] == "loop"])
    fallback = sorted((d for d in fin.values() if d["kind"] == "function" and d.get("sp_constant")),
                      key=lambda d: -d.get("sp", 0))[:3]
    info["candidates"] = ranked + rank_tick_candidates(fallback)
    info["finalists"] = {"loop_heads": len(loops), "function_entries": len(funcs)}
    info["functions"] = [[_hx(d["pc"]), _hx(d["sp"]) if "sp" in d else None] for d in fin.values() if d["kind"] == "function"]
    return info


def verify_tick(ctx: _Ctx, pc: int, ticks: int = 300, first_timeout_s: float = 10.0) -> dict:
    """Arm `pc` as the tick PC and step `ticks` ticks one at a time: every stop
    must be a tick stop at that PC, and at least one vsync must pass between
    two stops (once per frame, never twice).  `path_may_run_through` is the
    engine's answer (0.10.0) to whether arming this PC is timing-neutral:
    false = every path reaches it by a branch or jump.  (A stop's `exact`
    field is not looked at: it is true for every stop but a timed-out halt.)"""
    c = ctx.c
    armed = c.call("set_tick_pc", pc=pc, cpu="ee", reset=True)
    deltas: Counter = Counter()
    bad: list[str] = []
    last = None
    done = 0
    for i in range(ticks):
        r = ctx.step(ticks=1, timeout_s=first_timeout_s if i == 0 else 60)
        st = r["stop"]
        if st.get("reason") != "tick" or int(str(st.get("pc")), 16) != pc:
            bad.append(f"stop {i}: reason {st.get('reason')} at {st.get('pc')}")
            break
        if last is not None:
            deltas[st["vsync"] - last] += 1
        last = st["vsync"]
        done += 1
    total = sum(deltas.values())
    mode = deltas.most_common(1)[0] if deltas else (None, 0)
    out = {"pc": _hx(pc), "ticks": done, "asked": ticks, "vsyncs_per_tick": {str(k): v for k, v in sorted(deltas.items())},
           "twice_in_a_frame": deltas.get(0, 0), "steady_share": round(mode[1] / total, 4) if total else 0.0,
           "path_may_run_through": armed.get("path_may_run_through"), "problems": bad}
    out["ok"] = bool(not bad and done == ticks and total and not deltas.get(0) and mode[1] / total >= 0.9)
    return out


# ---------------------------------------------------------------- counters and the generator


def lcg_fit(vals: list[int]) -> tuple[int, int] | None:
    """(a, c) with x' = a*x + c (mod 2^32) for every consecutive pair of `vals` (4 or more), else None."""
    if len(vals) < 4:
        return None
    d = [(vals[i + 1] - vals[i]) & M32 for i in range(len(vals) - 1)]
    for i in range(len(d) - 1):
        if d[i] & 1:
            a = (d[i + 1] * pow(d[i], -1, 1 << 32)) & M32
            break
    else:
        return None
    k = (vals[1] - a * vals[0]) & M32
    if a in (0, 1) or any((a * vals[i] + k) & M32 != vals[i + 1] for i in range(len(vals) - 1)):
        return None
    return a, k


def lcg_fit_pairs(pairs: list[tuple[int, int]]) -> tuple[int, int] | None:
    """(a, c) with new = a*old + c (mod 2^32) for every (old, new) pair (4 or more), else None."""
    if len(pairs) < 4:
        return None
    for i in range(len(pairs) - 1):
        do = (pairs[i + 1][0] - pairs[i][0]) & M32
        if do & 1:
            a = ((pairs[i + 1][1] - pairs[i][1]) * pow(do, -1, 1 << 32)) & M32
            break
    else:
        return None
    k = (pairs[0][1] - a * pairs[0][0]) & M32
    if a in (0, 1) or any((a * o + k) & M32 != n for o, n in pairs):
        return None
    return a, k


def find_counters_and_rng(ctx: _Ctx, loop_sp: int | None, steps: int = 4, want_rng: bool = True) -> dict:
    """With the tick armed: snapshots at consecutive ticks, then the phase of each
    candidate against the vsync, then who writes the best ones."""
    snaps = [ctx.snapshot()]
    vs = [ctx.c.call("state")["vsync"]]
    for _ in range(steps):
        vs.append(ctx.step(ticks=1)["stop"]["vsync"])
        snaps.append(ctx.snapshot())
    dv = [vs[i + 1] - vs[i] for i in range(steps)]
    plus1, plusv, volatile = [], [], []
    for addr, vals in word_series(snaps):
        d = [(vals[i + 1] - vals[i]) & M32 for i in range(steps)]
        if all(x == 1 for x in d):
            plus1.append((addr, vals[-1]))
        elif d == dv:
            plusv.append((addr, vals[-1]))
        elif want_rng and len(set(d)) > 1:
            volatile.append((addr, vals))
    del snaps
    out: dict = {"vsyncs_per_tick": dv, "plus_one_per_tick": len(plus1), "plus_vsyncs_per_tick": len(plusv)}
    # Phase: where in the frame does each candidate change?  T = tick stop, V = the next vsync start.
    cand = sorted(plus1, key=lambda t: (-t[1] if t[1] < 1 << 31 else 1, t[0]))[:96] + plusv[:32]
    per_tick = {a for a, _ in plus1}
    phase: dict[int, Counter] = {a: Counter() for a, _ in cand}
    reads = [[a, 4] for a, _ in cand]
    if reads:
        prev = None
        for _ in range(6):
            t = [int.from_bytes(b, "little") for b in ctx.step(ticks=1, reads=reads)["data"]]
            v = ctx.to_vsync(reads)
            for i, (a, _) in enumerate(cand):
                if prev is not None and t[i] != prev[i]:
                    phase[a]["after_vsync"] += 1
                if v[i] != t[i]:
                    phase[a]["before_vsync"] += 1
            prev = v
        ctx.step(ticks=1)
    rows = []
    for a, val in cand:
        ph = phase[a]
        rows.append({"addr": a, "value": val, "per": "tick" if a in per_tick else "vsync",
                     "changes": "before the vsync" if ph["before_vsync"] and not ph["after_vsync"] else
                     "after the vsync" if ph["after_vsync"] and not ph["before_vsync"] else "mixed"})
    # Who writes each candidate, how often, and on which stack: the main loop's
    # own (within 1 MiB below the loop's stack pointer), the kernel's (an
    # interrupt handler called by the BIOS), or another one (a thread, or a
    # handler the game runs on a stack of its own).
    ram = [r["addr"] for r in rows if r["addr"] < RAM_HI]
    writes: dict[int, list[dict]] = {}
    for i in range(0, len(ram), 16):
        writes.update(ctx.watch_writes(ram[i:i + 16], 3))
    for r in rows:
        w = writes.get(r["addr"])
        r["stack"] = None
        if w is None:
            continue
        r["writes_per_tick"] = round(len(w) / max(len({x["tick"] for x in w}), 1), 2) if w else 0
        if w:
            sp = w[0]["sp"]
            r["writer_pc"] = _hx(w[0]["pc"])
            r["writers"] = len({x["pc"] for x in w})
            r["stack"] = ("kernel" if (sp & 0x1FFFFFFF) < RAM_LO else
                          "main" if loop_sp and 0 <= loop_sp - sp < 0x100000 else "other")
            r["interrupt_context"] = r["stack"] == "kernel"
            if r["stack"] == "main":
                r["depth_below_loop"] = loop_sp - sp
        else:
            r["note"] = "no CPU write seen in 3 ticks (written by DMA, or not written while watched)"
    all1 = all(x == 1 for x in dv)
    one = lambda r: r.get("writes_per_tick") == 1                                   # noqa: E731
    big = lambda r: -r["value"] if r["value"] < 1 << 31 else 1                      # noqa: E731
    tick_rows = [r for r in rows if r["per"] == "tick"]
    if all1:
        # Every tick took one vsync, so both kinds count alike: the writer's stack tells them apart.
        loops = [r for r in tick_rows if r["stack"] == "main" or (r["stack"] is None and r["changes"] == "before the vsync")]
        vsyncs = [r for r in tick_rows if r["stack"] in ("kernel", "other")
                  or (r["stack"] is None and r["changes"] != "before the vsync")]
        out["note"] = ("every tick took one vsync, so a per-tick and a per-vsync counter count alike here: they are "
                       "told apart by the stack of the code that writes them (the main loop's, or an interrupt "
                       "handler's or another thread's) and by where in the frame they change")
    else:
        loops = tick_rows
        vsyncs = [r for r in rows if r["per"] == "vsync"]
    loops.sort(key=lambda r: (not one(r), r["stack"] != "main", r.get("depth_below_loop", 1 << 30), big(r), r["addr"]))
    vsyncs.sort(key=lambda r: (r["stack"] is None, not one(r), r["changes"] != "after the vsync", big(r), r["addr"]))
    for r in loops:
        r["confidence"] = ("high" if r["stack"] == "main" and one(r) and r["changes"] == "before the vsync"
                           else "medium" if r["stack"] == "main" and one(r) else "low")
    for r in vsyncs:
        r["confidence"] = ("high" if not all1 or (r["stack"] == "kernel" and r["changes"] == "after the vsync")
                           else "medium" if r["stack"] == "other" and one(r) and r["changes"] == "after the vsync" else "low")
    out["loop_counter"] = loops[:64]
    out["vsync_counter"] = vsyncs[:64]
    if want_rng:
        out["rng"] = _find_rng(ctx, volatile)
    for r in rows:
        r["addr"] = _hx(r["addr"])
    return out


def _find_rng(ctx: _Ctx, volatile: list[tuple[int, list[int]]]) -> dict:
    fits = []
    scored = []
    for addr, vals in volatile:
        if addr >= RAM_HI:
            continue
        f = lcg_fit(vals)
        flips = sum(bin(vals[i] ^ vals[i + 1]).count("1") for i in range(len(vals) - 1)) / (len(vals) - 1)
        if f:
            fits.append((addr, vals, f))
        elif 10 <= flips <= 22:
            scored.append((abs(flips - 16), addr, vals))
    scored.sort()
    out: dict = {"changing_every_tick": len(volatile), "candidates": []}
    watch = [a for a, _, _ in fits][:10] + [a for _, a, _ in scored][:6]
    writes = ctx.watch_writes(watch, 6) if watch else {}
    first_seq = {}
    for a in watch:
        w = [x for x in writes.get(a, []) if x["size"] == 4]
        f = lcg_fit_pairs([(x["old"], x["new"]) for x in w])
        snap_fit = next((ff for aa, _, ff in fits if aa == a), None)
        row = {"addr": a, "writes_per_tick": round(len(w) / 6, 2), "writer_pc": _hx(w[0]["pc"]) if w else None}
        if f:
            row.update(kind="lcg", multiplier=f[0], increment=f[1], evidence=f"{len(w)} consecutive writes fit "
                       f"new = old * {f[0]} + {f[1]} (mod 2^32)", confidence="high")
        elif snap_fit:
            row.update(kind="lcg", multiplier=snap_fit[0], increment=snap_fit[1], confidence="medium",
                       evidence=f"its values at consecutive ticks fit x' = x * {snap_fit[0]} + {snap_fit[1]} (mod 2^32); "
                                "the writes seen did not show the single step (several steps per tick, or a copy)")
        else:
            row.update(kind="noisy", confidence="low",
                       evidence="changes every tick with about half its bits flipping; no linear congruential step found")
        if w:
            first_seq[a] = w[0]["seq"]
        out["candidates"].append(row)
    # A copy of the generator's state shows the same values; the state itself is written first.
    order = {"high": 0, "medium": 1, "low": 2}
    out["candidates"].sort(key=lambda r: (order[r["confidence"]], first_seq.get(r["addr"], 1 << 62), r["addr"]))
    seen = {}
    for r in out["candidates"]:
        if r["kind"] == "lcg":
            key = (r["multiplier"], r["increment"])
            if key in seen:
                r["note"] = f"same sequence as {_hx(seen[key])}, written later in the tick: probably a copy"
                r["confidence"] = "low"
            else:
                seen[key] = r["addr"]
    out["candidates"].sort(key=lambda r: order[r["confidence"]])
    for r in out["candidates"]:
        r["addr"] = _hx(r["addr"])
    if not out["candidates"]:
        out["note"] = "no word changed on every tick without a pattern: no generator candidate in this state"
    return out


# ---------------------------------------------------------------- the pad


def _bswap16(m: int) -> int:
    return ((m & 0xFF) << 8) | (m >> 8)


def _u16(snap, key) -> int:
    return struct.unpack_from("<H", snap[key[0]][1], key[1])[0]


def _press_cycle(ctx: _Ctx, mask: int, port: int, hold: int, release: int) -> dict:
    """Neutral pad, then `mask` held for `hold` ticks, then neutral for `release`
    ticks, with a snapshot after every tick.  Returns {(region, offset): {form,
    first, press [bool], release [bool], v0}} for the u16 words that differed
    from the neutral snapshot in exactly one bit at some tick (`form`: that bit)."""
    neutral = {"buttons": 0, "port": port}
    ctx.step(ticks=2, pad=neutral)
    n0 = ctx.snapshot()
    ctx.step(ticks=1, pad=neutral)
    base = ctx.snapshot()
    noisy: set = set()
    fmt = f"<{PAGE // 2}H"
    for r in range(len(base)):
        for o in _changed_pages(n0[r][1], base[r][1]):
            a, b = struct.unpack_from(fmt, n0[r][1], o), struct.unpack_from(fmt, base[r][1], o)
            noisy.update((r, o + 2 * i) for i in range(PAGE // 2) if a[i] != b[i])
    del n0
    cands: dict = {}
    seq = [("press", i, {"buttons": mask, "port": port}) for i in range(1, hold + 1)] + \
          [("release", j, neutral) for j in range(1, release + 1)]
    now = None
    for phase, idx, pad in seq:
        now = ctx.step(ticks=1, pad=pad).get("pad", {}).get("now") or now
        cur = ctx.snapshot()
        for r in range(len(base)):
            for o in _changed_pages(base[r][1], cur[r][1]):
                a, b = struct.unpack_from(fmt, base[r][1], o), struct.unpack_from(fmt, cur[r][1], o)
                for i in range(PAGE // 2):
                    x = a[i] ^ b[i]
                    if x and not x & (x - 1):
                        key = (r, o + 2 * i)
                        if key not in cands and key not in noisy:
                            cands[key] = {"form": x, "first": (phase, idx), "press": [False] * (idx - 1 if phase == "press" else hold),
                                          "release": [False] * (idx - 1 if phase == "release" else 0), "v0": a[i], "clean": True}
        for key, d in cands.items():
            v = _u16(cur, key)
            hit = (v ^ d["v0"]) == d["form"]
            if not hit and v != d["v0"]:
                d["clean"] = False
            d[phase].append(hit)
    return {"cands": cands, "pad_now": now, "bases": [b for b, _ in base]}


def _role(d: dict) -> tuple[str, int] | None:
    """held: on from tick n of the hold to its end, off again after the release;
    pressed: on for one or two ticks at the start of the hold; released: on for
    one or two ticks after the release.  Returns (role, n)."""
    if not d["clean"]:
        return None
    p, r = d["press"], d["release"]
    if True in p:
        f = p.index(True)
        tail = p[f:]
        if all(tail):
            if False in r and not any(r[r.index(False):]):
                return "held", f + 1
            return None
        run = tail.index(False)
        if run <= 2 and not any(tail[run:]) and not any(r):
            return "pressed", f + 1
        return None
    if True in r:
        f = r.index(True)
        tail = r[f:]
        run = tail.index(False) if False in tail else len(tail)
        if run <= 2 and run < len(tail) and not any(tail[run:]):
            return "released", f + 1
    return None


def pad_experiment(ctx: _Ctx, port: int = 0, buttons=("l2", "r2"), hold: int = 8, release: int = 8) -> dict:
    """Press, hold and release two buttons, one after the other, from the same
    checkpoint; a word counts only when it follows both in the same way."""
    c = ctx.c
    masks = [button_mask(b) for b in buttons]
    if len(masks) != 2 or masks[0] == masks[1]:
        raise DiscoverError("buttons: two different buttons (the second confirms the first)")
    out: dict = {"port": port, "buttons": [_hx(m) for m in masks], "hold_ticks": hold, "release_ticks": release, "words": []}
    c.call("checkpoint_save", name="discover-pad")
    try:
        runs = []
        for m in masks:
            runs.append(_press_cycle(ctx, m, port, hold, release))
            c.call("checkpoint_restore", name="discover-pad")
    finally:
        c.call("checkpoint_drop", name="discover-pad", check=False)
    out["pad_now"] = runs[0]["pad_now"]
    a, b = runs
    words = []
    for key, d in a["cands"].items():
        e = b["cands"].get(key)
        ra = _role(d)
        if not e or not ra:
            continue
        rb = _role(e)
        if not rb or rb[0] != ra[0] or d["form"] == e["form"]:
            continue
        xs = (d["form"], e["form"])
        form = ("direct" if xs == tuple(masks) else "byteswapped" if xs == tuple(_bswap16(m) for m in masks)
                else "remapped")
        words.append({"addr": a["bases"][key[0]] + key[1], "len": 2, "role": ra[0], "form": form,
                      "bits": [_hx(x)[-4:] for x in xs],
                      "polarity": "active_low" if d["v0"] & d["form"] else "active_high",
                      "latency_ticks": [ra[1], rb[1]]})
    out["responding_to_one_button"] = [len(a["cands"]), len(b["cands"])]
    if not words:
        out["found"] = False
        out["note"] = (f"no pad block found: no word followed both buttons (held {hold} ticks, released {release}) on port "
                       f"{port}. Either the program does not read the controller in this state (a loading screen, a "
                       "movie, a program without pad code), the controller is in another port (port:1), or it needs "
                       "more ticks to react (hold_ticks)")
        return out
    order = {"held": 0, "pressed": 1, "released": 2}
    # The game's own button word is active high (it inverted what the controller
    # sent); an active-low word is the raw controller data, or a copy of it.
    words.sort(key=lambda w: (order[w["role"]], w["form"] == "remapped", w["polarity"] != "active_high",
                              max(w["latency_ticks"]), w["addr"]))
    best = words[0]
    near = [w for w in words if abs(w["addr"] - best["addr"]) <= 256]
    out.update(found=True, chosen=_hx(best["addr"]), block={"addr": _hx(min(w["addr"] for w in near)),
               "len": max(w["addr"] for w in near) + 2 - min(w["addr"] for w in near)},
               latency_ticks=max(best["latency_ticks"]), latency_agrees=best["latency_ticks"][0] == best["latency_ticks"][1],
               first_shown_after_ticks=min(max(w["latency_ticks"]) for w in words),
               layout={"direct": "libpad masks as these tools write them (0x4000 = cross)",
                       "byteswapped": "the two bytes swapped against these tools' masks, the bit order of Sony's "
                                      "pad library (cross = 0x0040, select = 0x0100)",
                       "remapped": "the game's own bit order (words[].bits: the bits of the two buttons)"}[best["form"]],
               confidence="high" if best["role"] == "held" and best["form"] != "remapped"
               and best["latency_ticks"][0] == best["latency_ticks"][1] else "medium")
    for w in words:
        w["addr"] = _hx(w["addr"])
    out["words"] = words[:48]
    return out


# ---------------------------------------------------------------- the whole procedure


def discover(client, root, *, out: str = "discover", states: list | None = None, verify_ticks: int = 300,
             windows=(60, 120), port: int = 0, buttons=("l2", "r2"), hold_ticks: int = 8, release_ticks: int = 8,
             skip=(), wide: bool = False, restore: bool = True, log=None) -> dict:
    """Run the whole procedure on a game in a steady state.  Returns a summary
    with the proposals and the paths of the draft profile and the evidence file
    (under `root`/`out`).  `states`: save-state files of other moments of the
    same game (a menu, gameplay) to verify the tick in; `skip`: any of
    "counters", "pad", "rng".  Nothing is applied and, with `restore`, the
    machine is put back where it was."""
    c = client
    ctx = _Ctx(c, Path(root), out, log)
    hello = c.call("hello")
    game = hello.get("game") or {}
    feats = (c.call("capabilities", check=False).get("features") or {})
    if feats and not feats.get("probes", True):
        raise DiscoverError("this emulator build has no probes (no x86-64 recompilers): discovery needs them")
    if not game.get("running", True) or game.get("kind") in ("bios", "none"):
        raise DiscoverError("no game is running (the BIOS or nothing): launch the game, run it to a menu or gameplay "
                            "(pcsx2_run {until:{vsyncs:N}}), then discover")
    if c.call("memwatch_list").get("memwatches"):
        raise DiscoverError("memwatches are armed: remove them first (pcsx2_memwatch {action:'remove', all:true}); "
                            "discovery uses the memwatch log file")
    if any(p.get("action") == "log" for p in c.call("probe_list", symbols=False).get("probes", [])):
        raise DiscoverError("log probes are armed: remove them first (pcsx2_probe {action:'remove', all:true}); "
                            "discovery uses the call-trace file")
    c.call("halt")
    st0 = c.call("state")
    prev_tick = int(str(st0.get("tick_pc") or 0), 0)
    ev: dict = {"tool": "pcsx2dbg.discover", "version": __version__, "started_at_vsync": st0.get("vsync"),
                "game": {k: game.get(k) for k in ("kind", "serial", "crc", "title")},
                "params": {"states": [str(s) for s in states or []], "verify_ticks": verify_ticks, "windows": list(windows),
                           "port": port, "buttons": list(buttons), "skip": list(skip), "wide": wide}}
    c.call("checkpoint_save", name="discover")
    try:
        c.call("set_tick_pc", pc=0)
        tick = find_tick_candidates(ctx, windows, wide=wide)
        ev["tick"] = tick
        loops = [x for x in tick["candidates"] if x["kind"] == "loop"][:3]
        funcs = [x for x in tick["candidates"] if x["kind"] != "loop"][:2]
        verified = []
        for group in (loops, funcs):
            if any(x["verify"][0]["ok"] for x in verified):
                break
            for cand in group:
                ctx.log(f"verifying {_hx(cand['pc'])} over {verify_ticks} ticks")
                v = verify_tick(ctx, cand["pc"], verify_ticks)
                v["state"] = "current"
                cand["verify"] = [v]
                verified.append(cand)
        for sp in states or []:
            # The best candidate first; the others only where it does not tick.
            for cand in [x for x in verified if x["verify"][0]["ok"]]:
                c.call("state_load", path=str(sp))
                ctx.run_vsyncs(4)
                v = verify_tick(ctx, cand["pc"], verify_ticks)
                v["state"] = str(sp)
                cand["verify"].append(v)
                if v["ok"]:
                    break
        # The first candidate that ticks here and in the most of the given states.
        ok_here = [cand for cand in verified if cand["verify"][0]["ok"]]
        ok_here.sort(key=lambda x: -sum(v["ok"] for v in x["verify"]))     # stable: the ranking breaks ties
        chosen = ok_here[0] if ok_here else None
        if states:
            c.call("checkpoint_restore", name="discover")
        if chosen:
            others = [x for x in ok_here if x is not chosen]
            n_ok = sum(v["ok"] for v in chosen["verify"])
            failed = [v["state"] for v in chosen["verify"] if not v["ok"]]
            # high: a loop that never left, verified in two states or more, and no other
            # verified loop of that kind with half as much once-per-frame code under it.
            rivals = [x for x in others if x.get("never_left")
                      and 2 * (x.get("stack_mates") or 0) > (chosen.get("stack_mates") or 0)]
            conf = "medium"
            if chosen["kind"] != "loop" or not chosen.get("never_left"):
                conf = "low"
            elif n_ok >= 2 and not failed and not rivals:
                conf = "high"
            note = None
            if failed:
                note = (f"it did not tick once per frame in {len(failed)} of the given states ({', '.join(failed)}): a "
                        "movie or a loading loop may run inside one main-loop pass there (run such stretches by "
                        "vsyncs), or the game has another loop for that mode")
            elif n_ok < 2:
                note = ("verified in one game state only: pass states (a menu and gameplay) to check that the same "
                        "loop runs everywhere")
            through = chosen["verify"][0].get("path_may_run_through")
            if through:
                # Not a pure branch target: arming it ends a block on the path that runs into it.
                conf = "medium" if conf == "high" else conf
                note = ((note + "; ") if note else "") + (
                    "some path runs into this PC from the instruction before it, so arming it is not "
                    "timing-neutral (runs with the tick armed can differ by cycles from runs without it: "
                    "DETERMINISM.md); compare armed runs with armed runs")
            tick["chosen"] = {"pc": _hx(chosen["pc"]), "confidence": conf, "kind": chosen["kind"], "why": chosen["why"],
                              "verified_in_states": n_ok, "also_verified": [_hx(x["pc"]) for x in others],
                              "path_may_run_through": through, "note": note}
            c.call("set_tick_pc", pc=chosen["pc"], cpu="ee", reset=True)
            ctx.step(ticks=1)
            if "counters" not in skip:
                ctx.log("looking for counters" + ("" if "rng" in skip else " and a random number generator"))
                ev["memory"] = find_counters_and_rng(ctx, chosen.get("sp"), want_rng="rng" not in skip)
            if "pad" not in skip:
                ctx.log("pad experiment")
                ev["pad"] = pad_experiment(ctx, port, buttons, hold_ticks, release_ticks)
        else:
            tick["chosen"] = None
            tick.setdefault("note", "no candidate stopped exactly once per frame: see candidates[].verify; the game "
                                    "may be in a loading or movie loop, or its main loop lives in code that was not "
                                    "scanned (wide:true scans every page)")
    finally:
        ctx.remove_watches()
        ctx.remove_probes()
        if restore:
            c.call("checkpoint_restore", name="discover", check=False)
        c.call("checkpoint_drop", name="discover", check=False)
        c.call("set_tick_pc", pc=prev_tick, check=False)
    for cand in ev["tick"].get("candidates", []):
        for k in ("pc", "sp"):
            if isinstance(cand.get(k), int):
                cand[k] = _hx(cand[k])
    draft = build_draft(ev)
    ev_path = ctx.dir / "evidence.json"
    ev_path.write_text(json.dumps(ev, indent=1))
    summary = summarize(ev)
    summary["evidence"] = str(ev_path)
    if draft:
        dp = ctx.dir / "profile.draft.json"
        dp.write_text(json.dumps(draft, indent=2) + "\n")
        summary["draft"] = str(dp)
        summary["next"] = ("review the draft and the evidence, edit what is wrong, then load it: pcsx2_profile "
                           "{action:'load', path:<draft>} (Python: Profile.load(path).apply(client, root)). Nothing "
                           "was applied.")
    else:
        summary["draft"] = None
        summary["next"] = "no tick PC was verified, so no draft was written: " + str(ev["tick"].get("note") or "")
    return summary


def build_draft(ev: dict) -> dict | None:
    """The draft profile for an evidence record, or None when no tick PC was verified."""
    chosen = (ev.get("tick") or {}).get("chosen")
    if not chosen:
        return None
    game = ev.get("game") or {}
    conf = {"tick.pc": chosen["confidence"]}
    d: dict = {"schema": SCHEMA, "name": "DRAFT from profile discover: review before use"}
    if game.get("kind") == "disc" and game.get("serial"):
        d["serial"] = game["serial"]
    if game.get("crc") and int(str(game["crc"]), 0):
        d["crc"] = game["crc"]
    d["tick"] = {"pc": chosen["pc"], "cpu": "ee"}
    mem: dict = {}
    m = ev.get("memory") or {}
    for name in ("loop_counter", "vsync_counter"):
        rows = m.get(name) or []
        if rows:
            mem[name] = {"addr": rows[0]["addr"], "len": 4,
                         "note": f"draft, confidence {rows[0]['confidence']}; {len(rows) - 1} other candidates in the evidence"}
            conf[f"memory.{name}"] = rows[0]["confidence"]
    pad = ev.get("pad") or {}
    if pad.get("found"):
        w = pad["words"][0]
        mem["pad"] = {"addr": w["addr"], "len": 2,
                      "note": f"draft, confidence {pad['confidence']}; {w['role']} buttons, {w['form']}, {w['polarity']}"}
        conf["memory.pad"] = conf["pad.latency_ticks"] = pad["confidence"]
    rng = (m.get("rng") or {}).get("candidates") or []
    if rng:
        mem["rng"] = {"addr": rng[0]["addr"], "len": 4, "note": f"draft, confidence {rng[0]['confidence']}; {rng[0]['evidence']}"}
        conf["memory.rng"] = rng[0]["confidence"]
    if mem:
        d["memory"] = mem
    if pad.get("found"):
        d["pad"] = {"port": pad["port"], "latency_ticks": pad["latency_ticks"], "memory": "pad"}
    d["extra"] = {"draft": True, "discover": {"version": ev.get("version"), "confidence": conf,
                                              "evidence": "evidence.json"}}
    return d


def summarize(ev: dict) -> dict:
    """The short form of an evidence record (what an MCP reply carries)."""
    t = ev.get("tick") or {}
    out: dict = {"game": ev.get("game"), "tick": t.get("chosen") or {"found": False, "note": t.get("note")},
                 "tick_candidates": [{"pc": c["pc"], "kind": c["kind"], "score": c.get("score"),
                                      "verified": [v["ok"] for v in c.get("verify", [])] or None}
                                     for c in t.get("candidates", [])[:5]],
                 "frame_groups": t.get("groups")}
    m = ev.get("memory")
    if m:
        for name in ("loop_counter", "vsync_counter"):
            rows = m.get(name) or []
            out[name] = ({"addr": rows[0]["addr"], "confidence": rows[0]["confidence"], "candidates": len(rows)}
                         if rows else {"found": False})
        r = (m.get("rng") or {}).get("candidates") or []
        if "rng" in m:
            out["rng"] = ({k: r[0].get(k) for k in ("addr", "kind", "confidence", "multiplier", "increment")}
                          if r else {"found": False, "note": m["rng"].get("note")})
        if m.get("note"):
            out["counters_note"] = m["note"]
    p = ev.get("pad")
    if p:
        out["pad"] = ({k: p.get(k) for k in ("chosen", "block", "latency_ticks", "confidence", "port")}
                      if p.get("found") else {"found": False, "note": p.get("note")})
    return out


# ---------------------------------------------------------------- command line


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m pcsx2dbg.discover", description=__doc__.split("\n\n")[0],
                                 epilog="The game must be in a steady state (a menu or gameplay). Docs: agent/docs/PROFILES.md")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--port", type=int, help="attach to a running instance's DebugServer port")
    src.add_argument("--iso", help="launch this disc image (or ELF) hidden, under the run lock")
    ap.add_argument("--statefile", help="with --iso: boot from this save state")
    ap.add_argument("--settle-vsyncs", type=int, default=1800, help="with --iso: run this long before discovery (default 1800)")
    ap.add_argument("--state", action="append", default=[], help="another state of the same game to verify the tick in (repeat)")
    ap.add_argument("--verify-ticks", type=int, default=300)
    ap.add_argument("--pad-port", type=int, default=0)
    ap.add_argument("--buttons", default="l2,r2", help="two buttons for the pad experiment (default l2,r2)")
    ap.add_argument("--skip", default="", help="comma list of: counters, pad, rng")
    ap.add_argument("--wide", action="store_true", help="scan every non-empty page for code, not only pages near a `jr ra`")
    ap.add_argument("--out", default="discover", help="folder under the instance root (default discover)")
    a = ap.parse_args(argv)
    kw = dict(out=a.out, states=a.state, verify_ticks=a.verify_ticks, port=a.pad_port, buttons=tuple(a.buttons.split(",")),
              skip=tuple(s for s in a.skip.split(",") if s), wide=a.wide, log=lambda m: print("  " + m, file=sys.stderr))
    from .client import Client
    if a.port:
        c = Client(a.port)
        root = c.call("hello").get("instance", {}).get("root")
        if not root:
            raise SystemExit("the instance reports no write root (hello.instance.root): launch it with the launcher")
        print(json.dumps(discover(c, root, **kw), indent=1))
        return 0
    from .launcher import LaunchConfig, Session
    with Session() as s:
        inst = s.launch("discover", LaunchConfig(iso=Path(a.iso), statefile=Path(a.statefile) if a.statefile else None,
                                                 unlimited=True, rtc="2026-01-01 00:00:00"))
        c = inst.client()
        c.wait_vm()
        c.call("run", until={"vsyncs": a.settle_vsyncs}, timeout_s=600)
        print(json.dumps(discover(c, inst.root, restore=False, **kw), indent=1))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except DiscoverError as e:
        sys.exit(f"discover: {e}")
