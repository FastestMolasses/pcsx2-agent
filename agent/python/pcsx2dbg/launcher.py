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
  PCSX2_AGENT_SCRATCH   scratch base (default: <temp dir>/pcsx2-agent)
  PCSX2_AGENT_LOCK      run lock directory (default: <temp dir>/pcsx2-agent.lock)
  PCSX2_AGENT_PROTECTED more folders that must never be used as scratch
                        (os.pathsep separated)
  PCSX2_AGENT_DISPLAY   Linux: the X display of a virtual server for hidden runs

Safety rules enforced here (see agent/docs/SAFETY.md):
  * every instance gets its own scratch data directory (-datapath) built from
    READ-ONLY copies of the BIOS folder and the base ini; the user's own
    emulator data, memory cards and save slots are never opened for writing;
  * the AgentDebug write root (-agentdbg-root) is the instance's scratch "root"
    folder: the emulator refuses file writes anywhere else;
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

from .client import Client
from .sessions import (OwnershipError, RunLock, SessionRecord, default_label, default_lock, default_scratch,
                       new_token, owner_identity, proc_alive, proc_start, terminate_pid, token_sha)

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


def protected_dirs() -> list[Path]:
    """The human's own emulator data: never written, never used as scratch."""
    home = Path.home()
    out = [home / "Library/Application Support/PCSX2",                               # macOS
           Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config") / "PCSX2",    # Linux
           home / "Documents" / "PCSX2"]                                                 # Windows
    out += [Path(x).expanduser() for x in os.environ.get("PCSX2_AGENT_PROTECTED", "").split(os.pathsep) if x]
    return out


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
    mtvu: bool | None = None                 # override [EmuCore/Speedhacks] vuThread
    pads: int | None = None                  # 1 or 2: DualShock 2 controllers in ports 1..N, none in the others
                                             # (None: as the ini says; PCSX2's default is one, in port 1)
    upstream_blocks: bool = False            # A/B only: upstream block shapes (cache-history-dependent timing)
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
    if cfg.rtc:
        m = re.match(r"(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2}):(\d{2})", cfg.rtc)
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


def _spawn_macos(app: Path, args: list[str], envs: dict[str, str], data: Path, visible: bool) -> int:
    """LaunchServices start of a .app bundle (hidden: -g -j). `open` does not
    report the PID, so it is found by this instance's unique -datapath."""
    env = [x for k, v in envs.items() for x in ("--env", f"{k}={v}")]
    flags = ["-n"] if visible else ["-g", "-j", "-n"]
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


def _spawn_direct(binary: Path, args: list[str], envs: dict[str, str], visible: bool) -> int:
    """Start the executable directly (Linux, Windows, or a bare macOS binary).
    UNVERIFIED on Linux and Windows."""
    env = dict(os.environ, **envs)
    kw: dict = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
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
    return subprocess.Popen([str(binary), *args], env=env, **kw).pid


