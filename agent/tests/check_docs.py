#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: MIT
"""Link check of the fork's own docs (no emulator, no network, standard library).

Every relative Markdown link in README.md, the fork section of AGENTS.md and
the Markdown files under agent/ must point at a file or folder that exists in
the checkout, and a `#fragment` must name a heading of the target file (the
anchors GitHub generates). Links to other hosts are listed with --external but
never fetched: a check that depends on the network fails for reasons that have
nothing to do with the change under test.

    python3 agent/tests/check_docs.py
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FORK_END = "<!-- END agent-debug fork section -->"   # below it AGENTS.md is upstream's file

LINK = re.compile(r"(?<!\!)\[(?:[^\]\[]|\[[^\]]*\])*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
FENCE = re.compile(r"^\s*(```|~~~)")


def doc_files() -> list[Path]:
    files = [ROOT / "README.md", ROOT / "AGENTS.md"]
    files += sorted(p for p in (ROOT / "agent").rglob("*.md")
                    if ".venv" not in p.parts and "node_modules" not in p.parts)
    return [p for p in files if p.is_file()]


def prose_lines(path: Path) -> list[tuple[int, str]]:
    """(line number, text) outside fenced code blocks; inline code spans removed."""
    out, fenced = [], False
    text = path.read_text(encoding="utf-8")
    if path.name == "AGENTS.md" and FORK_END in text:
        text = text.split(FORK_END)[0]
    for n, line in enumerate(text.splitlines(), 1):
        if FENCE.match(line):
            fenced = not fenced
            continue
        if not fenced:
            out.append((n, line))
    return out


def slug(heading: str) -> str:
    """The anchor GitHub gives a heading: lower case, punctuation dropped,
    spaces to hyphens (Markdown markup in the heading does not count)."""
    h = re.sub(r"`([^`]*)`", r"\1", heading)
    h = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", h)
    h = re.sub(r"[*_]{1,3}([^*_]+)[*_]{1,3}", r"\1", h)
    h = h.strip().lower()
    h = re.sub(r"[^\w\- ]", "", h, flags=re.UNICODE)
    return h.replace(" ", "-")


def anchors(path: Path, cache: dict[Path, set[str]]) -> set[str]:
    if path not in cache:
        seen: dict[str, int] = {}
        found: set[str] = set()
        for _, line in prose_lines(path):
            m = HEADING.match(line)
            if not m:
                continue
            s = slug(m.group(2))
            k = seen.get(s, 0)
            seen[s] = k + 1
            found.add(s if k == 0 else f"{s}-{k}")       # GitHub numbers repeated headings
        cache[path] = found
    return cache[path]


def check() -> tuple[list[str], list[str], int]:
    errors, external, count = [], [], 0
    cache: dict[Path, set[str]] = {}
    for path in doc_files():
        rel = path.relative_to(ROOT).as_posix()
        for n, line in prose_lines(path):
            for target in LINK.findall(re.sub(r"`[^`]*`", "", line)):
                count += 1
                if re.match(r"^[a-z][a-z0-9+.-]*:", target, re.I):   # http:, https:, mailto:, pcsx2:
                    external.append(f"{rel}:{n}: {target}")
                    continue
                file_part, _, frag = target.partition("#")
                dest = path if not file_part else (path.parent / file_part)
                if not dest.exists():
                    errors.append(f"{rel}:{n}: {target}: no such file or folder")
                    continue
                if frag and dest.is_file() and dest.suffix.lower() == ".md":
                    if frag.lower() not in anchors(dest.resolve(), cache):
                        errors.append(f"{rel}:{n}: {target}: no heading with that anchor in "
                                      f"{dest.resolve().relative_to(ROOT).as_posix()}")
    return errors, external, count


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--external", action="store_true", help="also list the links to other hosts (not fetched)")
    a = ap.parse_args()
    errors, external, count = check()
    for e in errors:
        print(f"[FAIL] {e}")
    if a.external:
        for e in external:
            print(f"  external {e}")
    files = len(doc_files())
    print(f"{count - len(external) - len(errors)}/{count - len(external)} relative links resolve "
          f"({files} files, {len(external)} external links not fetched)")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
