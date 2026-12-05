# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: MIT
"""Per-game profiles: everything the tools need to know about ONE game.

The emulator and this client know nothing about any game.  A project that
drives a game writes a small JSON profile (schema "pcsx2-agent-profile/1",
documented with the procedure for finding each value in agent/docs/PROFILES.md)
and hands its path to the tools: `Profile.load(path)`, the MCP tool
`pcsx2_profile`, `pcsx2_launch {profile}`, the tests' `--profile`, or the
environment variable PCSX2_AGENT_PROFILE.

    {
      "schema": "pcsx2-agent-profile/1",
      "name": "Example Game",                    optional, free text
      "serial": "SLUS-00000",                    optional: checked against the running disc
      "crc": "0x12345678",                       optional: the disc's CRC, checked too
      "tick": {"pc": "0x00100000", "cpu": "ee"}, REQUIRED: the main-loop top
      "memory": {                                optional named ranges
        "loop_counter": {"addr": "0x00200000", "len": 4},
        "pad": {"addr": "0x00200010", "len": 2, "space": "ee", "note": "..."}
      },
      "pad": {"port": 0, "latency_ticks": 2, "memory": "pad"},   optional
      "symbols": [{"path": "main.sym", "tag": "main"},           optional
                  {"path": "ovl.sym", "tag": "ovl", "when": {"addr": "0x00200020", "value": 3, "size": 4}}],
      "timing": {"probe_blocks": "split"},       optional: the probe block shape this game's recordings need
      "extra": {}                                optional: the project's own keys
    }

Addresses are JSON numbers or "0x..." strings.  Relative symbol paths resolve
against the profile file's folder.  An example with made-up values ships as
agent/profiles/example.json.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

SCHEMA = "pcsx2-agent-profile/1"
ENV = "PCSX2_AGENT_PROFILE"
SPACES = ("ee", "iop", "spu2", "gs")
# Names with a documented meaning (PROFILES.md); any other name is allowed too.
WELL_KNOWN = ("loop_counter", "vsync_counter", "pad", "rng")


class ProfileError(ValueError):
    """The profile file is missing, unreadable or does not follow the schema."""


class ProfileMismatch(ProfileError):
    """The profile names another game than the one that is running."""


def normalize_serial(s: str | None) -> str:
    """"SLUS-000.00", "slus_00000" and "SLUS-00000" are the same serial."""
    return "".join(ch for ch in str(s or "").upper() if ch.isalnum())


def _num(v, what: str) -> int:
    if isinstance(v, bool):
        raise ProfileError(f"{what}: expected a number or a \"0x...\" string, got {v!r}")
    if isinstance(v, int):
        return v
    if isinstance(v, str):
        try:
            return int(v, 0)
        except ValueError:
            pass
    raise ProfileError(f"{what}: expected a number or a \"0x...\" string, got {v!r}")


class Profile:
    """A validated profile.  Attributes: path, name, serial, tick_pc, tick_cpu,
    memory {name: {addr, len, space, note}}, pad {port, latency_ticks, memory},
    symbols [{path, tag, base?, cpu?, when?}], extra, raw."""

    def __init__(self, data: dict, path: Path | None = None):
        if not isinstance(data, dict):
            raise ProfileError("a profile is a JSON object")
        if data.get("schema") != SCHEMA:
            raise ProfileError(f"schema must be \"{SCHEMA}\" (got {data.get('schema')!r}); see agent/docs/PROFILES.md")
        self.raw = data
        self.path = Path(path) if path else None
        self.name = str(data.get("name") or "")
        self.serial = str(data.get("serial") or "")
        self.crc = _num(data["crc"], "crc") if data.get("crc") is not None else None
        if self.crc is not None and not 0 < self.crc <= 0xFFFFFFFF:
            raise ProfileError("crc: a non-zero 32-bit number (the disc's CRC as hello.game.crc reports it)")
        tick = data.get("tick")
        if not isinstance(tick, dict) or "pc" not in tick:
            raise ProfileError("tick.pc is required: the PC of the game's main-loop top (PROFILES.md, step 1)")
        self.tick_pc = _num(tick["pc"], "tick.pc")
        self.tick_cpu = str(tick.get("cpu") or "ee")
        if self.tick_cpu not in ("ee", "iop"):
            raise ProfileError("tick.cpu: ee | iop")
        if self.tick_pc <= 0 or self.tick_pc & 3:
            raise ProfileError("tick.pc must be a non-zero, 4-byte aligned address")
        self.memory: dict[str, dict] = {}
        mem = data.get("memory") or {}
        if not isinstance(mem, dict):
            raise ProfileError("memory: an object of named ranges")
        for name, m in mem.items():
            if not isinstance(m, dict) or "addr" not in m:
                raise ProfileError(f"memory.{name}: needs addr (and len)")
            ln = _num(m.get("len", 4), f"memory.{name}.len")
            space = str(m.get("space") or "ee")
            if space not in SPACES:
                raise ProfileError(f"memory.{name}.space: one of {', '.join(SPACES)}")
            if not 1 <= ln <= 1 << 20:
                raise ProfileError(f"memory.{name}.len: 1 .. 1048576")
            self.memory[str(name)] = {"addr": _num(m["addr"], f"memory.{name}.addr"), "len": ln, "space": space,
                                      "note": str(m.get("note") or "")}
        pad = data.get("pad") or {}
        if not isinstance(pad, dict):
            raise ProfileError("pad: an object")
        self.pad = {"port": _num(pad.get("port", 0), "pad.port"),
                    "latency_ticks": (_num(pad["latency_ticks"], "pad.latency_ticks")
                                      if pad.get("latency_ticks") is not None else None),
                    "memory": str(pad.get("memory") or ("pad" if "pad" in self.memory else ""))}
        if self.pad["memory"] and self.pad["memory"] not in self.memory:
            raise ProfileError(f"pad.memory names {self.pad['memory']!r}, which is not in memory")
        self.symbols: list[dict] = []
        for i, e in enumerate(data.get("symbols") or []):
            if not isinstance(e, dict) or not e.get("path"):
                raise ProfileError(f"symbols[{i}]: needs path")
            sp = Path(os.path.expanduser(str(e["path"])))
            if not sp.is_absolute() and self.path is not None:
                sp = self.path.parent / sp
            ent = {"path": sp, "tag": str(e.get("tag") or sp.stem)}
            for k in ("base", "cpu", "when", "format"):
                if e.get(k) is not None:
                    ent[k] = e[k]
            if "when" in ent:
                w = ent["when"]
                if not isinstance(w, dict) or "addr" not in w or "value" not in w:
                    raise ProfileError(f"symbols[{i}].when: needs addr and value (and size)")
                ent["when"] = {"addr": _num(w["addr"], f"symbols[{i}].when.addr"),
                               "value": _num(w["value"], f"symbols[{i}].when.value"),
                               "size": _num(w.get("size", 4), f"symbols[{i}].when.size")}
            self.symbols.append(ent)
        # 0.8.0: recordings made by 0.4.0-0.7.x with the tick armed replay exactly
        # only with split probe blocks (DETERMINISM.md); a project that keeps such
        # recordings pins the shape here and apply() selects it.
        timing = data.get("timing", {})
        if timing is None:
            timing = {}
        if not isinstance(timing, dict) or timing.get("probe_blocks") not in (None, "split", "whole"):
            raise ProfileError('timing: an object; timing.probe_blocks: "split" | "whole"')
        self.probe_blocks: str | None = timing.get("probe_blocks")
        extra = data.get("extra") or {}
        if not isinstance(extra, dict):
            raise ProfileError("extra: an object")
        self.extra = extra

    # ---------------------------------------------------------------- loading
    @classmethod
    def load(cls, path: str | os.PathLike | None = None) -> "Profile":
        """Load `path`, or the file named by $PCSX2_AGENT_PROFILE."""
        src = path or os.environ.get(ENV)
        if not src:
            raise ProfileError(f"no profile: give a path or set {ENV} (schema and how to write one: "
                               "agent/docs/PROFILES.md)")
        p = Path(os.path.expanduser(str(src)))
        try:
            data = json.loads(p.read_text())
        except OSError as e:
            raise ProfileError(f"cannot read the profile {p}: {e}") from None
        except ValueError as e:
            raise ProfileError(f"the profile {p} is not valid JSON: {e}") from None
        return cls(data, p.resolve())

    # ---------------------------------------------------------------- views
    def addr(self, name: str) -> int:
        if name not in self.memory:
            raise ProfileError(f"the profile has no memory.{name}" + (f" ({self.path})" if self.path else ""))
        return self.memory[name]["addr"]

    def reads(self, names: list[str] | None = None) -> list[list]:
        """[[addr, len, space], ...] for step_ticks `reads`, in memory order."""
        return [[m["addr"], m["len"], m["space"]] for n, m in self.memory.items() if names is None or n in names]

    def read_names(self, names: list[str] | None = None) -> list[str]:
        return [n for n in self.memory if names is None or n in names]

    def table_spans(self, names: list[str] | None = None) -> list[dict]:
        """Spans for table_add (ee / iop / spu2 ranges only)."""
        return [{"name": n, "src": m["space"], "addr": m["addr"], "len": m["len"]}
                for n, m in self.memory.items() if (names is None or n in names) and m["space"] != "gs"]

    def summary(self) -> dict:
        return {"path": str(self.path) if self.path else None, "schema": SCHEMA, "name": self.name,
                "serial": self.serial, "crc": f"0x{self.crc:08x}" if self.crc is not None else None,
                "tick": {"pc": f"0x{self.tick_pc:08x}", "cpu": self.tick_cpu},
                "memory": {n: {"addr": f"0x{m['addr']:08x}", "len": m["len"], "space": m["space"]}
                           for n, m in self.memory.items()},
                "pad": self.pad, "symbols": [{**e, "path": str(e["path"])} for e in self.symbols],
                "timing": {"probe_blocks": self.probe_blocks} if self.probe_blocks else None,
                "extra_keys": sorted(self.extra),
                # Written by `profile discover` and not yet reviewed (PROFILES.md): remove extra.draft once it is.
                **({"draft": True} if self.extra.get("draft") is True else {})}

    # ---------------------------------------------------------------- the running game
    def check_game(self, hello: dict) -> dict:
        """Compare the profile's `serial` and `crc` with the game an instance
        runs (`hello.game`, engine 0.6.0+).  Returns {checked, match, profile,
        running, why}: `match` is True, False, or None when nothing could be
        compared (the profile names neither, no disc is running, or the engine
        is older and does not report the game)."""
        want = {"serial": self.serial or None, "crc": f"0x{self.crc:08x}" if self.crc is not None else None}
        out = {"checked": False, "match": None, "profile": want, "running": None, "why": None}
        game = hello.get("game") if isinstance(hello, dict) else None
        if not want["serial"] and not want["crc"]:
            out["why"] = "the profile names no serial and no crc: nothing to check (add them, PROFILES.md)"
            return out
        if not isinstance(game, dict):
            out["why"] = "this engine does not report the running game (hello.game, 0.6.0+): not checked"
            return out
        kind = game.get("kind") or ("disc" if game.get("has_disc") else "none")
        out["running"] = {"kind": kind, "serial": game.get("serial") or None, "crc": game.get("crc"),
                          "title": game.get("title") or None}
        if kind not in ("disc", "elf") or (kind == "elf" and not want["crc"]):
            out["why"] = {"bios": "the BIOS runs without a disc", "none": "the VM has not started",
                          "elf": "an ELF was booted directly and the profile names no crc"}.get(kind, kind) + ": not checked"
            return out
        problems = []
        # A directly booted ELF has no disc serial (PCSX2 reports its file name): only the crc says what it is.
        if kind == "disc" and want["serial"] and normalize_serial(want["serial"]) != normalize_serial(game.get("serial")):
            problems.append(f"serial {want['serial']} (profile) is not {game.get('serial') or 'none'} (running)")
        if want["crc"] and self.crc != _num(game.get("crc") or 0, "hello.game.crc"):
            problems.append(f"crc {want['crc']} (profile) is not {game.get('crc')} (running)")
        out.update(checked=True, match=not problems, why="; ".join(problems) or None)
        return out

    def require_game(self, hello: dict, allow_mismatch: bool = False) -> dict:
        """check_game(), raising ProfileMismatch when the profile is for another
        game (unless allow_mismatch)."""
        chk = self.check_game(hello)
        if chk["match"] is False and not allow_mismatch:
            raise ProfileMismatch(
                f"the profile {self.path or self.name or ''} is for another game: {chk['why']}. Its addresses would "
                "be wrong here, so it was not applied. Use the profile of the running game, or pass "
                "allow_mismatch=True (MCP: allow_profile_mismatch:true) if this really is the same program "
                "(another pressing, a patched disc)")
        if chk["match"] is False:
            chk["warning"] = "applied although the profile is for another game (allow_mismatch): " + str(chk["why"])
        return chk

    # ---------------------------------------------------------------- apply
    def apply(self, client, root: Path | None = None, symbols: bool = True, reset: bool = True,
              allow_mismatch: bool = False) -> dict:
        """Arm the tick PC and load the symbol sets on a running instance.
        `root` (the instance's write folder) is where non-.sym symbol sources
        are converted to nocash .sym files before loading.  First the profile's
        serial / crc are compared with the running game (check_game): a profile
        for another game raises ProfileMismatch and nothing is applied, unless
        allow_mismatch."""
        from . import symbols as _symbols
        hello = client.call("hello")
        check = self.require_game(hello, allow_mismatch)
        out: dict = {"game": check}
        if self.probe_blocks:
            emu = hello.get("emulator") or {}
            if "probe_blocks" not in emu:        # an engine before 0.8.0 has split probe blocks only
                out["timing"] = {"probe_blocks": "split", "changed": False}
                if self.probe_blocks != "split":
                    out["timing"]["warning"] = "this engine (before 0.8.0) cannot compile whole probe blocks"
            elif emu["probe_blocks"] != self.probe_blocks:
                r = client.call("jit_reset", cpu="ee", probe_blocks=self.probe_blocks)
                out["timing"] = {"probe_blocks": r.get("probe_blocks"), "changed": bool(r.get("changed"))}
            else:
                out["timing"] = {"probe_blocks": emu["probe_blocks"], "changed": False}
        out["tick"] = client.call("set_tick_pc", pc=self.tick_pc, cpu=self.tick_cpu, reset=reset)
        loaded = []
        for e in self.symbols if symbols else []:
            src = Path(e["path"])
            if not src.is_file():
                loaded.append({"tag": e["tag"], "error": f"no file {src}"})
                continue
            if src.suffix.lower() != ".sym":
                if root is None:
                    loaded.append({"tag": e["tag"], "error": "a non-.sym source needs the instance root to convert into"})
                    continue
                dst = Path(root) / "symbols" / f"{e['tag']}.sym"
                _symbols.convert([src], dst)
                src = dst
            kw = {k: e[k] for k in ("base", "cpu", "when") if k in e}
            r = client.call("symbols_load", path=str(src), tag=e["tag"], **kw)
            loaded.append({"tag": e["tag"], "count": r.get("count")})
        out["symbols"] = loaded
        return out
