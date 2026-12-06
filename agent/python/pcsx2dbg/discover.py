# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: MIT
"""profile discover and profile verify: a per-game profile for a running game, with evidence.

A new game has no profile, and the first hour on it used to be the manual
procedure of agent/docs/PROFILES.md.  `discover` runs that procedure against a
game that is in a steady state (a menu or gameplay) and proposes, each with its
evidence and a confidence, never silently:

  tick PC          the main-loop top: a loop head that runs once per game frame,
                   is entered through its back edge on every pass, and is the
                   loop the most once-per-frame code runs under.  The winner is
                   verified by arming it: one exact stop per frame over a few
                   hundred frames, in every state the caller gives.
  loop_counter     u32 words, in main memory or the scratchpad, that go up by
                   exactly one on every tick measured (64 by default, then one
                   free run whose length predicts the value) and are written on
                   the main loop's stack.
  vsync_counter    the same, written in interrupt context (or, where the game
                   lags, growing by the vsyncs a tick took).  Words that count
                   on most ticks but not all are rejected with the count.
  pad              the pad's way through memory as a chain of links, from a
                   controlled press / hold / release experiment with two
                   buttons: raw words (0 = pressed, the pad library's buffer),
                   the game's own word (1 = pressed) and its copies, edge
                   words; a latency in ticks per link; the word a profile
                   should name (the game's own) and pad.latency_ticks for it.
                   Every word is then checked in a second run with another pad
                   schedule against the history the first run predicts.
  rng              a word updated by a linear congruential step (or, with low
                   confidence, one that changes every tick with no pattern).

A value that was not found is reported as not found, with what was searched.
The result is a DRAFT profile (schema pcsx2-agent-profile/1, serial and crc from
`hello`) and an evidence file beside it, both under the instance's root folder.
Nothing is applied: the tick PC that was set before, the caller's probes and the
machine state (a checkpoint taken first) are put back.  Review the draft, then
load it (`Profile.load`, `pcsx2_profile {action:"load"}`).

`verify_profile` takes a finished profile (a reviewed draft, a hand-made one)
and runs the same kind of experiment per field: pass or fail, with what was
measured.  Run it after editing a draft and again after an emulator update.

What decides a latency is read at tick stops only.  Write watches shift
timing while armed (EXACTNESS.md, OBS-10), so they are used for one question
alone: who writes a counter.

How tick candidates are found, in short: every loop head (the target of a
backward branch) and every function entry (the target of a `jal`) in the code
that is in EE RAM gets an inline count probe (no observer effect); the game
runs two windows of vsyncs; the PCs that share the most common hit count are
the once-per-frame code.  A second window logs the stack pointer at those PCs
and counts each loop's back edge.

    python3 -m pcsx2dbg.discover --port 21512                     # a running, paused or running instance
    python3 -m pcsx2dbg.discover --iso /path/game.iso --settle-vsyncs 1800 [--state menu.p2s --state play.p2s]
    python3 -m pcsx2dbg.discover --port 21512 --verify /path/profile.json

MCP: pcsx2_profile {action:"discover"}, pcsx2_profile {action:"verify"}.  Standard library only.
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

    def watch_writes(self, addrs: list[int], ticks: int) -> dict[int, list[dict] | None]:
        """Every CPU write to each u32 at `addrs` (at most 16) over `ticks` ticks:
        {addr: [{seq, tick, pc, sp, size, old, new}]}, or None for an address
        the engine placed no watch on."""
        self.seq += 1
        name = self.rel(f"memwatch{self.seq}.bin")
        addrs = addrs[:16]
        out: dict[int, list[dict] | None] = {}
        try:
            for a in addrs:
                r = self.c.call("memwatch_add", start=a, len=4, access="w", path=name, check=False)
                if r.get("ok"):
                    self.watch_ids.append(r["id"])
                    out[a] = []
                else:
                    out[a] = None           # the engine refused a watch on this address
            self.step(ticks=ticks, timeout_s=120)
        finally:
            self.remove_watches()
        f = self.root / name
        data = _read_records(f, 96)
        f.unlink(missing_ok=True)
        for o in range(0, len(data), 96):
            seq, _vs, tick, _w, size, flags, _cyc, pc, _ra, addr, sp, old, new = struct.unpack_from(
                "<IIIHBBQIIII16s16s", data, o)
            word = addr & 0x1FFFFFFC if addr < 0x70000000 or addr >= 0x80000000 else addr & ~3
            if not flags & 1 or out.get(word) is None:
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

# Where a game's own words can be: its memory above the kernel and the
# scratchpad (16 KiB of fast memory at 0x70000000 that games use for hot
# variables).  Both are searched; the evidence says so.
SCANNED = [{"name": "ee_ram", "start": _hx(RAM_LO), "end": _hx(RAM_HI), "what": "EE main memory above the kernel"},
           {"name": "ee_scratch", "start": _hx(SCRATCH_LO), "end": _hx(SCRATCH_LO + SCRATCH_LEN), "what": "the EE scratchpad"}]
NOT_SCANNED = ("EE memory below 0x00100000 (the kernel's own words), IOP memory, VU memory and hardware registers; "
               "counters that are not a 4-byte aligned u32")
MAX_COUNTER_CANDIDATES = 256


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


def counter_run(vals: list[int], dv: list[int], state: str = "current") -> dict:
    """How a word behaved over consecutive ticks: `vals` at len(dv) + 1 tick
    stops, `dv` the vsyncs each tick took.  A counter of ticks has plus_one ==
    ticks, a counter of vsyncs plus_vsyncs == ticks; `lagged` says whether the
    two could be told apart in this run (some tick took another number of
    vsyncs than one)."""
    d = [(b - a) & M32 for a, b in zip(vals, vals[1:])]
    return {"state": state, "ticks": len(d), "plus_one": sum(x == 1 for x in d),
            "plus_vsyncs": sum(x == v for x, v in zip(d, dv)), "lagged": any(v != 1 for v in dv),
            "steps": {str(k): n for k, n in Counter(d).most_common(4)}}


def classify_counters(rows: list[dict]) -> tuple[list[dict], list[dict], list[dict], str | None]:
    """(loop counters, vsync counters, rejected, note) from measured rows (pure).

    A row: {addr, value, runs [counter_run], free_run {ticks, vsyncs, step}?,
    stack "main"|"kernel"|"other"|None, writes_per_tick?, depth_below_loop?}.

    A word that was not exact in every run (+1 on every tick, or + the tick's
    vsyncs on every tick) is rejected, with the count that shows it.  Where a
    run lagged, counting decides the kind.  Where every tick took one vsync the
    two kinds count alike, and only the context of the writer can tell: the
    main loop's own stack (a counter of passes) or the kernel's (an interrupt
    handler: a counter of vertical blanks).  A word written by another thread,
    or with no writer seen, is listed under both kinds at confidence low."""
    loops, vsyncs, rejected = [], [], []
    alike_only = True
    for r in rows:
        runs = r["runs"]
        fr = r.get("free_run")
        t_ok = all(m["plus_one"] == m["ticks"] for m in runs) and (not fr or fr["step"] == fr["ticks"])
        v_ok = all(m["plus_vsyncs"] == m["ticks"] for m in runs) and (not fr or fr["step"] == fr["vsyncs"])
        lagged = any(m["lagged"] for m in runs) or bool(fr and fr["ticks"] != fr["vsyncs"])
        n = sum(m["ticks"] for m in runs)
        if not t_ok and not v_ok:
            bad = next((m for m in runs if m["plus_one"] != m["ticks"] and m["plus_vsyncs"] != m["ticks"]), None)
            why = (f"+1 on {bad['plus_one']} of {bad['ticks']} ticks in state {bad['state']} (steps seen: {bad['steps']})" if bad
                   else f"+1 on every single tick, but +{fr['step']} over a free run of {fr['ticks']} ticks "
                        f"({fr['vsyncs']} vsyncs)" if fr else "not exact")
            rejected.append({**r, "why": why + ": not a counter"})
            continue
        one = r.get("writes_per_tick") == 1
        ev = [f"+1 on {n} of {n} ticks" if t_ok else f"+ the tick's vsyncs on {n} of {n} ticks"]
        if fr:
            ev.append(f"+{fr['step']} over a free run of {fr['ticks']} ticks ({fr['vsyncs']} vsyncs), as predicted")
        if r.get("writes_per_tick") is not None:
            ev.append(("one write" if one else f"{r['writes_per_tick']:g} writes") + " per tick"
                      + (f" from {r['writer_pc']}" if r.get("writer_pc") else "")
                      + {"main": " on the main loop's stack", "kernel": " on the kernel's stack (an interrupt handler)",
                         "other": " on another stack (another thread, or a handler with a stack of its own)"}.get(r.get("stack"), ""))
        elif r.get("note"):
            ev.append(r["note"])
        if lagged:
            alike_only = False
            kind = "ticks" if t_ok else "vsyncs"
            ev.insert(1, "some ticks took more than one vsync, so counting tells the two kinds apart")
            conf = "high" if one else "medium"
            (loops if t_ok else vsyncs).append({**r, "counts": kind, "confidence": conf, "why": ev})
            continue
        stack = r.get("stack")
        if stack == "main":
            loops.append({**r, "counts": "ticks and vsyncs alike", "confidence": "high" if one else "low", "why": ev})
        elif stack == "kernel":
            vsyncs.append({**r, "counts": "ticks and vsyncs alike", "confidence": "high" if one else "low", "why": ev})
        else:
            ev.append("counts ticks and vsyncs alike in every state measured, and the writer's context does not say "
                      "which it is: listed under both kinds")
            for lst in (loops, vsyncs):
                lst.append({**r, "counts": "ticks and vsyncs alike", "confidence": "low", "either": True, "why": ev})
    order = {"high": 0, "medium": 1, "low": 2}
    big = lambda r: -r["value"] if r["value"] < 1 << 31 else 1                      # noqa: E731
    one = lambda r: r.get("writes_per_tick") == 1                                   # noqa: E731
    loops.sort(key=lambda r: (order[r["confidence"]], not one(r), r.get("depth_below_loop", 1 << 30), big(r), r["addr"]))
    vsyncs.sort(key=lambda r: (order[r["confidence"]], not one(r), r.get("stack") != "kernel", big(r), r["addr"]))
    note = None
    if alike_only and (loops or vsyncs):
        note = ("every tick took one vsync in every state measured, so a counter of ticks and a counter of vsyncs count "
                "alike: they are told apart only by who writes them (the main loop's stack, or the kernel's stack in an "
                "interrupt handler). Words written by another thread are listed under both kinds at confidence low; a "
                "state in which the game takes more than one vsync per pass (give it with `states`) decides them")
    return loops, vsyncs, rejected, note


def _read_ticks(ctx: _Ctx, addrs: list[int], ticks: int) -> tuple[list[list[int]], list[int]]:
    """u32s at `addrs` at ticks + 1 consecutive tick stops (stepping to the
    first one), and the vsyncs each of the `ticks` ticks took."""
    reads = [[a, 4] for a in addrs]
    cols: list[list[int]] = [[] for _ in addrs]
    vs: list[int] = []
    for _ in range(ticks + 1):
        r = ctx.step(ticks=1, reads=reads)
        vs.append(r["stop"]["vsync"])
        for col, b in zip(cols, r["data"]):
            col.append(int.from_bytes(b, "little"))
    return cols, [b - a for a, b in zip(vs, vs[1:])]


def find_counters_and_rng(ctx: _Ctx, loop_sp: int | None, steps: int = 4, exact_ticks: int = 64, free_ticks: int = 37,
                          want_rng: bool = True) -> dict:
    """With the tick armed: memory snapshots at consecutive ticks give the words
    that went up by one (or by the tick's vsyncs) every time; each is then read
    at every one of `exact_ticks` ticks and over one free run of `free_ticks`
    ticks (a prediction: the value must have grown by exactly that much), its
    phase against the vsync is noted, and a write watch says who writes it.
    The rows are in out["rows"]; `finish_counters` sorts them into proposals
    (after `counters_in_state` added other states, if any)."""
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
    big = lambda t: (-t[1] if t[1] < 1 << 31 else 1, t[0])                           # noqa: E731
    cand = sorted(plus1, key=big)[:MAX_COUNTER_CANDIDATES] + sorted(plusv, key=big)[:MAX_COUNTER_CANDIDATES]
    out: dict = {"scanned": SCANNED, "not_scanned": NOT_SCANNED, "vsyncs_per_tick": dv,
                 "plus_one_per_tick": len(plus1), "plus_vsyncs_per_tick": len(plusv),
                 "candidates_not_measured": len(plus1) + len(plusv) - len(cand),
                 "exact_ticks": exact_ticks, "free_run_ticks": free_ticks}
    rows: list[dict] = []
    if cand:
        addrs = [a for a, _ in cand]
        cols, dvs = _read_ticks(ctx, addrs, exact_ticks)
        r = ctx.step(ticks=free_ticks, reads=[[a, 4] for a in addrs])
        free_vs = r["vsyncs_run"] if "vsyncs_run" in r else None
        ends = [int.from_bytes(b, "little") for b in r["data"]]
        for a, col, end in zip(addrs, cols, ends):
            row = {"addr": a, "region": "ee_scratch" if a >= SCRATCH_LO else "ee_ram", "value": end,
                   "runs": [counter_run(col, dvs)]}
            if free_vs is not None:
                row["free_run"] = {"ticks": free_ticks, "vsyncs": free_vs, "step": (end - col[-1]) & M32}
            rows.append(row)
    exact = [r for r in rows if not classify_counters([r])[2]]
    exact.sort(key=lambda r: (-r["value"] if r["value"] < 1 << 31 else 1, r["addr"]))
    watched = exact[:96]
    out["exact"] = len(exact)
    # Phase (evidence only: where the vsync wait sits in a main loop is the game's choice, so
    # "before" or "after" says nothing about the kind).  T = tick stop, V = the next vsync start.
    phase: dict[int, Counter] = {r["addr"]: Counter() for r in watched}
    reads = [[r["addr"], 4] for r in watched]
    if reads:
        prev = None
        for _ in range(6):
            t = [int.from_bytes(b, "little") for b in ctx.step(ticks=1, reads=reads)["data"]]
            v = ctx.to_vsync(reads)
            for i, r in enumerate(watched):
                if prev is not None and t[i] != prev[i]:
                    phase[r["addr"]]["after_vsync"] += 1
                if v[i] != t[i]:
                    phase[r["addr"]]["before_vsync"] += 1
            prev = v
        ctx.step(ticks=1)
    for r in watched:
        ph = phase[r["addr"]]
        r["changes"] = ("before the vsync" if ph["before_vsync"] and not ph["after_vsync"] else
                        "after the vsync" if ph["after_vsync"] and not ph["before_vsync"] else "mixed")
    # Who writes each one, how often, and on which stack: the main loop's own
    # (within 1 MiB below the loop's stack pointer), the kernel's (an interrupt
    # handler called by the BIOS), or another one (a thread, or a handler the
    # game runs on a stack of its own).  A write watch shifts timing while it
    # is armed; it is used for "who", never for "when".
    writes: dict[int, list[dict] | None] = {}
    todo = [r["addr"] for r in watched]
    for i in range(0, len(todo), 16):
        writes.update(ctx.watch_writes(todo[i:i + 16], 3))
    for r in exact:
        w = writes.get(r["addr"])
        r["stack"] = None
        if w is None:
            r["note"] = ("no write watch was placed on it" if r["addr"] not in writes
                         else "the engine could not place a write watch here")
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
            r["writes_per_tick"] = None
            r["note"] = "no CPU write seen in 3 ticks (written by DMA, or not written while watched)"
    out["rows"] = rows
    if want_rng:
        out["rng"] = _find_rng(ctx, volatile)
    return out


def counters_in_state(ctx: _Ctx, mem: dict, state: str, ticks: int = 40) -> None:
    """The same words in another state of the game (loaded, tick armed): read at
    every one of `ticks` ticks.  A state in which the game lags tells counters
    of ticks from counters of vsyncs; a word that does not count there is not
    a counter of either."""
    rows = [r for r in mem.get("rows", []) if not classify_counters([r])[2]]
    if not rows:
        return
    cols, dvs = _read_ticks(ctx, [r["addr"] for r in rows], ticks)
    for r, col in zip(rows, cols):
        r["runs"].append(counter_run(col, dvs, state))


def finish_counters(mem: dict) -> None:
    """Turn the measured rows into the proposals: loop_counter, vsync_counter
    (each sorted, with confidence and the evidence in words) and rejected."""
    loops, vsyncs, rejected, note = classify_counters(mem.pop("rows", []))
    for lst in (loops, vsyncs, rejected):
        for i, r in enumerate(lst):
            lst[i] = {**r, "addr": _hx(r["addr"]) if isinstance(r["addr"], int) else r["addr"]}
    mem["loop_counter"] = loops[:64]
    mem["vsync_counter"] = vsyncs[:64]
    mem["rejected"] = rejected[:64]
    mem["rejected_count"] = len(rejected)
    if note:
        mem["note"] = note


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


def pad_is_neutral(pad: dict | None) -> bool:
    """No button held and every stick within the centre (`input_status.pad`, `step_ticks.pad.now`)."""
    if not pad:
        return True
    if int(str(pad.get("buttons", 0)), 0):
        return False
    return all(0x60 <= int(pad.get(k, 0x7F)) <= 0xA0 for k in ("lx", "ly", "rx", "ry"))


def _press_cycle(ctx: _Ctx, mask: int, port: int, hold: int, release: int, settle: int = 8) -> dict:
    """Neutral pad for `settle` ticks, then `mask` held for `hold` ticks, then
    neutral for `release` ticks, with a snapshot after every tick.  Returns
    {(region, offset): {form, first, press [bool], release [bool], v0}} for the
    u16 words that differed from the neutral snapshot in exactly one bit at
    some tick (`form`: that bit).

    The settling matters: the controller may hold something when the
    experiment starts (a state saved in the middle of a move keeps that pad
    state until something sets another), and a word of the pad chain then
    changes some ticks after the pad went neutral.  Such a change inside the
    window that measures noise would throw the pad word itself out as noise,
    so the pad is neutral for `settle` ticks (longer than any pad latency)
    before that window opens."""
    neutral = {"buttons": 0, "port": port}
    ctx.step(ticks=max(settle, 1), pad=neutral)
    quiet = [ctx.snapshot()]
    for _ in range(2):
        ctx.step(ticks=1, pad=neutral)
        quiet.append(ctx.snapshot())
    base = quiet[-1]
    noisy: set = set()
    fmt = f"<{PAGE // 2}H"
    for q0, q1 in zip(quiet, quiet[1:]):
        for r in range(len(base)):
            for o in _changed_pages(q0[r][1], q1[r][1]):
                a, b = struct.unpack_from(fmt, q0[r][1], o), struct.unpack_from(fmt, q1[r][1], o)
                noisy.update((r, o + 2 * i) for i in range(PAGE // 2) if a[i] != b[i])
    del quiet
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
    return {"cands": cands, "pad_now": now, "bases": [b for b, _ in base], "noisy": len(noisy)}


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


def pad_schedule(masks: list[int]) -> list[int]:
    """The pad states of the verification run, one per tick: the first button
    alone, both, the second alone.  Another shape than the search's (one
    button for the whole hold): the buttons go down and up on odd and on even
    ticks and overlap, and the run starts one tick later than the search did,
    so that a word which only happened to follow the search is caught (one
    that is refreshed every other tick, for example)."""
    a, b = masks
    return [a, a, a, a | b, a | b, b, b]


def predict_pad_word(w: dict, masks: list[int], schedule: list[int], steps: int) -> list[int]:
    """What a pad word must differ from its neutral value by after each of
    `steps` ticks of `schedule` (then neutral), from what the search measured.

    w: {role, latency_ticks [per button], forms [the bit of each button],
    pulse [ticks an edge word stays on, per button]}.  The pad state set
    before tick i is schedule[i - 1]; a held word with latency L shows after
    tick i what was set before tick i - L + 1; an edge word shows, for `pulse`
    ticks, a button that went down (pressed) or up (released) there."""
    def state(k: int, j: int) -> bool:
        return 1 <= j <= len(schedule) and bool(schedule[j - 1] & masks[k])

    out = []
    for i in range(1, steps + 1):
        x = 0
        for k in (0, 1):
            j = i - w["latency_ticks"][k] + 1
            if w["role"] == "held":
                on = state(k, j)
            else:
                down = w["role"] == "pressed"
                on = any(state(k, j - q) == down and state(k, j - q - 1) != down and j - q >= 1
                         for q in range(max(w.get("pulse", [1, 1])[k], 1)))
            if on:
                x ^= w["forms"][k]
        out.append(x)
    return out


def pad_chain(words: list[dict]) -> list[dict]:
    """The pad's way through memory as links, earliest first (pure).  A link is
    the set of words that show a held button after the same number of ticks.
    `raw` words read 0 for a pressed button, as a DualShock reports its buttons
    and as the pad library's buffer therefore holds them; `game` words read 1
    for pressed: the game computed them.  Edge words (on for a tick or two
    when a button goes down or up) are counted at the link they appear with."""
    lats = sorted({max(w["latency_ticks"]) for w in words if w["role"] == "held"})
    chain = []
    for i, lat in enumerate(lats):
        at = [w for w in words if max(w["latency_ticks"]) == lat]
        chain.append({"link": i + 1, "latency_ticks": lat,
                      "raw_words": sum(w["kind"] == "raw" for w in at), "game_words": sum(w["kind"] == "game" for w in at),
                      "edge_words": sum(w["kind"] == "edge" for w in at)})
    return chain


def choose_pad_word(words: list[dict]) -> tuple[dict | None, str, str | None]:
    """(the word a profile's pad.memory should name, confidence, note) (pure).

    The first held word in the game's own form (1 = pressed): the game's logic
    reads that word or words made from it, and a script lines its inputs up
    with it.  Its later copies (the value of the pass before) come after it.
    With no such word, the earliest raw word is proposed and the note says
    that it is not the game's own.  Edge words are never proposed: they are
    zero most of the time."""
    def key(w):
        return (not w.get("verified", False), w["form"] == "remapped", max(w["latency_ticks"]), w["addr_int"])

    game = sorted((w for w in words if w["kind"] == "game"), key=key)
    raw = sorted((w for w in words if w["kind"] == "raw"), key=key)
    agree = lambda w: w["latency_ticks"][0] == w["latency_ticks"][1]                 # noqa: E731
    if game:
        w = game[0]
        if not w.get("verified", False):
            return w, "low", "its history in the verification run was not the predicted one: check it by hand"
        if w["form"] == "remapped" or not agree(w):
            return w, "medium", ("the game's own bit order (words[].bits)" if w["form"] == "remapped" else
                                 "the two buttons showed after different numbers of ticks")
        return w, "high", None
    if raw:
        w = raw[0]
        edges = sorted(max(x["latency_ticks"]) for x in words if x["kind"] == "edge")
        note = ("only raw words followed the buttons (0 = pressed: the pad library's buffer or copies of it); no held "
                "word in the game's own form was found in this state, so this is NOT the word the game's logic reads "
                "and its latency is the pad library's, not the game's")
        if edges:
            note += (f". Edge words in the game's form appear after {edges[0]} tick(s): the game's own held word, if it "
                     "has one, shows a button then")
        return w, ("medium" if w.get("verified", False) and agree(w) else "low"), note
    return None, "low", None


def pad_experiment(ctx: _Ctx, port: int = 0, buttons=("l2", "r2"), hold: int = 8, release: int = 8, settle: int = 8) -> dict:
    """Press, hold and release two buttons, one after the other, from the same
    checkpoint; a word counts only when it follows both in the same way.  The
    words found are then put through a second run with another pad schedule,
    read at every tick, and must show exactly the predicted history."""
    c = ctx.c
    masks = [button_mask(b) for b in buttons]
    if len(masks) != 2 or masks[0] == masks[1]:
        raise DiscoverError("buttons: two different buttons (the second confirms the first)")
    out: dict = {"port": port, "buttons": [_hx(m) for m in masks], "hold_ticks": hold, "release_ticks": release,
                 "settle_ticks": settle, "scanned": SCANNED, "words": []}
    before = (c.call("input_status", port=port, check=False) or {}).get("pad")
    out["pad_before"] = before
    if not pad_is_neutral(before):
        out["pad_before_note"] = ("the controller was not neutral when the experiment started (a state keeps the pad "
                                  f"it was saved with until something sets another): a neutral pad is held for {settle} "
                                  "ticks first")
    c.call("checkpoint_save", name="discover-pad")
    try:
        runs = []
        for m in masks:
            runs.append(_press_cycle(ctx, m, port, hold, release, settle))
            c.call("checkpoint_restore", name="discover-pad")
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
            low = bool(d["v0"] & d["form"])
            which = "press" if ra[0] != "released" else "release"
            addr = a["bases"][key[0]] + key[1]
            words.append({"addr_int": addr, "addr": _hx(addr), "len": 2, "role": ra[0], "form": form,
                          "bits": [_hx(x)[-4:] for x in xs], "forms": list(xs),
                          "polarity": "active_low" if low else "active_high",
                          "kind": "edge" if ra[0] != "held" else "raw" if low else "game",
                          "latency_ticks": [ra[1], rb[1]], "pulse": [sum(d[which]), sum(e[which])],
                          "region": "ee_scratch" if addr >= SCRATCH_LO else "ee_ram"})
        out["responding_to_one_button"] = [len(a["cands"]), len(b["cands"])]
        out["changing_without_input"] = [a["noisy"], b["noisy"]]
        order = {"held": 0, "pressed": 1, "released": 2}
        words.sort(key=lambda w: (order[w["role"]], max(w["latency_ticks"]), w["kind"] != "raw", w["addr_int"]))
        words = words[:96]
        # The second, independent run: another schedule, the words read at every tick.
        if words:
            sched = pad_schedule(masks)
            steps = len(sched) + max(max(w["latency_ticks"]) + max(w["pulse"]) for w in words) + 2
            reads = [[w["addr_int"], 2] for w in words]
            neutral = {"buttons": 0, "port": port}
            ctx.step(ticks=max(settle, 1), pad=neutral)
            v0 = [int.from_bytes(x, "little") for x in ctx.step(ticks=3, pad=neutral, reads=reads)["data"]]
            got: list[list[int]] = [[] for _ in words]
            for i in range(steps):
                pad = {"buttons": sched[i] if i < len(sched) else 0, "port": port}
                for col, x, z in zip(got, ctx.step(ticks=1, pad=pad, reads=reads)["data"], v0):
                    col.append(int.from_bytes(x, "little") ^ z)
            for w, col in zip(words, got):
                want = predict_pad_word(w, masks, sched, steps)
                w["verified"] = col == want
                if not w["verified"]:
                    w["verify_first_difference_tick"] = next(i + 1 for i in range(steps) if col[i] != want[i])
                    w["verify_note"] = ("its history in the second run is not the one predicted from the search: it "
                                        "does not show the pad of a fixed number of ticks earlier (a word that is "
                                        "refreshed only on some ticks behaves so: a pad library fills two buffers in "
                                        "turn), so it has no single latency")
            c.call("checkpoint_restore", name="discover-pad")
            out["verification"] = {"schedule": [_hx(m)[-4:] for m in sched], "ticks": steps, "words": len(words),
                                   "as_predicted": sum(w["verified"] for w in words)}
    finally:
        c.call("checkpoint_drop", name="discover-pad", check=False)
    best, conf, note = choose_pad_word(words)
    if not best:
        edges = [w for w in words if w["kind"] == "edge"]
        out["found"] = False
        out["note"] = (f"no pad block found: no word in EE main memory or the scratchpad stayed on with both buttons "
                       f"(each held {hold} ticks and released for {release}, after {settle} neutral ticks) on port {port}; "
                       f"{out['responding_to_one_button'][0]} and {out['responding_to_one_button'][1]} words changed in one "
                       "bit with one button alone. Either the program does not read the controller in this state (a "
                       "loading screen, a movie, a program without pad code), the controller is in another port (port:1), "
                       "the game ignores these two buttons here (buttons), or it needs more ticks to react (hold_ticks)")
        if edges:
            out["note"] += (f". {len(edges)} edge word(s) followed both buttons (on for a tick or two, after "
                            f"{min(max(w['latency_ticks']) for w in edges)} tick(s)): the game reads the pad, but no held "
                            "word was seen")
            out["words"] = [{k: v for k, v in w.items() if k not in ("addr_int", "forms")} for w in edges[:48]]
        return out
    chain = pad_chain(words)
    for w in words:
        w["link"] = next((ln["link"] for ln in chain if ln["latency_ticks"] == max(w["latency_ticks"])), None)
    near = [w for w in words if abs(w["addr_int"] - best["addr_int"]) <= 256]
    first = min(max(w["latency_ticks"]) for w in words if w["role"] == "held")
    out.update(found=True, chosen=best["addr"], link=best["link"], link_kind=best["kind"],
               block={"addr": _hx(min(w["addr_int"] for w in near)),
                      "len": max(w["addr_int"] for w in near) + 2 - min(w["addr_int"] for w in near)},
               latency_ticks=max(best["latency_ticks"]), latency_agrees=best["latency_ticks"][0] == best["latency_ticks"][1],
               first_shown_after_ticks=first, chain=chain, verified=bool(best.get("verified")),
               layout={"direct": "libpad masks as these tools write them (0x4000 = cross)",
                       "byteswapped": "the two bytes swapped against these tools' masks, the bit order of Sony's "
                                      "pad library (cross = 0x0040, select = 0x0100)",
                       "remapped": "the game's own bit order (words[].bits: the bits of the two buttons)"}[best["form"]],
               confidence=conf,
               which_word=("pad.memory should name the first word that stays on while a button is held and reads 1 for "
                           "pressed: the game computed it from the controller's data, its logic reads it (or the edge "
                           "words made from it in the same pass), and pad.latency_ticks is that word's latency. Raw "
                           "words (0 = pressed) are the pad library's buffer and copies of it: they can show a button "
                           "earlier, before the game has looked. Later game words are copies (the pass before)."))
    if note:
        out["note"] = note
    if first != out["latency_ticks"]:
        out["latency_note"] = (f"the first word of the chain shows a button after {first} tick(s), the proposed word "
                               f"after {out['latency_ticks']}: both are true, of different links")
    best_first = [best] + [w for w in words if w is not best]
    out["words"] = [{k: v for k, v in w.items() if k not in ("addr_int", "forms")} for w in best_first[:48]]
    return out


# ---------------------------------------------------------------- the whole procedure


def discover(client, root, *, out: str = "discover", states: list | None = None, verify_ticks: int = 300,
             windows=(60, 120), port: int = 0, buttons=("l2", "r2"), hold_ticks: int = 8, release_ticks: int = 8,
             settle_ticks: int = 8, counter_ticks: int = 64, skip=(), wide: bool = False, restore: bool = True,
             log=None) -> dict:
    """Run the whole procedure on a game in a steady state.  Returns a summary
    with the proposals and the paths of the draft profile and the evidence file
    (under `root`/`out`).  `states`: save-state files of other moments of the
    same game (a menu, gameplay, a loading screen) to verify the tick and the
    counters in; `skip`: any of "counters", "pad", "rng".  Nothing is applied
    and, with `restore`, the machine is put back where it was."""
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
    ins = c.call("input_status", check=False) or {}
    if "pad" not in skip and (ins.get("timeline_active") or ins.get("replay_active")):
        raise DiscoverError("an input timeline or a replay owns the pad, so the pad experiment could not press anything: "
                            "clear it first (pcsx2_input {action:'timeline', mode:'clear'}), or pass skip:['pad']")
    c.call("halt")
    st0 = c.call("state")
    prev_tick = int(str(st0.get("tick_pc") or 0), 0)
    ev: dict = {"tool": "pcsx2dbg.discover", "version": __version__, "started_at_vsync": st0.get("vsync"),
                "game": {k: game.get(k) for k in ("kind", "serial", "crc", "title")},
                "params": {"states": [str(s) for s in states or []], "verify_ticks": verify_ticks, "windows": list(windows),
                           "port": port, "buttons": list(buttons), "skip": list(skip), "wide": wide,
                           "hold_ticks": hold_ticks, "release_ticks": release_ticks, "settle_ticks": settle_ticks,
                           "counter_ticks": counter_ticks}}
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
                mem = ev["memory"] = find_counters_and_rng(ctx, chosen.get("sp"), exact_ticks=counter_ticks,
                                                           want_rng="rng" not in skip)
                # The same words in the other states the tick was verified in.
                good = [v["state"] for v in chosen["verify"][1:] if v["ok"]]
                for sp in good:
                    ctx.log(f"counters in {sp}")
                    c.call("state_load", path=sp)
                    ctx.run_vsyncs(4)
                    c.call("set_tick_pc", pc=chosen["pc"], cpu="ee", reset=True)
                    counters_in_state(ctx, mem, sp)
                if good:
                    c.call("checkpoint_restore", name="discover")
                    c.call("set_tick_pc", pc=chosen["pc"], cpu="ee", reset=True)
                    ctx.step(ticks=1)
                finish_counters(mem)
            if "pad" not in skip:
                ctx.log("pad experiment")
                ev["pad"] = pad_experiment(ctx, port, buttons, hold_ticks, release_ticks, settle_ticks)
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
        summary["next"] = ("review the draft and the evidence, edit what is wrong, load it (pcsx2_profile "
                           "{action:'load', path:<draft>}; Python: Profile.load(path).apply(client, root)), then check "
                           "it by experiment: pcsx2_profile {action:'verify'}. Nothing was applied.")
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
            same = sum(r["confidence"] == rows[0]["confidence"] for r in rows) - 1
            mem[name] = {"addr": rows[0]["addr"], "len": 4,
                         "note": f"draft, confidence {rows[0]['confidence']}; {len(rows) - 1} other candidates in the "
                                 f"evidence, {same} of them with the same confidence"}
            conf[f"memory.{name}"] = rows[0]["confidence"]
    pad = ev.get("pad") or {}
    if pad.get("found"):
        w = pad["words"][0]
        kind = {"game": "the game's own button word", "raw": "RAW controller data, not the game's own word"}.get(w.get("kind"), "")
        mem["pad"] = {"addr": w["addr"], "len": 2,
                      "note": f"draft, confidence {pad['confidence']}; {kind + '; ' if kind else ''}{w['role']} buttons, "
                              f"{w['form']}, {w['polarity']}; link {pad.get('link')} of {len(pad.get('chain') or [])} in "
                              f"the pad chain, the first link shows a button after {pad.get('first_shown_after_ticks')} tick(s)"}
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
            if rows:
                out[name] = {"addr": rows[0]["addr"], "confidence": rows[0]["confidence"], "candidates": len(rows),
                             "with_that_confidence": sum(r["confidence"] == rows[0]["confidence"] for r in rows)}
                if rows[0].get("why"):
                    out[name]["why"] = rows[0]["why"]
            else:
                out[name] = {"found": False, "note": "no u32 in EE main memory or the scratchpad went up by one on every "
                                                     f"one of {m.get('exact_ticks', '?')} ticks; "
                                                     f"{m.get('rejected_count', 0)} did so on some and were rejected"}
        r = (m.get("rng") or {}).get("candidates") or []
        if "rng" in m:
            out["rng"] = ({k: r[0].get(k) for k in ("addr", "kind", "confidence", "multiplier", "increment")}
                          if r else {"found": False, "note": m["rng"].get("note")})
        if m.get("note"):
            out["counters_note"] = m["note"]
    p = ev.get("pad")
    if p:
        if p.get("found"):
            out["pad"] = {k: p.get(k) for k in ("chosen", "block", "latency_ticks", "confidence", "port", "link_kind",
                                                "first_shown_after_ticks", "verified", "chain")}
            for k in ("note", "latency_note"):
                if p.get(k):
                    out["pad"][k] = p[k]
        else:
            out["pad"] = {"found": False, "note": p.get("note")}
    return out


# ---------------------------------------------------------------- profile verify


def _pad_word_report(col: list[int], settle: int, hold: int, mask: int) -> dict:
    """One 2-byte word over a neutral / held / released run (`col`: its value
    after every tick): when it showed the button, in which bits, whether it
    kept them to the end of the hold and when it let go."""
    base = col[settle - 1]
    x = [v ^ base for v in col]
    press = x[settle:settle + hold]
    on = next((i + 1 for i, v in enumerate(press) if v), None)
    bits = press[on - 1] if on else 0
    rel = x[settle + hold:]
    off = next((i + 1 for i, v in enumerate(rel) if not v & bits), None) if bits else None
    return {"button": _hx(mask)[-4:], "latency_ticks": on, "bits": _hx(bits)[-4:] if bits else None,
            "one_bit": bool(bits) and not bits & (bits - 1),
            "held_to_the_end": bool(bits) and all(v == bits for v in press[on - 1:]),
            "release_latency_ticks": off, "quiet_before": not any(x[max(settle - 3, 0):settle]),
            "history": " ".join(f"{v:x}" for v in x[max(settle - 3, 0):])}


def verify_profile(client, root, profile, *, out: str = "verify", ticks: int = 120, buttons=("l2", "r2"),
                   hold_ticks: int = 8, release_ticks: int = 8, settle_ticks: int = 8, restore: bool = True,
                   log=None) -> dict:
    """Check a finished profile against the running game by experiment: pass or
    fail per field, with what was measured.  Nothing is applied (the tick PC
    that was set before and the machine state are put back).

      tick.pc               armed and stepped `ticks` ticks: every stop a tick stop at
                            that PC, at least one vsync between two stops
      memory.loop_counter   read at every one of those ticks: +1 each time; then one
                            free run of 37 ticks: +37
      memory.vsync_counter  read at every tick: + the number of vsyncs the tick took
      pad                   from a checkpoint, a neutral pad for `settle_ticks`, then
                            each of two buttons held `hold_ticks` ticks and released:
                            a 2-byte word of the pad memory changes in one bit per
                            button, `pad.latency_ticks` ticks after the pad was set
                            (counting the tick that set it), keeps it while the
                            button is held and drops it after the release

    Run it after editing a draft, in every mode the project will drive, and
    again after an emulator update.  Reads happen at tick stops only (no write
    watch, no probe besides the tick): nothing here shifts the game's timing,
    so the latency is the one a script sees."""
    c = client
    ctx = _Ctx(c, Path(root), out, log)
    masks = [button_mask(b) for b in buttons]
    if len(masks) != 2 or masks[0] == masks[1]:
        raise DiscoverError("buttons: two different buttons (the second confirms the first)")
    pname = profile.pad.get("memory") or ("pad" if "pad" in profile.memory else None)
    ins = c.call("input_status", check=False) or {}
    if pname and (ins.get("timeline_active") or ins.get("replay_active")):
        raise DiscoverError("an input timeline or a replay owns the pad, so the pad check could not press anything: "
                            "clear it first (pcsx2_input {action:'timeline', mode:'clear'})")
    c.call("halt")
    st0 = c.call("state")
    prev_tick = int(str(st0.get("tick_pc") or 0), 0)
    res: dict = {"tool": "pcsx2dbg.discover.verify_profile", "version": __version__, "at_vsync": st0.get("vsync"),
                 "fields": {}}
    F = res["fields"]
    names = [n for n in ("loop_counter", "vsync_counter") if n in profile.memory and profile.memory[n].get("space", "ee") == "ee"]
    c.call("checkpoint_save", name="verify")
    try:
        reads = [[profile.addr(n), 4] for n in names]
        armed = c.call("set_tick_pc", pc=profile.tick_pc, cpu=profile.tick_cpu, reset=True)
        try:
            first = ctx.step(ticks=1, timeout_s=15, reads=reads)
        except Exception as e:  # noqa: BLE001  (the engine's error says why)
            first = {"stop": {"reason": f"error: {e}"}}
        if first["stop"].get("reason") != "tick":
            F["tick.pc"] = {"ok": False, "why": "the tick PC was not passed within 15 s (stop: "
                            f"{first['stop'].get('reason')}): the game is in a loop that does not go through it (a "
                            "movie, a loading screen), or the PC is wrong"}
            for n in names:
                F[f"memory.{n}"] = {"ok": None, "why": "not checked: no tick"}
            if pname:
                F["pad"] = {"ok": None, "why": "not checked: no tick"}
        else:
            vs, rows, bad = [first["stop"]["vsync"]], [[int.from_bytes(b, "little") for b in first.get("data", [])]], []
            for i in range(ticks):
                r = ctx.step(ticks=1, reads=reads)
                st = r["stop"]
                if st.get("reason") != "tick" or int(str(st.get("pc")), 16) != profile.tick_pc:
                    bad.append(f"stop {i}: reason {st.get('reason')} at {st.get('pc')}")
                    break
                vs.append(st["vsync"])
                rows.append([int.from_bytes(b, "little") for b in r.get("data", [])])
            dv = [b - a for a, b in zip(vs, vs[1:])]
            hist = Counter(dv)
            total = len(dv)
            mode = hist.most_common(1)[0] if hist else (None, 0)
            F["tick.pc"] = {"ok": bool(not bad and total == ticks and not hist.get(0) and mode[1] / max(total, 1) >= 0.9),
                            "ticks": total, "vsyncs_per_tick": {str(k): v for k, v in sorted(hist.items())},
                            "twice_in_a_frame": hist.get(0, 0), "path_may_run_through": armed.get("path_may_run_through"),
                            "problems": bad}
            if armed.get("path_may_run_through"):
                F["tick.pc"]["note"] = ("a path runs into this PC from the instruction before it: arming it is not "
                                        "timing-neutral (DETERMINISM.md)")
            free = ctx.step(ticks=37, reads=reads) if names and not bad else None
            for k, n in enumerate(names):
                col = [r[k] for r in rows]
                run = counter_run(col, dv)
                good = run["plus_one"] if n == "loop_counter" else run["plus_vsyncs"]
                f = {"ok": run["ticks"] > 0 and good == run["ticks"], "ticks": run["ticks"], "as_expected": good,
                     "steps": run["steps"],
                     "expected": "+1 on every tick" if n == "loop_counter" else "+ the vsyncs the tick took, on every tick"}
                if free:
                    step = (int.from_bytes(free["data"][k], "little") - col[-1]) & M32
                    want = 37 if n == "loop_counter" else free.get("vsyncs_run")
                    f["free_run"] = {"ticks": 37, "vsyncs": free.get("vsyncs_run"), "step": step, "ok": step == want}
                    f["ok"] = f["ok"] and step == want
                if not run["lagged"]:
                    f["note"] = ("every tick took one vsync here, so this cannot tell a counter of ticks from a counter "
                                 "of vsyncs: verify again in a state where the game takes more than one vsync per pass "
                                 "(a loading screen) to be sure which it is")
                F[f"memory.{n}"] = f
            if pname and profile.memory[pname].get("space", "ee") == "ee":
                m = profile.memory[pname]
                port = int(profile.pad.get("port", 0))
                want_lat = profile.pad.get("latency_ticks")
                units = [[m["addr"] + o, 2] for o in range(0, max(m["len"] - 1, 1), 2)][:16]
                neutral = {"buttons": 0, "port": port}
                c.call("checkpoint_save", name="verify-pad")
                hist2: list[list[list[int]]] = []
                try:
                    for mk in masks:
                        cols: list[list[int]] = [[] for _ in units]
                        for pad, n in ((neutral, settle_ticks), ({"buttons": mk, "port": port}, hold_ticks),
                                       (neutral, release_ticks)):
                            for _ in range(n):
                                for col, b in zip(cols, ctx.step(ticks=1, pad=pad, reads=units)["data"]):
                                    col.append(int.from_bytes(b, "little"))
                        hist2.append(cols)
                        c.call("checkpoint_restore", name="verify-pad")
                finally:
                    c.call("checkpoint_drop", name="verify-pad", check=False)
                words = [{"offset": 2 * u, "buttons": [_pad_word_report(hist2[k][u], settle_ticks, hold_ticks, mk)
                                                        for k, mk in enumerate(masks)]} for u in range(len(units))]

                def follows(w: dict) -> bool:
                    a, b = w["buttons"]
                    return (all(x["latency_ticks"] and x["one_bit"] and x["held_to_the_end"] and x["release_latency_ticks"]
                                for x in (a, b)) and a["bits"] != b["bits"] and a["latency_ticks"] == b["latency_ticks"])

                followers = [w for w in words if follows(w)]
                lat = min(w["buttons"][0]["latency_ticks"] for w in followers) if followers else None
                f = {"ok": bool(followers) and (want_lat is None or lat == want_lat), "port": port,
                     "buttons": [_hx(mk)[-4:] for mk in masks], "measured_latency_ticks": lat,
                     "profile_latency_ticks": want_lat, "words": words}
                if not followers:
                    f["why"] = (f"no 2-byte word of memory.{pname} followed both buttons (one bit each, on while held "
                                f"for {hold_ticks} ticks, off after the release) in this state: the game may not take "
                                "input here (a scene), may ignore these buttons (buttons), or the word is not the pad word")
                elif want_lat is not None and lat != want_lat:
                    f["why"] = f"the word shows a button {lat} tick(s) after the pad was set; the profile says {want_lat}"
                elif want_lat is None:
                    f["note"] = f"the profile states no pad.latency_ticks; measured {lat}"
                F["pad"] = f
    finally:
        if restore:
            c.call("checkpoint_restore", name="verify", check=False)
        c.call("checkpoint_drop", name="verify", check=False)
        c.call("set_tick_pc", pc=prev_tick, check=False)
    checked = [f for f in F.values() if f.get("ok") is not None]
    res["ok"] = bool(checked) and all(f["ok"] for f in checked)
    res["passed"] = [n for n, f in F.items() if f.get("ok")]
    res["failed"] = [n for n, f in F.items() if f.get("ok") is False]
    done = {"loop_counter", "vsync_counter", pname}
    res["not_checked"] = [n for n in profile.memory if n not in done]
    if res["not_checked"]:
        res["not_checked_note"] = "no experiment exists for these memory names (rng and a project's own): check them by hand"
    path = ctx.dir / "verify.json"
    path.write_text(json.dumps(res, indent=1))
    res["path"] = str(path)
    return res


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
    ap.add_argument("--out", default=None, help="folder under the instance root (default discover, or verify)")
    ap.add_argument("--verify", metavar="PROFILE", help="do not discover: check this finished profile by experiment "
                                                        "(pass or fail per field)")
    a = ap.parse_args(argv)
    if a.verify:
        from .profile import Profile
        prof = Profile.load(a.verify)
        vout = a.out or "verify"

        def run(c, root, **_):
            prof.require_game(c.call("hello"))
            r = verify_profile(c, root, prof, out=vout, buttons=tuple(a.buttons.split(",")),
                               log=lambda m: print("  " + m, file=sys.stderr))
            for f in r["fields"].values():
                f.pop("words", None)        # the per-word histories are in verify.json
            return r
    else:
        run = discover
    a.out = a.out or "discover"
    kw = dict(out=a.out, states=a.state, verify_ticks=a.verify_ticks, port=a.pad_port, buttons=tuple(a.buttons.split(",")),
              skip=tuple(s for s in a.skip.split(",") if s), wide=a.wide, log=lambda m: print("  " + m, file=sys.stderr))
    from .client import Client
    if a.port:
        c = Client(a.port)
        root = c.call("hello").get("instance", {}).get("root")
        if not root:
            raise SystemExit("the instance reports no write root (hello.instance.root): launch it with the launcher")
        print(json.dumps(run(c, root, **kw), indent=1))
        return 0
    from .launcher import LaunchConfig, Session
    with Session() as s:
        inst = s.launch("discover", LaunchConfig(iso=Path(a.iso), statefile=Path(a.statefile) if a.statefile else None,
                                                 unlimited=True, rtc="2026-01-01 00:00:00"))
        c = inst.client()
        c.wait_vm()
        c.call("run", until={"vsyncs": a.settle_vsyncs}, timeout_s=600)
        print(json.dumps(run(c, inst.root, restore=False, **kw), indent=1))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (DiscoverError, ValueError) as e:     # ValueError: a profile that does not load or is for another game
        sys.exit(f"discover: {e}")
