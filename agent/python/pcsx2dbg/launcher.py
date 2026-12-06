# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: MIT
"""Hidden, disposable emulator instances on scratch data.

Verified on macOS (an x86_64 build under Rosetta 2 on Apple Silicon). The Linux
and Windows paths exist but are UNVERIFIED (agent/docs/BUILD.md has the table).

Configuration (agent/docs/SETUP.md): the caller supplies its own BIOS folder
and, optionally, a base PCSX2.ini; nothing about any game is built in.
  PCSX2_AGENT_APP       the built emulator (a .app bundle or the executable)
  PCSX2_AGENT_BIOS_DIR  folder with the BIOS dumped from your own console
  PCSX2_AGENT_INI       base PCSX2.ini (optional; a minimal one is generated)
  PCSX2_AGENT_SCRATCH   scratch base (default: <temp dir>/pcsx2-agent): disposable
  PCSX2_AGENT_KEEP      keep root (default: <scratch base>/keep): what the
                        emulator writes on request; never deleted by a tool
  PCSX2_AGENT_LOCK      run lock directory (default: <temp dir>/pcsx2-agent.lock)
  PCSX2_AGENT_PROTECTED more folders that must never be used as scratch
                        (os.pathsep separated)
  PCSX2_AGENT_DISPLAY   Linux: the X display of a virtual server for hidden runs

Safety rules enforced here (see agent/docs/SAFETY.md):
  * every instance gets its own scratch data directory (-datapath) built from
    READ-ONLY copies of the BIOS folder and the base ini; the user's own
    emulator data, memory cards and save slots are never opened for writing;
  * the AgentDebug write root (-agentdbg-root) is the instance's folder under
    the keep root, <keep root>/<session id>/<instance>: the emulator refuses
    file writes anywhere else, and no cleaning command removes what is there;
  * when an instance has shut down, its disposable scratch (the data folder
    with the BIOS copies) is removed (cleanup.py; agent/docs/SAFETY.md 6);
  * macOS: scratch must be outside ~/Documents (macOS asks every rebuilt,
    ad-hoc-signed app for Documents access, and while hidden that prompt blocks
    file opens);
  * the run lock (mkdir; always rmdir) is held by a Session for as long as any of
    its instances runs; a lease makes an orphaned emulator exit by itself;
  * ownership (sessions.py): every Session writes an owner record (creating PID
    and start time, parent PID, caller label, emulator PIDs) in the scratch base
    and the run lock carries owner.json; close/shutdown run only in the creating
    process, stop targets only the PIDs recorded at launch (checked by start time
    and by the PID the DebugServer reports), and a lock is removed only by its
    holder.  Never stop what you did not start: `python3 -m pcsx2dbg.sessions list`;
  * launches are hidden unless LaunchConfig.visible is set (macOS: open -g -j -n,
    then System Events hides the process; Windows: a hidden start-up window;
    Linux: a virtual display named by PCSX2_AGENT_DISPLAY).

    from pcsx2dbg.launcher import Session, LaunchConfig
    with Session() as s:                       # takes the lock
        inst = s.launch("a", LaunchConfig(bios_only=True))
        c = inst.client()
        c.call("run", until={"vsyncs": 120})
    # instances shut down, lock released
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import cleanup
from ._version import __version__
from .client import Client, compatibility
from .sessions import (OwnershipError, RunLock, SessionRecord, _write_json, default_label, default_lock,
                       default_scratch, new_token, owner_identity, proc_alive, proc_start, protected_dirs,
                       terminate_pid, token_sha)

IS_MAC = sys.platform == "darwin"
IS_WIN = os.name == "nt"

# The repository root when this package runs from a checkout (also with
# `pip install -e agent/python`); meaningless for a copied install, where
# PCSX2_AGENT_APP names the emulator.
FORK = Path(__file__).resolve().parents[3]

# Where a build usually puts the emulator, relative to the repository root.
_APP_CANDIDATES = (
    "build/pcsx2-qt/PCSX2.app", "build-x64/pcsx2-qt/PCSX2.app", "build-arm64/pcsx2-qt/PCSX2.app",   # macOS
    "build/bin/pcsx2-qt", "build/pcsx2-qt/pcsx2-qt",                                               # Linux
    "bin/pcsx2-qt.exe", "bin/pcsx2-qtx64.exe", "bin/pcsx2-qtx64-avx2.exe", "build/pcsx2-qt/pcsx2-qt.exe",  # Windows
)


def _env_path(name: str) -> Path | None:
    v = os.environ.get(name)
    return Path(v).expanduser() if v else None


def default_app() -> Path | None:
    """$PCSX2_AGENT_APP, else the first existing usual build output of this checkout."""
    p = _env_path("PCSX2_AGENT_APP")
    if p:
        return p
    for c in _APP_CANDIDATES:
        if (FORK / c).exists():
            return FORK / c
    return None


DEFAULT_APP = default_app()
DEFAULT_BIOS_DIR = _env_path("PCSX2_AGENT_BIOS_DIR")   # None: the caller must give one
DEFAULT_INI = _env_path("PCSX2_AGENT_INI")             # None: a minimal ini is generated
DEFAULT_LOCK = default_lock()
# Real path: PCSX2 sets its host root from the real path of the ELF's folder and
# refuses the ELF unless -elf spells that same path, so a scratch under a
# symlink (macOS: the temp dir is /var/folders/..., /var -> /private/var) fails
# to boot.
DEFAULT_SCRATCH = default_scratch()

# The settings-version line PCSX2 needs to accept an ini without resetting it
# (and without the first-run wizard); every other key takes PCSX2's default.
MINIMAL_INI = "[UI]\nSettingsVersion = 1\n"


def _tcc_guarded(p: Path) -> bool:
    """macOS asks before an app may open files under ~/Documents; hidden, that
    prompt blocks the open. Other systems have no such rule."""
    return IS_MAC and _under(p, Path.home() / "Documents")


def _resolve_binary(app: Path) -> Path:
    """The executable for `app`: inside a macOS .app bundle, else the file itself."""
    if app.is_dir() and app.suffix == ".app":
        return app / "Contents/MacOS/PCSX2"
    return app

FOLDERS = {
    "Bios": "bios", "Snapshots": "snaps", "Savestates": "sstates", "MemoryCards": "memcards",
    "Logs": "logs", "Cheats": "cheats", "Patches": "patches", "UserResources": "resources",
    "Cache": "cache", "Textures": "textures", "InputProfiles": "inputprofiles", "Videos": "videos",
    "DebuggerLayouts": "debuggerlayouts", "DebuggerSettings": "debuggersettings", "Covers": "covers",
}


class LaunchError(RuntimeError):
    pass


__all__ = ["Session", "LaunchConfig", "Instance", "LaunchError", "OwnershipError", "sources_fingerprint",
           "default_app", "protected_dirs"]


@dataclasses.dataclass
class LaunchConfig:
    app: Path | None = DEFAULT_APP           # .app bundle (macOS) or the emulator executable
    bios_dir: Path | None = DEFAULT_BIOS_DIR # read-only source: your own console's BIOS dump
    ini: Path | None = DEFAULT_INI           # read-only base PCSX2.ini (None: a minimal one)
    renderer: int = 13                       # PCSX2 GSRendererType: 13 Software (pixels in GS memory), 11 Null,
                                             # 14 Vulkan, 12 OpenGL, 17 Metal (macOS), 3 / 15 Direct3D 11 / 12 (Windows)
    bios_only: bool = False                  # boot the BIOS (no disc)
    iso: Path | None = None                  # disc image (your own dump)
    clone_iso: bool = True                   # macOS: clone/copy an ISO under ~/Documents into scratch
    visible: bool = False                    # show the window (only when the human asks for it)
    elf: Path | None = None                  # -elf override
    statefile: Path | None = None            # -statefile (loads at boot; read-only)
    fastboot: bool = True
    unlimited: bool = False                  # -unlimited (no frame limiter)
    port: int | None = None                  # None = first free from 21512
    pine_slot: int | None = None             # None = 28011 for the first instance, else 28100+k
    lease_s: int = 900                       # emulator exits after this long without a request
    present: bool = False                    # copy frames to the hidden window (off: no 120 Hz cap)
    audio_backend: str = "Null"              # host audio output (emulation is unaffected)
    rtc: str | None = None                   # "YYYY-MM-DD HH:MM:SS" fixed RTC for cold boots
    preset: str = "auto"                     # 0.10.0: "reference" writes the reference configuration for ground-truth
                                             # captures into the ini (REFERENCE_INI below, agent/docs/EXACTNESS.md);
                                             # "none" writes none of it; "auto" = "reference" with the generated
                                             # minimal ini, "none" with a base ini of your own
    mtvu: bool | None = None                 # override [EmuCore/Speedhacks] vuThread
    pads: int | None = None                  # 1 or 2: DualShock 2 controllers in ports 1..N, none in the others
                                             # (None: as the ini says; PCSX2's default is one, in port 1)
    upstream_blocks: bool = False            # A/B only: upstream block shapes (cache-history-dependent timing)
    split_probe_blocks: bool = False         # the 0.4.0-0.7.x timing: an armed stop probe (the tick PC) splits its block;
                                             # needed to replay recordings made by those versions with a stop probe armed
    allow_incompatible_engine: bool = False  # keep an emulator build this client cannot drive (compatibility())
    cards: dict[int, Path] = dataclasses.field(default_factory=dict)  # {1 | 2: memory-card image}: copied into the
                                             # scratch as that slot's card (never opened in place); a slot without
                                             # one starts with a fresh, unformatted 8 MiB card
    extra_args: list[str] = dataclasses.field(default_factory=list)
    ini_overrides: dict[str, dict[str, str]] = dataclasses.field(default_factory=dict)
    boot_timeout_s: float = 120.0


def _under(p: Path, root: Path) -> bool:
    try:
        p.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _free_port(start: int = 21512) -> int:
    for p in range(start, start + 200):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", p))
                return p
            except OSError:
                continue
    raise LaunchError("no free TCP port")


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# The reference configuration for ground-truth captures (0.10.0), as ini keys.  Every value except the
# fixed clock is PCSX2's own default on the current base, written out so that the configuration does
# not move when a base ini or a later PCSX2 changes a default.  The engine reports the configuration in
# force (`config`), its fingerprint and every deviation from the reference; agent/docs/EXACTNESS.md
# says why each value is what it is.
REFERENCE_RTC = "2026-01-01 00:00:00"
REFERENCE_INI: dict[str, dict[str, str]] = {
    "EmuCore/Speedhacks": {"EECycleRate": "0", "EECycleSkip": "0", "fastCDVD": "false", "vuThread": "false",
                           "IntcStat": "true", "WaitLoop": "true", "vuFlagHack": "true", "vu1Instant": "true"},
    "EmuCore": {"EnablePatches": "false", "EnableCheats": "false", "EnableWideScreenPatches": "false",
                "EnableNoInterlacingPatches": "false", "EnableGameFixes": "true", "HostFs": "false"},
    "EmuCore/CPU/Recompiler": {"EnableEE": "true", "EnableIOP": "true", "EnableVU0": "true", "EnableVU1": "true"},
}


def effective_preset(cfg: LaunchConfig) -> str:
    """"reference" or "none": what `preset` means for this launch."""
    if cfg.preset not in ("auto", "reference", "none"):
        raise LaunchError('preset: "auto", "reference" or "none"')
    if cfg.preset == "auto":
        return "none" if cfg.ini else "reference"
    return cfg.preset


def _rewrite_ini(text: str, folders_root: Path, cfg: LaunchConfig, pine_slot: int) -> str:
    """Section-aware rewrite of a PCSX2.ini: scratch folders + safe settings."""
    sets: dict[str, dict[str, str]] = {
        "Folders": {k: str(folders_root / v) for k, v in FOLDERS.items()},
        "EmuCore": {"EnablePINE": "true", "PINESlot": str(pine_slot), "SaveStateOnShutdown": "false",
                    "BackupSavestate": "false", "EnableDiscordPresence": "false",
                    "EnableFastBoot": "true" if cfg.fastboot else "false", "EnablePatches": "false"},
        "EmuCore/GS": {"Renderer": str(cfg.renderer)},
        "SPU2/Output": {"Backend": cfg.audio_backend},
        "InputSources": {"Keyboard": "false", "Mouse": "false", "SDL": "false"},
        "UI": {"StartPaused": "false", "ConfirmShutdown": "false", "SetupWizardIncomplete": "false",
               "PauseOnFocusLoss": "false", "InhibitScreensaver": "false"},
        "Achievements": {"Enabled": "false"},
        "AutoUpdater": {"CheckAtStartup": "false"},
    }
    rtc = cfg.rtc
    if effective_preset(cfg) == "reference":
        for sec, kv in REFERENCE_INI.items():
            sets.setdefault(sec, {}).update(kv)
        rtc = rtc or REFERENCE_RTC          # a cold boot otherwise reads the host clock
    if rtc:
        m = re.match(r"(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2}):(\d{2})", rtc)
        if not m:
            raise LaunchError("rtc must be 'YYYY-MM-DD HH:MM:SS'")
        y, mo, d, h, mi, s = (int(x) for x in m.groups())
        sets["EmuCore"].update({"ManuallySetRealTimeClock": "true", "RtcYear": str(y % 100), "RtcMonth": str(mo),
                                "RtcDay": str(d), "RtcHour": str(h), "RtcMinute": str(mi), "RtcSecond": str(s)})
    if cfg.mtvu is not None:
        sets.setdefault("EmuCore/Speedhacks", {})["vuThread"] = "true" if cfg.mtvu else "false"
    if cfg.pads is not None:
        if cfg.pads not in (1, 2):
            raise LaunchError("pads: 1 or 2 (controllers in the console's two ports; multitaps go through ini_overrides)")
        sets["Pad1"] = {"Type": "DualShock2"}
        sets["Pad2"] = {"Type": "DualShock2" if cfg.pads == 2 else "None"}
    for sec, kv in cfg.ini_overrides.items():
        sets.setdefault(sec, {}).update(kv)
    drop_sections = {"Hotkeys"}  # no host hotkeys (Space would toggle pause)

    out: list[str] = []
    section = ""
    seen: dict[str, set[str]] = {}

    def flush_missing(sec: str):
        for k, v in sets.get(sec, {}).items():
            if k not in seen.get(sec, set()):
                out.append(f"{k} = {v}")

    for line in text.splitlines():
        m = re.match(r"^\[(.+)\]\s*$", line)
        if m:
            if section:
                flush_missing(section)
            section = m.group(1)
            seen.setdefault(section, set())
            out.append(line)
            continue
        if section in drop_sections and "=" in line:
            continue
        k = line.split("=", 1)[0].strip()
        if "=" in line and section in sets and k in sets[section]:
            out.append(f"{k} = {sets[section][k]}")
            seen[section].add(k)
            continue
        out.append(line)
    if section:
        flush_missing(section)
    for sec, kv in sets.items():
        if sec not in seen:
            out.append("")
            out.append(f"[{sec}]")
            out.extend(f"{k} = {v}" for k, v in kv.items())
    return "\n".join(out) + "\n"


def _hide(pid: int):
    """macOS: hide the process's windows (System Events). A no-op elsewhere."""
    if not IS_MAC:
        return
    try:
        subprocess.run(["osascript", "-e", 'tell application "System Events" to set visible of '
                        f"(first process whose unix id is {pid}) to false"], capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        pass


def _alive(pid: int) -> bool:
    return proc_alive(pid)


def _clone_file(src: Path, dst: Path) -> None:
    """A copy-on-write clone where the file system has one (APFS `cp -c`,
    `cp --reflink=auto` on Linux), else a plain copy."""
    cmds = []
    if IS_MAC:
        cmds.append(["cp", "-c", str(src), str(dst)])
    elif sys.platform.startswith("linux"):
        cmds.append(["cp", "--reflink=auto", str(src), str(dst)])
    for cmd in cmds:
        try:
            if subprocess.run(cmd, capture_output=True).returncode == 0:
                return
        except OSError:
            pass
    shutil.copy2(src, dst)


def _spawn_macos(app: Path, args: list[str], envs: dict[str, str], data: Path, visible: bool,
                 stderr: Path | None = None) -> int:
    """LaunchServices start of a .app bundle (hidden: -g -j). `open` does not
    report the PID, so it is found by this instance's unique -datapath.
    stderr: a file for the emulator's standard error (the DebugServer and the
    agent exit write their own lines there, not into the emulator's log)."""
    env = [x for k, v in envs.items() for x in ("--env", f"{k}={v}")]
    flags = ["-n"] if visible else ["-g", "-j", "-n"]
    if stderr is not None:
        flags += ["--stderr", str(stderr)]
    t0 = time.monotonic()
    subprocess.run(["open", *flags, *env, "-a", str(app), "--args", *args], check=True, capture_output=True)
    pid = None
    while pid is None and time.monotonic() - t0 < 30:
        out = subprocess.run(["pgrep", "-f", "--", f"-datapath {data} "], capture_output=True,
                             text=True).stdout.split()
        pids = [int(x) for x in out if int(x) != os.getpid()]
        pid = max(pids) if pids else None
        time.sleep(0.05)
    if pid is None:
        raise LaunchError("emulator process not found after launch")
    return pid


def _spawn_direct(binary: Path, args: list[str], envs: dict[str, str], visible: bool,
                  stderr: Path | None = None) -> subprocess.Popen:
    """Start the executable directly (Linux, Windows, or a bare macOS binary).
    Returns the Popen object: its exit status is the emulator's.
    UNVERIFIED on Linux and Windows."""
    env = dict(os.environ, **envs)
    kw: dict = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if stderr is not None:
        kw["stderr"] = open(stderr, "ab")       # noqa: SIM115  (the child's; closed here right after the spawn)
    if IS_WIN:
        if not visible:
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 0  # SW_HIDE
            kw["startupinfo"] = si
        kw["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kw["start_new_session"] = True
        if not visible and not IS_MAC:
            disp = os.environ.get("PCSX2_AGENT_DISPLAY")
            if not disp:
                raise LaunchError(
                    "a hidden launch on Linux needs a virtual display: start one (for example `Xvfb :99 &`) and "
                    "set PCSX2_AGENT_DISPLAY=:99, or pass visible=True if the human asked to see the window")
            env["DISPLAY"] = disp
            env["QT_QPA_PLATFORM"] = "xcb"
            env.pop("WAYLAND_DISPLAY", None)
    try:
        return subprocess.Popen([str(binary), *args], env=env, **kw)
    finally:
        if stderr is not None:
            kw["stderr"].close()


def _tail(path: Path, lines: int, width: int = 240) -> list[str]:
    """The last `lines` lines of a text file (at most its last 64 KiB), each cut to `width`."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 65536))
            text = f.read().decode("utf-8", "replace")
    except OSError:
        return []
    return [ln[:width] for ln in text.splitlines() if ln.strip()][-lines:]


class Instance:
    def __init__(self, name: str, port: int, pid: int, scratch: Path, cfg: LaunchConfig, pine_slot: int,
                 start: str | None = None, root: Path | None = None, log: Path | None = None):
        self.name, self.port, self.pid, self.scratch, self.cfg = name, port, pid, scratch, cfg
        self.pine_slot = pine_slot
        self.start = start if start is not None else proc_start(pid)   # PID + start time = this process
        # root: the write root, in the session's keep folder (kept).  scratch and
        # data: disposable, removed when the instance has shut down.
        self.root = Path(root) if root else scratch / "root"
        self.data = scratch / "data"
        self.log = Path(log) if log else scratch / "emulator.log"
        self.stderr_log = self.log.with_name(self.log.stem + ".stderr.log")
        self.proc: subprocess.Popen | None = None      # set when the launcher started the executable itself
        self.launched = time.time()
        self._client: Client | None = None

    def client(self) -> Client:
        """The instance's Client: ONE object, one connection, however often this
        is called.  A Client sends one request at a time (it holds a lock for
        each), so two threads that share it never talk to the emulator at the
        same moment: a request made while another thread's blocking `run` is
        out waits for that run.  For a second connection use new_client()."""
        if self._client is None:
            self._client = Client(self.port, process_report=self.process_report)
        return self._client

    def new_client(self) -> Client:
        """A further Client with a connection of its own.  The DebugServer has
        one thread per connection, so this one is answered while another
        connection waits in a blocking `run` (`state`, reads, `halt`).  Close
        it when done; the instance does not keep it."""
        return Client(self.port, process_report=self.process_report)

    def process_report(self, tail: int = 12) -> dict:
        """What became of the emulator process: {pid, alive, log, log_tail} and,
        once it is gone, {exit, cause, crash_reports}.

        exit: {code} or {signal} when the launcher started the executable itself
        (Linux, Windows); on macOS the app is started through LaunchServices,
        which gives no exit status, so {unknown: why}.  cause: read from the
        emulator's own last words (the lease ran out; a shutdown command) or
        from a crash report written since the launch."""
        alive = self.is_ours()
        rep: dict = {"pid": self.pid, "alive": alive, "log": str(self.log)}
        own = _tail(self.stderr_log, tail)
        if own:
            rep["stderr_log"] = str(self.stderr_log)
        if not alive:
            if self.proc is not None:
                rc = self.proc.poll()
                if rc is None:
                    rep["exit"] = {"unknown": "the process is gone but its status is not collected yet"}
                elif rc < 0:
                    import signal as _signal
                    try:
                        name = _signal.Signals(-rc).name
                    except ValueError:
                        name = str(-rc)
                    rep["exit"] = {"signal": name}
                else:
                    rep["exit"] = {"code": rc}
            else:
                rep["exit"] = {"unknown": "started through LaunchServices (macOS `open`), which reports no exit "
                                          "status"}
            crashes = self._crash_reports()
            if crashes:
                rep["crash_reports"] = crashes
            text = "\n".join(_tail(self.stderr_log, 60))
            if "lease expired" in text:
                rep["cause"] = (f"its lease ran out (no request for {self.cfg.lease_s} s), so it shut itself "
                                "down; nothing crashed")
            elif "[AgentDebug] shutdown" in text:
                rep["cause"] = "a shutdown command ended it"
            elif crashes:
                rep["cause"] = "it crashed (crash_reports names the report)"
            elif "signal" in rep["exit"]:
                rep["cause"] = f"it was ended by signal {rep['exit']['signal']}"
            elif rep["exit"].get("code") not in (None, 0):
                rep["cause"] = f"it exited with status {rep['exit']['code']}"
            else:
                rep["cause"] = "it exited without saying why (killed from outside, or it crashed without a report)"
        rep["log_tail"] = (own[-6:] + _tail(self.log, tail - min(6, len(own)))) if own else _tail(self.log, tail)
        return rep

    def _crash_reports(self) -> list[str]:
        """macOS: crash reports of the emulator written since this instance was
        launched (those that name our PID first)."""
        d = Path.home() / "Library/Logs/DiagnosticReports"
        out: list[tuple[int, str]] = []
        try:
            for p in d.glob("PCSX2-*.ips"):
                if p.stat().st_mtime < self.launched - 5:
                    continue
                head = p.read_text(errors="replace")[:8192]
                ours = bool(re.search(rf'"pid"\s*:\s*{self.pid}\b', head))
                out.append((0 if ours else 1, str(p) + ("" if ours else " (PID not confirmed)")))
        except OSError:
            pass
        return [name for _, name in sorted(out)]

    @property
    def pine_socket(self) -> Path | None:
        """PCSX2's PINE socket for this instance (None on Windows, where PINE
        listens on TCP port `pine_slot`)."""
        if IS_WIN:
            return None
        if IS_MAC:
            tmp = Path(os.environ.get("TMPDIR") or tempfile.gettempdir())
        else:
            tmp = Path(os.environ.get("XDG_RUNTIME_DIR") or "/tmp")
        return tmp / ("pcsx2.sock" if self.pine_slot == 28011 else f"pcsx2.sock.{self.pine_slot}")

    def alive(self) -> bool:
        """Cheap (signal 0; polled in wait loops).  is_ours() adds the start-time check."""
        return _alive(self.pid)

    def is_ours(self) -> bool:
        return proc_alive(self.pid, self.start)

    def info(self) -> dict:
        return {"name": self.name, "port": self.port, "pid": self.pid, "pid_start": self.start,
                "scratch": str(self.scratch),
                "root": str(self.root), "log": str(self.log), "pine_slot": self.pine_slot,
                "pine_socket": str(self.pine_socket) if self.pine_socket else None, "alive": self.alive()}

    def shutdown(self, timeout: float = 20.0) -> dict:
        """Stop THIS emulator.  The shutdown command goes out only while the
        recorded process is alive and the DebugServer on our port reports our
        PID (a dead instance's port may already serve another session's
        emulator); signals go only to our PID while its start time matches."""
        res = {"name": self.name, "pid": self.pid}
        ours = self.is_ours()
        if not ours:
            # Already gone (a crash, the lease, a kill): nothing to stop, and a
            # PID that some other process has since been given is not waited for.
            if self._client is not None:
                self._client.close()
            self._client = None
            res.update(clean_exit=True, exit_s=0.0, alive_after=False, already_gone=True)   # no signal was needed
            return res
        if ours:
            c = self._client or Client(self.port, timeout=10, connect_timeout=2)
            try:
                served = c.call("hello", timeout=10).get("instance", {}).get("pid")
                if served == self.pid:
                    c.call("shutdown", timeout=5)
                else:
                    res["shutdown_cmd_skipped"] = f"port {self.port} serves pid {served}, not {self.pid}"
            except Exception as e:  # noqa: BLE001
                res["shutdown_cmd_error"] = str(e)
            c.close()
        elif self._client is not None:
            self._client.close()
        self._client = None
        t0 = time.monotonic()
        while self.alive() and time.monotonic() - t0 < timeout:
            time.sleep(0.05)
        res["clean_exit"] = not self.alive()
        res["exit_s"] = round(time.monotonic() - t0, 2)
        if self.alive():
            res["signal"] = terminate_pid(self.pid, self.start)
        res["alive_after"] = self.is_ours()     # our process (PID and start time), not a reused PID
        return res


class Session:
    """Holds the run lock while instances run. Use as a context manager.

    Ownership (sessions.py): open() writes <scratch base>/<id>.session.json
    naming this process (PID, start time, parent PID, `label`) and the hash of
    `token`; launch() adds every emulator's PID, start time and port; close()
    removes it.  close() and shutdown() run only in the process that opened the
    session (a forked child that inherited this object is refused).  Another
    process may stop the session only by its id, as a descendant of this
    process or with `token` (`python3 -m pcsx2dbg.sessions stop <id> --token T`).

    lock: the run lock to take (mkdir + owner.json; fail fast, or wait up to
    `lock_wait` s).  lock=None with held_lock=<path>: a lane whose parent holds
    that lock (recorded, never released here).

    Files (agent/docs/SAFETY.md, "Where a session's files are"): `dir` =
    <scratch_base>/<id> is disposable and is removed as instances shut down;
    `keep_dir` = <keep_base>/<id> holds every instance's write root and log and
    is never deleted by a tool (it is removed at close only when nothing was
    written to it).  keep_base: $PCSX2_AGENT_KEEP, else <scratch_base>/keep.
    retain_scratch (or PCSX2_AGENT_RETAIN_SCRATCH=1): for debugging, remove
    only the BIOS copies and disc clones at shutdown and leave the rest of the
    data folder for `sessions clean`."""

    def __init__(self, scratch_base: Path = DEFAULT_SCRATCH, lock: Path | None = DEFAULT_LOCK,
                 session_id: str | None = None, label: str | None = None, token: str | None = None,
                 lock_wait: float = 0.0, held_lock: Path | None = None, keep_base: Path | None = None,
                 retain_scratch: bool | None = None):
        self.scratch_base = Path(scratch_base)
        self.keep_base = Path(keep_base).expanduser() if keep_base else cleanup.default_keep(self.scratch_base)
        self.retain_scratch = (os.environ.get("PCSX2_AGENT_RETAIN_SCRATCH", "") not in ("", "0")
                               if retain_scratch is None else bool(retain_scratch))
        self.lock = Path(lock) if lock else None
        self.held_lock = Path(held_lock) if held_lock else None
        self.lock_wait = lock_wait
        self.id = session_id or (time.strftime("%Y%m%d-%H%M%S-") + f"{os.getpid()}-{os.urandom(2).hex()}")
        self.dir = self.scratch_base / self.id
        self.keep_dir = self.keep_base / self.id
        self.cleanup: dict = {"freed_bytes": 0, "keepers": [], "kept_in": None, "refused": []}
        self.label = label or default_label()
        self.token = token or new_token()
        self.owner_pid = os.getpid()
        self.record: SessionRecord | None = None
        self.instances: dict[str, Instance] = {}
        self._locked = False
        self._runlock: RunLock | None = None
        self._iso_clones: list[Path] = []
        self._copies: list[str] = []            # the launcher's own copies of a statefile or ELF (disposable)
        self._marker_instances: list[str] = []
        self._owner: dict = {}
        self._created = time.time()
        self._closed_at: float | None = None

    # -------------------------------------------------------------- lock
    def __enter__(self):
        self.open()
        return self

    def __exit__(self, *exc):
        self.close()

    def _check_owner(self, what: str) -> None:
        if os.getpid() != self.owner_pid:
            raise OwnershipError(f"session {self.id}: {what} refused in pid {os.getpid()}; it belongs to pid "
                                 f"{self.owner_pid} ({self.label!r}). Never stop what you did not start.")

    def open(self):
        if _tcc_guarded(self.scratch_base):
            raise LaunchError(f"scratch must be outside ~/Documents (macOS privacy prompt): {self.scratch_base}")
        if _tcc_guarded(self.keep_base):
            raise LaunchError("the keep root must be outside ~/Documents (macOS asks before an app may write "
                              f"there, and a hidden emulator blocks on that question): {self.keep_base}. Name "
                              "another folder (PCSX2_AGENT_KEEP / keep_base) and copy recordings from there")
        for p in protected_dirs():
            if _under(self.scratch_base, p):
                raise LaunchError(f"scratch inside protected user data: {p}")
            if _under(self.keep_base, p):
                raise LaunchError(f"keep root inside protected user data: {p}")
        try:
            cleanup.check_root(self.scratch_base)
            cleanup.check_root(self.keep_base)
        except cleanup.CleanupRefused as e:
            raise LaunchError(f"not usable as scratch base or keep root: {e}") from None
        if Path(os.path.realpath(self.keep_base)) == Path(os.path.realpath(self.scratch_base)):
            raise LaunchError("the keep root must not be the scratch base itself (scratch is disposable): "
                              f"{self.keep_base}")
        if self.id == cleanup.KEEP_DIRNAME or not re.match(r"^[A-Za-z0-9_.-]{1,80}$", self.id) or self.id in (".", ".."):
            raise LaunchError(f"session id {self.id!r}: letters, digits, _ . - (max 80), and not 'keep'")
        if self.lock:
            rl = RunLock(self.lock, self.label, self.token, self.id)
            try:
                rl.acquire(self.lock_wait)
            except TimeoutError as e:
                # the text "run lock held" is matched by callers that poll
                raise LaunchError(str(e)) from None
            self._runlock, self._locked = rl, True
        made: list[Path] = []
        try:
            self.dir.mkdir(parents=True, exist_ok=False)
            made.append(self.dir)
            self.keep_base.mkdir(parents=True, exist_ok=True)
            self.keep_base = Path(os.path.realpath(self.keep_base))
            self.keep_dir = self.keep_base / self.id
            if self.keep_dir.exists() and cleanup.read_marker(self.keep_dir) is None and any(self.keep_dir.iterdir()):
                # A reused session id finds its earlier keep folder (new files go
                # next to the old ones); any other folder of that name is not ours.
                raise LaunchError(f"{self.keep_dir} exists and is not a keep folder of this fork (no "
                                  f"{cleanup.KEEP_MARKER}): choose another session id or keep root")
            if not self.keep_dir.exists():
                self.keep_dir.mkdir()
                made.append(self.keep_dir)
            self._owner = owner_identity(self.label)
            self._created = time.time()
            self._write_marker()
            if self.keep_base != Path(os.path.realpath(self.scratch_base)) / cleanup.KEEP_DIRNAME:
                cleanup.remember_keep_root(self.keep_base)
            self.record = SessionRecord.create(
                self.scratch_base, self.id, Path(os.path.realpath(self.dir)), self._owner,
                token_sha(self.token), self.lock if self._locked else self.held_lock,
                lock_held_by="caller" if (self.held_lock and not self._locked) else None,
                keep_dir=self.keep_dir, keep_base=self.keep_base)
        except BaseException:
            for d in made:                      # only what this call created, and only while empty
                try:
                    if d == self.keep_dir and (d / cleanup.KEEP_MARKER).is_file() and len(list(d.iterdir())) == 1:
                        (d / cleanup.KEEP_MARKER).unlink()
                    d.rmdir()
                except OSError:
                    pass
            self._release_lock()
            raise

    def _write_marker(self, closed: float | None = None) -> None:
        """<keep root>/<session id>/session.json: proof that this fork made the
        folder, and whose recordings these are."""
        self.keep_dir.mkdir(parents=True, exist_ok=True)
        _write_json(self.keep_dir / cleanup.KEEP_MARKER, {
            "marker": cleanup.KEEP_MARKER_KIND, "session_id": self.id, "label": self.label,
            "owner": {k: self._owner.get(k) for k in ("pid", "start", "label")},
            "created": self._created,
            "created_iso": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self._created)),
            "fork_version": __version__, "scratch_base": str(self.scratch_base),
            "instances": sorted(set(self._marker_instances)), "closed": closed})

    def keep_path(self, name: str) -> Path:
        """A path in this session's keep folder for a file the caller wants kept
        (a report, say).  The folder and its session.json are made again if
        close() removed them because nothing had been written."""
        if Path(name).name != name or name in ("", ".", "..", cleanup.KEEP_MARKER):
            raise ValueError("keep_path: a plain file name")
        if not (self.keep_dir / cleanup.KEEP_MARKER).is_file():
            self._write_marker(closed=self._closed_at)
        return self.keep_dir / name

    def _retire(self, names: list[str] | None) -> dict:
        """Remove what ended instances no longer need: their disposable scratch
        (BIOS copies first) and, if they wrote nothing, their log.  names=None:
        the whole session (also its disc clones, and the keep folder if it is
        empty).  Keepers are never removed.  Never raises."""
        rep = {"freed_bytes": 0, "keepers": [], "kept_in": None, "refused": []}
        try:
            s = cleanup.retire_scratch(self.dir, self.scratch_base, copies=self._copies, instances=names,
                                       only_bios=self.retain_scratch)
            k = cleanup.retire_keep(self.keep_dir, self.keep_base, instances=names)
            rep.update(freed_bytes=s["freed_bytes"] + k["freed_bytes"], keepers=s["keepers"],
                       refused=s["refused"] + k["refused"], scratch_left=s["left"],
                       kept_in=str(self.keep_dir) if k["left"] else None,
                       kept_bytes=sum(x["bytes"] for x in k["keepers"]))
            if names is None and not k["left"] and self.keep_base.name == cleanup.KEEP_DIRNAME:
                try:
                    self.keep_base.rmdir()      # the default keep root, when it is empty again
                except OSError:
                    pass
        except Exception as e:  # noqa: BLE001  (cleanup must never break a shutdown)
            rep["refused"].append(f"{type(e).__name__}: {e}")
        self.cleanup["freed_bytes"] += rep["freed_bytes"]
        self.cleanup["keepers"] = rep["keepers"]
        self.cleanup["kept_in"] = rep["kept_in"]
        self.cleanup["refused"] += rep["refused"]
        return rep

    def _release_lock(self) -> str | None:
        if self._locked and self._runlock is not None:
            self._locked = False
            try:
                self._runlock.release()
            except OwnershipError as e:
                return str(e)
        return None

    def info(self) -> dict:
        return {"session_id": self.id, "dir": str(self.dir), "keep_dir": str(self.keep_dir),
                "owner_pid": self.owner_pid, "label": self.label,
                "record": str(self.record.path) if self.record else None,
                "lock": str(self.lock) if self._locked else None,
                "instances": {n: i.info() for n, i in self.instances.items()}}

    def close(self) -> list[dict]:
        """Shut every instance down, then remove what the session no longer
        needs: disc clones, each instance's disposable scratch (BIOS copies,
        emulator data), the owner record, and the keep folder if nothing was
        written to it.  Keepers stay (`self.cleanup` says what and where).
        Returns the instances' shutdown results."""
        if self.record is None and not self._locked and not self.instances:
            return []
        self._check_owner("close")
        out = []
        for inst in list(self.instances.values()):
            out.append(inst.shutdown())
        alive = [r["name"] for r in out if r.get("alive_after")]
        self.instances.clear()
        self._closed_at = time.time()
        if self.record is not None:
            if alive:
                # An emulator that would not die still uses its data folder: its
                # files stay, and the record keeps naming it (reap or clean later).
                gone = [r["name"] for r in out if not r.get("alive_after")]
                if gone:
                    self._retire(gone)
                self._write_marker(closed=self._closed_at)
                self.record.data["closed"] = self._closed_at
                self.record.data["closed_by"] = "close"
                self.record.save()
            else:
                rep = self._retire(None)
                if rep.get("kept_in"):
                    self._write_marker(closed=self._closed_at)
                if rep.get("scratch_left"):
                    self.record.mark_closed("close")
                else:
                    self.record.delete()
            self.record = None
        self._iso_clones.clear()
        for r in out:
            r["cleanup"] = {k: self.cleanup[k] for k in ("freed_bytes", "kept_in")}
        err = self._release_lock()
        if err:
            out.append({"lock_not_released": err})
        return out

    # -------------------------------------------------------------- launch
    def launch(self, name: str, cfg: LaunchConfig | None = None) -> Instance:
        cfg = cfg or LaunchConfig()
        self._check_owner(f"launch of instance {name}")
        if self.record is None:
            raise LaunchError("open() the session first")
        if name in self.instances:
            raise LaunchError(f"instance {name} exists")
        if not re.match(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,39}$", name) or name == "session":
            raise LaunchError("instance names: letters, digits, _ . - (max 40), not starting with . or -, "
                              "and not 'session'")
        if not cfg.app:
            raise LaunchError("no emulator: build it (agent/docs/BUILD.md) and set PCSX2_AGENT_APP to the .app "
                              "bundle or the executable, or pass app")
        app = Path(cfg.app).expanduser().resolve()
        binary = _resolve_binary(app)
        if not binary.is_file():
            raise LaunchError(f"no emulator binary at {binary} (PCSX2_AGENT_APP / app)")
        if not cfg.bios_dir:
            raise LaunchError("no BIOS folder: set PCSX2_AGENT_BIOS_DIR (or pass bios_dir) to a folder holding the "
                              "BIOS dumped from your own console; none is included (agent/docs/SETUP.md)")
        bios_src = Path(cfg.bios_dir).expanduser()
        if not bios_src.is_dir() or not any(f.is_file() for f in bios_src.iterdir()):
            raise LaunchError(f"the BIOS folder {bios_src} does not exist or is empty")
        if not cfg.bios_only and not cfg.iso:
            raise LaunchError("nothing to boot: give iso (a disc image) or bios_only=True")
        if cfg.iso and not cfg.bios_only and not Path(cfg.iso).expanduser().is_file():
            raise LaunchError(f"no disc image at {cfg.iso}")
        ini_text = Path(cfg.ini).expanduser().read_text() if cfg.ini else MINIMAL_INI
        scratch = Path(os.path.realpath(self.dir / name))
        data = scratch / "data"
        root = data / "PCSX2"
        (root / "inis").mkdir(parents=True)
        (root / "bios").mkdir()
        for sub in set(FOLDERS.values()) - {"bios"}:
            (root / sub).mkdir(exist_ok=True)
        # The write root and the log live in the keep folder, outside everything
        # that is removed when the instance ends.
        write_root = Path(os.path.realpath(self.keep_dir)) / name
        write_root.mkdir(parents=True, exist_ok=True)
        log = write_root.with_name(name + ".log")
        self._marker_instances.append(name)
        self._write_marker()
        for f in sorted(bios_src.iterdir()):
            if f.is_file():
                shutil.copy2(f, root / "bios" / f.name)  # .nvm/.mec copies: the BIOS writes them
        for slot, card in sorted((cfg.cards or {}).items()):
            if int(slot) not in (1, 2) or not Path(card).expanduser().is_file():
                raise LaunchError(f"cards: {{1 | 2: an existing memory-card image}}, not {slot!r}: {card}")
            shutil.copy2(Path(card).expanduser(), root / "memcards" / f"Mcd{int(slot):03d}.ps2")  # PCSX2's default names
        k = len(self.instances)
        pine_slot = cfg.pine_slot if cfg.pine_slot is not None else (28011 if k == 0 else 28100 + k)
        (root / "inis" / "PCSX2.ini").write_text(
            _rewrite_ini(ini_text, root, cfg, pine_slot))
        port = cfg.port or _free_port(21512 + k)

        # Instance options go through the environment: a binary that predates an
        # option ignores an unknown variable, while an unknown -agentdbg-* flag would
        # make the Qt host show a modal "Unknown parameter" box.
        args = ["-datapath", str(data), "-nogui", "-logfile", str(log)]
        envs = {"PCSX2_MCP_PORT": str(port), "PCSX2_AGENTDBG_ROOT": str(write_root),
                "PCSX2_AGENTDBG_LEASE": str(cfg.lease_s), "PCSX2_AGENTDBG_NOPRESENT": "0" if cfg.present else "1"}
        if cfg.upstream_blocks:
            envs["PCSX2_AGENTDBG_UPSTREAM_BLOCKS"] = "1"
        if cfg.split_probe_blocks:
            envs["PCSX2_AGENTDBG_SPLIT_PROBE_BLOCKS"] = "1"
        if cfg.fastboot:
            args.append("-fastboot")
        if cfg.unlimited:
            args.append("-unlimited")
        if cfg.statefile:
            st = Path(cfg.statefile)
            if _tcc_guarded(st):
                local = scratch / st.name
                shutil.copy2(st, local)
                self._note_copy(local)
                st = local
            args += ["-statefile", str(st)]
        if cfg.elf:
            elf = Path(cfg.elf)
            if _tcc_guarded(elf):
                local = scratch / elf.name
                shutil.copy2(elf, local)
                self._note_copy(local)
                elf = local
            elf = Path(os.path.realpath(elf))  # see DEFAULT_SCRATCH
            args += ["-elf", str(elf)]
        args += list(cfg.extra_args)
        if cfg.bios_only:
            args.append("-bios")
        elif cfg.iso:
            iso = Path(cfg.iso).expanduser()
            if _tcc_guarded(iso):
                if not cfg.clone_iso:
                    raise LaunchError("the ISO is under ~/Documents; pass clone_iso=True (clone into scratch)")
                clone = self.dir / ("iso-" + iso.name)
                if not clone.exists():
                    _clone_file(iso, clone)
                    self._iso_clones.append(clone)
                iso = clone
            args.append(str(iso))
        t0 = time.monotonic()
        launched = time.time()
        stderr_log = log.with_name(name + ".stderr.log")
        proc = None
        if IS_MAC and app.suffix == ".app":
            pid = _spawn_macos(app, args, envs, data, cfg.visible, stderr_log)
        else:
            proc = _spawn_direct(binary, args, envs, cfg.visible, stderr_log)
            pid = proc.pid
        if not cfg.visible:
            _hide(pid)
        inst = Instance(name, port, pid, scratch, cfg, pine_slot, root=write_root, log=log)
        inst.proc, inst.launched = proc, launched
        self.instances[name] = inst
        if self.record is not None:     # recorded before anything can fail: the owner is always known
            self.record.add_emulator(name, pid, inst.start, port, pine_slot, scratch, cfg.lease_s)
        try:
            inst.client().wait_listening(60, alive=inst.alive)
            if not cfg.visible:
                _hide(pid)
            hello = inst.client().call("hello", timeout=30)
            served = hello.get("instance", {}).get("pid")
            if served != pid:
                raise LaunchError(f"port {port} is served by pid {served}, not by our emulator {pid} "
                                  "(another session's instance?)")
            vers = compatibility(hello.get("server_version"))
            if not vers["compatible"] and not cfg.allow_incompatible_engine:
                raise LaunchError(f"this client cannot drive the emulator build at {app}: {vers['note']}. The "
                                  "instance was shut down again (allow_incompatible_engine overrides)")
            inst.listen_s = time.monotonic() - t0
            info = json.dumps({**inst.info(), "session_id": self.id, "owner_pid": self.owner_pid,
                               "label": self.label}, indent=1)
            (scratch / "instance.json").write_text(info)
            write_root.with_name(name + ".json").write_text(info)
        except Exception as e:
            why = None if isinstance(e, LaunchError) else inst.process_report(8)
            res = inst.shutdown(5)
            del self.instances[name]
            if self.record is not None:
                self.record.remove_emulator(name)
            if not res.get("alive_after"):
                # The data folder (BIOS copies) goes; the log stays in the keep
                # folder until close, because it says why the launch failed.
                try:
                    cleanup.retire_scratch(self.dir, self.scratch_base, copies=self._copies, instances=[name],
                                           only_bios=self.retain_scratch)
                except Exception:  # noqa: BLE001
                    pass
            if why is not None:
                # Say what the emulator itself said: a launch that fails is mostly
                # a start-up problem that its log explains.
                tail = "\n    ".join(why.get("log_tail") or ["(the log is empty)"])
                raise LaunchError(f"instance {name} did not come up: {e}\n  process: pid {why.get('pid')}, "
                                  + ("alive at the time" if why.get("alive") else why.get("cause", "gone"))
                                  + f"\n  log: {why.get('log')}\n  last lines:\n    {tail}") from e
            raise
        return inst

    def _note_copy(self, path: Path) -> None:
        self._copies.append(str(path))
        if self.record is not None:
            self.record.data.setdefault("copies", []).append(str(path))
            self.record.save()

    def get(self, name: str) -> Instance:
        if name not in self.instances:
            raise LaunchError(f"no instance {name}")
        return self.instances[name]

    def shutdown(self, name: str) -> dict:
        """Shut one instance down.  Once its process is gone its disposable
        scratch is removed (`cleanup` in the result: bytes freed, and where its
        keepers are); what it wrote into its root stays."""
        self._check_owner(f"shutdown of instance {name}")
        inst = self.instances.pop(name)
        res = inst.shutdown()
        if not res.get("alive_after"):
            rep = self._retire([name])
            res["cleanup"] = {"freed_bytes": rep["freed_bytes"],
                              "kept_in": str(inst.root) if inst.root.is_dir() else None,
                              **({"keepers_in_scratch": rep["keepers"]} if rep["keepers"] else {}),
                              **({"refused": rep["refused"]} if rep["refused"] else {})}
            if self.record is not None:
                self.record.remove_emulator(name)
        return res


def sources_fingerprint(cfg: LaunchConfig) -> dict[str, str]:
    """SHA-256 of the read-only sources (prove they were not modified)."""
    files = [p for p in sorted(Path(cfg.bios_dir).iterdir()) if p.is_file()] if cfg.bios_dir else []
    if cfg.ini:
        files.append(Path(cfg.ini))
    return {str(p): _sha256(p) for p in files}
