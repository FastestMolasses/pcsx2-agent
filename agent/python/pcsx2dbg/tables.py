# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: MIT
"""Reader for watch tables (table_add): a 256-byte header, fixed-size rows, and
a JSON schema next to the file (<path>.json). Layout: docs/FORMATS.md.

    from pcsx2dbg.tables import Table
    t = Table("root/tables/player.tbl")
    for row in t.rows(): print(row["vsync"], row["pos"])
    arr = t.numpy()     # structured array over a read-only memmap (needs numpy)
"""
from __future__ import annotations

import json
import struct
from pathlib import Path

HEADER = 256


class Table:
    def __init__(self, path):
        self.path = Path(path)
        self.schema = json.loads(Path(str(self.path) + ".json").read_text())
        raw = self.path.read_bytes()[:HEADER]
        if len(raw) < HEADER:
            # The engine writes a table in the background while it is armed.
            raise ValueError(f"the watch table {self.path} is still being written (its file has no complete header "
                             "yet): remove the table first (pcsx2_table {action:'remove', name}; table_remove), the "
                             "file is complete when that returns")
        if raw[:8] != b"PXTBL001":
            raise ValueError(f"not a watch table: {self.path}")
        (self.version, self.row_size, self.n_spans, self.schema_len, self.trigger,
         self.every) = struct.unpack_from("<IIIIII", raw, 8)
        self.created_ms, self.trigger_pc, self.cpu, self.rows_at_close = struct.unpack_from("<QIIQ", raw, 32)

    def count(self) -> int:
        return (self.path.stat().st_size - HEADER) // self.row_size

    def rows(self, start: int = 0, end: int | None = None) -> list[dict]:
        data = self.path.read_bytes()[HEADER:]
        n = len(data) // self.row_size
        end = n if end is None else min(end, n)
        out = []
        for i in range(start, end):
            o = i * self.row_size
            seq, vsync, tick, flags, cyc = struct.unpack_from("<IIIIQ", data, o)
            row = {"seq": seq, "vsync": vsync, "tick": tick, "flags": flags, "ee_cycle": cyc}
            for s in self.schema["spans"]:
                row[s["name"]] = data[o + s["offset"]: o + s["offset"] + s["len"]]
            out.append(row)
        return out

    def to_columns(self, out_dir) -> dict:
        """Writes one raw little-endian file per column (true columnar layout) plus
        columns.json describing them; numpy.fromfile(path, dtype) loads each."""
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        data = self.path.read_bytes()[HEADER:]
        n = len(data) // self.row_size
        cols = [("seq", 0, 4, "<u4"), ("vsync", 4, 4, "<u4"), ("tick", 8, 4, "<u4"), ("flags", 12, 4, "<u4"),
                ("ee_cycle", 16, 8, "<u8")] + [(s["name"], s["offset"], s["len"], f"|u1x{s['len']}")
                                                for s in self.schema["spans"]]
        index = {"rows": n, "columns": []}
        for name, off, ln, dtype in cols:
            buf = bytearray(n * ln)
            for i in range(n):
                buf[i * ln:(i + 1) * ln] = data[i * self.row_size + off:i * self.row_size + off + ln]
            p = out / f"{name}.bin"
            p.write_bytes(bytes(buf))
            index["columns"].append({"name": name, "file": p.name, "item_size": ln, "dtype": dtype})
        (out / "columns.json").write_text(__import__("json").dumps(index, indent=1))
        return index

    def numpy(self):
        import numpy as np  # optional dependency

        fields = [("seq", "<u4", 0), ("vsync", "<u4", 4), ("tick", "<u4", 8), ("flags", "<u4", 12),
                  ("ee_cycle", "<u8", 16)]
        names, formats, offsets = zip(*fields)
        names, formats, offsets = list(names), list(formats), list(offsets)
        for s in self.schema["spans"]:
            names.append(s["name"])
            formats.append(("u1", (s["len"],)) if s["len"] > 1 else "u1")
            offsets.append(s["offset"])
        dt = np.dtype({"names": names, "formats": formats, "offsets": offsets, "itemsize": self.row_size})
        return np.memmap(self.path, dtype=dt, mode="r", offset=HEADER, shape=(self.count(),))
