# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: MIT
"""Reader for pxfs/1 frame stores written by the fork's capture_* commands.

A store is a directory:
    run.json                 manifest (regions, codecs, keyframes, stats)
    index.bin                64-byte header + one 64-byte record per frame
    regions/<name>/index.bin 32-byte header + one 32-byte record per frame
    regions/<name>/NNNNNN.dat sections (keyframes: all pages; deltas: dirty pages)
    states/kf_<frame>.p2s    real save states (restore_frame starts from these)
    fields/index.bin + NNNNNN.dat   displayed GS field per frame (optional)
    inputs.bin               32-byte applied-pad record per frame (one port)
    inputs_ports.bin         every pad slot per frame (engine 0.6.0+; inputs.py)
Byte layouts: agent/docs/FORMATS.md.

Standard library only. zstd comes from Python 3.14's compression.zstd, the
`zstandard` package, or the `zstd` command-line tool (in that order). XXH3 page
verification uses the `xxhash` package when available.

    from pcsx2dbg.pxfs import Store
    s = Store("/path/to/store")
    s.frames()                        # number of frames
    s.read("ee_ram", 120, 0x200010, 16)
    s.diff_pages("ee_ram", 100, 101)  # pages that changed
    s.history("ee_ram", 0x200012, 2)  # (frame, value) at every change
"""
from __future__ import annotations

import collections
import json
import os
import shutil
import struct
import subprocess
import zlib
from dataclasses import dataclass
from pathlib import Path

PAGE = 4096

# ---------------------------------------------------------------- zstd


def _zstd_backend():
    try:
        from compression import zstd as z  # Python 3.14+

        return lambda data: z.decompress(data)
    except ImportError:
        pass
    try:
        import zstandard  # type: ignore

        d = zstandard.ZstdDecompressor()
        return lambda data: d.decompress(data, max_output_size=1 << 30)
    except ImportError:
        pass
    exe = shutil.which("zstd") or ("/opt/homebrew/bin/zstd" if os.path.exists("/opt/homebrew/bin/zstd") else None)
    if exe:
        return lambda data: subprocess.run([exe, "-d", "-c", "-q"], input=data, capture_output=True,
                                           check=True).stdout
    raise RuntimeError("no zstd decompressor: use Python 3.14+, install `zstandard`, or the zstd tool")


_ZSTD = None


def zstd_decompress(data: bytes) -> bytes:
    global _ZSTD
    if _ZSTD is None:
        _ZSTD = _zstd_backend()
    return _ZSTD(data)


def _xxh3_backend():
    """XXH3-64 of bytes: the `xxhash` package, else the system's libxxhash
    (0.8+) through ctypes, else None (page verification is then skipped)."""
    try:
        import xxhash  # type: ignore

        return xxhash.xxh3_64_intdigest
    except ImportError:
        pass
    try:
        import ctypes
        import ctypes.util

        names = [ctypes.util.find_library("xxhash"), "libxxhash.so.0", "libxxhash.0.dylib",
                 "/opt/homebrew/lib/libxxhash.0.dylib", "/usr/local/lib/libxxhash.0.dylib", "xxhash.dll"]
        for name in names:
            if not name:
                continue
            try:
                fn = ctypes.CDLL(name).XXH3_64bits
            except (OSError, AttributeError):
                continue
            fn.restype = ctypes.c_uint64
            fn.argtypes = [ctypes.c_char_p, ctypes.c_size_t]
            if fn(b"", 0) == 0x2D06800538D394C2:      # XXH3-64 of the empty input
                return lambda data: fn(bytes(data), len(data))
    except Exception:  # noqa: BLE001  (no ctypes on this platform)
        pass
    return None


_XXH3: object = False       # False = not looked up yet


def xxh3_64(data: bytes) -> int | None:
    global _XXH3
    if _XXH3 is False:
        _XXH3 = _xxh3_backend()
    return _XXH3(data) if _XXH3 else None


