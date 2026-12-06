# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: MIT
"""Client for the fork's DebugServer: protocol v1 (flat JSON lines) and the
AgentDebug v2 commands (nested JSON; optional raw "blob" payloads).

One TCP connection per Client; calls are serialised with a lock, so a Client can
be shared between threads. Replies come back in request order.

Busy or gone (0.7.0).  A request that gets no reply raises one of two errors,
each with an `info` dict that says what happened and what to do next:

  * EmulatorBusy (a TimeoutError): no reply within the timeout, but the
    emulator is there.  The command may still be running: `info` has the VM's
    state, whether it advances, and how to wait (`run_wait`) or interrupt
    (`halt`);
  * EmulatorGone (a ConnectionError): nothing answers on the port.  With a
    launcher Instance behind the client, `info` has the process's fate (exit
    status where the system gives one, a crash report, whether the lease ran
    out) and the last log lines.

After either, and after any other interruption of a request, the connection is
closed: the reply that comes too late dies with it, so no later request can
read it as its own answer.

    from pcsx2dbg.client import Client
    c = Client(21512)
    print(c.call("hello"))
    r = c.call("run", until={"vsyncs": 60})
    data = c.call_blob("mem_read", addr=0x100000, len=0x10000, **{"as": "blob"})[1]
"""
from __future__ import annotations

import json
import os
import socket
import threading
import time
from typing import Any


from ._version import MIN_ENGINE, __version__


def version_tuple(v: str | None) -> tuple[int, ...]:
    """"0.6.0" -> (0, 6, 0); anything unparsable -> ()."""
    try:
        return tuple(int(x) for x in str(v).split(".")[:3])
    except ValueError:
        return ()


def compatibility(engine_version: str | None) -> dict:
    """How this client (pcsx2dbg.__version__) fits an engine's `server_version`
    (agent/docs/API.md, "Versions"): {client, engine, same, compatible, note}.

    The engine, the client and the MCP server share one version number.  The
    same MAJOR.MINOR is the tested pair.  A newer engine with the same MAJOR is
    compatible (the engine only adds).  An older engine is compatible down to
    MIN_ENGINE, minus the commands and reply keys it does not have yet.  Any
    other pair is not supported."""
    mine, eng = version_tuple(__version__), version_tuple(engine_version)
    out = {"client": __version__, "engine": engine_version, "same": bool(eng) and mine[:2] == eng[:2],
           "compatible": True, "note": None}
    if not eng:
        out.update(compatible=False, note="the engine reports no usable server_version: not this fork's DebugServer?")
    elif out["same"]:
        pass
    elif eng[:1] != mine[:1]:
        out.update(compatible=False, note=f"engine {engine_version} and client {__version__} differ in MAJOR: "
                                          "use the client from the engine's source tree")
    elif eng[:2] > mine[:2]:
        out["note"] = (f"the engine ({engine_version}) is newer than this client ({__version__}): it works, but the "
                       "client does not know the engine's newer commands; update the client (pip install -e agent/python)")
    elif eng[:2] >= MIN_ENGINE:
        out["note"] = (f"the engine ({engine_version}) is older than this client ({__version__}): commands and reply "
                       "keys added since are missing (the engine answers 'Unknown command'); rebuild the emulator "
                       "from this tree (agent/docs/BUILD.md)")
    else:
        out.update(compatible=False, note=f"the engine ({engine_version}) is older than {MIN_ENGINE[0]}.{MIN_ENGINE[1]}, "
                                          f"the oldest this client ({__version__}) drives: rebuild the emulator")
    return out


class AgentDebugError(RuntimeError):
    """The server replied {"ok": false, ...}."""

    def __init__(self, reply: dict):
        super().__init__(reply.get("error", json.dumps(reply)))
        self.reply = reply


class EmulatorBusy(TimeoutError):
    """No reply within the timeout, but the emulator is alive: it is busy (a
    long run, a big save, a loaded host), or stuck.  `info`: {error: "busy",
    message, cmd, waited_s, responding, state?, advancing?, run_in_progress?,
    run_seq?, process?, next: [what to do]}."""

    def __init__(self, info: dict):
        super().__init__(info.get("message", "the emulator is busy"))
        self.info = info


class EmulatorGone(ConnectionError):
    """Nothing answers on the DebugServer's port: the emulator exited, crashed,
    was killed, or never started.  `info`: {error: "gone", message, cmd,
    process? {pid, alive, exit, cause, crash_reports, log, log_tail}, next}."""

    def __init__(self, info: dict):
        super().__init__(info.get("message", "the emulator is gone"))
        self.info = info


# Commands that start or wait for a run inside the emulator: it goes on after
# the client stopped waiting.
_RUN_COMMANDS = {"run", "step_ticks", "restore_frame", "run_wait", "continue", "step", "step_over"}


