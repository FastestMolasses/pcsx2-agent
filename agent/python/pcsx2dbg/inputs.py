# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: MIT
"""Reader and replayer for input logs (`input_log`) and a frame store's inputs.

Two formats exist (agent/docs/FORMATS.md, "Input records"):

  format 1  one file of 32-byte records, one per vsync: the pad of ONE port.
            Every log and store written before engine 0.6.0.
  format 2  the same file, unchanged, plus a second file with every pad slot
            (a 64-byte header "PXPADS01", then one 80-byte record per vsync):
            "<log>.ports" next to an input log, "inputs_ports.bin" in a store.

read_log() reads either and returns the same records; a format-1 record has one
pad (its port), a format-2 record has every slot that held a controller.

    from pcsx2dbg.inputs import read_log, replay
    log = read_log("/path/to/take.inputs")          # .format, .records, .ports
    replay(client, log)                             # the VM paused at the take's start state
    client.call("run", until={"vsyncs": len(log.records)})

Pad slots: 0 and 1 are the console's two controller ports; 2..4 are port 1's
multitap slots B..D and 5..7 port 2's (PCSX2's unified pad numbering).
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field
from pathlib import Path

RECORD = 32
PORTS_MAGIC = b"PXPADS01"
PORTS_HEADER = 64
PORTS_RECORD = 80
PAD_SLOTS = 8
SOURCES = ("host", "v1", "timeline", "replay")
NEUTRAL = (0, 0x7F, 0x7F, 0x7F, 0x7F)


class InputLogError(ValueError):
    """The file is not an input log this reader understands."""


def _source(n: int):
    return SOURCES[n] if n < len(SOURCES) else n


def parse_records(raw: bytes) -> list[dict]:
    """The 32-byte records (format 1 and the main file of format 2)."""
    out = []
    for o in range(0, len(raw) - RECORD + 1, RECORD):
        vs, tk, buttons, lx, ly, rx, ry, port, src = struct.unpack_from("<IIHBBBBBB", raw, o)
        flags, cport, cslot, cards_out, cframes = struct.unpack_from("<BBBBH", raw, o + 16)
        frame = struct.unpack_from("<I", raw, o + 28)[0]
        rec = {"frame": frame, "vsync": vs, "tick": tk, "buttons": buttons, "lx": lx, "ly": ly, "rx": rx, "ry": ry,
               "port": port, "source": _source(src), "cards_out": cards_out}
        if flags & 1:
            rec["reseat"] = {"port": cport, "slot": cslot, "frames": cframes}
        out.append(rec)
    return out


def parse_ports(raw: bytes, what: str = "ports file") -> list[dict]:
    """The every-slot records: [{vsync, tick, frame, port, pads: {slot: {...}}}]."""
    if len(raw) < PORTS_HEADER or raw[:8] != PORTS_MAGIC:
        raise InputLogError(f"{what}: not an every-slot input file (no {PORTS_MAGIC.decode()} header)")
    version, head, rec_size, slots = struct.unpack_from("<IIII", raw, 8)
    if version != 1 or head < PORTS_HEADER or rec_size < PORTS_RECORD or slots != PAD_SLOTS:
        raise InputLogError(f"{what}: version {version} (header {head}, record {rec_size}, slots {slots}) is newer "
                            "than this reader (version 1): update pcsx2dbg")
    out = []
    for o in range(head, len(raw) - rec_size + 1, rec_size):
        vs, tk, frame, present, port = struct.unpack_from("<IIIBB", raw, o)
        pads = {}
        for slot in range(PAD_SLOTS):
            buttons, lx, ly, rx, ry, src, flags = struct.unpack_from("<HBBBBBB", raw, o + 16 + slot * 8)
            if flags & 1:
                pads[slot] = {"buttons": buttons, "lx": lx, "ly": ly, "rx": rx, "ry": ry, "source": _source(src)}
        out.append({"vsync": vs, "tick": tk, "frame": frame, "port": port, "pads": pads})
    return out


def parse_ports_timing(raw: bytes) -> dict | None:
    """What the every-slot file's header says about the run's timing (engine
    0.8.0+), or None for a file written before: {timing_model (1 upstream
    blocks, 2 canonical blocks + split probe blocks, 3 canonical + whole probe
    blocks), engine "M.m.p", tick_pc, tick_cpu, stop_probes (how many were
    armed, the tick included), stop_probes_hash}."""
    if len(raw) < PORTS_HEADER or raw[:8] != PORTS_MAGIC:
        return None
    model, ver, tick_pc, flags, nprobes, _ = struct.unpack_from("<IIIIII", raw, 24)
    (probes_hash,) = struct.unpack_from("<Q", raw, 48)
    if model == 0:
        return None
    return {"timing_model": model, "engine": f"{ver >> 16}.{(ver >> 8) & 0xff}.{ver & 0xff}",
            "tick_pc": tick_pc, "tick_cpu": "iop" if flags & 1 else "ee", "stop_probes": nprobes,
            "stop_probes_hash": f"0x{probes_hash:016x}"}


# A recording that does not say (made before 0.8.0) was timed with canonical
# blocks and split probe blocks, unless its instance ran upstream blocks.
LEGACY_TIMING_MODEL = 2
PROBE_BLOCKS = {2: "split", 3: "whole"}


@dataclass
class InputLog:
    """An input recording. `records`: one dict per vsync, in order: vsync, tick,
    frame, port (the 32-byte record's port), buttons/lx/ly/rx/ry and source of
    that port, cards_out, optional reseat {port, slot, frames}, and `pads`
    {slot: {buttons, lx, ly, rx, ry, source}} for every recorded slot."""

    path: Path
    format: int                       # 1 = one port; 2 = every pad slot
    records: list[dict] = field(default_factory=list)
    timing: dict | None = None        # parse_ports_timing(): None = recorded before 0.8.0

    @property
    def timing_model(self) -> int:
        """The timing model the recording was made under (LEGACY_TIMING_MODEL
        when it does not say)."""
        return int(self.timing["timing_model"]) if self.timing else LEGACY_TIMING_MODEL

    @property
    def ports(self) -> list[int]:
        """The pad slots the recording holds."""
        return sorted({s for r in self.records for s in r["pads"]})

    def active_ports(self) -> list[int]:
        """The slots whose pad left neutral at least once."""
        act = set()
        for r in self.records:
            for s, p in r["pads"].items():
                if (p["buttons"], p["lx"], p["ly"], p["rx"], p["ry"]) != NEUTRAL:
                    act.add(s)
        return sorted(act)

    def reseats(self) -> list[dict]:
        """Memory-card re-seats: [{offset (vsyncs from the first record), port, slot, frames}]."""
        if not self.records:
            return []
        v0 = self.records[0]["vsync"]
        return [{"offset": r["vsync"] - v0, **r["reseat"]} for r in self.records if "reseat" in r]

    def timeline(self) -> dict:
        """`input_timeline` parameters that replay the recording: one step
        function per recorded slot, offsets in vsyncs from the first record.
        A one-port recording gives {entries, port} (understood by every
        engine); several slots give {ports: {"0": [...], "1": [...]}} (0.6.0+)."""
        if not self.records:
            return {"entries": [], "port": 0, "index": "vsync"}
        v0 = self.records[0]["vsync"]
        tracks: dict[int, list] = {s: [] for s in self.ports}
        last: dict[int, tuple] = {}
        for r in self.records:
            for s, p in r["pads"].items():
                st = (p["buttons"], p["lx"], p["ly"], p["rx"], p["ry"])
                if last.get(s) != st:
                    tracks[s].append([r["vsync"] - v0, *st])
                    last[s] = st
        if len(tracks) == 1:
            (slot, entries), = tracks.items()
            return {"entries": entries, "port": slot, "index": "vsync"}
        return {"ports": {str(s): e for s, e in tracks.items()}, "index": "vsync"}

    def summary(self) -> dict:
        r = self.records
        return {"path": str(self.path), "format": self.format, "records": len(r), "ports": self.ports,
                "active_ports": self.active_ports(), "reseats": len(self.reseats()),
                "first_vsync": r[0]["vsync"] if r else None, "last_vsync": r[-1]["vsync"] if r else None,
                "first_tick": r[0]["tick"] if r else None, "last_tick": r[-1]["tick"] if r else None,
                "timing": self.timing, "timing_model": self.timing_model,
                "sources": sorted({str(p["source"]) for x in r for p in x["pads"].values()})}


def _merge(path: Path, raw: bytes, ports_raw: bytes | None, what: str) -> InputLog:
    if len(raw) % RECORD:
        # a log still being written may end in a partial record; anything else is not a log
        if len(raw) < RECORD:
            raise InputLogError(f"{what}: {len(raw)} bytes is not an input log (32-byte records)")
    recs = parse_records(raw)
    if ports_raw is None:
        for r in recs:
            r["pads"] = {r["port"]: {k: r[k] for k in ("buttons", "lx", "ly", "rx", "ry", "source")}}
        return InputLog(Path(path), 1, recs)
    allp = parse_ports(ports_raw, f"{what} (every-slot file)")
    n = min(len(recs), len(allp))        # a crash can leave one file a record ahead
    for r, a in zip(recs[:n], allp[:n]):
        if r["vsync"] != a["vsync"]:
            raise InputLogError(f"{what}: the every-slot file does not belong to this log (vsync {a['vsync']} "
                                f"against {r['vsync']})")
        r["pads"] = a["pads"]
    return InputLog(Path(path), 2, recs[:n], parse_ports_timing(ports_raw))


def read_log(path) -> InputLog:
    """Read an input log written by `input_log` (either format)."""
    path = Path(path)
    try:
        raw = path.read_bytes()
    except OSError as e:
        raise InputLogError(f"cannot read the input log {path}: {e}") from None
    if raw[:8] == PORTS_MAGIC:
        raise InputLogError(f"{path} is the every-slot file of a log: give the log itself "
                            f"({str(path)[:-6] if str(path).endswith('.ports') else 'the path without .ports'})")
    side = Path(str(path) + ".ports")
    return _merge(path, raw, side.read_bytes() if side.is_file() else None, str(path))


def read_store_inputs(store_dir) -> InputLog:
    """The inputs of a frame store (inputs.bin, with inputs_ports.bin when the
    store has it), as an InputLog."""
    d = Path(store_dir)
    main, side = d / "inputs.bin", d / "inputs_ports.bin"
    if not main.is_file():
        return InputLog(main, 1, [])
    return _merge(main, main.read_bytes(), side.read_bytes() if side.is_file() else None, str(main))


def select_timing(client, model: int, what: str = "the recording") -> dict:
    """Put the instance on the timing model a recording was made under, as far
    as that can be done at run time: the probe block shape (`jit_reset
    {probe_blocks}`: whole for model 3, split for model 2). Returns {model,
    probe_blocks, changed, warning?}. A warning, not an error, where it cannot
    be done: upstream blocks against canonical ones (a launch option), or an
    engine older than 0.8.0, which only knows split probe blocks."""
    emu = client.call("hello").get("emulator") or {}
    out = {"model": model, "probe_blocks": emu.get("probe_blocks", "split"), "changed": False}
    canonical = emu.get("canonical_blocks", True)
    if model == 1 or not canonical:
        if (model == 1) == bool(canonical):
            out["warning"] = (f"{what} was made with {'upstream' if model == 1 else 'canonical'} blocks and this "
                              f"instance runs {'canonical' if canonical else 'upstream'} blocks: timing differs "
                              "(launch with the matching upstream_blocks setting)")
        return out
    want = PROBE_BLOCKS.get(model)
    if want is None:
        out["warning"] = f"{what}: timing model {model} is newer than this client knows"
        return out
    if "probe_blocks" not in emu:                      # an engine before 0.8.0: split only
        if want != "split":
            out["warning"] = (f"{what} was made with whole probe blocks (0.8.0+); this engine only has split "
                              "ones: a replay with a stop probe armed can differ by cycles")
        return out
    if emu["probe_blocks"] != want:
        r = client.call("jit_reset", cpu="ee", probe_blocks=want)
        out.update(probe_blocks=r.get("probe_blocks"), changed=bool(r.get("changed")))
    return out


def replay(client, log: InputLog, reseats: bool = True, timing: str = "recording") -> dict:
    """Install `log` on a PAUSED instance that stands at the recording's start
    state: schedule its memory-card re-seats and upload its timeline (offset 0
    = the next vsync).  Then run len(log.records) vsyncs.  Returns {vsyncs,
    ports, entries, reseats, timeline, timing, config}.  `config` (0.10.0) is
    provenance.check(): whether this instance has the configuration the log
    was recorded under, with the differing keys and a `warning` when not.  Raises when the recording holds more
    than one slot and the engine is older than 0.6.0.

    0.8.0: `timing` "recording" (default) first puts the instance on the
    recording's probe block shape (select_timing: a log made before 0.8.0
    replays with split probe blocks, as it was recorded), and the result's
    `timing` says what was selected, with a `warning` when the armed tick PC
    differs from the recording's; "keep" leaves the instance as it is."""
    tl = log.timeline()
    hello = client.call("hello")
    timing_out = None
    if timing == "recording":
        timing_out = select_timing(client, log.timing_model, str(log.path))
        if log.timing:
            st = client.call("state")
            now_pc = int(st.get("tick_pc") or 0, 16) if isinstance(st.get("tick_pc"), str) else int(st.get("tick_pc") or 0)
            if now_pc != log.timing["tick_pc"] and "warning" not in timing_out:
                timing_out["warning"] = (f"the tick PC armed now (0x{now_pc:08x}) is not the recording's "
                                         f"(0x{log.timing['tick_pc']:08x}): arm the same stop probes as when it was "
                                         "recorded, or timing can differ")
    elif timing != "keep":
        raise ValueError('timing: "recording" or "keep"')
    if "ports" in tl:
        from .client import version_tuple
        if version_tuple(hello.get("server_version"))[:2] < (0, 6):
            raise InputLogError(f"{log.path} records pad slots {log.ports}; this engine "
                                f"({hello.get('server_version')}) replays one port only (0.6.0+ replays all)")
    now = client.call("state")["vsync"]
    scheduled = []
    for rs in log.reseats() if reseats else []:
        client.call("card_reseat", at_vsync=now + 1 + rs["offset"], port=rs["port"], slot=rs["slot"], frames=rs["frames"])
        scheduled.append(rs)
    r = client.call("input_timeline", hold_last=True, **tl)
    # 0.10.0: the configuration the log was recorded under (`<log>.json`) against this instance's.
    from . import provenance
    return {"vsyncs": len(log.records), "ports": log.ports, "entries": r.get("entries"), "reseats": scheduled,
            "timeline": {k: r.get(k) for k in ("index", "base_vsync", "base_tick", "ports")}, "timing": timing_out,
            "config": provenance.check(client, provenance.recorded(log.path))}