# ---------------------------------------------------------------- records

FRAME_FMT = struct.Struct("<IIIIQQQIIIIII")  # 64 bytes
REGION_FMT = struct.Struct("<IHHIIQQ")       # 32 bytes
FIELD_FMT_HEAD = struct.Struct("<IIIIHHHH")  # first 24 bytes of a 128-byte field record

FLAG_NAMES = {0: "keyframe", 1: "state", 2: "field", 3: "external_write", 4: "forced_keyframe",
              6: "hash_only", 7: "mid_frame_halt"}


@dataclass
class Frame:
    frame: int
    vsync: int
    tick: int
    flags: int
    ee_cycle: int
    iop_cycle: int
    root_hash: int
    keyframe: int
    stall_us: int
    queue_wait_us: int
    dirty_pages: int
    bytes: int
    crc_ok: bool

    @property
    def flag_names(self) -> list[str]:
        return [n for b, n in FLAG_NAMES.items() if self.flags & (1 << b)]

    def as_dict(self) -> dict:
        d = dict(self.__dict__)
        d["root_hash"] = f"0x{self.root_hash:016x}"
        d["flags"] = self.flag_names
        return d


@dataclass
class RegionRec:
    frame: int
    codec: int
    flags: int
    chunk: int
    length: int
    offset: int
    region_hash: int

    @property
    def keyframe(self) -> bool:
        return bool(self.flags & 1)

    @property
    def unchanged(self) -> bool:
        return bool(self.flags & 2)


class Region:
    def __init__(self, store: "Store", name: str):
        self.store, self.name = store, name
        self.dir = store.path / "regions" / name
        raw = (self.dir / "index.bin").read_bytes()
        if raw[:8] != b"PXRGIDX1":
            raise ValueError(f"bad region index {self.dir}")
        self.id, self.size, self.base, self.npages, self.recsize = struct.unpack_from("<IIIII", raw, 8)
        n = (len(raw) - 32) // 32
        self.recs = [RegionRec(*REGION_FMT.unpack_from(raw, 32 + i * 32)) for i in range(n)]
        self._chunks: dict[int, bytes] = {}

    def chunk(self, i: int) -> bytes:
        if i not in self._chunks:
            self._chunks[i] = (self.dir / f"{i:06d}.dat").read_bytes()
        return self._chunks[i]

    def section(self, frame: int) -> dict | None:
        r = self.recs[frame]
        if r.length == 0:
            return None
        data = self.chunk(r.chunk)[r.offset:r.offset + r.length]
        if data[:4] != b"PXSC":
            raise ValueError(f"{self.name}: bad section at frame {frame}")
        fr, n, raw_len, comp_len, rid, flags, _ = struct.unpack_from("<IIIIIII", data, 4)
        key = bool(flags & 1)
        codec = (flags >> 8) & 0xFF
        o = 32
        if key:
            pages = list(range(n))
        else:
            pages = list(struct.unpack_from(f"<{n}I", data, o))
            o += 4 * n
        hashes = list(struct.unpack_from(f"<{n}Q", data, o))
        o += 8 * n
        payload = data[o:o + comp_len] if comp_len else b""
        return {"frame": fr, "key": key, "codec": codec, "pages": pages, "hashes": hashes,
                "payload": payload, "raw_len": raw_len}

    def keyframe_at_or_before(self, frame: int) -> int:
        for f in range(frame, -1, -1):
            if self.recs[f].keyframe:
                return f
        raise ValueError(f"{self.name}: no keyframe at or before {frame}")


