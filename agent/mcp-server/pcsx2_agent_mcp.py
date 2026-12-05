#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: MIT
"""MCP server (stdio) for the agent-debug fork of PCSX2.

Standard library only. Launches hidden emulator instances on scratch data
(run lock held while any runs), talks to their DebugServer (protocol v1 + the
AgentDebug v2 commands), and analyses frame stores offline. Docs are exposed as
MCP resources (pcsx2://docs/...). Start: agent/README.md (resource
pcsx2://docs/overview), then agent/docs/AGENT_GUIDE.md.

Register (Claude Code; run from the repository root, any Python 3.10+; pass the
settings with --env, the server does not see your shell's exports):
  claude mcp add pcsx2-agent --env PCSX2_AGENT_BIOS_DIR=/path/to/bios \
      -- agent/.venv/bin/python agent/mcp-server/pcsx2_agent_mcp.py
or copy agent/mcp.example.json to .mcp.json in your project (agent/docs/SETUP.md).
Environment: PCSX2_AGENT_APP, PCSX2_AGENT_BIOS_DIR, PCSX2_AGENT_INI,
PCSX2_AGENT_LOCK, PCSX2_AGENT_SCRATCH, PCSX2_AGENT_PROFILE (see launcher.py and
profile.py). No game is built in: game knowledge comes from the caller's profile.
"""
from __future__ import annotations

import atexit
import json
import os
import signal
import sys
import threading
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "python"))

from pcsx2dbg import __version__, inputs as input_logs, pxfs, symbols  # noqa: E402
from pcsx2dbg.audio import AudioTap  # noqa: E402
from pcsx2dbg.client import AgentDebugError, Client, EmulatorBusy, EmulatorGone, compatibility  # noqa: E402
from pcsx2dbg.launcher import DEFAULT_LOCK, DEFAULT_SCRATCH, LaunchConfig, LaunchError, Session  # noqa: E402
from pcsx2dbg.profile import ENV as PROFILE_ENV, Profile, ProfileError, ProfileMismatch  # noqa: E402
from pcsx2dbg.tables import Table  # noqa: E402
from pcsx2dbg import sessions as owner_sessions  # noqa: E402
from pcsx2dbg import cleanup as session_cleanup  # noqa: E402

DOCS = HERE.parent / "docs"
PROTOCOL_VERSIONS = ["2025-06-18", "2025-03-26", "2024-11-05"]
INLINE_LIMIT = 8192  # characters of inline payload per tool result
# A tool that runs the emulator for up to timeout_s waits this much longer for
# the reply before it reports the emulator as busy (raise it on a loaded host).
REPLY_SLACK_S = float(os.environ.get("PCSX2_AGENT_REPLY_SLACK_S") or 30)

INSTRUCTIONS = """\
PCSX2 agent debugger: a PCSX2 fork with an in-emulator DebugServer + AgentDebug engine, for driving any PS2
game deterministically (exact stepping, per-tick tables, probes, frame stores, GS/audio taps, exact replays).
Nothing about any game is built in: the human supplies their own BIOS (PCSX2_AGENT_BIOS_DIR) and their own
disc image, and a per-game PROFILE (JSON: the tick PC = main-loop top, named memory, pad latency, symbols;
pcsx2_help {topic:"profiles"} explains how to find each value for a new game).
Rules: start emulators only with pcsx2_launch (hidden, scratch data, run lock, lease); one emulator user at
a time (the run lock); never touch the human's own emulator data, save slots or memory cards; stop only
what you started; pcsx2_shutdown when done (the bridge also shuts its instances down on exit); never delete
recordings or reference captures. Every file the emulator writes lands under the instance's root folder;
pass paths relative to it. Big data never comes back inline: tools return paths + short summaries.
First calls: pcsx2_launch {iso|bios_only, profile?, statefile?} -> pcsx2_tick {pc} (not needed with a
profile) -> pcsx2_run {until:{ticks:N}} -> pcsx2_capture {action:"start", dir} -> pcsx2_run ->
pcsx2_capture {action:"stop"} -> pcsx2_store {...} -> pcsx2_shutdown.
Exactness: vsync stops and stops at a block start (loop tops) are exact; count/log probes are inline (no
observer effect); saves made by this fork replay exactly (restore_frame verifies by hashes); block shapes
are canonical, so a checkpoint_restore/state_load/jit_reset followed by a script equals the same script run
straight, tick for tick. Load a game state into an instance that booted with it (statefile) or that
already runs the game.
Docs: resource pcsx2://docs/overview (start here), pcsx2://docs/agent-guide (how-to), pcsx2://docs/setup,
pcsx2://docs/profiles, pcsx2://docs/mcp-tools, pcsx2://docs/api, pcsx2://docs/recipes,
pcsx2://docs/determinism, pcsx2://docs/formats, pcsx2://docs/safety, pcsx2://docs/performance,
pcsx2://docs/troubleshooting, pcsx2://docs/build (or pcsx2_help {topic}).
"""

# ---------------------------------------------------------------- state


class Bridge:
    def __init__(self):
        self.session: Session | None = None
        self.attached: dict[str, Client] = {}
        self.attached_roots: dict[str, Path | None] = {}
        self.current: str | None = None
        self.profile: Profile | None = None
        self.lock = threading.Lock()

    # instances --------------------------------------------------------
    def client(self, name: str | None) -> tuple[str, Client]:
        name = name or self.current
        if name and name in self.attached:
            return name, self.attached[name]
        if self.session and name and name in self.session.instances:
            return name, self.session.instances[name].client()
        if name is None and self.session and len(self.session.instances) == 1:
            n = next(iter(self.session.instances))
            return n, self.session.instances[n].client()
        raise LaunchError("no instance: call pcsx2_launch (or pcsx2_attach) first" if not name else f"no instance {name}")

    def root(self, name: str | None) -> Path | None:
        """The instance's write root: the launcher's for a launched instance, the
        one `hello` reports for an attached one (None when it has none)."""
        name = name or self.current
        if name is None and self.session and len(self.session.instances) == 1:
            name = next(iter(self.session.instances))
        if self.session and name in self.session.instances:
            return self.session.instances[name].root
        if name in self.attached:
            if name not in self.attached_roots:
                try:
                    r = self.attached[name].call("hello").get("instance", {}).get("root")
                except Exception:  # noqa: BLE001  (an attached emulator that went away)
                    return None
                self.attached_roots[name] = Path(r) if r else None
            return self.attached_roots[name]
        return None

    def local_path(self, args: dict, key: str = "path") -> Path:
        """A file the bridge itself reads or writes (tables, audio, stores): an
        absolute path as given, a relative one under the instance's write root."""
        if not args.get(key):
            raise ValueError(f"{key}: a file path (relative to the instance root, or absolute)")
        p = Path(os.path.expanduser(str(args[key])))
        if p.is_absolute():
            return p
        r = self.root(args.get("instance"))
        if r is None:
            name = args.get("instance") or self.current
            why = (f"instance {name!r} is attached and reports no write root" if name in self.attached
                   else "no instance is running")
            raise LaunchError(f"the relative {key} {str(p)!r} needs an instance root to resolve against, and {why}: "
                              f"give an absolute {key}")
        return r / p

    def launch(self, args: dict) -> dict:
        if self.session is None:
            self.session = Session(scratch_base=Path(args.get("scratch") or DEFAULT_SCRATCH),
                                   lock=Path(args["lock"]) if args.get("lock") else DEFAULT_LOCK,
                                   label=args.get("label") or "pcsx2_agent_mcp",
                                   keep_base=Path(args["keep"]) if args.get("keep") else None)
            self.session.open()
        name = args.get("name") or f"i{len(self.session.instances)}"
        prof = None
        if args.get("profile") or (self.profile is None and os.environ.get(PROFILE_ENV)):
            prof = Profile.load(args.get("profile"))   # fail before anything starts
        cfg = LaunchConfig(unlimited=True, rtc="2026-01-01 00:00:00")
        for k in ("renderer", "fastboot", "unlimited", "lease_s", "present", "rtc", "mtvu", "clone_iso", "pads",
                  "bios_only", "upstream_blocks", "port", "pine_slot", "audio_backend", "visible"):
            if k in args:
                setattr(cfg, k, args[k])
        for k in ("iso", "elf", "statefile", "app", "bios_dir", "ini"):
            if args.get(k):
                setattr(cfg, k, Path(args[k]))
        if not cfg.bios_only and not cfg.iso:
            raise LaunchError("give iso (a disc image) or bios_only:true")
        inst = self.session.launch(name, cfg)
        self.current = name
        c = inst.client()
        if args.get("wait_vm", True):
            c.wait_vm(120)
        hello = c.call("hello")
        out = {"instance": inst.info(), "listen_s": round(inst.listen_s, 2), "emulator": hello["emulator"],
               "game": hello.get("game"), "versions": compatibility(hello.get("server_version")),
               "note": "instance root (write folder): " + str(inst.root)}
        use = prof or self.profile
        if use is not None and not cfg.bios_only and args.get("wait_vm", True):
            try:
                applied = use.apply(c, inst.root, allow_mismatch=bool(args.get("allow_profile_mismatch")))
            except ProfileMismatch as e:
                # A launch with the wrong profile is refused as a whole: nothing
                # is left running under addresses that belong to another game.
                self.shutdown(name, False)
                raise ProfileMismatch(f"{e}. The instance was shut down again; nothing is running.") from None
            out["profile"] = {"path": str(use.path), "applied": applied}
        elif use is not None:
            out["profile"] = {"path": str(use.path), "applied": None,
                              "note": "not applied (BIOS-only or wait_vm false): pcsx2_profile {action:'apply'}"}
        if prof is not None:
            self.profile = prof
        return out

    def shutdown(self, name: str | None, everything: bool) -> list:
        out = []
        if self.session:
            names = list(self.session.instances) if everything else [name or self.current]
            for n in names:
                if n in self.session.instances:
                    out.append(self.session.shutdown(n))
            if not self.session.instances:
                self.session.close()
                self.session = None
        if everything:
            for n, c in self.attached.items():
                c.close()
            self.attached.clear()
            self.attached_roots.clear()
        if self.current not in (self.session.instances if self.session else {}) and self.current not in self.attached:
            self.current = None
        return out

    def forget_dead(self) -> dict:
        """After an EmulatorGone: drop the launched instances whose process is
        gone (their disposable scratch is removed, what they wrote stays), and
        close the session, which releases the run lock, when none is left."""
        out: dict = {"removed_instances": [], "run_lock_released": False}
        if self.session:
            for n, inst in list(self.session.instances.items()):
                if inst.is_ours():
                    continue
                try:
                    res = self.session.shutdown(n)
                    out["removed_instances"].append({"name": n, "kept_in": res.get("cleanup", {}).get("kept_in")})
                except Exception as e:  # noqa: BLE001
                    out["removed_instances"].append({"name": n, "error": f"{type(e).__name__}: {e}"})
            if not self.session.instances:
                try:
                    self.session.close()
                    out["run_lock_released"] = True
                except Exception as e:  # noqa: BLE001
                    out["close_error"] = f"{type(e).__name__}: {e}"
                self.session = None
        for n in [n for n in self.attached if n == self.current]:
            # An attached emulator that went away is not ours to clean up: only forget it.
            self.attached.pop(n).close()
            self.attached_roots.pop(n, None)
            out["removed_instances"].append({"name": n, "attached": True})
        if self.current not in (self.session.instances if self.session else {}) and self.current not in self.attached:
            self.current = None
        return out

    def close_all(self):
        try:
            self.shutdown(None, True)
        except Exception:  # noqa: BLE001
            pass


