# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: MIT
"""What a save state file (.p2s) says about itself, without an emulator.

A state loads only in a build whose save-state version equals the file's
(`hello.emulator.save_version`).  The version is the first entry of the
archive, stored uncompressed, so the standard library reads it:

    from pcsx2dbg.states import state_info
    info = state_info("play.p2s")        # {"save_version": "0x9a5d0000", ...}

The game's serial is inside a compressed entry and is not reported here.
"""
from __future__ import annotations

import struct
import zipfile
from pathlib import Path

VERSION_ENTRY = "PCSX2 Savestate Version.id"
EXACT_ENTRY = "AgentDebugExact.bin"     # written by this fork's state_save {exact:true}


class StateFileError(ValueError):
    """Not a save state this tool can read."""


def state_info(path) -> dict:
    """{path, bytes, save_version (hex string, as hello.emulator.save_version),
    exact (saved by this fork with its exact-replay data), screenshot, entries:
    {name: uncompressed size}}.  Raises StateFileError for anything else."""
    path = Path(path)
    try:
        with zipfile.ZipFile(path) as z:
            sizes = {i.filename: i.file_size for i in z.infolist()}
            if VERSION_ENTRY not in sizes:
                raise StateFileError(f"{path}: no '{VERSION_ENTRY}' entry: not a PCSX2 save state")
            if z.getinfo(VERSION_ENTRY).compress_type != zipfile.ZIP_STORED:
                raise StateFileError(f"{path}: the version entry is compressed; this reader expects it stored")
            raw = z.read(VERSION_ENTRY)
    except (OSError, zipfile.BadZipFile) as e:
        raise StateFileError(f"{path}: not a readable save state archive ({e})") from None
    if len(raw) < 4:
        raise StateFileError(f"{path}: the version entry is {len(raw)} bytes long")
    return {"path": str(path), "bytes": path.stat().st_size, "save_version": f"0x{struct.unpack('<I', raw[:4])[0]:08x}",
            "exact": EXACT_ENTRY in sizes, "screenshot": "Screenshot.png" in sizes, "entries": sizes}


def loads_in(info: dict, hello: dict) -> dict:
    """Whether the state of `info` can load in the build that answered `hello`:
    {loads_here: True | False | None (the engine does not say), build_save_version, why}."""
    build = (hello.get("emulator") or {}).get("save_version")
    if not isinstance(build, str) or not build.startswith("0x"):
        return {"loads_here": None, "build_save_version": build,
                "why": "this engine does not report its save-state version (before 0.6.0)"}
    same = int(build, 16) == int(info["save_version"], 16)
    return {"loads_here": same, "build_save_version": build,
            "why": None if same else (f"the file was saved with save-state version {info['save_version']} and this "
                                      f"build loads only {build}: make the state again with this build, or use the "
                                      "build that saved it")}