class Store:
    def __init__(self, path: str | os.PathLike):
        self.path = Path(path)
        self.manifest = json.loads((self.path / "run.json").read_text())
        raw = (self.path / "index.bin").read_bytes()
        if raw[:8] != b"PXFSIDX1":
            raise ValueError(f"not a pxfs store: {self.path}")
        self.header = dict(zip(("version", "header_size", "record_size", "n_regions", "page_size",
                                "keyframe_every", "state_every", "flags"),
                               struct.unpack_from("<IIIIIIII", raw, 8)))
        n = (len(raw) - 64) // 64
        self._frames: list[Frame] = []
        for i in range(n):
            rec = raw[64 + i * 64: 128 + i * 64]
            vals = FRAME_FMT.unpack(rec)
            crc_ok = (zlib.crc32(rec[:60]) & 0xFFFFFFFF) == vals[-1]
            self._frames.append(Frame(*vals[:12], crc_ok))
        names = [r["name"] for r in sorted(self.manifest["regions"], key=lambda r: r["id"])]
        self.regions = {nm: Region(self, nm) for nm in names if (self.path / "regions" / nm).exists()}
        self._cache: "collections.OrderedDict[tuple, bytearray]" = collections.OrderedDict()
        self._hash_cache: "collections.OrderedDict[tuple, list]" = collections.OrderedDict()

    # ---------------------------------------------------------- basics
    def frames(self) -> int:
        # Only frames whose region records were all written are complete.
        n = len(self._frames)
        for r in self.regions.values():
            n = min(n, len(r.recs))
        return n

    def frame(self, i: int) -> Frame:
        return self._frames[i]

    def find_vsync(self, vsync: int) -> int | None:
        for f in self._frames:
            if f.vsync == vsync:
                return f.frame
        return None

    def region_for(self, space: str, addr: int) -> tuple[str, int]:
        """Maps (space, address) to (region, offset) the way the emulator's regions do."""
        a = addr
        if space == "ee":
            if 0x70000000 <= a < 0x70004000:
                return "ee_scratch", a - 0x70000000
            if 0x80000000 <= a < 0xC0000000:
                a &= 0x1FFFFFFF
            elif (a >> 28) in (2, 3):
                a &= 0x0FFFFFFF
            if a < 32 << 20:
                return "ee_ram", a
            for nm, base, size in (("ee_hw", 0x10000000, 0x10000), ("gs_priv", 0x12000000, 0x2000),
                                   ("vu0_code", 0x11000000, 0x1000), ("vu0_data", 0x11004000, 0x1000),
                                   ("vu1_code", 0x11008000, 0x4000), ("vu1_data", 0x1100C000, 0x4000)):
                if base <= a < base + size:
                    return nm, a - base
        elif space == "iop":
            if 0x80000000 <= a < 0xC0000000:
                a &= 0x1FFFFFFF
            if a < 0x800000:
                return "iop_ram", a & 0x1FFFFF
            if 0x1F800000 <= a < 0x1F810000:
                return "iop_hw", a - 0x1F800000
            if 0x1F900000 <= a < 0x1F910000:
                return "spu2_regs", a - 0x1F900000
        elif space == "spu2":
            return "spu2_ram", a
        raise ValueError(f"no region for {space}:0x{addr:08x}")

    # ---------------------------------------------------------- reconstruction
    def image(self, region: str, frame: int) -> bytes:
        """The full region contents at `frame` (keyframe + XOR deltas)."""
        if not self.manifest.get("contents", True):
            raise ValueError("hash-only store: no contents")
        reg = self.regions[region]
        key = (region, frame)
        if key in self._cache:
            self._cache.move_to_end(key)
            return bytes(self._cache[key])
        # Start from the nearest cached frame in [keyframe, frame], else the keyframe.
        kf = reg.keyframe_at_or_before(frame)
        start, img = None, None
        for f in range(frame - 1, kf - 1, -1):
            if (region, f) in self._cache:
                start, img = f, bytearray(self._cache[(region, f)])
                break
        if img is None:
            sec = reg.section(kf)
            raw = zstd_decompress(sec["payload"])
            img = bytearray(reg.npages * PAGE)
            img[:len(raw)] = raw
            start = kf
        for f in range(start + 1, frame + 1):
            sec = reg.section(f)
            if sec is None:
                continue
            raw = zstd_decompress(sec["payload"]) if sec["payload"] else b""
            if sec["key"]:
                img[:len(raw)] = raw
                continue
            for i, p in enumerate(sec["pages"]):
                chunk = raw[i * PAGE:(i + 1) * PAGE]
                o = p * PAGE
                if sec["codec"] == 2:
                    a = int.from_bytes(img[o:o + PAGE], "little")
                    b = int.from_bytes(chunk, "little")
                    img[o:o + PAGE] = (a ^ b).to_bytes(PAGE, "little")
                else:
                    img[o:o + PAGE] = chunk
        self._cache[key] = img
        while len(self._cache) > 24:
            self._cache.popitem(last=False)
        return bytes(img[:reg.size])

    def read(self, region: str, frame: int, offset: int, length: int) -> bytes:
        return self.image(region, frame)[offset:offset + length]

    def read_addr(self, space: str, addr: int, frame: int, length: int) -> bytes:
        region, off = self.region_for(space, addr)
        return self.read(region, frame, off, length)

    def page_hashes(self, region: str, frame: int) -> list[int]:
        """The page-hash vector of a region at `frame` (works for hash-only stores)."""
        reg = self.regions[region]
        key = (region, frame)
        if key in self._hash_cache:
            return list(self._hash_cache[key])
        kf = reg.keyframe_at_or_before(frame)
        start, vec = kf, None
        for f in range(frame - 1, kf - 1, -1):
            if (region, f) in self._hash_cache:
                start, vec = f, list(self._hash_cache[(region, f)])
                break
        if vec is None:
            vec = list(reg.section(kf)["hashes"])
        for f in range(start + 1, frame + 1):
            sec = reg.section(f)
            if sec is None:
                continue
            for p, h in zip(sec["pages"], sec["hashes"]):
                vec[p] = h
        self._hash_cache[key] = vec
        while len(self._hash_cache) > 64:
            self._hash_cache.popitem(last=False)
        return list(vec)

    def dirty_pages(self, region: str, frame: int) -> list[int]:
        sec = self.regions[region].section(frame)
        if sec is None or sec["key"]:
            return [] if sec is None else list(range(self.regions[region].npages))
        return sec["pages"]

    def diff_pages(self, region: str, fa: int, fb: int) -> list[int]:
        a, b = self.page_hashes(region, fa), self.page_hashes(region, fb)
        return [i for i, (x, y) in enumerate(zip(a, b)) if x != y]

    def diff_bytes(self, region: str, fa: int, fb: int, max_ranges: int = 256) -> list[tuple[int, int]]:
        """Changed byte ranges [(offset, length)] between two frames (contents stores)."""
        ia, ib = self.image(region, fa), self.image(region, fb)
        out = []
        for p in self.diff_pages(region, fa, fb):
            o = p * PAGE
            a, b = ia[o:o + PAGE], ib[o:o + PAGE]
            i = 0
            while i < len(a) and len(out) < max_ranges:
                if a[i] != b[i]:
                    j = i
                    while j < len(a) and a[j] != b[j]:
                        j += 1
                    out.append((o + i, j - i))
                    i = j
                else:
                    i += 1
        return out

    def history(self, region: str, offset: int, size: int, start: int = 0, end: int | None = None) -> list[tuple[int, bytes]]:
        """[(frame, bytes)] at `start` and at every frame where the value changed."""
        end = self.frames() - 1 if end is None else end
        page = offset // PAGE
        out, last = [], None
        for f in range(start, end + 1):
            if f > start and last is not None:
                sec = self.regions[region].section(f)
                if sec is None or (not sec["key"] and page not in sec["pages"] and
                                   (offset + size - 1) // PAGE not in sec["pages"]):
                    continue
            v = self.read(region, f, offset, size)
            if v != last:
                out.append((f, v))
                last = v
        return out

    def verify(self, frames: list[int] | None = None, regions: list[str] | None = None) -> dict:
        """Checks record CRCs and (with xxhash) that reconstructed pages hash to the stored hashes."""
        res = {"frames": self.frames(), "crc_bad": [f.frame for f in self._frames if not f.crc_ok],
               "pages_checked": 0, "pages_bad": [], "xxhash": xxh3_64(b"") is not None}
        if not res["xxhash"] or not self.manifest.get("contents", True):
            return res
        frames = frames if frames is not None else [0, self.frames() // 2, self.frames() - 1]
        for f in frames:
            for name in regions or list(self.regions):
                reg = self.regions[name]
                img = self.image(name, f)
                hashes = self.page_hashes(name, f)
                for p in range(reg.npages):
                    chunk = img[p * PAGE:min((p + 1) * PAGE, reg.size)]
                    res["pages_checked"] += 1
                    if xxh3_64(chunk) != hashes[p]:
                        res["pages_bad"].append((name, f, p))
        return res

    # ---------------------------------------------------------- fields
    def fields(self) -> list[dict]:
        p = self.path / "fields" / "index.bin"
        if not p.exists():
            return []
        raw = p.read_bytes()
        out = []
        for o in range(64, len(raw) - 127, 128):
            fr, vs, tk, flags, w, h, psm, circ = FIELD_FMT_HEAD.unpack_from(raw, o)
            regs = struct.unpack_from("<8Q", raw, o + 24)
            chunk, length, off, xxh, rawlen = struct.unpack_from("<IIQQI", raw, o + 88)
            out.append({"frame": fr, "vsync": vs, "tick": tk, "circuit": circ, "w": w, "h": h, "psm": psm,
                        "regs": regs, "chunk": chunk, "len": length, "off": off, "xxh3": xxh, "raw_len": rawlen})
        return out

    def field_rgba(self, frame: int, circuit: int | None = None) -> tuple[int, int, bytes, dict]:
        cands = [f for f in self.fields() if f["frame"] == frame and (circuit is None or f["circuit"] == circuit)]
        if not cands:
            raise ValueError(f"no field for frame {frame}")
        f = cands[-1]
        data = (self.path / "fields" / f"{f['chunk']:06d}.dat").read_bytes()[f["off"]:f["off"] + f["len"]]
        return f["w"], f["h"], zstd_decompress(data), f

    def inputs(self) -> list[dict]:
        """The applied pad per frame: frame, vsync, tick, buttons, lx, ly, rx,
        ry, port, source (the 32-byte record's port), and `pads` {slot: {...}}:
        every recorded pad slot for stores made by engine 0.6.0+, the one port
        for older stores (inputs.py; `inputs_format` tells which)."""
        from .inputs import read_store_inputs

        return read_store_inputs(self.path).records

    @property
    def inputs_format(self) -> int:
        """1 = the store records one port (made before 0.6.0); 2 = every pad slot."""
        return 2 if (self.path / "inputs_ports.bin").is_file() else 1

    def info(self) -> dict:
        n = self.frames()
        m = self.manifest
        sizes = {}
        for name, r in self.regions.items():
            sizes[name] = sum(f.stat().st_size for f in r.dir.glob("*.dat"))
        return {"path": str(self.path), "frames": n, "regions": list(self.regions),
                "keyframe_every": m.get("keyframe_every"), "state_every": m.get("state_every"),
                "contents": m.get("contents"), "codec": m.get("codec"), "final": m.get("final"),
                "stop_reason": m.get("stop_reason"), "stall_ms": m.get("stall_ms"),
                "first": self._frames[0].as_dict() if n else None,
                "last": self._frames[n - 1].as_dict() if n else None,
                "bytes_by_region": sizes,
                "states": sorted(int(p.stem[3:]) for p in (self.path / "states").glob("kf_*.p2s")),
                "fields": len(self.fields())}


# ---------------------------------------------------------------- divergence


def diverge(a: Store, b: Store, align: str = "frame", symbolize=None, max_bytes: int = 64) -> dict:
    """First divergence between two stores: frame, then regions, pages, bytes.

    align: "frame" (frame i vs i), "vsync" or "tick" (records with equal counters).
    symbolize(space, addr) -> str|None names addresses (optional).
    """
    pairs = []
    if align == "frame":
        pairs = [(i, i) for i in range(min(a.frames(), b.frames()))]
    else:
        key = (lambda f: f.vsync) if align == "vsync" else (lambda f: f.tick)
        idx_b = {}
        for f in b._frames[:b.frames()]:
            idx_b.setdefault(key(f), f.frame)
        for f in a._frames[:a.frames()]:
            if key(f) in idx_b:
                pairs.append((f.frame, idx_b[key(f)]))
    # 0.10.0: the lengths, so that "no divergence" over a common prefix is not read as "equal stores".
    report = {"compared": len(pairs), "align": align, "diverged": False,
              "frames_a": a.frames(), "frames_b": b.frames(), "same_length": a.frames() == b.frames()}
    for fa, fb in pairs:
        ra, rb = a.frame(fa), b.frame(fb)
        # 0.10.0: iop_cycle too.  The root hash does not cover the cycle counters, so two
        # frames with equal hashes can still stand at different emulated instants.
        if ra.root_hash == rb.root_hash and ra.ee_cycle == rb.ee_cycle and ra.iop_cycle == rb.iop_cycle:
            continue
        report.update(diverged=True, frame_a=fa, frame_b=fb, vsync_a=ra.vsync, vsync_b=rb.vsync,
                      tick_a=ra.tick, tick_b=rb.tick, ee_cycle_a=ra.ee_cycle, ee_cycle_b=rb.ee_cycle,
                      iop_cycle_a=ra.iop_cycle, iop_cycle_b=rb.iop_cycle,
                      root_equal=ra.root_hash == rb.root_hash)
        regions = []
        for name in a.regions:
            if name not in b.regions:
                continue
            ha, hb = a.regions[name].recs[fa].region_hash, b.regions[name].recs[fb].region_hash
            if ha == hb:
                continue
            pa, pb = a.page_hashes(name, fa), b.page_hashes(name, fb)
            pages = [i for i, (x, y) in enumerate(zip(pa, pb)) if x != y]
            ent = {"region": name, "pages": pages[:64], "n_pages": len(pages)}
            if a.manifest.get("contents", True) and b.manifest.get("contents", True) and pages:
                ia, ib = a.image(name, fa), b.image(name, fb)
                diffs = []
                base = a.regions[name].base
                for p in pages[:8]:
                    o = p * PAGE
                    for i in range(o, min(o + PAGE, len(ia))):
                        if ia[i] != ib[i]:
                            d = {"offset": i, "addr": f"0x{base + i:08x}", "a": ia[i], "b": ib[i]}
                            if symbolize:
                                d["symbol"] = symbolize(name, base + i)
                            diffs.append(d)
                            if len(diffs) >= max_bytes:
                                break
                    if len(diffs) >= max_bytes:
                        break
                ent["bytes"] = diffs
            regions.append(ent)
        report["regions"] = regions
        break
    return report


# ---------------------------------------------------------------- PNG (stdlib)


def write_png(path: str | os.PathLike, w: int, h: int, rgba: bytes, opaque: bool = True):
    rows = []
    for y in range(h):
        row = bytearray(rgba[y * w * 4:(y + 1) * w * 4])
        if opaque:
            row[3::4] = b"\xff" * w
        rows.append(b"\x00" + bytes(row))
    raw = zlib.compress(b"".join(rows), 6)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)) + \
        chunk(b"IDAT", raw) + chunk(b"IEND", b"")
    Path(path).write_bytes(png)
