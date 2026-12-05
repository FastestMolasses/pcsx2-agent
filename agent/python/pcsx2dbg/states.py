# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: MIT
"""What a save state file (.p2s) says about itself, without an emulator.

A state loads only in a build whose save-state version equals the file's
(`hello.emulator.save_version`).  The version is the first entry of the
archive, stored uncompressed, so the standard library reads it:

    from pcsx2dbg.states import state_info
    info = state_info("play.p2s")        # {"save_version": "0x9a5d0000", ...}

The same call says which game the state belongs to (`game`: the executable's
CRC, its name on the disc and the serial that name spells), read from the start
of the state's internal-structures entry.  That entry is usually zstd
compressed; it is decompressed with what pxfs already uses (Python 3.14's
compression.zstd, the `zstandard` package or the `zstd` tool).  `same_game()`
compares it with what an instance runs, so a state of another game can be
refused before it is loaded.
"""
from __future__ import annotations

import re
import struct
import zipfile
from pathlib import Path

VERSION_ENTRY = "PCSX2 Savestate Version.id"
STRUCTS_ENTRY = "PCSX2 Internal Structures.dat"
ZIP_ZSTD = 93
EXACT_ENTRY = "AgentDebugExact.bin"     # written by this fork's state_save {exact:true}


class StateFileError(ValueError):
    """Not a save state this tool can read."""


def _entry(path: Path, z: zipfile.ZipFile, name: str) -> bytes:
    """An archive entry's bytes: stored and deflated ones through zipfile, zstd
    ones (which zipfile reads only from Python 3.14) through pxfs's decompressor."""
    info = z.getinfo(name)
    if info.compress_type != ZIP_ZSTD:
        return z.read(name)
    with open(path, "rb") as f:
        f.seek(info.header_offset)
        hdr = f.read(30)
        if len(hdr) < 30 or hdr[:4] != b"PK\x03\x04":
            raise ValueError("bad local header")
        name_len, extra_len = struct.unpack_from("<HH", hdr, 26)
        f.seek(info.header_offset + 30 + name_len + extra_len)
        raw = f.read(info.compress_size)
    from .pxfs import zstd_decompress
    return zstd_decompress(raw)


def _game(data: bytes) -> dict:
    """The start of the internal-structures stream: the tag "BIOS" (32 bytes), the
    BIOS checksum (u32) and description (256 bytes), then the running executable's
    CRC (u32), its path (u32 length + bytes) and whether it had started (u8)."""
    if len(data) < 300 or data[:5] != b"BIOS\0":
        raise ValueError("the entry does not start with the BIOS tag")
    crc, n = struct.unpack_from("<II", data, 292)
    if n > 4096 or 300 + n + 1 > len(data):
        raise ValueError("implausible executable path length")
    elf = data[300:300 + n].decode("utf-8", "replace")
    m = re.search(r"([A-Za-z]{4})[_-](\d{3})\.(\d{2})", elf)
    on_disc = elf.lower().startswith("cdrom")
    return {"crc": f"0x{crc:08x}",
            # A disc executable is named after the serial (SLUS_000.00); a host file's folder is nobody's business.
            "elf": elf if on_disc else re.split(r"[\\/]", elf)[-1],
            "serial": f"{m.group(1).upper()}-{m.group(2)}{m.group(3)}" if m and on_disc else None,
            "elf_executed": bool(data[300 + n]),
            "bios": data[36:292].split(b"\0", 1)[0].decode("utf-8", "replace")}


def state_info(path) -> dict:
    """{path, bytes, save_version (hex string, as hello.emulator.save_version),
    exact (saved by this fork with its exact-replay data), screenshot, entries:
    {name: uncompressed size}, game: {crc, elf, serial, elf_executed, bios} or
    None with game_why}.  Raises StateFileError for a file that is no state."""
    path = Path(path)
    game, game_why = None, None
    try:
        with zipfile.ZipFile(path) as z:
            sizes = {i.filename: i.file_size for i in z.infolist()}
            if VERSION_ENTRY not in sizes:
                raise StateFileError(f"{path}: no '{VERSION_ENTRY}' entry: not a PCSX2 save state")
            if z.getinfo(VERSION_ENTRY).compress_type != zipfile.ZIP_STORED:
                raise StateFileError(f"{path}: the version entry is compressed; this reader expects it stored")
            raw = z.read(VERSION_ENTRY)
            if STRUCTS_ENTRY not in sizes:
                game_why = f"no '{STRUCTS_ENTRY}' entry"
            else:
                try:
                    game = _game(_entry(path, z, STRUCTS_ENTRY))
                except Exception as e:  # noqa: BLE001  (no decompressor, another layout: the version still stands)
                    game_why = f"the game could not be read from the state: {e}"
    except (OSError, zipfile.BadZipFile) as e:
        raise StateFileError(f"{path}: not a readable save state archive ({e})") from None
    if len(raw) < 4:
        raise StateFileError(f"{path}: the version entry is {len(raw)} bytes long")
    out = {"path": str(path), "bytes": path.stat().st_size, "save_version": f"0x{struct.unpack('<I', raw[:4])[0]:08x}",
           "exact": EXACT_ENTRY in sizes, "screenshot": "Screenshot.png" in sizes, "entries": sizes, "game": game}
    if game is None:
        out["game_why"] = game_why
    return out


def same_game(info: dict, hello: dict) -> dict:
    """Whether the state of `info` belongs to the game the instance of `hello`
    runs: {same_game: True | False | None (cannot tell), state_game, running, why}.
    Compared: the executable's CRC, and the serial when both sides name one."""
    sg = info.get("game")
    run = hello.get("game") if isinstance(hello, dict) else None
    out = {"same_game": None, "state_game": sg and {k: sg[k] for k in ("serial", "crc")}, "why": None,
           "running": run and {k: run.get(k) for k in ("kind", "serial", "crc")}}
    if not sg:
        out["why"] = info.get("game_why") or "the state does not say which game it belongs to"
    elif not isinstance(run, dict) or run.get("kind") not in ("disc", "elf"):
        out["why"] = "no game runs in the instance (the BIOS, or an engine before 0.6.0): not compared"
    elif not sg["elf_executed"] or not int(sg["crc"], 16):
        out["why"] = "the state was saved before the game's executable started: not compared"
    else:
        from .profile import normalize_serial
        want = {int(str(run.get(k) or "0"), 16) for k in ("crc", "current_crc")} - {0}
        if int(sg["crc"], 16) in want:
            out["same_game"] = True
        elif run.get("kind") == "disc" and sg["serial"] and normalize_serial(sg["serial"]) == normalize_serial(run.get("serial")):
            out.update(same_game=True, why="same serial, another executable CRC (a patched or another pressing)")
        elif want:
            out.update(same_game=False, why=(
                f"the state is of {sg['serial'] or sg['elf']} (crc {sg['crc']}) and the instance runs "
                f"{run.get('serial') or 'another program'} (crc {run.get('crc')}): loading it would put another game's "
                "memory under this disc. Launch that game and load the state there (pcsx2_launch {iso, statefile})"))
        else:
            out["why"] = "the instance does not report its executable's CRC yet: not compared"
    return out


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
