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

from pcsx2dbg import __version__, discover as profile_discover, inputs as input_logs, pxfs, recording, states, symbols  # noqa: E402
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
PCSX2 agent debugger: a PCSX2 fork with a DebugServer inside the emulator, for driving any PS2 game
deterministically (exact stepping, per-tick tables, probes, frame stores, GS and audio taps, exact replays).
No game is built in: the human supplies a BIOS folder (PCSX2_AGENT_BIOS_DIR), a disc image and a per-game
PROFILE (JSON: the tick PC = main-loop top, named memory, symbols; pcsx2_help {topic:"profiles"}). A new game
has none: run it to a menu or to gameplay, then pcsx2_profile {action:"discover"} proposes a draft with evidence.
Instances: every tool acts on an instance (parameter `instance`; default: the current one) unless its
description says otherwise, so call pcsx2_launch or pcsx2_attach first.
Rules: start emulators only with pcsx2_launch (hidden, scratch data, run lock, lease); one emulator user at a
time (if the run lock is held, wait; never remove it); stop only what you started; pcsx2_shutdown when done;
never touch the human's own emulator data, save slots or memory cards; never delete recordings.
Files: the emulator writes only under the instance root (in the launch reply); give paths relative to it. The
root stays after shutdown and no tool deletes it; it lies in a temp folder unless `keep` / PCSX2_AGENT_KEEP
names a durable one. Big data never comes back inline: tools return paths and short summaries.
Errors: {error:"busy"} = the emulator is alive but has not answered yet (`next` says how to wait or
interrupt); {error:"gone"} = it ended (cause and last log lines included): launch again.
First calls: pcsx2_launch {iso|bios_only, profile?} -> pcsx2_run {until:{ticks:N}} (without a profile:
pcsx2_tick {pc} first) -> pcsx2_step_ticks, or pcsx2_capture {action:"start", dir} -> pcsx2_run ->
pcsx2_capture {action:"stop"} -> pcsx2_store -> pcsx2_shutdown.
Exactness: vsync stops and stops at a stop probe are exact; count/log probes have no observer effect, and
since 0.8.0 neither has an armed tick PC or stop probe at a branch target (recordings made before 0.8.0 with
the tick armed replay with split_probe_blocks; replay and restore_frame select it); states saved by this fork replay exactly, and a restore followed by a script equals the same script
run straight, tick for tick. Load a game state into an instance that booted with it (statefile) or that
already runs the game.
Docs: pcsx2_help {topic}, or resources pcsx2://docs/<topic>: overview (start here), agent-guide, recipes,
profiles, troubleshooting, safety, setup, api, mcp-tools, formats, determinism, performance, build.
"""

# ---------------------------------------------------------------- state


class Bridge:
    def __init__(self):
        self.session: Session | None = None
        self.attached: dict[str, Client] = {}
        self.attached_roots: dict[str, Path | None] = {}
        self.current: str | None = None
        self.profile: Profile | None = None
        self.recorders: dict[str, "recording.Recorder"] = {}   # instance name -> the boot-rooted recording in progress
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
                  "bios_only", "upstream_blocks", "split_probe_blocks", "port", "pine_slot", "audio_backend", "visible",
                  "allow_incompatible_engine"):
            if k in args:
                setattr(cfg, k, args[k])
        for k in ("iso", "elf", "statefile", "app", "bios_dir", "ini"):
            if args.get(k):
                setattr(cfg, k, Path(args[k]))
        if not cfg.bios_only and not cfg.iso:
            raise LaunchError("give iso (a disc image) or bios_only:true")
        boot_rec = bool(args.get("boot_recording"))
        if boot_rec:
            # Paused at power-on with a fixed clock: where a boot-rooted recording starts.
            cfg = recording.boot_config(cfg)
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
        if boot_rec:
            out["boot_recording"] = ("paused at power-on (vsync 0); next: pcsx2_capture {action:'record_start', dir} "
                                     "(it applies the profile), then drive, then record_stop")
            if prof is not None:
                self.profile = prof
            return out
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
    vers = compatibility(h.get("server_version"))
    if not vers["compatible"] and not a.get("allow_incompatible_engine"):
        c.close()
        raise LaunchError(f"not attached: this bridge cannot drive the emulator on port {a['port']}: {vers['note']} "
                          "(allow_incompatible_engine:true attaches anyway)")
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
    kw = _pick(a, "ticks", "until", "pad", "pads", "reads", "read_format", "hash", "halt_on_timeout")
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
    if act == "discover":
        name, c = BRIDGE.client(a.get("instance"))
        root = BRIDGE.root(name)
        if root is None:
            raise ValueError("discover writes its draft and evidence under the instance root, and this instance "
                             "reports none: launch the game with pcsx2_launch")
        kw = {k: v for k, v in _pick(a, "states", "verify_ticks", "buttons", "hold_ticks", "release_ticks",
                                     "settle_ticks", "counter_ticks", "skip", "wide", "restore").items() if v is not None}
        if a.get("port") is not None:
            kw["port"] = int(a["port"])
        return profile_discover.discover(c, root, out=str(a.get("out") or "discover"), **kw)
    if act == "verify":
        # The loaded profile against the running game, by experiment (PROFILES.md "profile verify").
        prof = _profile()
        name, c = BRIDGE.client(a.get("instance"))
        root = BRIDGE.root(name)
        if root is None:
            raise ValueError("verify writes verify.json under the instance root, and this instance reports none: "
                             "launch the game with pcsx2_launch")
        prof.require_game(c.call("hello"), allow)
        kw = {k: v for k, v in _pick(a, "buttons", "hold_ticks", "release_ticks", "settle_ticks", "restore").items()
              if v is not None}
        if a.get("verify_ticks") is not None:
            kw["ticks"] = int(a["verify_ticks"])
        r = profile_discover.verify_profile(c, root, prof, out=str(a.get("out") or "verify"), **kw)
        for f in r["fields"].values():        # the per-word histories stay in verify.json
            f.pop("words", None)
        return r
    raise ValueError("action: load | show | check | apply | read | unload | discover | verify")


def t_run_wait(a):
    t = float(a.get("timeout_s", 60))
    return _call(a, "run_wait", run_seq=a.get("run_seq", 0), timeout_s=t, _timeout=t + REPLY_SLACK_S)


def t_halt(a):
    return _call(a, "halt")


def t_state_info(a):
    r = _call(a, "state")
    if a.get("activity") and isinstance(r, dict):
        r["activity"] = _call(a, "activity")
    return r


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
    if act == "info":
        # The file's save-state version and game, read without loading it; with
        # an instance, also whether this build can load it and runs that game.
        info = states.state_info(BRIDGE.local_path(a))
        info["entries"] = len(info["entries"])
        try:
            name, c = BRIDGE.client(a.get("instance"))
        except LaunchError:
            info["loads_here"] = None
            info["why"] = "no instance runs: compare save_version with emulator.save_version of a launch reply"
        else:
            hello = c.call("hello")
            info.update(states.loads_in(info, hello))
            sg = states.same_game(info, hello)
            info.update(same_game=sg["same_game"], running=sg["running"])
            if sg["why"]:
                info["same_game_why"] = sg["why"]
        return info
    if act not in m:
        raise ValueError("action: info | " + " | ".join(m))
    if "slot" in a:
        raise ValueError("slot-based saves are refused (they would touch the user's save slots); use path")
    if act == "load" and a.get("path") and not a.get("allow_other_game"):
        # A state of another game loads without complaint and leaves that game's
        # memory under this disc: read the file's game first and refuse.
        try:
            f = BRIDGE.local_path(a)
            info = states.state_info(f) if f.is_file() else None
        except (ValueError, states.StateFileError):
            info = None             # the engine's own message is the better one
        if info:
            sg = states.same_game(info, BRIDGE.client(a.get("instance"))[1].call("hello"))
            if sg["same_game"] is False:
                raise ValueError(f"not loaded: {sg['why']}; or pass allow_other_game:true")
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
        out = input_logs.replay(c, log, reseats=a.get("reseats", True), timing=a.get("timing", "recording"))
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
    if act.startswith("record") or act == "regenerate":
        return _recording(a, act)
    raise ValueError("action: start | stop | status | record_start | record_state | record_take | record_stop | "
                     "record_info | record_compare | regenerate")


def _recording(a: dict, act: str):
    """Boot-rooted recordings (pcsx2dbg.recording; FORMATS.md section 9)."""
    if act == "record_info":
        return _small(recording.Recording(BRIDGE.local_path(a, "recording")).summary())
    if act == "record_compare":
        return _small(recording.compare(BRIDGE.local_path(a, "recording"), BRIDGE.local_path(a, "other"),
                                        a.get("alignment", "vsync")))
    if act == "regenerate":
        # Launches its own instance (paused at power-on) on `app`, in this bridge's session.
        if BRIDGE.session is None:
            BRIDGE.session = Session(scratch_base=Path(a.get("scratch") or DEFAULT_SCRATCH),
                                     lock=Path(a["lock"]) if a.get("lock") else DEFAULT_LOCK, label="pcsx2_agent_mcp")
            BRIDGE.session.open()
        src = Path(os.path.expanduser(str(a.get("recording") or "")))
        out = Path(os.path.expanduser(str(a.get("out") or "")))
        if not src.is_absolute() or not out.is_absolute():
            raise ValueError("recording and out: absolute paths (out: a new folder for the regenerated recording "
                             "and its report)")
        try:
            rep = recording.regenerate(src, out, app=a.get("app"), session=BRIDGE.session,
                                       alignment=a.get("alignment", "vsync"), bios_dir=a.get("bios_dir"),
                                       iso=a.get("iso"), elf=a.get("elf"), strict=bool(a.get("strict")),
                                       page_hashes=bool(a.get("page_hashes")), timing_model=a.get("timing_model"),
                                       name=a.get("name") or "regen")
        finally:
            if BRIDGE.session is not None and not BRIDGE.session.instances:
                BRIDGE.session.close()
                BRIDGE.session = None
        return {"ok": True, "verdict": rep["verdict"], "meaning": rep["meaning"], "alignment": rep["alignment"],
                "warnings": rep["warnings"], "states": len(rep["states"]), "seconds": rep["seconds"],
                "report": str(out / "regeneration.json"), "summary": str(out / "REPORT.txt"),
                "regenerated": rep["regenerated"], "text": recording.report_text(rep)[:INLINE_LIMIT]}
    name, c = BRIDGE.client(a.get("instance"))
    if act == "record_start":
        if name in BRIDGE.recorders:
            raise ValueError(f"instance {name} is already recording into {BRIDGE.recorders[name].dest}")
        inst = BRIDGE.session.instances.get(name) if BRIDGE.session else None
        rec = recording.Recorder.begin((c, BRIDGE.root(name)), a.get("dir") or "recording",
                                       cfg=inst.cfg if inst is not None else None, profile=BRIDGE.profile,
                                       words=a.get("words"), page_hashes=bool(a.get("page_hashes")))
        BRIDGE.recorders[name] = rec
        return {"ok": True, "recording": str(rec.dest), "take": rec.take["name"], "tick_pc": rec.m.get("profile"),
                "timing_model": rec.m["engine"]["timing_model"],
                "next": "drive with pcsx2_input / pcsx2_run / pcsx2_step_ticks; record_state {name} saves an "
                        "accelerator at a tick stop or a vsync boundary; record_take starts the next take; record_stop"}
    rec = BRIDGE.recorders.get(name)
    if rec is None:
        raise ValueError(f"instance {name} records nothing: pcsx2_launch {{boot_recording:true}}, then record_start")
    if act == "record_state":
        return {"ok": True, "state": rec.state(a.get("name") or f"s{len(rec.take['states'])}")}
    if act == "record_take":
        return {"ok": True, "take": rec.next_take(a.get("name"))}
    if act == "record_stop":
        path = rec.finish(end_state=a.get("end_state", True))
        del BRIDGE.recorders[name]
        return _small({"ok": True, **recording.Recording(path).summary()})
    raise ValueError("action: record_start | record_state | record_take | record_stop | record_info | "
                     "record_compare | regenerate")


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
    return _call(a, "jit_reset", **_pick(a, "cpu", "probe_blocks"))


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
    # A machine that has run for weeks holds hundreds of ended sessions: live ones in full, the
    # newest `limit` (default 10) ended ones that still fit one reply, a count of the rest;
    # all:true lists everything (and may be cut by the size cap).
    if not a.get("all"):
        limit = max(0, int(a["limit"])) if a.get("limit") is not None else 10
        d["unowned_folders_omitted"] = max(0, len(d["unowned_folders"]) - limit)
        d["unowned_folders"] = d["unowned_folders"][len(d["unowned_folders"]) - min(limit, len(d["unowned_folders"])):]
        ended = [s["session_id"] for s in d["sessions"] if s.get("ended")]
        keep = min(limit, len(ended))
        full = d["sessions"]
        while True:
            drop = set(ended[:len(ended) - keep])
            d["sessions"] = [s for s in full if s["session_id"] not in drop]
            d["ended_omitted"] = len(drop)
            if not drop:
                break
            d["hint"] = (f"{len(drop)} older ended sessions omitted; pcsx2_sessions {{all:true}} lists every one, "
                         "{limit:N} the newest N ended")
            if keep == 0 or len(json.dumps(d, default=str)) <= INLINE_LIMIT - 400:
                break
            keep -= 1
        if not d["ended_omitted"]:
            del d["ended_omitted"]
        if not d["unowned_folders_omitted"]:
            del d["unowned_folders_omitted"]
    if BRIDGE.session:
        d["this_bridge_session"] = BRIDGE.session.id
    return d if a.get("all") else _small(d)  # all:true was asked for: not cut by the size cap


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
# Every description says what the tool does, what comes back, what it needs and
# what usually follows.  The list is always in an agent's context: keep it short
# (test_offline.py bounds its size), say shared facts once in INSTRUCTIONS, and
# regenerate docs/MCP_TOOLS.md after a change (--dump-tools-md).

INST = {"instance": {"type": "string"}}     # the instance to act on; default: the current one
ADDR = {"description": "number, '0x..' or symbol name"}
B, I, N, S = {"type": "boolean"}, {"type": "integer"}, {"type": "number"}, {"type": "string"}
ARR = {"type": "array"}


def obj(props: dict, required: list | None = None, instance: bool = True) -> dict:
    p = dict(INST) if instance else {}
    p.update(props)
    return {"type": "object", "properties": p, **({"required": required} if required else {})}


def enum(*values: str) -> dict:
    return {"type": "string", "enum": list(values)}


def d(text: str, **schema) -> dict:
    return {**schema, "description": text}


UNTIL = d("{vsyncs:N} | {ticks:N} | {pc:ADDR, hits:N, cpu?:'ee'|'iop'}", type="object")
NEEDS = " Needs an instance."

TOOLS = [
    # ---------------------------------------------------------------- instances
    ("pcsx2_launch", t_launch,
     "Start a hidden emulator on fresh scratch data and make it the current instance. Boots iso (the human's own "
     "disc image) or the BIOS (bios_only). profile: its tick PC and symbols are applied once the VM runs; a profile "
     "for another game fails the launch. statefile: start from a .p2s made by this build. Takes the run lock (the "
     "error 'run lock held' means another agent runs emulators: wait, never remove it); the emulator exits by "
     "itself after lease_s without a request. Returns instance {port, pid, root, log}, emulator {pcsx2_version, "
     "save_version}, game {serial, crc, title} and versions. root is the only folder the emulator writes to: give "
     "file paths relative to it; no tool deletes it. Next: pcsx2_run.",
     obj({"name": S, "iso": S, "bios_only": B, "statefile": S, "elf": S,
          "profile": d("per-game profile JSON (default PCSX2_AGENT_PROFILE)", **S),
          "allow_profile_mismatch": B, "allow_incompatible_engine": B,
          "bios_dir": d("the human's BIOS folder (default PCSX2_AGENT_BIOS_DIR; one of the two is required)", **S),
          "ini": d("base PCSX2.ini (default: a minimal one)", **S),
          "app": d("emulator .app or executable (default: this checkout's build)", **S),
          "visible": d("show the window: only when the human asked", **B),
          "renderer": d("13 software (default: pictures are readable), 11 null, 14 vulkan, 12 opengl, 17 metal", **I),
          "unlimited": d("no frame limiter (default true)", **B),
          "present": B, "mtvu": B,
          "pads": d("1 or 2 controllers", **I),
          "upstream_blocks": d("A/B tests only", **B),
          "boot_recording": d("paused at power-on, fixed clock: for pcsx2_capture record_start", type="boolean"),
          "split_probe_blocks": d("the 0.4.0-0.7.x timing (an armed tick PC splits its block): to replay "
                                  "recordings made then", **B),
          "rtc": d("fixed clock 'YYYY-MM-DD HH:MM:SS' (default 2026-01-01 00:00:00)", **S),
          "lease_s": d("default 900", **I), "fastboot": B, "clone_iso": B,
          "scratch": d("scratch base (default PCSX2_AGENT_SCRATCH; macOS: outside ~/Documents)", **S),
          "keep": d("keep root: instance roots live in <keep>/<session>/<instance> (default PCSX2_AGENT_KEEP, else "
                    "<scratch>/keep, which is a temp folder: name a durable one for recordings that must last)", **S),
          "lock": d("run lock directory (default PCSX2_AGENT_LOCK)", **S),
          "wait_vm": B}, instance=False)),
    ("pcsx2_attach", t_attach,
     "Use an emulator that already runs (one the human started, say) by its DebugServer port; it becomes the current "
     "instance. Never shut down by this bridge. An engine this bridge cannot drive (another major version, or too "
     "old) is refused. Returns its hello (versions, game). Next: pcsx2_state_info.",
     obj({"port": I, "name": S, "allow_incompatible_engine": B}, ["port"], instance=False)),
    ("pcsx2_instances", t_instances,
     "This bridge's instances (launched and attached), the current one, and the session's scratch and keep folders. "
     "Needs nothing.", obj({}, instance=False)),
    ("pcsx2_use", t_use, "Make an instance the current one: the default target of every tool.", obj({}, ["instance"])),
    ("pcsx2_shutdown", t_shutdown,
     "Shut down the current instance (or all:true); only instances this bridge launched. Removes their scratch data "
     "(BIOS copies); the files they wrote stay (cleanup.kept_in). The run lock is released when none remain. Call "
     "it when you are done.", obj({"all": B})),
    ("pcsx2_sessions", t_sessions,
     "Every emulator session, any agent's: owner label and PID, age, emulator PIDs and ports, alive "
     "or not, and who holds the run lock; live ones and the newest 10 ended (limit, all). reap:true clears sessions "
     "whose owner died and whose emulators are gone; clean:true removes the disposable leftovers of ended sessions "
     "and lists the rest with size and contents; dry_run:true only reports. Neither "
     "deletes a recording or touches a live session. Needs nothing.",
     obj({"reap": B, "clean": B, "dry_run": B, "all": B, "limit": I,
          "sessions": d("clean: only these session ids", **ARR)},
         instance=False)),
    ("pcsx2_help", t_help,
     "Read a doc page as text. Topics: overview (start here), agent-guide, setup, profiles, mcp-tools, api, "
     "protocol-v1, recipes, determinism, formats, safety, performance, troubleshooting, build, upstream-sync, "
     "implementation, tests, roadmap, changelog. A long page is cut and the reply names its file. Needs nothing.",
     obj({"topic": S}, instance=False)),
    ("pcsx2_profile", t_profile,
     "The per-game profile (JSON: tick PC, named memory, symbols; how to make one: pcsx2_help {topic:'profiles'}). "
     "load {path} validates it and, when an instance runs, checks its serial/crc against the disc, sets "
     "the tick PC and loads its symbols (another game is an error; allow_profile_mismatch overrides); check = that "
     "comparison alone; apply {symbols, reset}; read {names?} = the named memory now; show; unload. load, show "
     "and unload work without an instance. With a profile loaded, "
     "pcsx2_step_ticks takes reads:'profile' and pcsx2_table spans:'profile'. No profile yet: discover (game in a "
     "menu or in gameplay; about a minute; presses two buttons) proposes tick PC, counters, the pad word with "
     "latency and RNG with evidence and confidence, writes profile.draft.json and evidence.json under the root "
     "and applies nothing; review, load, then verify: pass/fail per field of the loaded profile by experiment.",
     obj({"action": enum("load", "show", "check", "apply", "read", "unload", "discover", "verify"),
          "path": d("default PCSX2_AGENT_PROFILE", **S), "apply": B, "symbols": B, "reset": B, "names": ARR,
          "allow_profile_mismatch": B,
          "states": d("discover: other .p2s of the game", **ARR),
          "buttons": d("two buttons (default l2, r2)", **ARR), "port": N, "verify_ticks": N,
          "skip": d("discover: counters, pad, rng", **ARR), "wide": B, "out": S})),
    # ---------------------------------------------------------------- run control
    ("pcsx2_run", t_run,
     "Run until a condition, in one request. until {vsyncs:N} stops exactly at the Nth vsync; {ticks:N} at the Nth "
     "pass of the tick PC (needs a profile or pcsx2_tick); {pc, hits} at a PC. Returns the stop {reason, pc, "
     "symbol, vsync, tick, ee_cycle, exact} and vsyncs/s; after timeout_s (300) it halts with reason timeout. "
     "async:true returns run_seq at once (then pcsx2_run_wait). The error 'busy' means the run goes on: follow its "
     "'next'." + NEEDS + " Next: pcsx2_mem, pcsx2_gs or pcsx2_step_ticks.",
     obj({"until": UNTIL, "timeout_s": N, "async": B, "halt_on_timeout": B}, ["until"])),
    ("pcsx2_step_ticks", t_step_ticks,
     "One closed-loop step in one request: set the pad, run N ticks (default 1, or any until), read memory. Returns "
     "the stop, paused:true, the pad the game reads, the reads (hex or base64; reads:'profile' adds read_names) and "
     "optional region hashes. Deterministic under host load. Needs a paused instance (pcsx2_halt, or a finished "
     "pcsx2_run) and a tick PC. Next: the same call for the next tick.",
     obj({"ticks": I, "until": UNTIL,
          "pad": d("{buttons (mask as in pcsx2_input), lx, ly, rx, ry, port} sets the hold; {clear:true} releases "
                   "it; omitted = unchanged", type="object"),
          "pads": d("per slot: {'0': {buttons, lx, ..}, '1': {clear:true}}", type="object"),
          "reads": d("[[addr, len], [addr, len, 'iop'], ...] (1 MiB in all) or 'profile'"),
          "read_format": enum("hex", "base64"),
          "hash": d("true (default regions) or [region names]"),
          "timeout_s": N, "halt_on_timeout": B})),
    ("pcsx2_run_wait", t_run_wait,
     "Wait for a run to stop: an async pcsx2_run, or one whose reply was lost (the error 'busy' gives its "
     "run_seq). Returns stopped and the stop." + NEEDS,
     obj({"run_seq": I, "timeout_s": d("default 60", **N)})),
    ("pcsx2_halt", t_halt,
     "Pause at the next vsync boundary and return the stop. Use it before pcsx2_step_ticks or a state load while "
     "the VM runs." + NEEDS, obj({})),
    ("pcsx2_state_info", t_state_info,
     "Where the VM stands: paused, pc, iop_pc, ee/iop cycles, vsync and tick counters, run_seq and last_stop_seq, "
     "capture status. Cheap. activity:true adds what the devices do (disc read, IPU, DMA, memory cards, "
     "voices, pending events)." + NEEDS, obj({"activity": B})),
    ("pcsx2_tick", t_tick,
     "Set the tick PC: the address whose passes count as ticks, normally the top of the game's main loop (a "
     "profile sets it). pc 0 clears; reset (true) zeroes the counter. Returns tick_pc and tick." + NEEDS
     + " Next: pcsx2_run {until:{ticks:N}}.",
     obj({"pc": ADDR, "cpu": S, "reset": B})),
    ("pcsx2_probe", t_probe,
     "Probes on EE/IOP PCs. add {pc|pcs|names, kind count|log|stop, path (the call-trace file of kind log)}: "
     "count and log probes run inline with no effect on the game; stop probes halt. list {hit_only, path} = hits "
     "and first vsync/tick per probe (coverage; a long list goes to path); remove {id|ids|all}; reset zeroes the "
     "counts. add returns ids." + NEEDS + " Arm many while paused. Next: pcsx2_run, then list.",
     obj({"action": enum("add", "remove", "list", "reset"), "pc": ADDR, "pcs": ARR, "names": ARR,
          "kind": enum("count", "log", "stop"), "cpu": S, "path": S, "label": S, "id": I, "ids": ARR, "all": B,
          "hit_only": B})),
    ("pcsx2_jit_reset", t_jit_reset,
     "Drop compiled code (cpu ee|iop|all), as a state load does; it does not change timing. probe_blocks "
     "split|whole also selects how a block at an armed stop probe (the tick PC) is compiled: whole (default "
     "since 0.8.0) = arming changes no timing at a branch target; split = the 0.4.0-0.7.x timing that recordings "
     "made then with the tick armed need. Returns probe_blocks, timing_model, changed." + NEEDS,
     obj({"cpu": S, "probe_blocks": enum("whole", "split")})),
    # ---------------------------------------------------------------- states
    ("pcsx2_state", t_state,
     "Save states by path (slots are refused). save {path, compression} writes a .p2s under the instance root that "
     "replays exactly; load {path} needs a paused VM that booted the same game (another game's state is refused) "
     "and a file with this build's save_version; info {path} reads a file's save_version and game without "
     "loading it and says whether it loads here (no instance needed); checkpoint_save / checkpoint_restore / "
     "checkpoint_list / checkpoint_drop {name} keep states in memory." + NEEDS
     + " Next: pcsx2_run or pcsx2_step_ticks.",
     obj({"action": enum("save", "load", "info", "checkpoint_save", "checkpoint_restore", "checkpoint_list",
                         "checkpoint_drop"),
          "path": S, "name": S, "compression": d("zstd1 (default) | zstd3 | deflate | store", **S), "exact": B,
          "tick": I, "allow_other_game": B}, ["action"])),
    # ---------------------------------------------------------------- input
    ("pcsx2_input", t_input,
     "Controller input scheduled inside the emulator. timeline {entries: [[offset, buttons, lx, ly, rx, ry], ...] "
     "(a step function; offset 0 = the next vsync), port (0), index vsync|tick, hold_last, end}, or for two "
     "controllers ports: {\"0\": [entries], \"1\": [entries]} (launch with pads:2); clear; log_on {path} / log_off "
     "record the pad applied at each vsync into a file under the root; log_info {path}; replay {path} installs a "
     "recorded log on a paused VM that stands at the recording's start state (then pcsx2_run the vsyncs it names) "
     "and selects the recording's probe block shape (timing recording|keep); "
     "status. Buttons, a libpad mask: SELECT 1, L3 2, R3 4, START 8, UP 0x10, RIGHT 0x20, DOWN 0x40, LEFT 0x80, "
     "L2 0x100, R2 0x200, L1 0x400, R1 0x800, TRIANGLE 0x1000, CIRCLE 0x2000, CROSS 0x4000, SQUARE 0x8000; sticks "
     "0..255, 0x7f neutral." + NEEDS + " Next: pcsx2_run.",
     obj({"action": enum("timeline", "clear", "log_on", "log_off", "log_info", "replay", "status"),
          "entries": ARR, "ports": d("{slot: [entries]} or [{port, entries}]"), "index": S, "mode": S, "port": I,
          "hold_last": B, "end": I, "path": S, "reseats": B, "timing": enum("recording", "keep")})),
    ("pcsx2_card", t_card,
     "The instance's memory cards (scratch files, never the human's). reseat {port 0, slot 0, frames 60, at_vsync | "
     "after_vsyncs}: pull the card and put it back `frames` vsyncs later, so that the game reads it again; "
     "scheduled by vsync, recorded in input logs and repeated by replays. cancel {port, slot}; status = each "
     "card's state and the pending re-seats." + NEEDS,
     obj({"action": enum("reseat", "cancel", "status"), "port": I, "slot": I, "frames": I, "at_vsync": I,
          "after_vsyncs": I})),
    # ---------------------------------------------------------------- frame store
    ("pcsx2_capture", t_capture,
     "Frame store: every frame's memory, for rewind and offline queries. start {dir (new, under "
     "the root), keyframe_every (60), state_every (= keyframe_every; 0 = no rewind), "
     "contents (false = hashes only), fields (every frame's picture), regions, max_frames, "
     "max_bytes (8 GiB), min_free_gb (2), dry_run (report the disk budget, start nothing)}; then pcsx2_run; stop "
     "finalises the store; status. A start whose max_frames do not fit on the disk is refused (the error says "
     "how many fit). start returns dir and disk {free_bytes, estimate_bytes, "
     "room_frames}; stop: frames, bytes. Recordings that outlive the emulator version (after pcsx2_launch "
     "{boot_recording:true}): record_start {dir}, record_state {name}, record_take, record_stop; record_info, "
     "record_compare {recording, other}; regenerate {recording, out, app, alignment vsync|tick} replays one from "
     "power-on on another build, re-saves its states, reports the first differing tick."
     + NEEDS + " Next: pcsx2_store, pcsx2_restore_frame.",
     obj({"action": enum("start", "stop", "status", "record_start", "record_state", "record_take", "record_stop",
                         "record_info", "record_compare", "regenerate"),
          "dir": S, "keyframe_every": I, "state_every": I,
          "contents": B, "fields": B, "regions": d("'default' | 'all' | [names]"), "max_frames": I, "max_bytes": I,
          "min_free_gb": N, "dry_run": B, "codec": S, "hash_threads": I, "name": S, "page_hashes": B,
          "recording": S, "other": S, "out": S, "app": S, "alignment": S, "iso": S, "bios_dir": S, "strict": B,
          "timing_model": I})),
    ("pcsx2_restore_frame", t_restore_frame,
     "Rewind the emulator to frame F of a store: loads the nearest state keyframe, replays the recorded inputs and "
     "checks every replayed frame's hashes. Returns verified true/false (with the first mismatch); the VM ends "
     "paused at frame F. Needs an instance that runs the store's game, and a store with state keyframes.",
     obj({"dir": S, "frame": I, "verify": B, "timeout_s": N}, ["dir", "frame"])),
    ("pcsx2_store", t_store,
     "Offline queries on a frame store; no emulator needed (store = its dir relative to the instance root, or "
     "absolute). info; frame {frame}; read {frame, region+offset | space+addr, len} (over 2 KiB goes to a file); "
     "diff {frame_a, frame_b, region, bytes}; history {region+offset | space+addr, size, start, end} = every "
     "change of a value; first_where {addr|region+offset, size, op (== != < <= > >= &), value, signed}; field_png "
     "{frame} writes a picture; inputs; verify {frames}; diverge {other, align frame|vsync|tick} = the first "
     "frame at which two stores differ, then regions, pages, bytes.",
     obj({"action": enum("info", "frame", "read", "diff", "history", "first_where", "field_png", "verify",
                         "inputs", "diverge"),
          "store": S, "frame": I, "frame_a": I, "frame_b": I, "region": S, "space": S, "addr": {}, "offset": {},
          "len": I, "size": I, "start": I, "end": I, "op": S, "value": {}, "signed": B, "other": S, "align": S,
          "bytes": B, "out": S, "frames": ARR}, ["store"])),
    # ---------------------------------------------------------------- watch tables / memwatch
    ("pcsx2_table", t_table,
     "Watch tables: memory sampled inside the emulator into fixed-size rows of a file. add {name, path, trigger "
     "vsync|tick|{pc}, every, spans: [{name, src ee|iop|spu2|regs_ee|regs_iop, addr, len}] or 'profile'}; remove "
     "{name|all}; list; read {path, start, max} returns rows; columns {path, out} writes one file per column. "
     "add, remove and list need an instance; read and columns do not. Next: pcsx2_run, then read.",
     obj({"action": enum("add", "remove", "list", "read", "columns"), "name": S, "path": S, "trigger": {},
          "every": I, "spans": {}, "start": I, "max": I, "all": B, "out": S})),
    ("pcsx2_memwatch", t_memwatch,
     "Who writes or reads a memory range (EE), without halting. add {start, end|len, access w|r|rw, onchange, stop "
     "(halt instead of log), path}; log {since, max} = the writer's PC (symbolised) and RA, address, size, old and "
     "new value, vsync, tick; list; remove {id|all}. At most 16. While one is armed the emulator is slower and "
     "event timing may shift: arm for short windows." + NEEDS,
     obj({"action": enum("add", "remove", "list", "log"), "start": ADDR, "end": ADDR, "len": I, "access": S,
          "stop": B, "onchange": B, "path": S, "since": I, "max": I, "id": I, "all": B})),
    # ---------------------------------------------------------------- taps
    ("pcsx2_audio", t_audio,
     "Audio exactly as the game mixed it (an agent cannot listen, so analyze). start {path .wav} records from the "
     "next vsync (48 kHz stereo; <path>.marks = the sample index at every vsync); stop; status; analyze {path, "
     "out?, start?, max?} returns a summary (peak, silent vsyncs, first/last/loudest vsync with sound, onsets) and "
     "writes one CSV row per vsync to out (default <path>.vsync.csv). Paths: relative to the instance root, or "
     "absolute. start, stop and status need an instance; analyze does not.",
     obj({"action": enum("start", "stop", "status", "analyze"), "path": S, "per_vsync": B, "out": S, "start": I,
          "max": d("also return up to 200 rows inline", **I)})),
    ("pcsx2_gs", t_gs,
     "Write the picture or GS memory to a file. field {path, format png|rgba} = the displayed "
     "picture and the display registers; vram {path} = the 4 MiB of GS memory; dump {path, frames} = a GS dump of "
     "the next N frames. Exact and read-only with the software renderer only (else renderer_warning). "
     "Returns the path and dimensions; read the PNG to look." + NEEDS,
     obj({"action": enum("field", "vram", "dump"), "path": S, "format": S, "circuit": I, "frames": I})),
    ("pcsx2_display", t_display,
     "present true/false: copy frames to the hidden window or not. No effect on emulation; off is faster." + NEEDS,
     obj({"present": B})),
    # ---------------------------------------------------------------- memory / hashes / symbols
    ("pcsx2_mem", t_mem,
     "Guest memory, read without side effects. read {space ee|iop|spu2|gs, addr, len, path?}: hex inline up to "
     "4 KiB, more needs path (a file under the root); write {space, addr, hex} (counted as an external mutation); "
     "search {space, start, end, pattern hex | value+size, mask, align, max}; hash {space, addr, len, page}; "
     "regions = the named ranges." + NEEDS,
     obj({"action": enum("read", "write", "search", "hash", "regions"), "space": S, "addr": ADDR, "len": {},
          "path": S, "hex": S, "start": ADDR, "end": ADDR, "pattern": S, "mask": S, "value": {}, "size": I,
          "align": I, "max": I, "page": I})),
    ("pcsx2_hash_regions", t_hash_regions,
     "XXH3 hashes of the machine's regions now: a root hash and one per region (pages:true adds page vectors). "
     "Equal roots mean equal hashed regions; cycle counters, GS memory and device internals are not hashed: "
     "compare ee_cycle and iop_cycle too (docs: exactness)." + NEEDS,
     obj({"regions": ARR, "pages": B})),
    ("pcsx2_symbols", t_symbols,
     "Symbols (names and addresses only). build {sources: [paths], tag, out?, load (true)} merges symbol lists "
     "(.sym, .csv, 'name = 0xADDR;') into one .sym file and loads it; without an instance it is only written, and "
     "the reply says so. load {path, tag, base, cpu, when {addr, value, size}}; unload {tag}; list; resolve "
     "{name|addr}. Once loaded, any address parameter takes a name. A profile's symbols load with pcsx2_profile.",
     obj({"action": enum("build", "load", "unload", "list", "resolve"), "sources": ARR, "out": S, "load": B,
          "path": S, "tag": S, "base": {}, "cpu": S, "when": {"type": "object"}, "name": S, "addr": {}})),
    ("pcsx2_raw", t_raw,
     "Send any DebugServer command (v1 or v2: pcsx2_help {topic:'api'}) with params. Returns the raw reply, cut at "
     "8 KiB." + NEEDS + " 'shutdown' works only on an instance this bridge launched.",
     obj({"cmd": S, "params": {"type": "object"}}, ["cmd"])),
]


def _v1(name: str, cmd: str, keys: list, text: str, props: dict | None = None, required: list | None = None):
    """A protocol v1 command under its legacy tool name: one line, the same
    closing words for all of them."""
    TOOLS.append((name, v1(cmd, keys), "v1: " + text + NEEDS, obj(props or {}, required)))


# ---------------------------------------------------------------- v1 (legacy names; replies are small JSON)
_v1("pcsx2_status", "status", [], "alive, paused, pc, cycles (pcsx2_state_info says more).")
_v1("pcsx2_read_memory", "read_memory", ["address", "length", "cpu"],
    "read bytes through the debug interface (at most 65536; prefer pcsx2_mem).",
    {"address": ADDR, "length": I, "cpu": S}, ["address"])
_v1("pcsx2_write_memory", "write_memory", ["address", "data", "cpu"], "write memory from a hex string (pcsx2_mem also logs the write).",
    {"address": ADDR, "data": S, "cpu": S}, ["address", "data"])
_v1("pcsx2_read_string", "read_string", ["address", "max_length", "cpu"], "read a NUL-terminated string.",
    {"address": ADDR, "max_length": I}, ["address"])
_v1("pcsx2_read_registers", "read_registers", ["category", "cpu"], "registers (category -1 = all).",
    {"category": I, "cpu": S})
_v1("pcsx2_write_register", "write_register", ["category", "index", "value", "cpu"],
    "write a register (value: a hex string of up to 32 digits).",
    {"category": I, "index": I, "value": S}, ["category", "index", "value"])
_v1("pcsx2_set_pc", "set_pc", ["value", "cpu"], "set the PC of a paused VM.", {"value": ADDR}, ["value"])
_v1("pcsx2_disassemble", "disassemble", ["address", "count", "simplify", "cpu"],
    "disassembly, for live debugging only: it is the game's own code, so never paste it into a repository, "
    "document or commit.", {"address": ADDR, "count": I}, ["address"])
_v1("pcsx2_evaluate", "evaluate", ["expression", "cpu"], "evaluate an expression (registers, loaded symbols).",
    {"expression": S}, ["expression"])
_v1("pcsx2_set_breakpoint", "set_breakpoint", ["address", "temporary", "enabled", "condition", "description", "cpu"],
    "a halting breakpoint (prefer pcsx2_run {until:{pc}} or a stop probe).",
    {"address": ADDR, "condition": S, "temporary": B}, ["address"])
_v1("pcsx2_remove_breakpoint", "remove_breakpoint", ["address", "cpu"], "remove a breakpoint.",
    {"address": ADDR}, ["address"])
_v1("pcsx2_list_breakpoints", "list_breakpoints", ["cpu"], "list breakpoints.")
_v1("pcsx2_clear_all_breakpoints", "clear_breakpoints", [], "remove every breakpoint and memcheck.")
_v1("pcsx2_set_watchpoint", "set_memcheck", ["address", "end", "type", "action", "condition", "description", "cpu"],
    "a memcheck (type read|write|readwrite|onchange, action break|log|both); prefer pcsx2_memwatch.",
    {"address": ADDR, "end": ADDR, "type": S, "action": S}, ["address"])
_v1("pcsx2_remove_watchpoint", "remove_memcheck", ["address", "end", "cpu"], "remove a memcheck.",
    {"address": ADDR, "end": ADDR}, ["address"])
_v1("pcsx2_list_watchpoints", "list_memchecks", ["cpu"], "list memchecks and their hit counts.")
_v1("pcsx2_pause", "pause", [], "pause at the next vsync (pcsx2_halt also returns the stop).")
_v1("pcsx2_continue", "resume", [], "resume; returns at once (pcsx2_run runs to a condition).")
_v1("pcsx2_step", "step", ["cpu"], "one instruction (a temporary breakpoint at pc+4; not branch-aware).")
_v1("pcsx2_step_over", "step_over", ["cpu"], "step over a call.")
_v1("pcsx2_get_threads", "get_threads", ["cpu"], "the EE or IOP kernel threads.")
_v1("pcsx2_get_modules", "get_modules", ["cpu"], "the loaded IOP modules (cpu iop).")
_v1("pcsx2_get_backtrace", "get_backtrace", ["max_frames", "cpu"], "a stack walk: the return addresses of the current thread.", {"max_frames": I})
_v1("pcsx2_pad_set", "pad_set", ["buttons", "lx", "ly", "rx", "ry", "port", "clear"],
    "hold a pad state at every vsync until clear:true (buttons as in pcsx2_input; ignored while a timeline runs).",
    {"buttons": I, "lx": I, "ly": I, "rx": I, "ry": I, "port": I, "clear": B})
_v1("pcsx2_pad_press", "pad_press", ["buttons", "frames", "lx", "ly", "rx", "ry", "port"],
    "press buttons for `frames` vsyncs.", {"buttons": I, "frames": I})
_v1("pcsx2_watch_change", "watch_change", ["address", "size", "interval_ms", "description", "cpu"],
    "pause near a change of a value, polled from the host (prefer pcsx2_memwatch).",
    {"address": ADDR, "size": I}, ["address"])
_v1("pcsx2_watch_list", "watch_list", [], "list the polled watches.")
_v1("pcsx2_watch_clear", "watch_clear", ["id"], "clear polled watches.", {"id": I})

TOOL_MAP = {name: (fn, desc, schema) for name, fn, desc, schema in TOOLS}

RESOURCE_FILES = {
    "overview": "../README.md",  # agent/README.md: what the fork adds, quick start, the docs map
    "agent-guide": "AGENT_GUIDE.md", "setup": "SETUP.md", "profiles": "PROFILES.md", "mcp-tools": "MCP_TOOLS.md", "exactness": "EXACTNESS.md",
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
           "Tools act on an instance (`instance`, default: the current one) unless their description says they "
           "need none. Commands: [API.md](API.md).", "",
           f"The served list (`tools/list`) is {len(json.dumps([{'name': n, 'description': d_, 'inputSchema': s} for n, _, d_, s in TOOLS]))} "
           "characters; it is in an agent's context all the time, so keep descriptions short.", ""]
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
