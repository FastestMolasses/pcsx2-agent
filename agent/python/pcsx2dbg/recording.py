# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: MIT
"""Boot-rooted recordings, and their regeneration on another emulator build.

A save state loads only in the PCSX2 version family that saved it, so a
recording that starts from a state dies with that version.  A recording that
starts at power-on needs no state: its inputs replayed from a cold boot on any
build reproduce it, as far as that build emulates the same machine.  This
module records such recordings (`Recorder`), reads them (`Recording`), replays
one on a build and re-saves its states there (`regenerate`), and compares two
recordings tick by tick (`compare`).  Format: agent/docs/FORMATS.md section 9
(`pcsx2-agent-recording/1`); what survives an emulator update, measured:
agent/docs/UPSTREAM_SYNC.md.

    from pcsx2dbg import recording
    from pcsx2dbg.launcher import LaunchConfig, Session
    with Session() as s:
        cfg = recording.boot_config(LaunchConfig(bios_only=True, pads=2))   # paused at power-on, fixed clock
        inst = s.launch("rec", cfg)
        rec = recording.Recorder.begin(inst, "boot", cfg=cfg)               # vsync 0: logs, tables, hashes on
        rec.pads({"0": [[60, 0x4000, 127, 127, 127, 127], [64, 0, 127, 127, 127, 127]]})
        rec.run(vsyncs=600)
        rec.state("menu")                                                    # an accelerator, not the root
        rec.run(vsyncs=300)
        path = rec.finish()                                                  # <instance root>/boot
    report = recording.regenerate(path, out="regen", app="/other/build/PCSX2.app")

Command line: `python3 -m pcsx2dbg.recording info|compare|record|regenerate`.

Everything a recording holds (states, memory words, hashes, card images) comes
from the BIOS and the game that ran: treat it like the game itself.
"""
from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import os
import shutil
import struct
import sys
import time
from pathlib import Path

from . import inputs as _inputs
from ._version import __version__
from .client import version_tuple

FORMAT = "pcsx2-agent-recording/1"
REPORT_FORMAT = "pcsx2-agent-regeneration/1"
DEFAULT_RTC = "2026-01-01 00:00:00"
VSYNC_MAGIC = b"PXRVS001"
VSYNC_HEADER = 64
NEUTRAL = (0, 0x7F, 0x7F, 0x7F, 0x7F)
RUN_CHUNK = 3600            # vsyncs or ticks per `run` request
ALIGNMENTS = ("vsync", "tick")


class RecordingError(ValueError):
    """A recording cannot be made, read or replayed as asked; the message says why."""


# ------------------------------------------------------------------ helpers
def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _num(v) -> int:
    return int(v, 16) if isinstance(v, str) else int(v or 0)


def _write_json(path: Path, obj) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(obj, indent=1, sort_keys=False) + "\n")
    os.replace(tmp, path)


def bios_identity(bios_dir) -> dict:
    """{file name: sha256} of a BIOS folder (the ROM and its NVRAM / MEC files):
    identity only, never content."""
    d = Path(bios_dir).expanduser()
    return {p.name: _sha256(p) for p in sorted(d.iterdir()) if p.is_file()} if d.is_dir() else {}


def boot_config(cfg, rtc: str | None = None):
    """A copy of LaunchConfig `cfg` for a boot-rooted recording or its replay:
    the VM is created paused at power-on (vsync 0, nothing executed) and the
    real-time clock is fixed, so that every instance starts from the same
    machine state whenever the client connects."""
    cfg = dataclasses.replace(cfg)
    cfg.ini_overrides = {k: dict(v) for k, v in (cfg.ini_overrides or {}).items()}
    cfg.ini_overrides.setdefault("UI", {})["StartPaused"] = "true"
    cfg.rtc = rtc or cfg.rtc or DEFAULT_RTC
    cfg.unlimited = True
    return cfg


def launch_fingerprint(cfg) -> dict:
    """What of a LaunchConfig decides the emulated machine (paths are not kept:
    files are named by hash)."""
    ini = Path(cfg.ini).expanduser() if cfg.ini else None
    over = {s: dict(kv) for s, kv in (cfg.ini_overrides or {}).items()}
    out = {"renderer": cfg.renderer, "bios_only": bool(cfg.bios_only), "fastboot": bool(cfg.fastboot),
           "rtc": cfg.rtc, "mtvu": cfg.mtvu, "pads": cfg.pads, "upstream_blocks": bool(cfg.upstream_blocks),
           "split_probe_blocks": bool(cfg.split_probe_blocks),
           "ini": {"base": "minimal" if ini is None else "file", "sha256": _sha256(ini) if ini else None,
                   "overrides": over},
           "bios": bios_identity(cfg.bios_dir) if cfg.bios_dir else {}}
    out["cards"] = {str(int(k)): {"bytes": Path(v).stat().st_size, "sha256": _sha256(Path(v))}
                    for k, v in sorted((getattr(cfg, "cards", None) or {}).items())}
    for key in ("iso", "elf"):
        p = Path(getattr(cfg, key)).expanduser() if getattr(cfg, key) else None
        if p and p.is_file():
            size = p.stat().st_size
            # A disc image is large: its size and the engine's serial / CRC name it; an ELF is hashed.
            out[key] = {"bytes": size, "sha256": _sha256(p) if (key == "elf" or size <= (64 << 20)) else None}
    return out


def _tracks(records: list[dict], key: str, t0: int) -> dict[int, list]:
    """One step function per pad slot from input records: [[offset, buttons, lx,
    ly, rx, ry], ...], offsets in `key` units ("vsync": vsyncs from the first
    record; "tick": ticks from `t0`).  A one-port log (engines before 0.6.0)
    names one slot per record: a slot the log stops naming is released."""
    tracks: dict[int, list] = {}
    last: dict[int, tuple] = {}
    v0 = records[0]["vsync"] if records else 0
    for r in records:
        at = (r["vsync"] - v0) if key == "vsync" else max(0, r["tick"] - t0)
        seen = set()
        for s, p in r["pads"].items():
            s = int(s)
            seen.add(s)
            st = (p["buttons"], p["lx"], p["ly"], p["rx"], p["ry"])
            if last.get(s) != st:
                tr = tracks.setdefault(s, [])
                if tr and tr[-1][0] == at:
                    tr[-1] = [at, *st]          # several vsyncs inside one tick: the last one stands
                else:
                    tr.append([at, *st])
                last[s] = st
        for s in list(last):
            if s not in seen and last[s] != NEUTRAL:
                tracks[s].append([at, *NEUTRAL])
                last[s] = NEUTRAL
    return tracks


