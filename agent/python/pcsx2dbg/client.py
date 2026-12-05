# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: MIT
"""Client for the fork's DebugServer: protocol v1 (flat JSON lines) and the
AgentDebug v2 commands (nested JSON; optional raw "blob" payloads).

One TCP connection per Client; calls are serialised with a lock, so a Client can
be shared between threads. Replies come back in request order.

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


def default_min_free_gb() -> float | None:
    """$PCSX2_AGENT_MIN_FREE_GB: this machine's free-disk floor for captures, used
    when a `capture_start` request names none (the engine's own default is 20)."""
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
                 connect_timeout: float = 5.0):
        self.host, self.port, self.timeout = host, port, timeout
        self._lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._buf = b""
        self._connect_timeout = connect_timeout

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
            if self._sock is not None:
                try:
                    self._sock.close()
                finally:
                    self._sock = None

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
        with self._lock:
            for attempt in (0, 1):
                try:
                    self._connect()
                    assert self._sock is not None
                    self._sock.settimeout(timeout if timeout is not None else self.timeout)
                    self._sock.sendall(line)
                    reply = json.loads(self._read_line())
                    blob = None
                    if isinstance(reply, dict) and isinstance(reply.get("blob"), int):
                        blob = self._read_exact(reply["blob"])
                    return reply, blob
                except (ConnectionError, BrokenPipeError, ConnectionResetError):
                    # One reconnect for a dropped idle connection; never for a timeout
                    # (the command may have run).
                    if self._sock is not None:
                        self._sock.close()
                    self._sock = None
                    if attempt:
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
                raise RuntimeError("emulator exited before the DebugServer listened")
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
                   read_format: str = "base64", timeout_s: float = 120.0, **params: Any) -> dict:
        """One closed-loop step in one request (DebugServer 0.3.0, API.md "step_ticks").

        The VM must be paused. pad: {buttons, lx, ly, rx, ry, port} sets the v1 hold exactly as
        pad_set would ({clear: True} releases it; None keeps it). reads: [(addr, len) or
        (addr, len, space)]. The reply's "data" holds the reads decoded to bytes, in order."""
        req: dict[str, Any] = {"ticks": ticks, "timeout_s": timeout_s, "read_format": read_format, **params}
        if pad is not None:
            req["pad"] = pad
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