def _brief(obj: dict, limit: int = 160) -> str:
    """A request in one short line, for error messages (never the payloads)."""
    params = {k: v for k, v in obj.items() if k not in ("cmd", "hex", "entries", "ports", "reads", "spans")}
    s = obj.get("cmd", "?") + (" " + json.dumps(params, separators=(",", ":"), default=str) if params else "")
    return s if len(s) <= limit else s[:limit - 3] + "..."


def default_min_free_gb() -> float | None:
    """$PCSX2_AGENT_MIN_FREE_GB: this machine's free-disk floor for captures, used
    when a `capture_start` request names none (the engine's own default is 2;
    a capture that names max_frames must also fit above the floor)."""
    v = os.environ.get("PCSX2_AGENT_MIN_FREE_GB")
    if not v:
        return None
    try:
        gb = float(v)
    except ValueError:
        raise ValueError(f"PCSX2_AGENT_MIN_FREE_GB must be a number of GiB, not {v!r}") from None
    if gb < 0:
        raise ValueError("PCSX2_AGENT_MIN_FREE_GB must not be negative")
    return gb


def _with_defaults(obj: dict) -> dict:
    if obj.get("cmd") == "capture_start" and "min_free_gb" not in obj:
        gb = default_min_free_gb()
        if gb is not None:
            return {**obj, "min_free_gb": gb}
    return obj