BRIDGE = Bridge()

# ---------------------------------------------------------------- helpers


def _small(obj, limit=INLINE_LIMIT):
    text = json.dumps(obj, default=str)
    if len(text) <= limit:
        return obj
    return {"truncated": True, "chars": len(text), "head": text[:limit // 2]}


def _call(args: dict, cmd: str, **params):
    name, c = BRIDGE.client(args.get("instance"))
    timeout = params.pop("_timeout", None)
    return c.call(cmd, timeout=timeout, **{k: v for k, v in params.items() if v is not None})


def _pick(args: dict, *keys):
    return {k: args[k] for k in keys if k in args and args[k] is not None}


def _store_path(args: dict) -> Path:
    return BRIDGE.local_path(args, "store")


# ---------------------------------------------------------------- tool implementations


def t_launch(a):
    return BRIDGE.launch(a)


def t_attach(a):
    c = Client(int(a["port"]))
    h = c.call("hello")
    name = a.get("name") or f"port{a['port']}"
    BRIDGE.attached[name] = c
    BRIDGE.attached_roots.pop(name, None)
    BRIDGE.current = name
    return {"attached": name, "versions": compatibility(h.get("server_version")), "hello": _small(h, 2000)}


def t_instances(a):
    out = []
    if BRIDGE.session:
        for n, i in BRIDGE.session.instances.items():
            out.append(i.info())
    for n, c in BRIDGE.attached.items():
        out.append({"name": n, "port": c.port, "attached": True})
    return {"current": BRIDGE.current, "instances": out,
            "session_dir": str(BRIDGE.session.dir) if BRIDGE.session else None,
            "keep_dir": str(BRIDGE.session.keep_dir) if BRIDGE.session else None}


def t_shutdown(a):
    return {"shutdown": BRIDGE.shutdown(a.get("instance"), bool(a.get("all")))}


def t_use(a):
    BRIDGE.client(a["instance"])
    BRIDGE.current = a["instance"]
    return {"current": BRIDGE.current}


def t_run(a):
    until = a.get("until")
    if not until:
        raise ValueError("until: {vsyncs:N} | {ticks:N} | {pc:X|name, hits:N}")
    t = float(a.get("timeout_s", 300))
    return _call(a, "run", until=until, timeout_s=t, halt_on_timeout=a.get("halt_on_timeout"),
                 **({"async": True} if a.get("async") else {}), _timeout=t + REPLY_SLACK_S)


def _profile() -> Profile:
    if BRIDGE.profile is None:
        raise ProfileError("no profile loaded: pcsx2_profile {action:'load', path} or pcsx2_launch {profile} "
                           f"(or set {PROFILE_ENV}); pcsx2_help {{topic:'profiles'}} explains the file")
    return BRIDGE.profile


def t_step_ticks(a):
    t = float(a.get("timeout_s", 120))
    kw = _pick(a, "ticks", "until", "pad", "reads", "read_format", "hash", "halt_on_timeout")
    names = None
    if kw.get("reads") == "profile":
        names = _profile().read_names()
        kw["reads"] = _profile().reads()
    r = _call(a, "step_ticks", **kw, timeout_s=t, _timeout=t + REPLY_SLACK_S)
    if names is not None and isinstance(r, dict):
        r["read_names"] = names
    return r


def t_profile(a):
    act = a.get("action", "show")
    allow = bool(a.get("allow_profile_mismatch"))
    if act == "load":
        prof = Profile.load(a.get("path"))
        out = {"loaded": prof.summary()}
        try:
            name, c = BRIDGE.client(a.get("instance"))
        except LaunchError:
            out["applied"] = None   # no instance yet: pcsx2_launch applies (and checks) it
        else:
            # Checked against the running game before it becomes the loaded
            # profile: one for another game is refused, not half kept.
            if a.get("apply", True):
                out["applied"] = prof.apply(c, BRIDGE.root(name), allow_mismatch=allow)
            else:
                out["game"] = prof.require_game(c.call("hello"), allow)
        BRIDGE.profile = prof
        return out
    if act == "check":
        name, c = BRIDGE.client(a.get("instance"))
        return _profile().check_game(c.call("hello"))
    if act == "show":
        return _profile().summary() if BRIDGE.profile else {"profile": None, "env": PROFILE_ENV,
                                                             "doc": "pcsx2_help {topic:'profiles'}"}
    if act == "apply":
        name, c = BRIDGE.client(a.get("instance"))
        return _profile().apply(c, BRIDGE.root(name), symbols=a.get("symbols", True), reset=a.get("reset", True),
                                allow_mismatch=allow)
    if act == "read":
        prof = _profile()
        names = [n for n in (a.get("names") or prof.read_names()) if n in prof.memory]
        out = {}
        for n in names:
            m = prof.memory[n]
            if m["len"] > 4096:
                out[n] = {"error": "over 4096 bytes: use pcsx2_mem {action:'read', path}"}
                continue
            r = _call(a, "mem_read", space=m["space"], addr=m["addr"], len=m["len"], **{"as": "hex"})
            hx = r.get("hex", "")
            out[n] = {"addr": f"0x{m['addr']:08x}", "hex": hx}
            if m["len"] <= 8 and hx:
                out[n]["value"] = int.from_bytes(bytes.fromhex(hx), "little")
        return out
    if act == "unload":
        BRIDGE.profile = None
        return {"profile": None}
    raise ValueError("action: load | show | check | apply | read | unload")


def t_run_wait(a):
    t = float(a.get("timeout_s", 60))
    return _call(a, "run_wait", run_seq=a.get("run_seq", 0), timeout_s=t, _timeout=t + REPLY_SLACK_S)


def t_halt(a):
    return _call(a, "halt")


def t_state_info(a):
    return _call(a, "state")


def t_tick(a):
    return _call(a, "set_tick_pc", **_pick(a, "pc", "cpu", "reset"))


def t_probe(a):
    act = a.get("action", "list")
    if act == "add":
        return _call(a, "probe_add", **_pick(a, "pc", "pcs", "names", "cpu", "path", "label"),
                     action=a.get("kind", "count"))
    if act == "remove":
        return _call(a, "probe_remove", **_pick(a, "id", "ids", "all"))
    if act == "reset":
        return _call(a, "probe_reset")
    if act == "list":
        r = _call(a, "probe_list", **_pick(a, "hit_only", "path"))
        return _small(r)
    raise ValueError("action: add | remove | list | reset")


def t_state(a):
    act = a.get("action")
    m = {"save": "state_save", "load": "state_load", "checkpoint_save": "checkpoint_save",
         "checkpoint_restore": "checkpoint_restore", "checkpoint_list": "checkpoint_list",
         "checkpoint_drop": "checkpoint_drop"}
    if act not in m:
        raise ValueError("action: " + " | ".join(m))
    if "slot" in a:
        raise ValueError("slot-based saves are refused (they would touch the user's save slots); use path")
    return _call(a, m[act], **_pick(a, "path", "name", "compression", "exact", "tick"), _timeout=300)


def t_input(a):
    act = a.get("action", "status")
    if act == "timeline":
        return _call(a, "input_timeline", **_pick(a, "entries", "ports", "mode", "index", "base", "port", "hold_last",
                                                 "end"))
    if act == "log_info":
        return _small(input_logs.read_log(BRIDGE.local_path(a)).summary())
    if act == "replay":
        # An input log replays from the state it was recorded from: the VM must
        # stand there, paused, and the caller then runs `vsyncs` vsyncs.
        log = input_logs.read_log(BRIDGE.local_path(a))
        name, c = BRIDGE.client(a.get("instance"))
        st = c.call("state")
        if not st.get("paused"):
            raise ValueError("replay needs a paused VM standing at the recording's start state (pcsx2_halt, then "
                             "pcsx2_state load of that state)")
        out = input_logs.replay(c, log, reseats=a.get("reseats", True))
        out["format"] = log.format
        out["next"] = (f"pcsx2_run {{until: {{vsyncs: {out['vsyncs']}}}}} plays the recording; then "
                       "pcsx2_hash_regions and compare with the recording's end hash")
        return _small(out)
    if act == "clear":
        return _call(a, "input_timeline", mode="clear")
    if act == "log_on":
        return _call(a, "input_log", on=True, path=a.get("path", "inputs.log"))
    if act == "log_off":
        return _call(a, "input_log", on=False)
    if act == "status":
        return _call(a, "input_status", **_pick(a, "port"))
    raise ValueError("action: timeline | clear | log_on | log_off | log_info | replay | status")


def t_card(a):
    act = a.get("action", "status")
    if act == "reseat":
        return _call(a, "card_reseat", **_pick(a, "port", "slot", "frames", "at_vsync", "after_vsyncs"))
    if act == "cancel":
        return _call(a, "card_reseat", cancel=True, **_pick(a, "port", "slot"))
    if act == "status":
        return _call(a, "card_status")
    raise ValueError("action: reseat | cancel | status")


def t_capture(a):
    act = a.get("action", "status")
    if act == "start":
        return _call(a, "capture_start", **_pick(a, "dir", "regions", "keyframe_every", "state_every", "contents",
                                               "fields", "codec", "zstd_level", "max_frames", "max_bytes",
                                               "min_free_gb", "hash_threads", "dry_run"))
    if act == "stop":
        r = _call(a, "capture_stop", _timeout=600)
        m = r.get("manifest", {})
        keep = {k: m.get(k) for k in ("frames", "bytes", "stop_reason", "stall_ms", "states", "fields_written",
                                      "error", "keyframe_every", "state_every", "contents")}
        return {"ok": True, "finish_s": r.get("finish_s"), "manifest": keep}
    if act == "status":
        return _call(a, "capture_status")
    raise ValueError("action: start | stop | status")


def t_restore_frame(a):
    t = float(a.get("timeout_s", 600))
    return _call(a, "restore_frame", **_pick(a, "dir", "frame", "verify"), timeout_s=t, _timeout=t + REPLY_SLACK_S)


def t_store(a):
    act = a.get("action", "info")
    s = pxfs.Store(_store_path(a))
    if act == "info":
        return s.info()
    if act == "frame":
        f = s.frame(int(a["frame"]))
        return f.as_dict()
    if act == "read":
        region = a.get("region")
        if region:
            data = s.read(region, int(a["frame"]), int(a.get("offset", 0)), int(a.get("len", 64)))
        else:
            data = s.read_addr(a.get("space", "ee"), int(str(a["addr"]), 0), int(a["frame"]), int(a.get("len", 64)))
        if len(data) > 2048:
            out = Path(a.get("out") or (s.path / f"read_{a['frame']}.bin"))
            out.write_bytes(data)
            return {"path": str(out), "len": len(data)}
        return {"hex": data.hex(), "len": len(data)}
    if act == "diff":
        reg = a.get("region", "ee_ram")
        pages = s.diff_pages(reg, int(a["frame_a"]), int(a["frame_b"]))
        res = {"region": reg, "changed_pages": len(pages), "pages": pages[:200]}
        if a.get("bytes") and s.manifest.get("contents", True):
            base = s.regions[reg].base
            res["ranges"] = [{"addr": f"0x{base + o:08x}", "len": n} for o, n in
                             s.diff_bytes(reg, int(a["frame_a"]), int(a["frame_b"]), max_ranges=int(a.get("max", 100)))]
        return res
    if act == "history":
        reg, off = (a["region"], int(str(a["offset"]), 0)) if a.get("region") else s.region_for(a.get("space", "ee"), int(str(a["addr"]), 0))
        h = s.history(reg, off, int(a.get("size", 4)), int(a.get("start", 0)), a.get("end"))
        return {"region": reg, "offset": off, "changes": len(h),
                "history": [{"frame": f, "hex": v.hex()} for f, v in h[:500]]}
    if act == "first_where":
        reg, off = (a["region"], int(str(a["offset"]), 0)) if a.get("region") else s.region_for(a.get("space", "ee"), int(str(a["addr"]), 0))
        size = int(a.get("size", 4))
        signed = bool(a.get("signed", False))
        op, val = a.get("op", "=="), int(str(a["value"]), 0)
        ops = {"==": lambda x: x == val, "!=": lambda x: x != val, "<": lambda x: x < val, "<=": lambda x: x <= val,
               ">": lambda x: x > val, ">=": lambda x: x >= val, "&": lambda x: (x & val) != 0}
        for f, v in s.history(reg, off, size, int(a.get("start", 0)), a.get("end")):
            x = int.from_bytes(v, "little", signed=signed)
            if ops[op](x):
                return {"frame": f, "value": x, "vsync": s.frame(f).vsync, "tick": s.frame(f).tick}
        return {"frame": None}
    if act == "field_png":
        f = int(a["frame"])
        w, h, rgba, meta = s.field_rgba(f, a.get("circuit"))
        out = Path(a.get("out") or (s.path / f"field_{f:06d}.png"))
        pxfs.write_png(out, w, h, rgba)
        return {"path": str(out), "width": w, "height": h, "psm": meta["psm"], "circuit": meta["circuit"]}
    if act == "verify":
        frames = a.get("frames")
        return s.verify(frames=[int(x) for x in frames] if frames else None)
    if act == "inputs":
        ins = s.inputs()
        return {"count": len(ins), "inputs": ins[int(a.get("start", 0)):int(a.get("start", 0)) + int(a.get("max", 120))]}
    if act == "diverge":
        other = pxfs.Store(Path(a["other"]) if Path(a["other"]).is_absolute() else _store_path({**a, "store": a["other"]}))
        return _small(pxfs.diverge(s, other, align=a.get("align", "frame")))
    raise ValueError("action: info | frame | read | diff | history | first_where | field_png | verify | inputs | diverge")


def t_table(a):
    act = a.get("action", "list")
    if act == "add":
        kw = _pick(a, "name", "path", "trigger", "every", "spans", "max_rows")
        if kw.get("spans") == "profile":
            kw["spans"] = _profile().table_spans()
        return _call(a, "table_add", **kw)
    if act == "remove":
        return _call(a, "table_remove", **_pick(a, "name", "all"))
    if act == "list":
        return _call(a, "table_list")
    if act == "read":
        t = Table(BRIDGE.local_path(a))
        rows = t.rows(int(a.get("start", 0)), int(a.get("start", 0)) + int(a.get("max", 50)))
        return {"rows_total": t.count(), "schema": t.schema["spans"],
                "rows": [{k: (v.hex() if isinstance(v, bytes) else v) for k, v in r.items()} for r in rows]}
    if act == "columns":
        p = BRIDGE.local_path(a)
        out = BRIDGE.local_path(a, "out") if a.get("out") else Path(str(p) + ".columns")
        return {"out": str(out), **Table(p).to_columns(out)}
    raise ValueError("action: add | remove | list | read | columns")


def t_memwatch(a):
    act = a.get("action", "list")
    if act == "add":
        return _call(a, "memwatch_add", **_pick(a, "start", "end", "len", "access", "stop", "onchange", "path",
                                              "description"))
    if act == "remove":
        return _call(a, "memwatch_remove", **_pick(a, "id", "all"))
    if act == "list":
        return _call(a, "memwatch_list")
    if act == "log":
        return _small(_call(a, "memwatch_log", **_pick(a, "since", "max", "symbols")))
    raise ValueError("action: add | remove | list | log")


def t_audio(a):
    act = a.get("action", "status")
    if act == "analyze":
        p = BRIDGE.local_path(a)
        tap = AudioTap(p)
        per = tap.per_vsync()
        out = tap.analyse(per=per)
        if not tap.marks:
            out["note"] = f"no {p.name}.marks next to the WAV: nothing is known per vsync"
            return out
        # Big data never comes back inline: the per-vsync rows go to a CSV file,
        # and only a small window of them (start, max) into the reply.
        if a.get("per_vsync", True):
            dst = BRIDGE.local_path(a, "out") if a.get("out") else Path(str(p) + ".vsync.csv")
            try:
                out["per_vsync"] = tap.write_per_vsync(dst, per)
            except OSError as e:
                out["per_vsync"] = {"error": f"cannot write {dst}: {e}; give out (a writable path) or per_vsync:false"}
        n = min(int(a.get("max", 0)), 200)
        if n > 0:
            first = int(a.get("start", 0))
            out["rows"] = [{k: (round(r[k], 1) if isinstance(r[k], float) else r[k]) for k in tap.PER_VSYNC_COLUMNS}
                           for r in per[first:first + n]]
        return out
    return _call(a, "audio_tap", action=act, **_pick(a, "path"))


def t_gs(a):
    act = a.get("action", "field")
    if act == "field":
        return _call(a, "gs_field", path=a.get("path", "field.png"), **_pick(a, "format", "circuit"))
    if act == "vram":
        return _call(a, "gs_vram", path=a.get("path", "vram.bin"))
    if act == "dump":
        return _call(a, "gs_dump", path=a.get("path", "gsdump"), frames=int(a.get("frames", 1)))
    raise ValueError("action: field | vram | dump")


def t_mem(a):
    act = a.get("action", "read")
    if act == "read":
        ln = int(str(a.get("len", 64)), 0)
        if ln > 4096 and not a.get("path"):
            raise ValueError("reads over 4096 bytes need path (written under the instance root)")
        kw = _pick(a, "space", "addr", "path")
        kw["len"] = ln
        kw["as"] = "file" if a.get("path") else "hex"
        return _call(a, "mem_read", **kw)
    if act == "write":
        return _call(a, "mem_write", **_pick(a, "space", "addr", "hex"))
    if act == "search":
        return _call(a, "mem_search", **_pick(a, "space", "start", "end", "pattern", "mask", "value", "size", "align", "max"))
    if act == "hash":
        return _small(_call(a, "mem_hash", **_pick(a, "space", "addr", "len", "page")))
    if act == "regions":
        return _call(a, "regions")
    raise ValueError("action: read | write | search | hash | regions")


def t_hash_regions(a):
    return _small(_call(a, "hash_regions", **_pick(a, "regions", "pages")))


def t_symbols(a):
    act = a.get("action", "list")
    if act == "build":
        srcs = a.get("sources") or []
        if not srcs:
            raise ValueError("build: sources = [paths], lowest priority first (.sym, .csv, or 'name = 0xADDR;' lists)")
        root = BRIDGE.root(a.get("instance"))
        tag = a.get("tag") or "main"
        out = Path(a["out"]) if a.get("out") else (root / "symbols" if root else Path(DEFAULT_SCRATCH) / "symbols") / f"{tag}.sym"
        res = symbols.convert([Path(x) for x in srcs], out)
        if not a.get("load", True):
            res["loaded"] = None
            return res
        try:
            BRIDGE.client(a.get("instance"))
        except LaunchError:
            # Say so: a build that quietly skips the load looks like a loaded set.
            res["loaded"] = None
            res["note"] = ("written but NOT loaded: no instance is running. After pcsx2_launch (or pcsx2_attach): "
                           f"pcsx2_symbols {{action:'load', path:'{res['path']}', tag:'{tag}'}}")
            return res
        res["loaded"] = _call(a, "symbols_load", path=res["path"], tag=tag, **_pick(a, "base", "cpu", "when"))
        return res
    if act == "load":
        return _call(a, "symbols_load", **_pick(a, "path", "tag", "base", "cpu", "format", "when", "debugger"))
    if act == "unload":
        return _call(a, "symbols_unload", **_pick(a, "tag"))
    if act == "list":
        return _call(a, "symbols_list")
    if act == "resolve":
        return _call(a, "resolve", **_pick(a, "name", "addr", "cpu"))
    raise ValueError("action: build | load | unload | list | resolve")


def t_display(a):
    return _call(a, "display", **_pick(a, "present"))


def t_jit_reset(a):
    return _call(a, "jit_reset", **_pick(a, "cpu"))


def t_raw(a):
    params = dict(a.get("params") or {})
    if a["cmd"] == "shutdown":
        # Never stop what you did not start: an attached port may be another session's emulator.
        name = a.get("instance") or BRIDGE.current
        if not (BRIDGE.session and name in BRIDGE.session.instances):
            raise LaunchError(f"refused: 'shutdown' through pcsx2_raw on {name!r}, which this bridge did not "
                              "launch. Never stop what you did not start (pcsx2_sessions shows the owner).")
        return {"shutdown": BRIDGE.shutdown(name, False)}
    return _small(_call(a, a["cmd"], **params))


def t_sessions(a):
    """Every recorded emulator session (owner, age, emulator PIDs, alive), or reap stale ones."""
    if a.get("reap"):
        return _small(owner_sessions.reap(dry_run=bool(a.get("dry_run"))))
    if a.get("clean"):
        # Disposable leftovers only.  Deleting keepers has no MCP form: that is
        # the command line's --delete-keepers, for when the human asked.
        d = session_cleanup.clean(dry_run=bool(a.get("dry_run")), sessions=a.get("sessions") or None)
        for row in d["scratch"] + d["keep"]:
            if len(row.get("keepers", [])) > 8:
                row["keepers_more"] = len(row["keepers"]) - 8
                row["keepers"] = row["keepers"][:8]
        return _small(d)
    d = owner_sessions.list_sessions()
    if BRIDGE.session:
        d["this_bridge_session"] = BRIDGE.session.id
    return _small(d)


def t_help(a):
    topic = a.get("topic", "agent-guide")
    if topic not in RESOURCE_FILES:  # known topics only: no paths outside the docs
        return {"topics": list(RESOURCE_FILES)}
    p = DOCS / RESOURCE_FILES[topic]
    if not p.exists():
        return {"topics": list(RESOURCE_FILES)}
    text = p.read_text()
    limit = INLINE_LIMIT * 3
    if len(text) > limit:  # long pages: the rest via resources/read or the file itself
        return {"topic": topic, "text": text[:limit], "truncated": True, "chars": len(text),
                "path": str(p.resolve()), "resource": f"pcsx2://docs/{topic}"}
    return {"topic": topic, "text": text}


# ---- v1 tools (same names as the legacy PCSX2-MCP bridge where they map 1:1)
def v1(cmd, keys):
    def f(a):
        return _small(_call(a, cmd, **_pick(a, *keys)))
    return f


# ---------------------------------------------------------------- tool table

S_INST = {"instance": {"type": "string", "description": "Instance name (default: the current one)."}}
ADDR = {"description": "Address: number, \"0x...\" string, or a loaded symbol name (\"name\" / \"name+0x10\")."}


def obj(props: dict, required: list | None = None) -> dict:
    p = dict(S_INST)
    p.update(props)
    return {"type": "object", "properties": p, **({"required": required} if required else {}),
            "additionalProperties": True}


UNTIL = {"type": "object", "description": "Stop condition: {vsyncs:N} (exact, at a vsync boundary), {ticks:N} "
         "(N hits of the tick PC), or {pc:ADDR, hits:N, cpu?:'ee'|'iop'}.",
         "properties": {"vsyncs": {"type": "integer"}, "ticks": {"type": "integer"}, "pc": {}, "hits": {"type": "integer"},
                        "cpu": {"type": "string"}}}

TOOLS = [
    # ---------------------------------------------------------------- instances
    ("pcsx2_launch", t_launch,
     "Start a HIDDEN emulator instance on a fresh scratch data dir (copies of the BIOS folder + base ini; the "
     "human's own emulator data is never touched; run lock held while any instance runs; lease: the emulator "
     "exits by itself if the bridge disappears). Boots a disc image (iso: the human's own dump; on macOS one under "
     "~/Documents is cloned into scratch) or the BIOS (bios_only). The BIOS folder comes from bios_dir or "
     "PCSX2_AGENT_BIOS_DIR (never included). profile = a per-game profile JSON (or PCSX2_AGENT_PROFILE): its tick "
     "PC and symbols are applied once the VM runs, after its serial / crc were compared with the disc that runs "
     "(another game = the launch fails and the instance is shut down, unless allow_profile_mismatch). statefile "
     "loads a .p2s at boot (the right way to start from a state; it loads only in a build with the same "
     "emulator.save_version). Defaults: renderer 13 (software: GS memory holds pixels), presentation off, fixed "
     "RTC unless rtc given. Returns ports, PINE socket, the instance root (every file the emulator writes goes "
     "there), emulator (PCSX2 version, upstream base, save_version), game (serial, crc, title of what runs) and "
     "versions (engine against this client).",
     obj({"name": {"type": "string"}, "iso": {"type": "string"}, "bios_only": {"type": "boolean"},
          "statefile": {"type": "string"}, "elf": {"type": "string"},
          "profile": {"type": "string", "description": "path of the per-game profile JSON (see pcsx2_profile)"},
          "allow_profile_mismatch": {"type": "boolean", "description": "apply the profile although its serial / crc "
                                     "name another game than the disc (default false: the launch is refused and "
                                     "nothing is left running)"},
          "bios_dir": {"type": "string", "description": "folder with the human's own BIOS dump (default PCSX2_AGENT_BIOS_DIR)"},
          "ini": {"type": "string", "description": "base PCSX2.ini (default PCSX2_AGENT_INI, else a minimal one)"},
          "app": {"type": "string", "description": "emulator .app bundle or executable (default PCSX2_AGENT_APP, else this checkout's build)"},
          "visible": {"type": "boolean", "description": "show the window; only when the human asked (default false)"},
          "renderer": {"type": "integer", "description": "13 software (default), 11 null, 14 vulkan, 12 opengl, 17 metal (macOS), 3/15 direct3d 11/12 (Windows)"},
          "unlimited": {"type": "boolean", "description": "no frame limiter (default true)"},
          "present": {"type": "boolean", "description": "copy frames to the hidden window (default false)"},
          "mtvu": {"type": "boolean", "description": "override the ini's MTVU (VU1 thread) setting"},
          "pads": {"type": "integer", "description": "1 or 2 DualShock 2 controllers (ports 1..N; default: as the "
                   "ini says, PCSX2's default being one). Two-player input goes through pcsx2_input timeline {ports}"},
          "upstream_blocks": {"type": "boolean", "description": "A/B only: upstream block shapes, whose timing "
                              "depends on the code cache's history (default false: canonical, 0.4.0)"},
          "rtc": {"type": "string", "description": "fixed real-time clock 'YYYY-MM-DD HH:MM:SS' (default 2026-01-01 00:00:00)"},
          "lease_s": {"type": "integer"}, "fastboot": {"type": "boolean"}, "clone_iso": {"type": "boolean"},
          "scratch": {"type": "string", "description": "scratch base (default PCSX2_AGENT_SCRATCH; on macOS outside ~/Documents)"},
          "keep": {"type": "string", "description": "keep root: instance roots (everything the emulator writes) "
                   "live in <keep>/<session id>/<instance> and are never deleted by a tool (default "
                   "PCSX2_AGENT_KEEP, else <scratch>/keep; on macOS outside ~/Documents)"},
          "lock": {"type": "string", "description": "run lock directory (default PCSX2_AGENT_LOCK)"},
          "wait_vm": {"type": "boolean"}})),
    ("pcsx2_attach", t_attach, "Attach to an already running DebugServer (for example an emulator the human started) by TCP port. "
     "Nothing is launched or shut down by the bridge for attached instances (pcsx2_raw refuses 'shutdown' on "
     "them: never stop what you did not start).",
     obj({"port": {"type": "integer"}, "name": {"type": "string"}}, ["port"])),
    ("pcsx2_instances", t_instances, "List instances (launched and attached) and the current one.", obj({})),
    ("pcsx2_use", t_use, "Make an instance the current one.", obj({}, ["instance"])),
    ("pcsx2_shutdown", t_shutdown, "Shut down an instance (or all:true). The run lock is released when none remain. "
     "Only instances this bridge launched; never stop what you did not start.",
     obj({"all": {"type": "boolean"}})),
    ("pcsx2_sessions", t_sessions,
     "List every recorded emulator session on this machine (any agent's): session id, owner PID and label, owner "
     "alive, age, emulator PIDs/ports and whether they are alive, the run lock's holder. reap:true removes only "
     "sessions whose owner process is dead AND whose emulators are gone (dry_run:true reports). clean:true "
     "removes the disposable leftovers of ended sessions (BIOS copies, emulator data) and lists the rest with "
     "owner, age, size and contents (dry_run:true only lists; sessions:[ids] limits it). Neither removes a "
     "keeper (a capture, state, table, picture, audio file) or touches a live session. Read-only for other "
     "agents' live sessions: there is no tool to stop another session.",
     obj({"reap": {"type": "boolean"}, "clean": {"type": "boolean"}, "dry_run": {"type": "boolean"},
          "sessions": {"type": "array", "items": {"type": "string"}}})),
    ("pcsx2_help", t_help, "Read a doc page (topics: overview = start here, agent-guide, setup, profiles, mcp-tools, api, "
     "protocol-v1, recipes, determinism, formats, safety, performance, troubleshooting, build, upstream-sync, "
     "implementation, tests, roadmap, changelog).", obj({"topic": {"type": "string"}})),
    ("pcsx2_profile", t_profile,
     "The per-game profile (JSON, schema pcsx2-agent-profile/1; pcsx2_help {topic:'profiles'} has the schema and "
     "how to find each value for a new game). load {path (default PCSX2_AGENT_PROFILE), apply (true)} validates "
     "it and, when an instance runs, compares its serial / crc with the running disc, sets the tick PC and loads "
     "its symbol sets; show; check = the comparison alone {checked, match, profile, running, why}; apply "
     "{symbols, reset}; read {names?} = the profile's named memory now (hex + little-endian value up to 8 "
     "bytes); unload. A profile for another game is an error and is not applied or kept "
     "(allow_profile_mismatch:true overrides, for another pressing of the same program). With a profile loaded, "
     "pcsx2_step_ticks {reads:'profile'} and pcsx2_table {action:'add', spans:'profile'} use its named memory.",
     obj({"action": {"type": "string", "enum": ["load", "show", "check", "apply", "read", "unload"]},
          "path": {"type": "string"}, "apply": {"type": "boolean"}, "symbols": {"type": "boolean"},
          "reset": {"type": "boolean"}, "names": {"type": "array"},
          "allow_profile_mismatch": {"type": "boolean"}})),
    # ---------------------------------------------------------------- run control
    ("pcsx2_run", t_run,
     "Resume and run until a condition, in ONE request (no per-frame round trips): {vsyncs:N} stops exactly at the "
     "Nth vsync boundary; {ticks:N} at the Nth hit of the tick PC (pcsx2_tick); {pc, hits} at the Nth execution of a "
     "PC. Replies with the stop (reason, pc, symbol, vsync, tick, ee_cycle, iop_cycle, exact) and vsyncs/s. "
     "timeout_s (default 300) then halts. async:true returns at once (use pcsx2_run_wait).",
     obj({"until": UNTIL, "timeout_s": {"type": "number"}, "async": {"type": "boolean"},
          "halt_on_timeout": {"type": "boolean"}}, ["until"])),
    ("pcsx2_step_ticks", t_step_ticks,
     "Closed-loop step in ONE request: refuses unless the VM is paused; sets the pad hold (exactly as "
     "pcsx2_pad_set while paused: it reaches the controller at the first vsync start inside the step); runs N "
     "ticks (default 1; or any pcsx2_run 'until'); then, still paused, returns the stop (reason, vsync, tick, "
     "ee_cycle, ...), paused:true, the pad hold and the pad the game reads now, memory reads [[addr,len(,space)],...] "
     "as hex or base64 (reads:'profile' = the loaded profile's named memory; the reply adds read_names), and "
     "optional region hashes (hash:true or [names]). Deterministic under host load.",
     obj({"ticks": {"type": "integer"}, "until": UNTIL,
          "pad": {"type": "object", "description": "{buttons (libpad mask, 1 = pressed), lx, ly, rx, ry (0x7f "
                  "neutral), port} sets the hold; {clear:true} releases it; omit to keep the current hold.",
                  "properties": {"buttons": {"type": "integer"}, "lx": {"type": "integer"}, "ly": {"type": "integer"},
                                 "rx": {"type": "integer"}, "ry": {"type": "integer"}, "port": {"type": "integer"},
                                 "clear": {"type": "boolean"}}},
          "reads": {"description": "[[addr, len], [addr, len, 'iop'], {addr, len, space}] (1 MiB in all), or "
                    "the string 'profile'"},
          "read_format": {"type": "string", "enum": ["hex", "base64"]},
          "hash": {"description": "true = the default regions, or a list of region names (hash_regions)"},
          "timeout_s": {"type": "number"}, "halt_on_timeout": {"type": "boolean"}})),
    ("pcsx2_run_wait", t_run_wait, "Wait for an async run's stop.",
     obj({"run_seq": {"type": "integer"}, "timeout_s": {"type": "number"}})),
    ("pcsx2_halt", t_halt, "Pause at the next vsync boundary (synchronous; returns the stop).", obj({})),
    ("pcsx2_state_info", t_state_info,
     "VM state: paused, pc, iop_pc, 64-bit ee/iop cycles, agent vsync counter, tick, capture status.", obj({})),
    ("pcsx2_tick", t_tick,
     "Set the tick PC: a probe whose hit count stamps every record (use the game's main-loop top, a branch target, "
     "so stops there are exact and unperturbed). pc 0 clears. reset (default true) zeroes the tick counter.",
     obj({"pc": ADDR, "cpu": {"type": "string"}, "reset": {"type": "boolean"}})),
    ("pcsx2_probe", t_probe,
     "Probes on EE/IOP PCs. action add {pc|pcs|names, kind: count|log|stop, path (call trace file, kind log)}: count "
     "and log probes are INLINE (a call in place, no observer effect; 1200 armed = same hash log, same speed); stop "
     "probes halt (compiled as a block start). list {hit_only} = function coverage (hits, first vsync/tick, "
     "code_changed for overlays); remove {id|ids|all}; reset (zero counts).",
     obj({"action": {"type": "string", "enum": ["add", "remove", "list", "reset"]}, "pc": ADDR,
          "pcs": {"type": "array"}, "names": {"type": "array"}, "kind": {"type": "string", "enum": ["count", "log", "stop"]},
          "cpu": {"type": "string"}, "path": {"type": "string"}, "label": {"type": "string"},
          "id": {"type": "integer"}, "ids": {"type": "array"}, "all": {"type": "boolean"},
          "hit_only": {"type": "boolean"}})),
    ("pcsx2_jit_reset", t_jit_reset, "Drop compiled code (ee | iop | all), exactly as a state load does.",
     obj({"cpu": {"type": "string"}})),
    # ---------------------------------------------------------------- states
    ("pcsx2_state", t_state,
     "Save states by PATH (never by slot): save {path, compression zstd1|zstd3|deflate|store, exact (default true)} "
     "is synchronous and replays exactly; load {path, tick?} refuses other save versions (a state saved by "
     "another PCSX2 version loads only in that version); checkpoint_save/restore/list/drop {name} keep states "
     "in memory (~60 ms).",
     obj({"action": {"type": "string", "enum": ["save", "load", "checkpoint_save", "checkpoint_restore",
                                                 "checkpoint_list", "checkpoint_drop"]},
          "path": {"type": "string"}, "name": {"type": "string"}, "compression": {"type": "string"},
          "exact": {"type": "boolean"}, "tick": {"type": "integer"}}, ["action"])),
    # ---------------------------------------------------------------- input
    ("pcsx2_input", t_input,
     "Controller input without round trips. timeline {entries: [[offset, buttons, lx, ly, rx, ry], ...] (step "
     "function; offset 0 = next vsync), port (pad slot, default 0), index vsync|tick, hold_last, end}, or for "
     "several controllers at once {ports: {\"0\": [entries], \"1\": [entries]}} (slots 0 and 1 = the console's "
     "two ports; launch with pads:2); clear; log_on {path} / log_off = the pad state actually applied each vsync: "
     "<path> holds 32-byte records of one port (the format of every version) and <path>.ports every pad slot "
     "(0.6.0); log_info {path} = a log's format, record count, slots and vsync range; replay {path} = install a "
     "recorded log (either format, every recorded slot, its card re-seats) on the paused VM standing at the "
     "recording's start state, then run the vsyncs it names; status {port} (also the pad the game reads now, and "
     "every slot's pad). New input applies at the next vsync; a state saved by this fork restores the pad it was "
     "saved with. Buttons: libpad mask (SELECT 0x1, L3 0x2, R3 "
     "0x4, START 0x8, UP 0x10, RIGHT 0x20, DOWN 0x40, LEFT 0x80, L2 0x100, R2 0x200, L1 0x400, R1 0x800, TRIANGLE "
     "0x1000, CIRCLE 0x2000, CROSS 0x4000, SQUARE 0x8000); sticks 0..255, 0x7f/0x80 neutral.",
     obj({"action": {"type": "string", "enum": ["timeline", "clear", "log_on", "log_off", "log_info", "replay",
                                                 "status"]},
          "entries": {"type": "array"}, "ports": {"description": "{slot: [entries]} or [{port, entries}]"},
          "index": {"type": "string"}, "mode": {"type": "string"},
          "port": {"type": "integer"}, "hold_last": {"type": "boolean"}, "end": {"type": "integer"},
          "path": {"type": "string"}, "reseats": {"type": "boolean"}})),
    ("pcsx2_card", t_card,
     "Memory cards (0.5.0). reseat {port 0 (= the console's slot 1), slot 0, frames 60, at_vsync | after_vsyncs 1}: "
     "pull the card at that vsync start and put it back `frames` vsyncs later, as upstream's force eject does (the "
     "slot answers as empty, then the card returns NOT_READY, so the game's next card check sees a changed card and "
     "re-reads it). Deterministic: scheduled by absolute vsync; the input log marks it (record byte 16 bit 0, port, "
     "slot, frames) so a replay repeats it (frame-store replays do; for an input_log replay call reseat {at_vsync} per "
     "marked record before running). cancel {port, slot}; status = each card's present/out/terminator/eject ticks + "
     "pending and applied re-seats.",
     obj({"action": {"type": "string", "enum": ["reseat", "cancel", "status"]}, "port": {"type": "integer"},
          "slot": {"type": "integer"}, "frames": {"type": "integer"}, "at_vsync": {"type": "integer"},
          "after_vsyncs": {"type": "integer"}})),
    # ---------------------------------------------------------------- frame store
    ("pcsx2_capture", t_capture,
     "Frame store (every frame, compact): start {dir, keyframe_every (60), state_every (= keyframe_every; 0 = none: "
     "no observer effect at all but no restore_frame), contents (true; false = hash-only log), fields (displayed GS "
     "field per frame, software renderer), regions (default|all|[names]), max_frames, max_bytes (8 GiB), "
     "min_free_gb (20)}; then run; stop (finalises run.json with stall/bytes stats); status.",
     obj({"action": {"type": "string", "enum": ["start", "stop", "status"]}, "dir": {"type": "string"},
          "keyframe_every": {"type": "integer"}, "state_every": {"type": "integer"}, "contents": {"type": "boolean"},
          "fields": {"type": "boolean"}, "regions": {}, "max_frames": {"type": "integer"},
          "max_bytes": {"type": "integer"}, "min_free_gb": {"type": "number"}, "codec": {"type": "string"},
          "hash_threads": {"type": "integer"}})),
    ("pcsx2_restore_frame", t_restore_frame,
     "Rewind to frame F of a store: loads the nearest state keyframe <= F, replays the recorded inputs, verifies "
     "every replayed frame's hashes against the store. Replies verified true/false (+ first mismatch frame and "
     "regions). The VM ends paused at frame F's vsync boundary.",
     obj({"dir": {"type": "string"}, "frame": {"type": "integer"}, "verify": {"type": "boolean"},
          "timeout_s": {"type": "number"}}, ["dir", "frame"])),
    ("pcsx2_store", t_store,
     "Offline queries on a frame store (no emulator needed; store = dir relative to the instance root or "
     "absolute): info; frame {frame}; read {frame, region+offset | space+addr, len}; diff {frame_a, frame_b, "
     "region, bytes}; history {region+offset | space+addr, size, start, end}; first_where {addr|region+offset, size, "
     "op (== != < <= > >= &), value, signed}; field_png {frame}; inputs; verify {frames}; diverge {other, align "
     "frame|vsync|tick}: first differing frame, then regions, pages, bytes.",
     obj({"action": {"type": "string"}, "store": {"type": "string"}, "frame": {"type": "integer"},
          "frame_a": {"type": "integer"}, "frame_b": {"type": "integer"}, "region": {"type": "string"},
          "space": {"type": "string"}, "addr": {}, "offset": {}, "len": {"type": "integer"},
          "size": {"type": "integer"}, "start": {"type": "integer"}, "end": {"type": "integer"},
          "op": {"type": "string"}, "value": {}, "signed": {"type": "boolean"}, "other": {"type": "string"},
          "align": {"type": "string"}, "bytes": {"type": "boolean"}, "out": {"type": "string"},
          "frames": {"type": "array"}}, ["store"])),
    # ---------------------------------------------------------------- watch tables / memwatch
    ("pcsx2_table", t_table,
     "Watch tables: memory sampled inside the emulator into fixed-size rows (numpy-mappable). add {name, path, "
     "trigger vsync|tick|{pc}, every, spans:[{name, src ee|iop|spu2|regs_ee|regs_iop, addr, len}] or 'profile' "
     "(the loaded profile's named memory)}; remove {name}; "
     "list; read {path, start, max}; columns {path, out} = one file per column (columnar) + columns.json.",
     obj({"action": {"type": "string", "enum": ["add", "remove", "list", "read", "columns"]}, "name": {"type": "string"},
          "path": {"type": "string"}, "trigger": {}, "every": {"type": "integer"}, "spans": {},
          "start": {"type": "integer"}, "max": {"type": "integer"}, "all": {"type": "boolean"}})),
    ("pcsx2_memwatch", t_memwatch,
     "Logging watchpoints (EE): who writes/reads a range, with writer PC, RA, address, size, old/new value, "
     "vsync/tick/cycle, without halting (stop:true halts). add {start, end|len, access w|r|rw, onchange, stop, "
     "path}; log {since, max} (symbolised PCs); list; remove {id|all}. Max 16; while any is armed, memory "
     "instructions compile as single blocks (slower, and event timing may change).",
     obj({"action": {"type": "string", "enum": ["add", "remove", "list", "log"]}, "start": ADDR, "end": ADDR,
          "len": {"type": "integer"}, "access": {"type": "string"}, "stop": {"type": "boolean"},
          "onchange": {"type": "boolean"}, "path": {"type": "string"}, "since": {"type": "integer"},
          "max": {"type": "integer"}, "id": {"type": "integer"}, "all": {"type": "boolean"}})),
    # ---------------------------------------------------------------- taps
    ("pcsx2_audio", t_audio,
     "Emulated-time audio: start {path .wav} (sample 0 = next vsync; 48 kHz s16 stereo exactly as the SPU2 mixed "
     "it; <path>.marks = sample index at every vsync), stop, status, analyze {path, per_vsync (true), out?, start?, "
     "max?} (agents cannot listen): replies with a summary (peak, silent vsyncs, first/last/loudest vsync with "
     "sound, onsets) and writes one CSV row per vsync (vsync, tick, start sample, samples, rms_l, rms_r, peak) "
     "to out (default <path>.vsync.csv); max N (up to 200) also returns rows start..start+N inline. Paths: "
     "relative to the instance root, or absolute.",
     obj({"action": {"type": "string", "enum": ["start", "stop", "status", "analyze"]}, "path": {"type": "string"},
          "per_vsync": {"type": "boolean"}, "out": {"type": "string"}, "start": {"type": "integer"},
          "max": {"type": "integer"}})),
    ("pcsx2_gs", t_gs,
     "GS reads (in order with the EE's GS traffic): field {path, format png|rgba} = the displayed CRTC circuit "
     "from GS local memory (software renderer for rendered pixels) + PMODE/SMODE/DISPFB/DISPLAY registers; vram "
     "{path} = all 4 MiB of GS local memory; dump {path, frames} = a GS dump (.gs.zst: initial GS state + every "
     "GIF transfer and vsync of the next N frames; replay headless with this fork's pcsx2-gsrunner).",
     obj({"action": {"type": "string", "enum": ["field", "vram", "dump"]}, "path": {"type": "string"},
          "format": {"type": "string"}, "circuit": {"type": "integer"}, "frames": {"type": "integer"}})),
    ("pcsx2_display", t_display, "present:false/true: skip/do copying frames to the hidden window (no effect on "
     "emulation; off removes the display-refresh cap).", obj({"present": {"type": "boolean"}})),
    # ---------------------------------------------------------------- memory / hashes / symbols
    ("pcsx2_mem", t_mem,
     "Memory without side effects (backing arrays, no MMIO handlers): read {space ee|iop|spu2|gs, addr, len, path?} "
     "(inline hex up to 4 KiB, else path); write {space, addr, hex} (logged as an external mutation); search "
     "{space, start, end, pattern hex|value+size, mask, align, max}; hash {space, addr, len, page}; regions.",
     obj({"action": {"type": "string", "enum": ["read", "write", "search", "hash", "regions"]},
          "space": {"type": "string"}, "addr": ADDR, "len": {}, "path": {"type": "string"}, "hex": {"type": "string"},
          "start": ADDR, "end": ADDR, "pattern": {"type": "string"}, "mask": {"type": "string"}, "value": {},
          "size": {"type": "integer"}, "align": {"type": "integer"}, "max": {"type": "integer"},
          "page": {"type": "integer"}})),
    ("pcsx2_hash_regions", t_hash_regions,
     "XXH3 hashes of the machine regions now (root + per region; pages:true adds page vectors). Equal roots = "
     "equal machine state.", obj({"regions": {"type": "array"}, "pages": {"type": "boolean"}})),
    ("pcsx2_symbols", t_symbols,
     "Symbols (names + addresses only): build {sources:[paths], tag (main), out?, load (true)} merges the "
     "project's own symbol lists (.sym, .csv with address+name columns, or 'name = 0xADDR;' lists; lowest "
     "priority first) into one nocash .sym file and loads it into the current instance (without an instance "
     "the file is written and the reply's note says it was not loaded; each source reports count and skipped "
     "lines, and a warning names sources that gave no symbol); load {path, tag, base, cpu, when {addr, value, "
     "size}} (conditional sets for code loaded at run time); unload {tag}; list; resolve {name|addr}. A profile's "
     "symbols list is loaded by pcsx2_profile.",
     obj({"action": {"type": "string"}, "sources": {"type": "array"}, "out": {"type": "string"},
          "load": {"type": "boolean"}, "path": {"type": "string"}, "tag": {"type": "string"}, "base": {},
          "cpu": {"type": "string"}, "when": {"type": "object"}, "name": {"type": "string"}, "addr": {}})),
    ("pcsx2_raw", t_raw, "Send any DebugServer command (v1 or v2) with params; replies are truncated at 8 KiB.",
     obj({"cmd": {"type": "string"}, "params": {"type": "object"}}, ["cmd"])),
    # ---------------------------------------------------------------- v1 (legacy names)
    ("pcsx2_status", v1("status", []), "v1 status: alive, paused, pc, cycles (low 32 bits of the EE cycle counter).", obj({})),
    ("pcsx2_read_memory", v1("read_memory", ["address", "length", "cpu"]),
     "v1 byte-wise read through the debug interface (max 65536; prefer pcsx2_mem).",
     obj({"address": ADDR, "length": {"type": "integer"}, "cpu": {"type": "string"}}, ["address"])),
    ("pcsx2_write_memory", v1("write_memory", ["address", "data", "cpu"]), "v1 write (hex data) on the CPU thread.",
     obj({"address": ADDR, "data": {"type": "string"}, "cpu": {"type": "string"}}, ["address", "data"])),
    ("pcsx2_read_string", v1("read_string", ["address", "max_length", "cpu"]), "v1 NUL-terminated string read.",
     obj({"address": ADDR, "max_length": {"type": "integer"}}, ["address"])),
    ("pcsx2_read_registers", v1("read_registers", ["category", "cpu"]), "v1 registers (category -1 = all).",
     obj({"category": {"type": "integer"}, "cpu": {"type": "string"}})),
    ("pcsx2_write_register", v1("write_register", ["category", "index", "value", "cpu"]),
     "v1 register write (value: hex STRING up to 32 digits).",
     obj({"category": {"type": "integer"}, "index": {"type": "integer"}, "value": {"type": "string"}}, ["category", "index", "value"])),
    ("pcsx2_set_pc", v1("set_pc", ["value", "cpu"]), "v1 set PC (VM paused).", obj({"value": ADDR}, ["value"])),
    ("pcsx2_disassemble", v1("disassemble", ["address", "count", "simplify", "cpu"]),
     "v1 disassembly for interactive debugging only. The output is the game's own code: do not paste it into "
     "any repository, document or commit that must stay free of copyrighted game code.", obj({"address": ADDR, "count": {"type": "integer"}}, ["address"])),
    ("pcsx2_evaluate", v1("evaluate", ["expression", "cpu"]), "v1 expression (registers, loaded symbols).",
     obj({"expression": {"type": "string"}}, ["expression"])),
    ("pcsx2_set_breakpoint", v1("set_breakpoint", ["address", "temporary", "enabled", "condition", "description", "cpu"]),
     "v1 halting breakpoint (prefer pcsx2_run {until:{pc}} or stop probes).",
     obj({"address": ADDR, "condition": {"type": "string"}, "temporary": {"type": "boolean"}}, ["address"])),
    ("pcsx2_remove_breakpoint", v1("remove_breakpoint", ["address", "cpu"]), "v1 remove breakpoint.",
     obj({"address": ADDR}, ["address"])),
    ("pcsx2_list_breakpoints", v1("list_breakpoints", ["cpu"]), "v1 list breakpoints.", obj({})),
    ("pcsx2_clear_all_breakpoints", v1("clear_breakpoints", []), "v1 clear ALL breakpoints and memchecks.", obj({})),
    ("pcsx2_set_watchpoint", v1("set_memcheck", ["address", "end", "type", "action", "condition", "description", "cpu"]),
     "v1 memcheck (type read|write|readwrite|onchange, action break|log|both); prefer pcsx2_memwatch.",
     obj({"address": ADDR, "end": ADDR, "type": {"type": "string"}, "action": {"type": "string"}}, ["address"])),
    ("pcsx2_remove_watchpoint", v1("remove_memcheck", ["address", "end", "cpu"]), "v1 remove memcheck.",
     obj({"address": ADDR, "end": ADDR}, ["address"])),
    ("pcsx2_list_watchpoints", v1("list_memchecks", ["cpu"]), "v1 list memchecks (hits monotonic).", obj({})),
    ("pcsx2_pause", v1("pause", []), "v1 pause (lands at the next vsync).", obj({})),
    ("pcsx2_continue", v1("resume", []), "v1 resume.", obj({})),
    ("pcsx2_step", v1("step", ["cpu"]), "v1 single step (temporary breakpoint at pc+4, not branch-aware).", obj({})),
    ("pcsx2_step_over", v1("step_over", ["cpu"]), "v1 step over a call.", obj({})),
    ("pcsx2_get_threads", v1("get_threads", ["cpu"]), "v1 EE/IOP kernel threads.", obj({})),
    ("pcsx2_get_modules", v1("get_modules", ["cpu"]), "v1 IOP modules (cpu iop).", obj({})),
    ("pcsx2_get_backtrace", v1("get_backtrace", ["max_frames", "cpu"]), "v1 stack walk.",
     obj({"max_frames": {"type": "integer"}})),
    ("pcsx2_pad_set", v1("pad_set", ["buttons", "lx", "ly", "rx", "ry", "port", "clear"]),
     "v1 hold pad state every vsync until clear (ignored while an input timeline runs).",
     obj({"buttons": {"type": "integer"}, "lx": {"type": "integer"}, "ly": {"type": "integer"},
          "rx": {"type": "integer"}, "ry": {"type": "integer"}, "clear": {"type": "boolean"}})),
    ("pcsx2_pad_press", v1("pad_press", ["buttons", "frames", "lx", "ly", "rx", "ry", "port"]),
     "v1 press buttons for N vsyncs.", obj({"buttons": {"type": "integer"}, "frames": {"type": "integer"}})),
    ("pcsx2_watch_change", v1("watch_change", ["address", "size", "interval_ms", "description", "cpu"]),
     "v1 host-polled change watch (pauses near the change; prefer pcsx2_memwatch).",
     obj({"address": ADDR, "size": {"type": "integer"}}, ["address"])),
    ("pcsx2_watch_list", v1("watch_list", []), "v1 list polled watches.", obj({})),
    ("pcsx2_watch_clear", v1("watch_clear", ["id"]), "v1 clear polled watches.", obj({"id": {"type": "integer"}})),
]
TOOL_MAP = {name: (fn, desc, schema) for name, fn, desc, schema in TOOLS}

RESOURCE_FILES = {
    "overview": "../README.md",  # agent/README.md: what the fork adds, quick start, the docs map
    "agent-guide": "AGENT_GUIDE.md", "setup": "SETUP.md", "profiles": "PROFILES.md", "mcp-tools": "MCP_TOOLS.md",
    "api": "API.md", "protocol-v1": "PROTOCOL_V1.md", "recipes": "RECIPES.md", "determinism": "DETERMINISM.md",
    "formats": "FORMATS.md", "safety": "SAFETY.md", "performance": "PERFORMANCE.md",
    "troubleshooting": "TROUBLESHOOTING.md", "build": "BUILD.md", "upstream-sync": "UPSTREAM_SYNC.md",
    "implementation": "IMPLEMENTATION.md", "tests": "TESTS.md", "roadmap": "ROADMAP.md", "changelog": "CHANGELOG.md",
}

# ---------------------------------------------------------------- JSON-RPC


def reply(id_, result=None, error=None):
    msg = {"jsonrpc": "2.0", "id": id_}
    if error is not None:
        msg["error"] = error
    else:
        msg["result"] = result
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def handle(msg: dict):
    method = msg.get("method")
    id_ = msg.get("id")
    params = msg.get("params") or {}
    if method == "initialize":
        want = params.get("protocolVersion")
        ver = want if want in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
        return reply(id_, {"protocolVersion": ver,
                           "capabilities": {"tools": {"listChanged": False}, "resources": {"listChanged": False}},
                           "serverInfo": {"name": "pcsx2-agentdebug", "version": __version__},
                           "instructions": INSTRUCTIONS})
    if method in ("notifications/initialized", "notifications/cancelled"):
        return None
    if method == "ping":
        return reply(id_, {})
    if method == "tools/list":
        return reply(id_, {"tools": [{"name": n, "description": d, "inputSchema": s} for n, _, d, s in TOOLS]})
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if name not in TOOL_MAP:
            return reply(id_, error={"code": -32602, "message": f"unknown tool {name}"})
        fn = TOOL_MAP[name][0]
        try:
            with BRIDGE.lock:
                res = fn(args)
            text = json.dumps(res, indent=1, default=str)
            if len(text) > INLINE_LIMIT * 4:
                text = text[:INLINE_LIMIT * 4] + "\n... (truncated)"
            return reply(id_, {"content": [{"type": "text", "text": text}], "isError": False})
        except AgentDebugError as e:
            return reply(id_, {"content": [{"type": "text", "text": json.dumps(e.reply)}], "isError": True})
        except (EmulatorBusy, EmulatorGone) as e:
            # Busy or gone, never a bare "timed out": what the emulator is doing
            # or what became of it, and the calls that come next.
            info = dict(e.info)
            if isinstance(e, EmulatorGone):
                with BRIDGE.lock:
                    info["bridge"] = BRIDGE.forget_dead()
            text = json.dumps(info, indent=1, default=str)
            if len(text) > INLINE_LIMIT:
                info.get("process", {}).pop("log_tail", None)
                text = json.dumps(info, indent=1, default=str)
            return reply(id_, {"content": [{"type": "text", "text": text}], "isError": True})
        except Exception as e:  # noqa: BLE001
            return reply(id_, {"content": [{"type": "text", "text": f"{type(e).__name__}: {e}"}], "isError": True})
    if method == "resources/list":
        res = []
        for key, fn in RESOURCE_FILES.items():
            if (DOCS / fn).exists():
                res.append({"uri": f"pcsx2://docs/{key}", "name": Path(fn).name, "mimeType": "text/markdown",
                            "description": f"PCSX2 agent-debug fork: {key}"})
        return reply(id_, {"resources": res})
    if method == "resources/read":
        uri = params.get("uri", "")
        key = uri.rsplit("/", 1)[-1]
        fn = RESOURCE_FILES.get(key)
        if not fn or not (DOCS / fn).exists():
            return reply(id_, error={"code": -32002, "message": f"no resource {uri}"})
        return reply(id_, {"contents": [{"uri": uri, "mimeType": "text/markdown", "text": (DOCS / fn).read_text()}]})
    if method == "prompts/list":
        return reply(id_, {"prompts": []})
    if id_ is not None:
        return reply(id_, error={"code": -32601, "message": f"method not found: {method}"})
    return None


def dump_tools_md() -> str:
    out = ["# MCP tools (generated)", "",
           "Generated from the bridge's tool table by "
           "`python3 agent/mcp-server/pcsx2_agent_mcp.py --dump-tools-md`; do not edit by hand.",
           "Every tool also takes `instance` (default: the current instance). Commands: [API.md](API.md).", ""]
    for name, _, desc, schema in TOOLS:
        props = [k for k in schema.get("properties", {}) if k != "instance"]
        req = schema.get("required", [])
        out.append(f"## `{name}`")
        out.append("")
        out.append(desc)
        out.append("")
        if props:
            out.append("Parameters: " + ", ".join(f"`{k}`" + (" (required)" if k in req else "") for k in props))
            out.append("")
    return "\n".join(out) + "\n"


def heartbeat_loop():
    """Keeps launched instances' leases alive while the bridge runs (own short
    connections, so it never interleaves with a tool call). If the bridge dies,
    the emulators exit by themselves after their lease."""
    while True:
        time.sleep(60)
        sess = BRIDGE.session
        if not sess:
            continue
        for inst in list(sess.instances.values()):
            try:
                Client(inst.port, timeout=5).call("heartbeat")
            except Exception:  # noqa: BLE001
                pass


def main():
    if "--dump-tools-md" in sys.argv:
        sys.stdout.write(dump_tools_md())
        return
    threading.Thread(target=heartbeat_loop, daemon=True).start()
    atexit.register(BRIDGE.close_all)
    signal.signal(signal.SIGTERM, lambda *a: (BRIDGE.close_all(), os._exit(0)))
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            reply(None, error={"code": -32700, "message": "parse error"})
            continue
        try:
            handle(msg)
        except Exception as e:  # noqa: BLE001
            if msg.get("id") is not None:
                reply(msg.get("id"), error={"code": -32603, "message": f"{e}\n{traceback.format_exc()}"})
    BRIDGE.close_all()


if __name__ == "__main__":
    main()
