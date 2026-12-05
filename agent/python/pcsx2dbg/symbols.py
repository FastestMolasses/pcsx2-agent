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
address.  The result reports, per source, how many symbols it gave and how many
lines with text were not understood (`skipped_lines`, `first_skipped`), and a
`warning` when a source gave none.  One output file is one symbol set; for code that is loaded at run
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


COMMENT = re.compile(r"^\s*(//|#|;|/\*|\*)")


def _skip(skipped: list | None, lineno: int, line: str) -> None:
    """Count a line that holds text but gave no symbol (blank lines and
    comment lines are not counted)."""
    if skipped is not None and line.strip() and not COMMENT.match(line):
        skipped.append(lineno)


def read_assignments(path: Path, skipped: list | None = None) -> dict[int, tuple[str, int]]:
    out: dict[int, tuple[str, int]] = {}
    for i, line in enumerate(Path(path).read_text(errors="replace").splitlines(), 1):
        m = ASSIGN.match(line)
        if not m or not NAME_OK.match(m.group(1)):
            _skip(skipped, i, line)
            continue
        name, addr, rest = m.group(1), int(m.group(2), 0), m.group(3)
        sm = SIZE.search(rest)
        size = int(sm.group(1), 0) if sm else 0
        out[addr] = (name, size)
    return out


def read_csv(path: Path, skipped: list | None = None) -> dict[int, tuple[str, int]]:
    out: dict[int, tuple[str, int]] = {}
    with open(path, newline="") as f:
        for i, row in enumerate(csv.DictReader(f), 2):       # line 1 is the header row
            name = (row.get("name") or "").strip()
            try:
                addr = int(row.get("vram") or row.get("address") or row.get("addr") or "", 0)
            except ValueError:
                _skip(skipped, i, ",".join(str(v) for v in row.values() if v))
                continue
            try:
                size = int(row.get("size_bytes") or row.get("size") or "0", 0)
            except ValueError:
                size = 0
            if NAME_OK.match(name):
                out[addr] = (name, size)
            else:
                _skip(skipped, i, name or "?")
    return out


def read_sym(path: Path, skipped: list | None = None) -> dict[int, tuple[str, int]]:
    out: dict[int, tuple[str, int]] = {}
    for i, line in enumerate(Path(path).read_text(errors="replace").splitlines(), 1):
        m = NOCASH.match(line)
        if m and NAME_OK.match(m.group(2)):
            out[int(m.group(1), 16)] = (m.group(2), int(m.group(3), 16) if m.group(3) else 0)
        else:
            _skip(skipped, i, line)
    return out


def read_any(path: Path, skipped: list | None = None) -> dict[int, tuple[str, int]]:
    """The symbols of one source. `skipped` (a list) receives the line numbers
    that hold text but were not understood."""
    suffix = Path(path).suffix.lower()
    if suffix == ".sym":
        return read_sym(path, skipped)
    if suffix == ".csv":
        return read_csv(path, skipped)
    return read_assignments(path, skipped)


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
        skipped: list[int] = []
        syms = read_any(src, skipped)
        merged.update(syms)
        ent = {"path": str(src), "count": len(syms), "skipped_lines": len(skipped)}
        if skipped:
            ent["first_skipped"] = skipped[:5]
        per_source.append(ent)
    res = {"path": str(out), "count": write_sym(Path(out), merged), "sources": per_source}
    empty = [e["path"] for e in per_source if e["count"] == 0]
    if empty:
        res["warning"] = ("no symbol was read from: " + ", ".join(empty) + " (formats by suffix: .sym nocash, "
                          ".csv with an address and a name column, anything else 'name = 0xADDR;' lists)")
    return res


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("sources", type=Path, nargs="+", help="symbol lists, lowest priority first")
    ap.add_argument("--out", type=Path, required=True, help="the nocash .sym file to write")
    a = ap.parse_args()
    print(json.dumps(convert(a.sources, a.out), indent=1))


if __name__ == "__main__":
    main()
