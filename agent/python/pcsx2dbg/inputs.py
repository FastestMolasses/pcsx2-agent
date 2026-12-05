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


@dataclass
class InputLog:
    """An input recording. `records`: one dict per vsync, in order: vsync, tick,
    frame, port (the 32-byte record's port), buttons/lx/ly/rx/ry and source of
    that port, cards_out, optional reseat {port, slot, frames}, and `pads`
    {slot: {buttons, lx, ly, rx, ry, source}} for every recorded slot."""

    path: Path
    format: int                       # 1 = one port; 2 = every pad slot
    records: list[dict] = field(default_factory=list)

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
    return InputLog(Path(path), 2, recs[:n])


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


def replay(client, log: InputLog, reseats: bool = True) -> dict:
    """Install `log` on a PAUSED instance that stands at the recording's start
    state: schedule its memory-card re-seats and upload its timeline (offset 0
    = the next vsync).  Then run len(log.records) vsyncs.  Returns {vsyncs,
    ports, entries, reseats, timeline}.  Raises when the recording holds more
    than one slot and the engine is older than 0.6.0."""
    tl = log.timeline()
    hello = client.call("hello")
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
    return {"vsyncs": len(log.records), "ports": log.ports, "entries": r.get("entries"), "reseats": scheduled,
            "timeline": {k: r.get(k) for k in ("index", "base_vsync", "base_tick", "ports")}}