# ------------------------------------------------------------------ per-vsync table
def write_vsync_table(store_dir: Path, out: Path) -> dict:
    """Condense a hash-only frame store into one fixed-record file: per vsync
    the tick, the EE and IOP cycle, the root hash and every region's hash
    (FORMATS.md section 9).  Returns {rows, regions}."""
    manifest = json.loads((store_dir / "run.json").read_text())
    regions = [r["name"] for r in sorted(manifest["regions"], key=lambda r: r["id"])]
    idx = (store_dir / "index.bin").read_bytes()
    n = (len(idx) - 64) // 64
    reg = []
    for nm in regions:
        raw = (store_dir / "regions" / nm / "index.bin").read_bytes()
        reg.append(raw)
        n = min(n, (len(raw) - 32) // 32)
    rec_size = 32 + 8 * len(regions)
    head = VSYNC_MAGIC + struct.pack("<IIII", 1, VSYNC_HEADER, rec_size, len(regions))
    with open(out, "wb") as f:
        f.write(head.ljust(VSYNC_HEADER, b"\0"))
        for i in range(n):
            _frame, vsync, tick, _flags, ee, iop, root = struct.unpack_from("<IIIIQQQ", idx, 64 + i * 64)
            row = struct.pack("<IIQQQ", vsync, tick, ee, iop, root)
            row += b"".join(raw[32 + i * 32 + 24: 32 + i * 32 + 32] for raw in reg)
            f.write(row)
    ext = sum(1 for i in range(n) if struct.unpack_from("<I", idx, 64 + i * 64 + 12)[0] & 8)
    return {"rows": n, "regions": regions, "external_writes": ext}


def read_vsync_table(path: Path) -> list[tuple]:
    """Rows of a per-vsync table: (vsync, tick, ee_cycle, iop_cycle, root_hash, (region hashes...))."""
    raw = Path(path).read_bytes()
    if raw[:8] != VSYNC_MAGIC:
        raise RecordingError(f"not a per-vsync table: {path}")
    ver, hsize, rsize, nreg = struct.unpack_from("<IIII", raw, 8)
    if ver != 1:
        raise RecordingError(f"{path}: per-vsync table version {ver} is newer than this reader (1)")
    fmt = struct.Struct("<IIQQQ" + "Q" * nreg)
    out = []
    for o in range(hsize, len(raw) - rsize + 1, rsize):
        v = fmt.unpack_from(raw, o)
        out.append((v[0], v[1], v[2], v[3], v[4], v[5:]))
    return out


# ------------------------------------------------------------------ recorder
class Recorder:
    """Records one recording (a chain of takes) on one instance.  Create with
    `begin` (a boot-rooted recording: the instance stands at power-on) or
    `resume` (a further take, in an instance that stands at the previous take's
    end, for example launched from that take's end state)."""

    def __init__(self, client, root: Path, dest: Path, manifest: dict, profile=None, words=None,
                 hash_regions="default", page_hashes: bool = False):
        self.c, self.root, self.dest, self.m = client, Path(root), Path(dest), manifest
        self.profile, self.words = profile, words
        self.hash_regions, self.page_hashes = hash_regions, page_hashes
        self.take: dict | None = None
        self.last_stop: dict | None = None
        self._work: Path | None = None
        self._engine = version_tuple(manifest["engine"].get("server_version"))

    # -- construction
    @classmethod
    def begin(cls, inst, name: str = "recording", cfg=None, profile=None, words: list[str] | None = None,
              hash_regions="default", page_hashes: bool = False, take: str | None = None,
              dest: Path | None = None) -> "Recorder":
        """Start a boot-rooted recording on `inst` (a launcher Instance, or a
        (client, write root) pair) that was launched with boot_config(): it must
        stand paused at power-on.  `profile` arms the tick and names the words of
        the per-tick table (`words`: a subset).  The recording is written to
        `dest` (default: <instance root>/<name>).  `cfg` (the LaunchConfig the
        instance was launched with) gives the launch fingerprint a replay needs,
        and its memory-card images are copied beside the recording."""
        c, root = (inst.client(), inst.root) if hasattr(inst, "client") else inst
        c.wait_vm(120)
        st = c.call("state")
        if not st.get("paused") or _num(st.get("vsync")) != 0:
            raise RecordingError(f"the instance does not stand at power-on (paused {st.get('paused')}, vsync "
                                 f"{st.get('vsync')}): launch it with recording.boot_config(cfg) so that the VM is "
                                 "created paused before the first instruction")
        ext = _num(st.get("external_mutations"))
        dest = Path(dest) if dest else Path(root) / name
        if dest.exists() and any(dest.iterdir()):
            raise RecordingError(f"{dest} exists and is not empty: a recording is never overwritten")
        dest.mkdir(parents=True, exist_ok=True)
        applied = None
        if profile is not None:
            # At power-on nothing of the game runs yet: the profile is checked again at finish.
            applied = profile.apply(c, root, allow_mismatch=True)
        hello = c.call("hello")
        emu = hello.get("emulator") or {}
        m = {"format": FORMAT, "created_unix": int(time.time()), "client_version": __version__, "final": False,
             "root": {"kind": "boot", "vsync": 0, "ee_cycle": _num(st.get("ee_cycle")),
                      "iop_cycle": _num(st.get("iop_cycle")), "external_mutations_before": ext},
             "engine": {"server_version": hello.get("server_version"), "protocol": hello.get("protocol"),
                        "emulator": emu,
                        "timing_model": int(emu.get("timing_model") or
                                            (_inputs.LEGACY_TIMING_MODEL if emu.get("canonical_blocks", True) else 1)),
                        # Room for a fuller configuration fingerprint: whatever the engine reports under these
                        # keys is stored as given and compared key by key at regeneration.
                        # 0.10.0: hello.emulator.config_fingerprint (one hash of the emulation-affecting
                        # configuration in force; `config` lists its keys) and reference_config.
                        "fingerprint": {**{k: hello[k] for k in ("fingerprint", "config") if k in hello},
                                        **{k: emu[k] for k in ("config_fingerprint", "reference_config") if k in emu}}},
             "launch": launch_fingerprint(cfg) if cfg is not None else None,
             "game": hello.get("game"),
             "profile": None, "cards": {}, "takes": []}
        for slot, src in sorted((getattr(cfg, "cards", None) or {}).items()):
            (dest / "cards").mkdir(exist_ok=True)
            shutil.copy2(src, dest / "cards" / f"slot{int(slot)}.ps2")
            m["cards"][str(int(slot))] = {"file": f"cards/slot{int(slot)}.ps2", **m["launch"]["cards"][str(int(slot))]}
        if profile is not None:
            src = Path(profile.path) if profile.path else None
            if src and src.is_file():
                shutil.copy2(src, dest / "profile.json")
            m["profile"] = {"file": "profile.json" if src else None, "sha256": _sha256(src) if src else None,
                            "tick_pc": f"0x{profile.tick_pc:08x}", "tick_cpu": profile.tick_cpu,
                            "applied": {k: applied.get(k) for k in ("timing",) if applied and k in applied}}
        rec = cls(c, root, dest, m, profile, words, hash_regions, page_hashes)
        _write_json(dest / "recording.json", m)
        rec._begin_take(take or "take000", {"kind": "boot"})
        return rec

    @classmethod
    def resume(cls, inst, recording, profile=None, take: str | None = None, **kw) -> "Recorder":
        """Append a take to `recording` on an instance that stands, paused, at
        its last take's end (same cycle counts and words): the same instance
        later, or one launched from that take's end state."""
        c, root = (inst.client(), inst.root) if hasattr(inst, "client") else inst
        r = Recording(recording)
        if not r.takes:
            raise RecordingError(f"{r.path} has no finished take to continue from")
        prev = r.takes[-1]
        if profile is None and r.profile_path:
            from .profile import Profile
            profile = Profile.load(r.profile_path)
        if profile is not None and _num(c.call("state").get("tick_pc")) != profile.tick_pc:
            profile.apply(c, root, reset=False)
        m = dict(r.manifest)
        m["final"] = False
        rec = cls(c, root, r.path, m, profile, kw.get("words"), kw.get("hash_regions", "default"),
                  kw.get("page_hashes", False))
        snap = rec._snapshot()
        diff = _snapshot_diff(prev.manifest["end"], snap)
        if diff:
            raise RecordingError(f"the instance does not stand at the end of take {prev.name}: {diff} differ "
                                 "(load that take's end state into a build with its save version first)")
        rec._begin_take(take or f"take{len(r.takes):03d}", {"kind": "take", "previous": prev.name}, snap)
        return rec

    # -- takes
    def _rel(self, *parts: str) -> str:
        return str(Path(self._work.relative_to(self.root), *parts))

    def _words(self) -> list[dict]:
        return self.profile.table_spans(self.words) if self.profile is not None else []

    def _snapshot(self) -> dict:
        """The instant the VM stands at: counters, hashes and the profile's words."""
        st = self.c.call("state")
        h = self.c.call("hash_regions")
        skip = {"ok", "root_hash", "vsync", "tick", "ee_cycle", "iop_cycle"}
        regions = h.get("regions") if isinstance(h.get("regions"), dict) else {k: v for k, v in h.items()
                                                                               if k not in skip}
        words = {}
        for s in self._words():
            r = self.c.call("mem_read", space=s["src"], addr=s["addr"], len=s["len"])
            words[s["name"]] = r.get("hex")
        return {"vsync": _num(st.get("vsync")), "tick": _num(st.get("tick")), "pc": st.get("pc"),
                "ee_cycle": _num(st.get("ee_cycle")), "iop_cycle": _num(st.get("iop_cycle")),
                "root_hash": h.get("root_hash"), "regions": regions, "words": words,
                "external_mutations": _num(st.get("external_mutations"))}

    def _stop_kind(self) -> str:
        """"tick" when the VM stands at a tick stop, "vsync" at a vsync boundary
        (or at power-on).  Anything else cannot be found again by a replay."""
        stop = self.last_stop
        st = self.c.call("state")
        if stop is None or _num(stop.get("vsync")) != _num(st.get("vsync")) or \
                _num(stop.get("ee_cycle")) != _num(st.get("ee_cycle")):
            stop = None
            seq = _num(st.get("last_stop_seq"))
            if seq:                                   # 0.7.0+: the engine remembers its last stop
                try:
                    stop = self.c.call("run_wait", run_seq=seq, timeout_s=1).get("stop")
                except Exception:  # noqa: BLE001
                    stop = None
        if stop is None:
            if _num(st.get("ee_cycle")) == self.m["root"]["ee_cycle"] and _num(st.get("vsync")) == 0:
                return "vsync"
            tick_pc = _num(st.get("tick_pc"))
            return "tick" if tick_pc and _num(st.get("pc")) == tick_pc else "vsync"
        reason = stop.get("reason")
        if reason in ("tick",):
            return "tick"
        if reason in ("vsync", "halt", "pause", "already_paused", "timeout"):
            return "vsync"
        raise RecordingError(f"the VM stands at a {reason!r} stop: a replay finds only tick stops and vsync "
                             "boundaries again (run to one of those first)")

    def _begin_take(self, name: str, root: dict, snap: dict | None = None) -> None:
        if any(t == name for t in self.m["takes"]) or (self.dest / name).exists():
            raise RecordingError(f"take {name} exists in {self.dest}")
        self._work = self.root / "_recording" / f"{self.dest.name}-{name}-{os.getpid()}"
        if self._work.exists():
            raise RecordingError(f"{self._work} exists")
        (self._work / "states").mkdir(parents=True)
        st = self.c.call("state")
        if not st.get("paused"):
            raise RecordingError("a take begins and ends on a paused VM (halt first)")
        kind = "vsync" if root["kind"] == "boot" else self._stop_kind()
        start = snap or self._snapshot()
        start["kind"] = kind
        self.take = {"name": name, "root": root, "start": start, "states": [], "final": False,
                     "inputs": None, "ticks": None, "vsyncs": None}
        log = self.c.call("input_log", on=True, path=self._rel("inputs.bin"))
        self.take["inputs"] = {"file": "inputs.bin", "every_slot": bool(log.get("ports_path")),
                               "format": int(log.get("format") or 1)}
        spans = self._words()
        if self.profile is not None:
            # A table needs at least one span: without words it still gives the tick-to-vsync map.
            spans = spans or [{"name": "_pc", "src": "regs_ee", "addr": 0x2A4, "len": 4}]
            t = self.c.call("table_add", name="recording_ticks", path=self._rel("ticks.tbl"), trigger="tick",
                            every=1, spans=spans)
            self.take["ticks"] = {"file": "ticks.tbl", "words": [s["name"] for s in spans],
                                  "row_size": t.get("row_size")}
        if self.hash_regions:
            kw = {} if self.hash_regions == "default" else {"regions": self.hash_regions}
            self.c.call("capture_start", dir=self._rel("vsyncs.store"), contents=False, state_every=0,
                        keyframe_every=600 if self.page_hashes else 1000000, **kw)
            self.take["vsyncs"] = {"file": "vsyncs.bin"}
        _write_json(self._work / "take.json", self.take)

    def _end_take(self, end_state: bool) -> None:
        t = self.take
        if not self.c.call("state").get("paused"):
            raise RecordingError("a take ends on a paused VM (halt first)")
        kind = self._stop_kind()
        if end_state:
            self.state("end")
        end = self._snapshot()
        end["kind"] = kind
        t["end"] = end
        if t["vsyncs"]:
            self.c.call("capture_stop")
            info = write_vsync_table(self._work / "vsyncs.store", self._work / "vsyncs.bin")
            t["vsyncs"].update(rows=info["rows"], regions=info["regions"])
            t["external_writes"] = info["external_writes"]
            if self.page_hashes:
                t["vsyncs"]["store"] = "vsyncs.store"
            else:
                shutil.rmtree(self._work / "vsyncs.store")
        if t["ticks"]:
            r = self.c.call("table_remove", name="recording_ticks")
            t["ticks"]["rows"] = r.get("rows")
        r = self.c.call("input_log", on=False)
        t["inputs"]["records"] = r.get("records")
        ext = end["external_mutations"] - t["start"].get("external_mutations", 0)
        if ext or t.get("external_writes"):
            t["warning"] = (f"{ext} external memory or register writes happened during this take: inputs alone "
                            "do not reproduce it")
        t["final"] = True
        _write_json(self._work / "take.json", t)
        shutil.move(str(self._work), str(self.dest / t["name"]))
        try:
            self._work.parent.rmdir()
        except OSError:
            pass
        self.m["takes"].append(t["name"])
        _write_json(self.dest / "recording.json", self.m)
        self.take, self._work = None, None

    # -- driving (thin wrappers that remember the last stop)
    def run(self, vsyncs: int | None = None, ticks: int | None = None, timeout_s: float = 600.0) -> dict:
        """Run to a vsync boundary or a tick stop (in chunks; exact stops)."""
        key, n = ("vsyncs", vsyncs) if vsyncs is not None else ("ticks", ticks)
        r = {}
        while n > 0:
            step = min(n, RUN_CHUNK)
            r = self.c.call("run", until={key: step}, timeout_s=timeout_s, timeout=timeout_s + 30)
            if (r.get("stop") or {}).get("reason") not in ("vsync", "tick"):
                raise RecordingError(f"run stopped early: {r.get('stop')}")
            n -= step
        self.last_stop = r.get("stop") or self.last_stop
        return r

    def step(self, **kw) -> dict:
        """`step_ticks` (pad, reads, hash ...) that remembers its stop."""
        r = self.c.call("step_ticks", **kw)
        self.last_stop = r.get("stop")
        return r

    def pads(self, ports: dict, index: str = "vsync", hold_last: bool = True) -> dict:
        """Schedule controller input from here: {slot: [[offset, buttons, lx, ly,
        rx, ry], ...]} (offset 0 = the next vsync, or the current tick with
        index "tick").  Several slots at once need engine 0.6.0."""
        ports = {str(k): v for k, v in ports.items()}
        if len(ports) == 1:
            (slot, entries), = ports.items()
            return self.c.call("input_timeline", entries=entries, port=int(slot), index=index, hold_last=hold_last)
        if self._engine[:2] < (0, 6):
            raise RecordingError("this engine (before 0.6.0) drives one pad slot per timeline: schedule the slots "
                                 "one after the other, each ending neutral")
        return self.c.call("input_timeline", ports=ports, index=index, hold_last=hold_last)

    def state(self, name: str) -> dict:
        """Save a state here as an accelerator (states/<name>.p2s): later work
        on this emulator version can start from it; it is never the recording's
        root.  The VM must stand at a tick stop or a vsync boundary."""
        if self.take is None:
            raise RecordingError("no take is being recorded")
        if any(s["name"] == name for s in self.take["states"]):
            raise RecordingError(f"state {name} exists in this take")
        kind = self._stop_kind()
        r = self.c.call("state_save", path=self._rel("states", name + ".p2s"))
        f = self._work / "states" / (name + ".p2s")
        ver = r.get("save_version")
        if not ver or ver == 0:
            from .states import state_info
            ver = state_info(f).get("save_version")
        ent = {"name": name, "file": f"states/{name}.p2s", "kind": kind, "vsync": _num(r.get("vsync")),
               "tick": _num(r.get("tick")), "ee_cycle": _num(r.get("ee_cycle")), "iop_cycle": _num(r.get("iop_cycle")),
               "save_version": ver if isinstance(ver, str) else f"0x{_num(ver):08x}",
               "bytes": f.stat().st_size, "sha256": _sha256(f)}
        self.take["states"].append(ent)
        _write_json(self._work / "take.json", self.take)
        return ent

    def next_take(self, name: str | None = None, end_state: bool = True) -> str:
        """End the current take here and begin the next one at the same instant."""
        self._end_take(end_state)
        name = name or f"take{len(self.m['takes']):03d}"
        self._begin_take(name, {"kind": "take", "previous": self.m["takes"][-1]})
        return name

    def finish(self, end_state: bool = True) -> Path:
        """End the take and close the recording.  Returns its folder."""
        if self.take is not None:
            self._end_take(end_state)
        hello = self.c.call("hello")
        self.m["game"] = hello.get("game") or self.m.get("game")
        # The configuration at the end.  `engine.fingerprint` was taken at power-on, and PCSX2
        # applies a game's own fixes (the game database's) when its executable starts: while
        # the BIOS runs another set is in force.  This is the fingerprint the game ran under.
        emu = hello.get("emulator") or {}
        self.m["engine"]["fingerprint_end"] = {k: emu[k] for k in ("config_fingerprint", "reference_config") if k in emu}
        if self.profile is not None:
            self.m["profile"]["game_check"] = self.profile.check_game(hello)
        self.m["final"] = True
        _write_json(self.dest / "recording.json", self.m)
        return self.dest


def _snapshot_diff(a: dict, b: dict, cycles: bool = True, hashes: bool = True) -> list[str]:
    """Names of what differs between two instants (cycle counts, the root hash,
    words).  The vsync and tick counters are per process and are not compared."""
    out = []
    if cycles:
        out += [k for k in ("ee_cycle", "iop_cycle") if a.get(k) != b.get(k)]
    if hashes and a.get("root_hash") != b.get("root_hash"):
        ra, rb = a.get("regions") or {}, b.get("regions") or {}
        out += [f"hash:{k}" for k in sorted(set(ra) | set(rb)) if ra.get(k) != rb.get(k)] or ["root_hash"]
    wa, wb = a.get("words") or {}, b.get("words") or {}
    out += [f"word:{k}" for k in sorted(set(wa) | set(wb)) if wa.get(k) != wb.get(k)]
    return out


# ------------------------------------------------------------------ reader
class Take:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.manifest = json.loads((self.path / "take.json").read_text())
        self.name = self.manifest["name"]
        self._ticks = self._vs = self._log = None

    @property
    def log(self) -> "_inputs.InputLog":
        if self._log is None:
            self._log = _inputs.read_log(self.path / "inputs.bin")
        return self._log

    @property
    def vsyncs(self) -> list[tuple]:
        """Per-vsync rows (vsync, tick, ee_cycle, iop_cycle, root_hash, region hashes); [] without hashes."""
        if self._vs is None:
            f = self.path / "vsyncs.bin"
            self._vs = read_vsync_table(f) if f.is_file() else []
        return self._vs

    @property
    def ticks(self) -> list[tuple]:
        """Per-tick rows (vsync, tick, ee_cycle, words bytes); [] without a tick PC."""
        if self._ticks is None:
            f = self.path / "ticks.tbl"
            self._ticks = []
            if f.is_file():
                from .tables import HEADER, Table
                t = Table(f)
                data = f.read_bytes()[HEADER:]
                lo = min(s["offset"] for s in t.schema["spans"])
                hi = max(s["offset"] + s["len"] for s in t.schema["spans"])
                for o in range(0, len(data) - t.row_size + 1, t.row_size):
                    _seq, vsync, tick, _fl, cyc = struct.unpack_from("<IIIIQ", data, o)
                    self._ticks.append((vsync, tick, cyc, data[o + lo: o + hi]))
                self._spans = [(s["name"], s["offset"] - lo, s["len"]) for s in t.schema["spans"]]
        return self._ticks

    def words(self, blob: bytes) -> dict[str, str]:
        return {n: blob[o: o + ln].hex() for n, o, ln in self._spans}


class Recording:
    """A recording on disk (read-only)."""

    def __init__(self, path):
        self.path = Path(path)
        f = self.path / "recording.json"
        if not f.is_file():
            raise RecordingError(f"no recording at {self.path} (recording.json is missing)")
        self.manifest = json.loads(f.read_text())
        fmt = self.manifest.get("format")
        if fmt != FORMAT:
            raise RecordingError(f"{self.path}: format {fmt!r}; this reader knows {FORMAT!r}")
        self.takes = [Take(self.path / n) for n in self.manifest.get("takes", [])]

    @property
    def profile_path(self) -> Path | None:
        p = (self.manifest.get("profile") or {}).get("file")
        return self.path / p if p and (self.path / p).is_file() else None

    @property
    def timing_model(self) -> int:
        return int(self.manifest["engine"].get("timing_model") or _inputs.LEGACY_TIMING_MODEL)

    def summary(self) -> dict:
        m = self.manifest
        emu = m["engine"].get("emulator") or {}
        size = sum(p.stat().st_size for p in self.path.rglob("*") if p.is_file())
        return {"path": str(self.path), "format": m["format"], "final": m.get("final"), "root": m["root"]["kind"],
                "engine": m["engine"].get("server_version"), "pcsx2": emu.get("pcsx2_version") or emu.get("rev"),
                "timing_model": self.timing_model, "renderer": emu.get("renderer"),
                "game": {k: (m.get("game") or {}).get(k) for k in ("kind", "serial", "crc")},
                "profile": bool(m.get("profile")), "bytes": size,
                "takes": [{"name": t.name, "root": t.manifest["root"]["kind"],
                           "vsyncs": (t.manifest.get("inputs") or {}).get("records"),
                           "ticks": (t.manifest.get("ticks") or {}).get("rows"),
                           "states": [{k: s[k] for k in ("name", "kind", "vsync", "tick", "save_version")}
                                      for s in t.manifest["states"]],
                           "every_slot": (t.manifest.get("inputs") or {}).get("every_slot"),
                           "warning": t.manifest.get("warning")} for t in self.takes]}


# ------------------------------------------------------------------ comparison
def _first_diff(n: int, differ) -> int | None:
    for i in range(n):
        if differ(i):
            return i
    return None


def compare_takes(a: Take, b: Take, alignment: str = "vsync") -> dict:
    """Compare take `b` (a replay) with take `a` (the recording).  Counters
    are compared relative to each take's start, because the vsync and tick
    counters belong to a process."""
    out: dict = {"take": a.name, "alignment": alignment}
    sa, sb = a.manifest["start"], b.manifest["start"]
    # -- per vsync: cycle counts and hashes (meaningful on one vsync timeline)
    va, vb = a.vsyncs, b.vsyncs
    n = min(len(va), len(vb))
    regions = (a.manifest.get("vsyncs") or {}).get("regions") or []
    same_regions = regions == ((b.manifest.get("vsyncs") or {}).get("regions") or [])

    def vdiff(i):
        x, y = va[i], vb[i]
        return (x[1] - sa["tick"], x[2], x[3], x[4]) != (y[1] - sb["tick"], y[2], y[3], y[4])

    i = _first_diff(n, vdiff) if n else None
    pv: dict = {"compared": n, "recorded": len(va), "replayed": len(vb), "equal": n if i is None else i}
    if i is not None:
        x, y = va[i], vb[i]
        names = [k for k, p, q in (("tick", x[1] - sa["tick"], y[1] - sb["tick"]), ("ee_cycle", x[2], y[2]),
                                   ("iop_cycle", x[3], y[3]), ("root_hash", x[4], y[4])) if p != q]
        rg = [regions[k] for k in range(min(len(x[5]), len(y[5]))) if x[5][k] != y[5][k]] if same_regions else None
        # The cycle counts can agree while memory differs, and the reverse: say which came first.
        j = _first_diff(n, lambda k: (va[k][2], va[k][3]) != (vb[k][2], vb[k][3]))
        h = _first_diff(n, lambda k: va[k][4] != vb[k][4])
        pv["first_difference"] = {
            "row": i, "vsync_in_take": x[0] - sa["vsync"], "differs": names, "regions": rg,
            "recorded": {"vsync": x[0], "tick": x[1], "ee_cycle": x[2], "iop_cycle": x[3], "root_hash": f"{x[4]:016x}"},
            "replayed": {"vsync": y[0], "tick": y[1], "ee_cycle": y[2], "iop_cycle": y[3], "root_hash": f"{y[4]:016x}"},
            "last_equal_row": i - 1 if i else None,
            "first_cycle_difference_row": j, "first_hash_difference_row": h}
        if j is not None:
            pv["first_difference"]["cycle_delta"] = {"ee": vb[j][2] - va[j][2], "iop": vb[j][3] - va[j][3]}
        if h is not None and rg is not None:
            pages = _page_diff(a, b, h, [regions[k] for k in range(len(regions)) if va[h][5][k] != vb[h][5][k]])
            if pages is not None:
                pv["first_difference"]["pages_at_first_hash_difference"] = pages
    out["per_vsync"] = pv
    # -- per tick: the profile's words (game-visible values) and when each tick ran
    ta, tb = a.ticks, b.ticks
    n = min(len(ta), len(tb))
    pt: dict = {"compared": n, "recorded": len(ta), "replayed": len(tb)}
    if ta and tb and (a.manifest["ticks"]["words"] != b.manifest["ticks"]["words"]):
        pt["error"] = "the two takes recorded different words"
        n = 0
    w = _first_diff(n, lambda k: ta[k][3] != tb[k][3])
    t = _first_diff(n, lambda k: (ta[k][0] - sa["vsync"], ta[k][2]) != (tb[k][0] - sb["vsync"], tb[k][2]))
    pt["words_equal"] = n if w is None else w
    pt["timing_equal"] = n if t is None else t
    if t is not None:
        x, y = ta[t], tb[t]
        drift = [(tb[k][0] - sb["vsync"]) - (ta[k][0] - sa["vsync"]) for k in range(t, n)]
        pt["first_timing_difference"] = {
            "row": t, "tick_in_take": x[1] - sa["tick"],
            "recorded": {"vsync_in_take": x[0] - sa["vsync"], "ee_cycle": x[2]},
            "replayed": {"vsync_in_take": y[0] - sb["vsync"], "ee_cycle": y[2]},
            "ee_cycle_delta": y[2] - x[2], "vsync_drift": {"min": min(drift), "max": max(drift), "last": drift[-1]}}
    if w is not None:
        x, y = ta[w], tb[w]
        wx, wy = a.words(x[3]), b.words(y[3])
        pt["first_word_difference"] = {
            "row": w, "tick_in_take": x[1] - sa["tick"], "last_equal_tick_in_take": (ta[w - 1][1] - sa["tick"]) if w else None,
            "words": {k: {"recorded": wx[k], "replayed": wy[k]} for k in wx if wx[k] != wy[k]},
            "recorded": {"vsync_in_take": x[0] - sa["vsync"], "ee_cycle": x[2], **_iop_at(va, x[0])},
            "replayed": {"vsync_in_take": y[0] - sb["vsync"], "ee_cycle": y[2], **_iop_at(vb, y[0])}}
    out["per_tick"] = pt
    # -- the inputs that were applied
    out["inputs"] = _inputs_equal(a.log.records, b.log.records, alignment, sa["tick"], sb["tick"])
    # -- the end of the take
    ea, eb = a.manifest.get("end"), b.manifest.get("end")
    if ea and eb:
        out["end"] = {"differs": _snapshot_diff(ea, eb),
                      "ticks": [ea["tick"] - sa["tick"], eb["tick"] - sb["tick"]],
                      "vsyncs": [ea["vsync"] - sa["vsync"], eb["vsync"] - sb["vsync"]]}
    out["verdict"] = _verdict(out, bool(ta and tb))
    return out


def _page_diff(a: "Take", b: "Take", row: int, regions: list[str], limit: int = 16) -> dict | None:
    """Which 4 KiB pages differ at a vsync row, when both takes kept their page
    hashes (recorded with page_hashes): {region: {count, base, pages: [index...]}}."""
    sa, sb = a.path / "vsyncs.store", b.path / "vsyncs.store"
    if not (sa.is_dir() and sb.is_dir()):
        return None
    from .pxfs import Store
    x, y = Store(sa), Store(sb)
    out = {}
    for r in regions:
        px, py = x.page_hashes(r, row), y.page_hashes(r, row)
        d = [i for i in range(min(len(px), len(py))) if px[i] != py[i]]
        out[r] = {"count": len(d), "base": f"0x{x.regions[r].base:08x}", "pages": d[:limit]}
    return out


def _tick_groups(records: list[dict]) -> list[dict]:
    """Pad changes grouped by the tick counter's value at the vsync they
    applied at: [{tick, vsync (of the first record with that tick), ports:
    {slot: [[j, buttons, lx, ly, rx, ry], ...]}}], j = vsyncs since the first
    vsync start at which the counter had that value.  Every group restates, at
    j 0, the pad of each slot that changed before, so that a group replaces
    the timeline of the one before it."""
    groups: list[dict] = []
    last: dict[int, tuple] = {}
    first: dict[int, int] = {}
    for k, r in enumerate(records):
        first.setdefault(r["tick"], k)
        j = k - first[r["tick"]]
        seen = {int(s): (p["buttons"], p["lx"], p["ly"], p["rx"], p["ry"]) for s, p in r["pads"].items()}
        for s in list(last):                       # a one-port log: a slot it stops naming is released
            seen.setdefault(s, NEUTRAL if int(r.get("port", -1)) != s and len(r["pads"]) == 1 else last[s])
        changed = {s: st for s, st in seen.items() if last.get(s, NEUTRAL) != st}
        if not changed:
            continue
        if not groups or groups[-1]["tick"] != r["tick"]:
            groups.append({"tick": r["tick"], "vsync": records[first[r["tick"]]]["vsync"],
                           "ports": {str(s): [[0, *st]] for s, st in last.items()}})
        g = groups[-1]["ports"]
        for s, st in changed.items():
            tr = g.setdefault(str(s), [])
            if tr and tr[-1][0] == j:
                tr[-1] = [j, *st]
            else:
                tr.append([j, *st])
            last[s] = st
    return groups


def _steps(records: list[dict], key: str, t0: int) -> dict[int, list]:
    """_tracks without the entries that change nothing (a slot starts released),
    so that a one-port log and an every-slot log of the same input compare equal."""
    out = {}
    for s, entries in _tracks(records, key, t0).items():
        last, keep = NEUTRAL, []
        for e in entries:
            if tuple(e[1:]) != last:
                keep.append(e)
                last = tuple(e[1:])
        if keep:
            out[s] = keep
    return out


def _inputs_equal(la: list[dict], lb: list[dict], alignment: str, ta: int, tb: int) -> dict:
    """Were the same pad changes applied at the same vsync of the take (vsync
    alignment) or on the same tick (tick alignment)?"""
    x, y = _steps(la, alignment, ta), _steps(lb, alignment, tb)
    out = {"records": [len(la), len(lb)], "equal": x == y, "by": alignment}
    if x != y:
        first = None
        for s in sorted(set(x) | set(y)):
            ex, ey = x.get(s, []), y.get(s, [])
            for k in range(max(len(ex), len(ey))):
                p, q = (ex[k] if k < len(ex) else None), (ey[k] if k < len(ey) else None)
                if p != q:
                    at = min(e[0] for e in (p, q) if e)
                    if first is None or at < first["at"]:
                        first = {"at": at, "slot": s, "recorded": p, "replayed": q}
                    break
        out["first_difference"] = first
    return out


def _iop_at(vrows: list[tuple], vsync: int) -> dict:
    """The IOP cycle at the last vsync start at or before `vsync` (a tick row has no IOP cycle of its own)."""
    if not vrows:
        return {}
    i = vsync - vrows[0][0]
    if 0 <= i < len(vrows):
        return {"iop_cycle_at_vsync_start": vrows[i][3]}
    return {}


def _verdict(c: dict, has_ticks: bool) -> str:
    pv, pt = c["per_vsync"], c["per_tick"]
    v_equal = pv["compared"] > 0 and "first_difference" not in pv and pv["recorded"] == pv["replayed"]
    words_equal = has_ticks and pt["words_equal"] == pt["compared"] and pt["recorded"] == pt["replayed"] and \
        "error" not in pt
    timing_equal = has_ticks and pt["timing_equal"] == pt["compared"]
    end_ok = not (c.get("end") or {}).get("differs")
    if v_equal and (not has_ticks or (words_equal and timing_equal)) and end_ok:
        return "identical"
    if pv["compared"] == 0 and has_ticks and words_equal and timing_equal:
        return "identical-words"            # no hashes were recorded: only the words and their timing are known
    if has_ticks and words_equal:
        return "timing-only"                # every tick computed the same words; when the ticks ran differs
    if has_ticks:
        return "game-visible"               # a tick's words differ
    return "differs"                        # no per-tick words to tell timing from values


VERDICTS = {
    "identical": "every vsync's cycle counts and hashes and every tick's words and timing equal the recording",
    "identical-words": "every tick's words and timing equal the recording (no hashes to compare)",
    "timing-only": "every tick computed the recording's words, but emulated time passed differently",
    "game-visible": "a tick's words differ from the recording",
    "differs": "cycle counts or hashes differ and there are no per-tick words to tell timing from values",
}


def compare(a, b, alignment: str = "vsync") -> dict:
    """Compare recording `b` (a replay or a regeneration) with recording `a`,
    take by take.  Returns {verdict, takes: [...], boundaries: [...]}."""
    a = a if isinstance(a, Recording) else Recording(a)
    b = b if isinstance(b, Recording) else Recording(b)
    if alignment not in ALIGNMENTS:
        raise RecordingError("alignment: vsync | tick")
    out = {"alignment": alignment, "takes": [], "boundaries": []}
    for k, ta in enumerate(a.takes):
        if k >= len(b.takes):
            out["takes"].append({"take": ta.name, "verdict": "missing"})
            continue
        out["takes"].append(compare_takes(ta, b.takes[k], alignment))
        if k + 1 < len(a.takes) and b.takes[k].manifest.get("end"):
            # The next recorded take started from this take's end: does the replay's end stand there?
            d = _snapshot_diff(a.takes[k + 1].manifest["start"], b.takes[k].manifest["end"])
            out["boundaries"].append({"after": ta.name, "next": a.takes[k + 1].name, "equal": not d, "differs": d})
    order = ["identical", "identical-words", "timing-only", "differs", "game-visible", "missing"]
    out["verdict"] = max((t["verdict"] for t in out["takes"]), key=order.index) if out["takes"] else "empty"
    return out


# ------------------------------------------------------------------ regeneration
def launch_config_for(rec: Recording, app, bios_dir=None, iso=None, elf=None, ini=None, lease_s: int = 900,
                      timing_model: int | None = None):
    """The LaunchConfig that replays `rec` on the build `app`, and the list of
    differences between what the recording was made with and what is supplied
    now ({what, recorded, now})."""
    from .launcher import DEFAULT_BIOS_DIR, LaunchConfig
    L = rec.manifest.get("launch")
    if not L:
        raise RecordingError(f"{rec.path} does not say how its instance was launched (recorded without cfg)")
    model = timing_model or rec.timing_model
    over = {s: dict(kv) for s, kv in (L["ini"].get("overrides") or {}).items()}
    cfg = LaunchConfig(app=Path(app) if app else LaunchConfig().app, bios_dir=Path(bios_dir) if bios_dir else DEFAULT_BIOS_DIR,
                       ini=Path(ini) if ini else None, renderer=L["renderer"], bios_only=L["bios_only"],
                       iso=Path(iso) if iso else None, elf=Path(elf) if elf else None, fastboot=L["fastboot"],
                       unlimited=True, rtc=L["rtc"], mtvu=L["mtvu"], pads=L["pads"], lease_s=lease_s,
                       upstream_blocks=(model == 1), split_probe_blocks=(model == 2), ini_overrides=over)
    cfg.cards = {int(k): rec.path / v["file"] for k, v in (rec.manifest.get("cards") or {}).items()}
    cfg = boot_config(cfg, rtc=L["rtc"])
    now = launch_fingerprint(cfg)
    diffs = []
    for name in sorted(set(L["bios"]) | set(now["bios"])):
        if L["bios"].get(name) != now["bios"].get(name):
            diffs.append({"what": f"bios file {name}", "recorded": L["bios"].get(name), "now": now["bios"].get(name)})
    if L["ini"]["sha256"] != now["ini"]["sha256"]:
        diffs.append({"what": "base ini", "recorded": L["ini"]["sha256"] or "minimal", "now": now["ini"]["sha256"] or "minimal"})
    for key in ("iso", "elf"):
        if (L.get(key) is None) != (now.get(key) is None) or (L.get(key) and L[key] != now[key]):
            diffs.append({"what": key, "recorded": L.get(key), "now": now.get(key)})
    return cfg, diffs


def _run_to(c, key: str, target: int, timeout_s: float = 600.0) -> dict:
    """Run until the instance's `key` counter ("vsync" | "tick") equals `target`."""
    stop = None
    while True:
        st = c.call("state")
        left = target - _num(st.get(key))
        if left <= 0:
            return stop or {"reason": "already", "vsync": st.get("vsync"), "tick": st.get("tick")}
        r = c.call("run", until={key + "s": min(left, RUN_CHUNK)}, timeout_s=timeout_s, timeout=timeout_s + 30)
        stop = r.get("stop") or {}
        if stop.get("reason") != key:
            raise RecordingError(f"the replay stopped early ({stop}); {left} {key}s were left")


def regenerate(recording, out, app=None, session=None, alignment: str = "vsync", bios_dir=None, iso=None,
               elf=None, ini=None, profile=None, scratch=None, lock="default", strict: bool = False,
               page_hashes: bool = False, name: str = "regen", progress=None,
               timing_model: int | None = None) -> dict:
    """Replay `recording` from power-on on the build `app` (default: this
    checkout's) and write to `out` (a new folder): the regenerated recording
    (itself a boot-rooted recording made by that build, with every state
    re-saved at the recorded instant), `regeneration.json` and `REPORT.txt`.
    The original is only read.

    alignment "vsync": every input is applied at the vsync it was recorded at.
    Proves, when the verdict is `identical`, that the build computed the same
    machine state at every vsync; any change in emulated timing makes inputs
    land at other points of the game's logic, and the comparison says where.
    alignment "tick": every input is applied when the game's tick counter
    reaches the tick it was recorded on, however many vsyncs that takes (and,
    inside a tick that lasts several vsyncs, as many vsyncs after that as recorded).
    Proves, when the profile's words are equal at every tick, that the game's
    logic took the same path through those words; it cannot prove that memory
    the profile does not name is equal, and it does not hold for a game whose
    main loop keeps ticking while it waits for the disc.

    `session`: an open launcher Session to launch in (else one is opened with
    `scratch` / `lock`).  `timing_model` (1, 2 or 3): run under another timing
    model than the recording's (an A/B control; the default follows the
    recording, which is what a replay needs).  `strict`: refuse when the BIOS, ini or disc differ
    from the recording's instead of noting it.  Returns the report."""
    from .launcher import DEFAULT_LOCK, DEFAULT_SCRATCH, Session
    from .profile import Profile
    rec = recording if isinstance(recording, Recording) else Recording(recording)
    if alignment not in ALIGNMENTS:
        raise RecordingError("alignment: vsync | tick")
    if rec.manifest["root"]["kind"] != "boot":
        raise RecordingError(f"{rec.path} starts from a save state, which only its own emulator version loads: "
                             "only a boot-rooted recording can be regenerated")
    if not rec.takes:
        raise RecordingError(f"{rec.path} has no finished take")
    out = Path(out)
    if out.exists() and any(out.iterdir()):
        raise RecordingError(f"{out} exists and is not empty")
    if out.resolve() == rec.path.resolve() or rec.path.resolve() in out.resolve().parents:
        raise RecordingError("write the regeneration outside the original recording")
    if profile is None and rec.profile_path:
        profile = Profile.load(rec.profile_path)
    if alignment == "tick" and profile is None:
        raise RecordingError("tick alignment needs the recording's profile (a tick PC)")
    cfg, diffs = launch_config_for(rec, app, bios_dir, iso, elf, ini, timing_model=timing_model)
    if diffs and strict:
        raise RecordingError(f"not the recording's inputs: {diffs}")
    say = progress or (lambda *_: None)
    own = session is None
    if own:
        session = Session(scratch_base=Path(scratch) if scratch else DEFAULT_SCRATCH,
                          lock=DEFAULT_LOCK if lock == "default" else (Path(lock) if lock else None),
                          label="pcsx2dbg.recording regenerate")
        session.open()
    t0 = time.monotonic()
    warnings: list[str] = []
    try:
        inst = session.launch(name, cfg)
        try:
            c = inst.client()
            regen = Recorder.begin(inst, "regenerated", cfg=cfg, profile=profile, page_hashes=page_hashes,
                                   words=(rec.takes[0].manifest.get("ticks") or {}).get("words") if profile else None,
                                   take=rec.takes[0].name, dest=out / "recording",
                                   hash_regions="default" if rec.takes[0].manifest.get("vsyncs") else None)
            want = _inputs.PROBE_BLOCKS.get(timing_model or rec.timing_model)
            now_emu = c.call("hello").get("emulator") or {}
            if want and "probe_blocks" in now_emu and now_emu["probe_blocks"] != want:
                # The profile pins a probe block shape of its own; the recording's model wins for its replay.
                c.call("jit_reset", cpu="ee", probe_blocks=want)
                regen.m["engine"]["emulator"] = c.call("hello").get("emulator")
                regen.m["engine"]["timing_model"] = int(regen.m["engine"]["emulator"].get("timing_model") or 0)
            emu = regen.m["engine"]
            if emu["timing_model"] != rec.timing_model:
                warnings.append(f"the recording was made under timing model {rec.timing_model}; this build runs "
                                f"model {emu['timing_model']}: cycle counts can differ for that reason alone")
            saved = []
            for k, take in enumerate(rec.takes):
                if k:
                    regen.next_take(take.name)
                say(f"take {take.name}: {take.manifest['inputs'].get('records')} vsyncs")
                saved += _replay_take(regen, take, alignment, warnings)
            regen.finish()
        finally:
            session.shutdown(name)
    finally:
        if own:
            session.close()
    new = Recording(out / "recording")
    cmp_ = compare(rec, new, alignment)
    report = {"format": REPORT_FORMAT, "client_version": __version__, "alignment": alignment,
              "original": {"path": str(rec.path), **{k: rec.summary()[k] for k in ("engine", "pcsx2", "timing_model")},
                           "save_versions": sorted({s["save_version"] for t in rec.takes for s in t.manifest["states"]})},
              "build": {"engine": new.manifest["engine"].get("server_version"),
                        "pcsx2": new.summary()["pcsx2"], "timing_model": new.timing_model,
                        "save_version": _save_version(new),
                        "base": (new.manifest["engine"]["emulator"] or {}).get("base")},
              "input_differences": diffs, "fingerprint_differences": _fingerprint_diff(rec, new),
              "warnings": warnings, "verdict": cmp_["verdict"], "meaning": VERDICTS.get(cmp_["verdict"]),
              "states": saved, "comparison": cmp_, "seconds": round(time.monotonic() - t0, 1),
              "regenerated": str(out / "recording")}
    _write_json(out / "regeneration.json", report)
    (out / "REPORT.txt").write_text(report_text(report))
    return report


def _save_version(rec: Recording) -> str | None:
    """The save-state version of the build that made `rec` (engines before
    0.6.0 do not report it: the states they saved say)."""
    v = (rec.manifest["engine"].get("emulator") or {}).get("save_version")
    if isinstance(v, str) and _num(v):
        return v
    return next((s["save_version"] for t in rec.takes for s in t.manifest["states"]), None)


def _fingerprint_diff(a: Recording, b: Recording) -> list[dict]:
    """What the two engines report differently about themselves (versions aside)."""
    ea, eb = a.manifest["engine"], b.manifest["engine"]
    out = []
    xa, xb = ea.get("emulator") or {}, eb.get("emulator") or {}
    for k in ("arch", "ee", "iop", "mtvu", "renderer", "canonical_blocks"):
        if k in xa and k in xb and xa[k] != xb[k]:
            out.append({"what": f"emulator.{k}", "recorded": xa[k], "now": xb[k]})
    fa, fb = ea.get("fingerprint") or {}, eb.get("fingerprint") or {}
    for top in sorted(set(fa) & set(fb)):
        if isinstance(fa[top], dict) and isinstance(fb[top], dict):
            for k in sorted(set(fa[top]) | set(fb[top])):
                if fa[top].get(k) != fb[top].get(k):
                    out.append({"what": f"{top}.{k}", "recorded": fa[top].get(k), "now": fb[top].get(k)})
        elif fa[top] != fb[top]:
            out.append({"what": top, "recorded": fa[top], "now": fb[top]})
    # 0.11.0: the configuration in force when each recording was finished (the game's own fixes applied).
    ga, gb = ea.get("fingerprint_end") or {}, eb.get("fingerprint_end") or {}
    for k in sorted(set(ga) & set(gb)):
        if ga[k] != gb[k]:
            out.append({"what": f"{k} at the end", "recorded": ga[k], "now": gb[k]})
    return out


def _replay_take(regen: Recorder, take: Take, alignment: str, warnings: list[str]) -> list[dict]:
    """Install one take's inputs on the replaying instance, run it to each of
    its instants (states, the end) and save the states there."""
    c = regen.c
    start = take.manifest["start"]
    now = regen.take["start"]
    recs = take.log.records
    if not take.manifest["inputs"].get("every_slot"):
        slots = sorted({s for r in recs for s in r["pads"]})
        if len(slots) > 1 and not any("one pad slot per vsync" in w for w in warnings):
            warnings.append("the recording's engine logged one pad slot per vsync: the other slots are replayed "
                            "as released")
    events = []
    kw = {"index": "vsync", "hold_last": True, "mode": "replace"}
    if alignment == "tick":
        # Keyed by tick: a pad change is placed at "the j-th vsync after the tick counter reached T", so that
        # input given while the game is not ticking (a load, a movie) keeps its place inside that tick.
        if regen._engine[:2] < (0, 6) and len({s for r in recs for s in r["pads"]}) > 1:
            raise RecordingError("this recording drives several pad slots; the build's engine (before 0.6.0) "
                                 "replays them by vsync only")
        for g in _tick_groups(recs):
            events.append(("pads", {"kind": "tick", "tick": g["tick"], "vsync": g["vsync"]}, {"ports": g["ports"], **kw}))
        tracks = {}
    else:
        tracks = {s: e for s, e in _tracks(recs, "vsync", 0).items() if e}
    if len(tracks) > 1 and regen._engine[:2] < (0, 6):
        # An engine before 0.6.0 drives one slot per timeline: hand the pad over at the vsyncs where
        # the recording's own one-port log changes slot.
        if take.manifest["inputs"].get("every_slot"):
            raise RecordingError("this recording drives several pad slots at once; the build's engine (before "
                                 "0.6.0) replays one slot at a time")
        k0 = 0
        for k in range(1, len(recs) + 1):
            if k == len(recs) or recs[k]["port"] != recs[k0]["port"]:
                seg = _tracks(recs[k0:k], "vsync", 0).get(recs[k0]["port"]) or []
                events.append(("pads", {"kind": "vsync", "vsync": start["vsync"] + k0, "tick": recs[k0]["tick"]},
                               {"entries": seg, "port": recs[k0]["port"], **kw}))
                k0 = k
    elif len(tracks) == 1:
        (slot, entries), = tracks.items()
        c.call("input_timeline", entries=entries, port=slot, **kw)
    elif tracks:
        c.call("input_timeline", ports={str(s): e for s, e in tracks.items()}, **kw)
    # Instants in order: card re-seats (scheduled by vsync, or reached by tick), states, the end.
    v0 = recs[0]["vsync"] if recs else start["vsync"] + 1
    for r in recs:
        if "reseat" in r:
            if alignment == "vsync":
                c.call("card_reseat", at_vsync=now["vsync"] + 1 + (r["vsync"] - v0), **r["reseat"])
            else:
                events.append(("reseat", {"kind": "tick", "tick": r["tick"], "vsync": r["vsync"]}, r["reseat"]))
    events += [("state", s, s) for s in take.manifest["states"] if s["name"] != "end"]
    end = dict(take.manifest["end"])
    events.append(("end", end, None))
    events.sort(key=lambda e: (e[1]["vsync"], e[1]["tick"], {"pads": 0, "reseat": 1}.get(e[0], 2)))
    saved = []
    first_vsync: dict[int, int] = {}
    tick_at: dict[int, int] = {start["tick"]: now["vsync"]} if start["kind"] == "vsync" else {}
    for r in recs:
        first_vsync.setdefault(r["tick"], r["vsync"])
    for what, at, arg in events:
        d_tick, d_vsync = at["tick"] - start["tick"], at["vsync"] - start["vsync"]
        if at["kind"] == "tick" or (alignment == "tick" and d_tick > 0):
            stop = _run_to(c, "tick", now["tick"] + d_tick)
            if stop.get("reason") == "tick":          # the replay's vsync counter where this tick began
                tick_at[at["tick"]] = _num(stop.get("vsync"))
            regen.last_stop = stop if stop.get("reason") != "already" else regen.last_stop
            if at["kind"] == "vsync":
                # A vsync boundary, reached by tick: as many boundaries after that tick began as were recorded.
                n = max(1, at["vsync"] - (first_vsync.get(at["tick"], at["vsync"]) - 1))
                base = tick_at.get(at["tick"], _num(c.call("state").get("vsync")))
                stop = _run_to(c, "vsync", base + n)
                regen.last_stop = stop if stop.get("reason") != "already" else regen.last_stop
        else:
            stop = _run_to(c, "vsync", now["vsync"] + d_vsync)
            regen.last_stop = stop if stop.get("reason") != "already" else regen.last_stop
        if what == "pads":
            if arg.get("entries") or arg.get("ports"):
                if "ports" in arg and len(arg["ports"]) == 1:      # one slot: the form every engine takes
                    (slot, entries), = arg["ports"].items()
                    arg = {k: v for k, v in arg.items() if k != "ports"} | {"entries": entries, "port": int(slot)}
                c.call("input_timeline", **arg)
        elif what == "reseat":
            c.call("card_reseat", after_vsyncs=1, **arg)
        elif what == "state":
            ent = regen.state(arg["name"])
            saved.append({"take": take.name, "name": arg["name"], "file": f"recording/{take.name}/{ent['file']}",
                          "save_version": ent["save_version"], "recorded_save_version": arg["save_version"],
                          "kind": ent["kind"], "tick_in_take": [d_tick, ent["tick"] - now["tick"]],
                          "vsync_in_take": [d_vsync, ent["vsync"] - now["vsync"]],
                          "cycles_equal": (ent["ee_cycle"], ent["iop_cycle"]) == (arg["ee_cycle"], arg["iop_cycle"])})
    return saved


def report_text(rep: dict) -> str:
    """The short readable summary of a regeneration report."""
    o, b = rep["original"], rep["build"]
    L = [f"Regeneration by replay ({rep['alignment']} alignment)",
         f"  recording : engine {o['engine']}, PCSX2 {o['pcsx2']}, timing model {o['timing_model']}, "
         f"states of save version {', '.join(o['save_versions']) or 'none'}",
         f"  this build: engine {b['engine']}, PCSX2 {b['pcsx2']}, timing model {b['timing_model']}, "
         f"save version {b['save_version']}",
         f"  verdict   : {rep['verdict']}: {rep['meaning']}"]
    for w in rep["warnings"]:
        L.append(f"  warning   : {w}")
    for d in rep["input_differences"] + rep["fingerprint_differences"]:
        L.append(f"  differs from the recording's set-up: {d['what']}")
    for t in rep["comparison"]["takes"]:
        if t.get("verdict") == "missing":
            L.append(f"  take {t['take']}: not replayed")
            continue
        pv, pt = t["per_vsync"], t["per_tick"]
        L.append(f"  take {t['take']}: {t['verdict']}")
        L.append(f"    per vsync: {pv['equal']} of {pv['compared']} rows equal (cycle counts, root hash)"
                 + ("" if pv["recorded"] == pv["replayed"] else f"; lengths {pv['recorded']} / {pv['replayed']}"))
        fd = pv.get("first_difference")
        if fd:
            L.append(f"      first difference at vsync {fd['vsync_in_take']} of the take: {', '.join(fd['differs'])}"
                     + (f"; regions {', '.join(fd['regions'])}" if fd.get("regions") else ""))
            L.append(f"        recorded EE {fd['recorded']['ee_cycle']} IOP {fd['recorded']['iop_cycle']} tick "
                     f"{fd['recorded']['tick']}; replayed EE {fd['replayed']['ee_cycle']} IOP "
                     f"{fd['replayed']['iop_cycle']} tick {fd['replayed']['tick']}")
            L.append(f"        first cycle difference at row {fd['first_cycle_difference_row']}"
                     + (f" ({fd['cycle_delta']})" if fd.get("cycle_delta") else "")
                     + f", first hash difference at row {fd['first_hash_difference_row']}")
        if pt["compared"] or pt["recorded"] or pt["replayed"]:
            L.append(f"    per tick : words equal for {pt['words_equal']} of {pt['compared']} ticks, timing for "
                     f"{pt['timing_equal']}" + ("" if pt["recorded"] == pt["replayed"]
                                                else f"; lengths {pt['recorded']} / {pt['replayed']}"))
            ft, fw = pt.get("first_timing_difference"), pt.get("first_word_difference")
            if ft:
                L.append(f"      timing first differs at tick {ft['tick_in_take']} of the take: EE cycle "
                         f"{ft['recorded']['ee_cycle']} -> {ft['replayed']['ee_cycle']} ({ft['ee_cycle_delta']:+d}), "
                         f"vsync {ft['recorded']['vsync_in_take']} -> {ft['replayed']['vsync_in_take']}; vsync drift "
                         f"after it {ft['vsync_drift']['min']:+d}..{ft['vsync_drift']['max']:+d}")
            if fw:
                L.append(f"      words first differ at tick {fw['tick_in_take']} of the take (last equal tick "
                         f"{fw['last_equal_tick_in_take']}): " + ", ".join(
                             f"{k} {v['recorded']} -> {v['replayed']}" for k, v in fw["words"].items()))
                L.append(f"        recorded {fw['recorded']}; replayed {fw['replayed']}")
        L.append(f"    inputs applied as recorded (by {t['inputs']['by']}): "
                 + ("yes" if t["inputs"]["equal"] else f"NO, first at {t['inputs'].get('first_difference')}")
                 + "; end of take differs in: "
                 f"{', '.join((t.get('end') or {}).get('differs') or []) or 'nothing'}")
    for bd in rep["comparison"]["boundaries"]:
        L.append(f"  take {bd['next']} starts where the replay of {bd['after']} ended: "
                 + ("yes" if bd["equal"] else "NO (" + ", ".join(bd["differs"]) + ")"))
    for s in rep["states"]:
        L.append(f"  state {s['take']}/{s['name']}: re-saved as {s['file']} (save version {s['save_version']}; "
                 f"recorded with {s['recorded_save_version']}), tick {s['tick_in_take'][1]} and vsync "
                 f"{s['vsync_in_take'][1]} of the take (recorded {s['tick_in_take'][0]} / {s['vsync_in_take'][0]}), "
                 f"cycle counts {'equal' if s['cycles_equal'] else 'differ'}")
    L.append(f"  regenerated recording: {rep['regenerated']}   ({rep['seconds']} s)")
    return "\n".join(L) + "\n"


# ------------------------------------------------------------------ scripts and the command line
def play_script(rec: Recorder, script: list[dict]) -> None:
    """Drive a recorder from a list of steps: {"run": {"vsyncs" | "ticks": N}},
    {"pads": {slot: entries}, "index": "vsync" | "tick"}, {"state": name},
    {"take": name}."""
    for step in script:
        if "run" in step:
            rec.run(**step["run"])
        elif "pads" in step:
            rec.pads(step["pads"], index=step.get("index", "vsync"))
        elif "state" in step:
            rec.state(step["state"])
        elif "take" in step:
            rec.next_take(step["take"])
        else:
            raise RecordingError(f"unknown script step {step}")


def record_script(out, script: list[dict], app=None, session=None, bios_dir=None, iso=None, elf=None, profile=None,
                  pads: int | None = None, renderer: int = 13, scratch=None, lock="default",
                  split_probe_blocks: bool = False, page_hashes: bool = False, name: str = "record") -> Path:
    """Launch a build at power-on, record a boot-rooted recording while
    `script` plays (play_script), and write it to `out`."""
    from .launcher import DEFAULT_BIOS_DIR, DEFAULT_LOCK, DEFAULT_SCRATCH, LaunchConfig, Session
    from .profile import Profile
    out = Path(out)
    if out.exists() and any(out.iterdir()):
        raise RecordingError(f"{out} exists and is not empty")
    prof = Profile.load(profile) if profile and not hasattr(profile, "tick_pc") else profile
    cfg = boot_config(LaunchConfig(app=Path(app) if app else LaunchConfig().app,
                                   bios_dir=Path(bios_dir) if bios_dir else DEFAULT_BIOS_DIR, renderer=renderer,
                                   bios_only=not (iso or elf), iso=Path(iso) if iso else None,
                                   elf=Path(elf) if elf else None, pads=pads, split_probe_blocks=split_probe_blocks))
    own = session is None
    if own:
        session = Session(scratch_base=Path(scratch) if scratch else DEFAULT_SCRATCH,
                          lock=DEFAULT_LOCK if lock == "default" else (Path(lock) if lock else None),
                          label="pcsx2dbg.recording record")
        session.open()
    try:
        inst = session.launch(name, cfg)
        try:
            rec = Recorder.begin(inst, "recording", cfg=cfg, profile=prof, page_hashes=page_hashes, dest=out)
            play_script(rec, script)
            rec.finish()
        finally:
            session.shutdown(name)
    finally:
        if own:
            session.close()
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m pcsx2dbg.recording",
                                 description="Boot-rooted recordings: inspect, compare, record a script, regenerate "
                                             "on another emulator build (agent/docs/FORMATS.md section 9).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("info", help="what a recording holds")
    p.add_argument("recording")
    p = sub.add_parser("compare", help="compare a replay (or a regeneration) with a recording, offline")
    p.add_argument("recording")
    p.add_argument("other")
    p.add_argument("--alignment", choices=ALIGNMENTS, default="vsync")
    for cmd, text in (("record", "record a boot-rooted recording while a script plays"),
                      ("regenerate", "replay a recording from power-on on a build; re-save its states; report")):
        p = sub.add_parser(cmd, help=text)
        if cmd == "record":
            p.add_argument("script", help="JSON file: a list of steps ({run}, {pads}, {state}, {take})")
            p.add_argument("--profile")
            p.add_argument("--pads", type=int)
            p.add_argument("--renderer", type=int, default=13)
            p.add_argument("--split-probe-blocks", action="store_true")
        else:
            p.add_argument("recording")
            p.add_argument("--alignment", choices=ALIGNMENTS + ("both",), default="vsync")
            p.add_argument("--strict", action="store_true", help="refuse when the BIOS, ini or disc differ")
            p.add_argument("--timing-model", type=int, choices=(1, 2, 3),
                           help="an A/B control: run under another timing model than the recording's")
        p.add_argument("--out", required=True, help="a new folder")
        p.add_argument("--app", help="the emulator build (default: PCSX2_AGENT_APP, else this checkout's)")
        p.add_argument("--bios-dir")
        p.add_argument("--iso")
        p.add_argument("--elf")
        p.add_argument("--scratch")
        p.add_argument("--lock", default="default")
        p.add_argument("--page-hashes", action="store_true", help="keep every vsync's page hashes (larger)")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "info":
            print(json.dumps(Recording(a.recording).summary(), indent=1))
            return 0
        if a.cmd == "compare":
            c = compare(a.recording, a.other, a.alignment)
            print(json.dumps(c, indent=1))
            return 0 if c["verdict"] in ("identical", "identical-words") else 1
        common = {"app": a.app, "bios_dir": a.bios_dir, "iso": a.iso, "elf": a.elf, "scratch": a.scratch,
                  "lock": a.lock, "page_hashes": a.page_hashes}
        if a.cmd == "record":
            path = record_script(a.out, json.loads(Path(a.script).read_text()), profile=a.profile, pads=a.pads,
                                 renderer=a.renderer, split_probe_blocks=a.split_probe_blocks, **common)
            print(json.dumps(Recording(path).summary(), indent=1))
            return 0
        worst = 0
        for al in (ALIGNMENTS if a.alignment == "both" else (a.alignment,)):
            out = Path(a.out) / al if a.alignment == "both" else Path(a.out)
            rep = regenerate(a.recording, out, alignment=al, strict=a.strict, timing_model=a.timing_model,
                             progress=lambda m: print(m, file=sys.stderr, flush=True), **common)
            print(report_text(rep))
            worst = max(worst, 0 if rep["verdict"] in ("identical", "identical-words") else 1)
        return worst
    except RecordingError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
