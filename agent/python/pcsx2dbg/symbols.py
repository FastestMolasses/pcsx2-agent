# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: MIT
"""Converts a project's own symbol lists to nocash .sym files (one
"address name[,size]" per line) for symbols_load.

Reads NAMES AND ADDRESSES ONLY (never code or data).  Source formats, chosen by
the file's suffix:

  *.sym   nocash: "00100000 name" or "00100000 name,00000040"
  *.csv   a header row with a column vram | address | addr, a column name, and
          optionally size_bytes | size
  other   assignment lists as linkers and splitters write them:
          "name = 0x00100000; // type:func size:0x40"

    python3 -m pcsx2dbg.symbols --out /scratch/root/symbols/main.sym symbols.txt functions.csv

Sources are merged lowest priority first: a later file's name wins at the same
address.  One output file is one symbol set; for code that is loaded at run
time (overlays, modules) write one set per module and load it with a "when"
condition (see the profile's `symbols` list, agent/docs/PROFILES.md).
"""
from __future__ import annotations

import argparse
import csv
import json
import re
from pathlib import Path

ASSIGN = re.compile(r"^\s*([A-Za-z_.$][\w.$@]*)\s*=\s*(0x[0-9A-Fa-f]+|\d+)\s*;(.*)$")
SIZE = re.compile(r"size:(0x[0-9A-Fa-f]+|\d+)")
NOCASH = re.compile(r"^\s*([0-9A-Fa-f]{1,8})\s+([^\s,]+)(?:,([0-9A-Fa-f]+))?\s*$")
NAME_OK = re.compile(r"^[A-Za-z_.$][\w.$@:]{0,254}$")


def read_assignments(path: Path) -> dict[int, tuple[str, int]]:
    out: dict[int, tuple[str, int]] = {}
    for line in Path(path).read_text(errors="replace").splitlines():
        m = ASSIGN.match(line)
        if not m:
            continue
        name, addr, rest = m.group(1), int(m.group(2), 0), m.group(3)
        sm = SIZE.search(rest)
        size = int(sm.group(1), 0) if sm else 0
        if NAME_OK.match(name):
            out[addr] = (name, size)
    return out


def read_csv(path: Path) -> dict[int, tuple[str, int]]:
    out: dict[int, tuple[str, int]] = {}
    with open(path, newline="") as f:
        for row in csv.DictReader(f):
            try:
                addr = int(row.get("vram") or row.get("address") or row.get("addr") or "", 0)
            except ValueError:
                continue
            name = (row.get("name") or "").strip()
            try:
                size = int(row.get("size_bytes") or row.get("size") or "0", 0)
            except ValueError:
                size = 0
            if NAME_OK.match(name):
                out[addr] = (name, size)
    return out


def read_sym(path: Path) -> dict[int, tuple[str, int]]:
    out: dict[int, tuple[str, int]] = {}
    for line in Path(path).read_text(errors="replace").splitlines():
        m = NOCASH.match(line)
        if m and NAME_OK.match(m.group(2)):
            out[int(m.group(1), 16)] = (m.group(2), int(m.group(3), 16) if m.group(3) else 0)
    return out


def read_any(path: Path) -> dict[int, tuple[str, int]]:
    suffix = Path(path).suffix.lower()
    if suffix == ".sym":
        return read_sym(path)
    if suffix == ".csv":
        return read_csv(path)
    return read_assignments(path)


def write_sym(path: Path, syms: dict[int, tuple[str, int]]) -> int:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for addr in sorted(syms):
        name, size = syms[addr]
        lines.append(f"{addr:08x} {name},{size:08x}" if size > 1 else f"{addr:08x} {name}")
    path.write_text("\n".join(lines) + "\n")
    return len(lines)


def convert(sources: list, out: Path) -> dict:
    """Merge `sources` (lowest priority first) into the nocash file `out`."""
    merged: dict[int, tuple[str, int]] = {}
    per_source = []
    for src in sources:
        src = Path(src)
        if not src.is_file():
            raise FileNotFoundError(f"no symbol source {src}")
        syms = read_any(src)
        merged.update(syms)
        per_source.append({"path": str(src), "count": len(syms)})
    return {"path": str(out), "count": write_sym(Path(out), merged), "sources": per_source}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("sources", type=Path, nargs="+", help="symbol lists, lowest priority first")
    ap.add_argument("--out", type=Path, required=True, help="the nocash .sym file to write")
    a = ap.parse_args()
    print(json.dumps(convert(a.sources, a.out), indent=1))


if __name__ == "__main__":
    main()