class Client:
    def __init__(self, port: int = 21512, host: str = "127.0.0.1", timeout: float = 600.0,
                 connect_timeout: float = 5.0, process_report=None):
        self.host, self.port, self.timeout = host, port, timeout
        self._lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._buf = b""
        self._connect_timeout = connect_timeout
        # process_report: () -> {pid, alive, exit?, cause?, crash_reports?, log, log_tail}
        # (launcher.Instance.process_report): what became of the emulator process.
        self.process_report = process_report

    # ------------------------------------------------------------ transport
    def _connect(self):
        if self._sock is None:
            s = socket.create_connection((self.host, self.port), timeout=self._connect_timeout)
            s.settimeout(self.timeout)
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self._sock = s
            self._buf = b""

    def close(self):
        with self._lock:
            self._drop()

    def _drop(self) -> None:
        """Close the connection and forget what was buffered: whatever the
        server still sends on it (a late reply) is never read."""
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        self._sock = None
        self._buf = b""

    # ------------------------------------------------------------ busy or gone
    def _process(self) -> dict | None:
        if self.process_report is None:
            return None
        try:
            return self.process_report()
        except Exception as e:  # noqa: BLE001
            return {"error": f"{type(e).__name__}: {e}"}

    def _probe(self, timeout: float = 3.0) -> dict:
        """Ask the DebugServer on a connection of its own (the server has one
        thread per connection, so a command that blocks ours does not block
        this).  {listening, responding, heartbeat?, state?, advancing?}."""
        out: dict = {"listening": False, "responding": False}
        try:
            s = socket.create_connection((self.host, self.port), timeout=min(timeout, self._connect_timeout))
        except OSError as e:
            out["connect_error"] = f"{type(e).__name__}: {e}"
            return out
        out["listening"] = True
        try:
            s.settimeout(timeout)
            f = s.makefile("rwb")

            def ask(cmd: str) -> dict:
                f.write(json.dumps({"cmd": cmd}).encode() + b"\n")
                f.flush()
                line = f.readline()
                if not line:
                    raise ConnectionError("closed")
                return json.loads(line)
            hb = ask("heartbeat")            # answered by the connection's own thread
            out["responding"] = True
            time.sleep(0.25)
            hb2 = ask("heartbeat")
            if "vsync" in hb and "vsync" in hb2:
                out["advancing"] = hb2["vsync"] > hb["vsync"]
                out["vsync"] = hb2["vsync"]
            try:
                st = ask("state")            # may wait for the CPU thread
                out["state"] = {k: st[k] for k in ("vm", "paused", "pc", "vsync", "tick", "run_seq", "last_stop_seq",
                                                   "capture_active", "capture_frame") if k in st}
            except (OSError, ValueError):
                out["state_error"] = f"`state` did not answer within {timeout:.0f} s (the CPU thread is occupied)"
        except (OSError, ValueError) as e:
            out["probe_error"] = f"{type(e).__name__}: {e}"
        finally:
            try:
                s.close()
            except OSError:
                pass
        return out

    def _gone(self, obj: dict, why: str, proc: dict | None) -> EmulatorGone:
        info: dict = {"error": "gone", "cmd": _brief(obj), "port": self.port}
        if proc is not None:
            info["process"] = proc
        if proc is not None and proc.get("alive") is False:
            msg = (f"the emulator (pid {proc.get('pid')}) is gone: " + (proc.get("cause") or "it exited")
                   + f". It did not answer `{obj.get('cmd')}` ({why})")
            nxt = ["read process.log_tail (the last lines of its log) and process.crash_reports",
                   "launch a new instance (pcsx2_launch / Session.launch); states, captures and other files it "
                   "wrote are still in its root"]
        else:
            msg = (f"nothing answers on the DebugServer port {self.port} ({why}): the emulator exited, was "
                   "killed, or never started")
            nxt = ["check what runs: pcsx2_sessions / `python3 -m pcsx2dbg.sessions list`",
                   "launch a new instance (pcsx2_launch / Session.launch), or attach to the right port"]
        info.update(message=msg, next=nxt)
        return EmulatorGone(info)

    def _no_reply(self, obj: dict, waited: float, why: str) -> Exception:
        """The error for a request that got no reply: busy or gone."""
        probe = self._probe()
        proc = self._process()
        alive = proc.get("alive") if proc else None
        if not probe["listening"] and alive is not True:
            return self._gone(obj, why, proc)
        cmd = obj.get("cmd", "?")
        info: dict = {"error": "busy", "cmd": _brief(obj), "waited_s": round(waited, 1), "port": self.port,
                      "responding": probe["responding"]}
        for k in ("state", "advancing", "state_error"):
            if k in probe:
                info[k] = probe[k]
        if proc is not None:
            info["process"] = {k: proc[k] for k in ("pid", "alive") if k in proc}
        st = probe.get("state") or {}
        nxt: list[str] = []
        if not probe["responding"]:
            what = ("its DebugServer does not answer either (the host is overloaded, or the emulator is stuck)"
                    if probe["listening"] else "its port does not accept connections, but the process is alive")
            nxt += ["wait and ask again (state / pcsx2_state_info); every request renews the lease",
                    "if it stays silent, shut the instance down (pcsx2_shutdown: the launcher signals only the "
                    "PID it recorded) and launch a new one"]
        elif cmd in _RUN_COMMANDS:
            running = st.get("paused") is False
            seq = st.get("run_seq")
            info["run_in_progress"] = bool(running)
            if seq is not None:
                info["run_seq"] = seq
            if running:
                what = "the run it started goes on inside the emulator" + (
                    "" if probe.get("advancing", True) else ", but the vsync counter is not advancing")
                nxt += [f"wait for it: run_wait {{run_seq: {seq if seq is not None else 0}, timeout_s: N}} "
                        "(pcsx2_run_wait) returns its stop",
                        "interrupt it: halt (pcsx2_halt) stops at the next vsync boundary",
                        "next time give the call a longer timeout_s, or start it with async:true and use run_wait"]
            else:
                what = "the VM is paused now: the run ended after the client stopped waiting"
                nxt += [f"its stop: run_wait {{run_seq: {seq if seq is not None else 0}}} (pcsx2_run_wait) "
                        "returns it at once", "state (pcsx2_state_info) shows where the VM stands"]
        else:
            what = "the command may still be carried out"
            nxt += ["check its effect before repeating it (state / pcsx2_state_info; the file it writes)",
                    "call again with a longer timeout if it was only slow"]
        info["message"] = (f"no reply to `{cmd}` within {waited:.0f} s ({why}), but the emulator is alive: {what}. "
                           "The connection was reset, so the late reply is discarded and cannot be mistaken for "
                           "the answer to a later request")
        info["next"] = nxt
        return EmulatorBusy(info)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _read_line(self) -> bytes:
        assert self._sock is not None
        while b"\n" not in self._buf:
            chunk = self._sock.recv(1 << 20)
            if not chunk:
                raise ConnectionError("DebugServer closed the connection")
            self._buf += chunk
        line, self._buf = self._buf.split(b"\n", 1)
        return line

    def _read_exact(self, n: int) -> bytes:
        assert self._sock is not None
        out = bytearray(self._buf[:n])
        self._buf = self._buf[n:]
        while len(out) < n:
            chunk = self._sock.recv(min(1 << 22, n - len(out)))
            if not chunk:
                raise ConnectionError("DebugServer closed the connection mid-blob")
            out += chunk
        return bytes(out)

    def request(self, obj: dict, timeout: float | None = None) -> tuple[dict, bytes | None]:
        """Sends one request object; returns (reply, blob-or-None). Never raises on ok:false."""
        obj = _with_defaults(obj)
        line = json.dumps(obj, separators=(",", ":")).encode() + b"\n"
        limit = timeout if timeout is not None else self.timeout
        with self._lock:
            for attempt in (0, 1):
                reused = self._sock is not None
                t0 = time.monotonic()
                try:
                    self._connect()
                    assert self._sock is not None
                    self._sock.settimeout(limit)
                    self._sock.sendall(line)
                    reply = json.loads(self._read_line())
                    blob = None
                    if isinstance(reply, dict) and isinstance(reply.get("blob"), int):
                        blob = self._read_exact(reply["blob"])
                    return reply, blob
                except TimeoutError:
                    # No reply in time.  Never resent (the command may have run), and
                    # the connection goes: its late reply must not answer a later request.
                    connected = self._sock is not None
                    self._drop()
                    waited = time.monotonic() - t0
                    why = (f"client timeout {limit:.0f} s" if connected
                           else f"no connection within {self._connect_timeout:.0f} s")
                    raise self._no_reply(obj, waited, why) from None
                except (ConnectionError, BrokenPipeError, ConnectionResetError) as e:
                    self._drop()
                    # One reconnect for a connection that was already open and had
                    # been dropped while idle; a fresh connection that fails is final.
                    if reused and not attempt:
                        continue
                    err = self._no_reply(obj, time.monotonic() - t0, f"{type(e).__name__}: {e}")
                    raise err from None
                except BaseException:
                    # Interrupted mid-request (KeyboardInterrupt, a bad reply line): a
                    # half-read reply must not be left for the next request.
                    self._drop()
                    raise
        raise AssertionError("unreachable")

    # ------------------------------------------------------------ API
    def call(self, cmd: str, check: bool = True, timeout: float | None = None, **params: Any) -> dict:
        reply, _ = self.request({"cmd": cmd, **params}, timeout=timeout)
        if check and not reply.get("ok", False):
            raise AgentDebugError(reply)
        return reply

    def call_blob(self, cmd: str, check: bool = True, timeout: float | None = None,
                  **params: Any) -> tuple[dict, bytes | None]:
        reply, blob = self.request({"cmd": cmd, **params}, timeout=timeout)
        if check and not reply.get("ok", False):
            raise AgentDebugError(reply)
        return reply, blob

    def versions(self) -> dict:
        """compatibility() of this client with the connected engine (one `hello`)."""
        return compatibility(self.call("hello").get("server_version"))

    # ------------------------------------------------------------ helpers
    def wait_listening(self, timeout: float = 60.0, alive=None) -> float:
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            if alive is not None and not alive():
                raise self._gone({"cmd": "hello"}, "the emulator exited before the DebugServer listened",
                                 self._process())
            try:
                socket.create_connection((self.host, self.port), timeout=0.5).close()
                return time.monotonic() - t0
            except OSError:
                time.sleep(0.1)
        raise TimeoutError(f"DebugServer did not listen on {self.port} within {timeout:.0f} s")

    def wait_vm(self, timeout: float = 120.0) -> dict:
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            st = self.call("state")
            if st.get("vm"):
                return st
            time.sleep(0.1)
        raise TimeoutError("VM did not start")

    def step_ticks(self, ticks: int = 1, pad: dict | None = None, reads=None, hash=None,
                   read_format: str = "base64", timeout_s: float = 120.0, pads: dict | None = None,
                   **params: Any) -> dict:
        """One closed-loop step in one request (DebugServer 0.3.0, API.md "step_ticks").

        The VM must be paused. pad: {buttons, lx, ly, rx, ry, port} sets the v1 hold exactly as
        pad_set would ({clear: True} releases it; None keeps it). pads (engine 0.11.0): holds on
        several pad slots at once, {slot: {buttons, lx, ly, rx, ry} | {clear: True}}; slots that
        are not named keep theirs. reads: [(addr, len) or (addr, len, space)]. The reply's "data"
        holds the reads decoded to bytes, in order."""
        req: dict[str, Any] = {"ticks": ticks, "timeout_s": timeout_s, "read_format": read_format, **params}
        if pad is not None:
            req["pad"] = pad
        if pads is not None:
            req["pads"] = {str(k): v for k, v in pads.items()}
        if reads:
            req["reads"] = [list(r) for r in reads]
        if hash is not None:
            req["hash"] = hash
        r = self.call("step_ticks", timeout=timeout_s + 30, **req)
        if "reads" in r:
            if r.get("read_format") == "base64":
                import base64
                r["data"] = [base64.b64decode(x) for x in r["reads"]]
            else:
                r["data"] = [bytes.fromhex(x) for x in r["reads"]]
        return r

    def read(self, addr: int, length: int, space: str = "ee") -> bytes:
        _, blob = self.call_blob("mem_read", addr=addr, len=length, space=space, **{"as": "blob"})
        return blob or b""

    def u32(self, addr: int, space: str = "ee") -> int:
        return int.from_bytes(self.read(addr, 4, space), "little")