class Instance:
    def __init__(self, name: str, port: int, pid: int, scratch: Path, cfg: LaunchConfig, pine_slot: int,
                 start: str | None = None):
        self.name, self.port, self.pid, self.scratch, self.cfg = name, port, pid, scratch, cfg
        self.pine_slot = pine_slot
        self.start = start if start is not None else proc_start(pid)   # PID + start time = this process
        self.root = scratch / "root"
        self.data = scratch / "data"
        self.log = scratch / "emulator.log"
        self._client: Client | None = None

    def client(self) -> Client:
        if self._client is None:
            self._client = Client(self.port)
        return self._client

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
        if self.is_ours():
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
        res["alive_after"] = self.alive()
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
    that lock (recorded, never released here)."""

    def __init__(self, scratch_base: Path = DEFAULT_SCRATCH, lock: Path | None = DEFAULT_LOCK,
                 session_id: str | None = None, label: str | None = None, token: str | None = None,
                 lock_wait: float = 0.0, held_lock: Path | None = None):
        self.scratch_base = Path(scratch_base)
        self.lock = Path(lock) if lock else None
        self.held_lock = Path(held_lock) if held_lock else None
        self.lock_wait = lock_wait
        self.id = session_id or (time.strftime("%Y%m%d-%H%M%S-") + f"{os.getpid()}-{os.urandom(2).hex()}")
        self.dir = self.scratch_base / self.id
        self.label = label or default_label()
        self.token = token or new_token()
        self.owner_pid = os.getpid()
        self.record: SessionRecord | None = None
        self.instances: dict[str, Instance] = {}
        self._locked = False
        self._runlock: RunLock | None = None
        self._iso_clones: list[Path] = []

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
        for p in protected_dirs():
            if _under(self.scratch_base, p):
                raise LaunchError(f"scratch inside protected user data: {p}")
        if self.lock:
            rl = RunLock(self.lock, self.label, self.token, self.id)
            try:
                rl.acquire(self.lock_wait)
            except TimeoutError as e:
                # the text "run lock held" is matched by callers that poll
                raise LaunchError(str(e)) from None
            self._runlock, self._locked = rl, True
        try:
            self.dir.mkdir(parents=True, exist_ok=False)
            self.record = SessionRecord.create(
                self.scratch_base, self.id, Path(os.path.realpath(self.dir)), owner_identity(self.label),
                token_sha(self.token), self.lock if self._locked else self.held_lock,
                lock_held_by="caller" if (self.held_lock and not self._locked) else None)
        except BaseException:
            self._release_lock()
            raise

    def _release_lock(self) -> str | None:
        if self._locked and self._runlock is not None:
            self._locked = False
            try:
                self._runlock.release()
            except OwnershipError as e:
                return str(e)
        return None

    def info(self) -> dict:
        return {"session_id": self.id, "dir": str(self.dir), "owner_pid": self.owner_pid, "label": self.label,
                "record": str(self.record.path) if self.record else None,
                "lock": str(self.lock) if self._locked else None,
                "instances": {n: i.info() for n, i in self.instances.items()}}

    def close(self) -> list[dict]:
        if self.record is None and not self._locked and not self.instances:
            return []
        self._check_owner("close")
        out = []
        for inst in list(self.instances.values()):
            out.append(inst.shutdown())
        self.instances.clear()
        for clone in self._iso_clones:
            if clone.exists() and not clone.is_symlink():
                clone.unlink()
        self._iso_clones.clear()
        if self.record is not None:
            self.record.delete()
            self.record = None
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
        if not re.match(r"^[A-Za-z0-9_.-]{1,40}$", name):
            raise LaunchError("instance names: letters, digits, _ . - (max 40)")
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
        (scratch / "root").mkdir()
        for f in sorted(bios_src.iterdir()):
            if f.is_file():
                shutil.copy2(f, root / "bios" / f.name)  # .nvm/.mec copies: the BIOS writes them
        k = len(self.instances)
        pine_slot = cfg.pine_slot if cfg.pine_slot is not None else (28011 if k == 0 else 28100 + k)
        (root / "inis" / "PCSX2.ini").write_text(
            _rewrite_ini(ini_text, root, cfg, pine_slot))
        port = cfg.port or _free_port(21512 + k)

        # Instance options go through the environment: a binary that predates an
        # option ignores an unknown variable, while an unknown -agentdbg-* flag would
        # make the Qt host show a modal "Unknown parameter" box.
        args = ["-datapath", str(data), "-nogui", "-logfile", str(scratch / "emulator.log")]
        envs = {"PCSX2_MCP_PORT": str(port), "PCSX2_AGENTDBG_ROOT": str(scratch / "root"),
                "PCSX2_AGENTDBG_LEASE": str(cfg.lease_s), "PCSX2_AGENTDBG_NOPRESENT": "0" if cfg.present else "1"}
        if cfg.upstream_blocks:
            envs["PCSX2_AGENTDBG_UPSTREAM_BLOCKS"] = "1"
        if cfg.fastboot:
            args.append("-fastboot")
        if cfg.unlimited:
            args.append("-unlimited")
        if cfg.statefile:
            st = Path(cfg.statefile)
            if _tcc_guarded(st):
                local = scratch / st.name
                shutil.copy2(st, local)
                st = local
            args += ["-statefile", str(st)]
        if cfg.elf:
            elf = Path(cfg.elf)
            if _tcc_guarded(elf):
                local = scratch / elf.name
                shutil.copy2(elf, local)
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
        if IS_MAC and app.suffix == ".app":
            pid = _spawn_macos(app, args, envs, data, cfg.visible)
        else:
            pid = _spawn_direct(binary, args, envs, cfg.visible)
        if not cfg.visible:
            _hide(pid)
        inst = Instance(name, port, pid, scratch, cfg, pine_slot)
        self.instances[name] = inst
        if self.record is not None:     # recorded before anything can fail: the owner is always known
            self.record.add_emulator(name, pid, inst.start, port, pine_slot, scratch, cfg.lease_s)
        try:
            inst.client().wait_listening(60, alive=inst.alive)
            if not cfg.visible:
                _hide(pid)
            served = inst.client().call("hello", timeout=30).get("instance", {}).get("pid")
            if served != pid:
                raise LaunchError(f"port {port} is served by pid {served}, not by our emulator {pid} "
                                  "(another session's instance?)")
            inst.listen_s = time.monotonic() - t0
            (scratch / "instance.json").write_text(json.dumps(
                {**inst.info(), "session_id": self.id, "owner_pid": self.owner_pid, "label": self.label},
                indent=1))
        except Exception:
            inst.shutdown(5)
            del self.instances[name]
            if self.record is not None:
                self.record.remove_emulator(name)
            raise
        return inst

    def get(self, name: str) -> Instance:
        if name not in self.instances:
            raise LaunchError(f"no instance {name}")
        return self.instances[name]

    def shutdown(self, name: str) -> dict:
        self._check_owner(f"shutdown of instance {name}")
        inst = self.instances.pop(name)
        res = inst.shutdown()
        if self.record is not None:
            self.record.remove_emulator(name)
        return res


def sources_fingerprint(cfg: LaunchConfig) -> dict[str, str]:
    """SHA-256 of the read-only sources (prove they were not modified)."""
    files = [p for p in sorted(Path(cfg.bios_dir).iterdir()) if p.is_file()] if cfg.bios_dir else []
    if cfg.ini:
        files.append(Path(cfg.ini))
    return {str(p): _sha256(p) for p in files}
