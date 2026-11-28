"""Shared bridge client for lua/bridge*.lua (mGBA scripting bridge, NDJSON-RPC over TCP).

Protocol (newline-delimited JSON-RPC):
    request:  {"id":N,"method":"name","params":{...}}
    response: {"id":N,"result":...} or {"id":N,"error":{"code":..,"message":..}}

Path-B hygiene rules (PLAN.md §13.3) are enforced here in the client:
  * every file-touching request (screenshot, save_state with path) MUST carry an
    absolute path under an R1-allowed dir (project root or D:\\tmp).

This module is the single implementation used by both:
  * the CLI wrapper (tools/bridge_client.py), and
  * the persistent session layer (src/mgba_mcp/session.py).
"""
from __future__ import annotations

import json
import os
import socket
import time
from pathlib import Path

from .emulator import PROJECT_ROOT

ROOT = PROJECT_ROOT
ALLOWED_DIRS = (ROOT, Path("D:\\tmp"))


def assert_r1_path(p: str) -> str:
    """Enforce PLAN.md R1: file-touching requests must target root or D:\\tmp."""
    ap = Path(os.path.normpath(p))
    if not ap.is_absolute():
        raise ValueError(f"path must be absolute (R1 hygiene): {p!r}")
    for allowed in ALLOWED_DIRS:
        try:
            ap.relative_to(allowed)
            return str(ap)
        except ValueError:
            continue
    raise ValueError(f"path not under an R1-allowed dir ({[str(a) for a in ALLOWED_DIRS]}): {p!r}")


class BridgeError(RuntimeError):
    def __init__(self, code: int | None, message: str):
        super().__init__(f"bridge error {code}: {message}")
        self.code = code


class BridgeClient:
    def __init__(self, host: str = "127.0.0.1", port: int = 8765, timeout: float = 10.0):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.sock: socket.socket | None = None
        self.buf = b""
        self._next_id = 1

    # ── transport ────────────────────────────────────────────────────────────
    def connect(self, wait_s: float = 30.0):
        """Connect, retrying until the bridge's accept loop picks us up."""
        deadline = time.time() + wait_s
        last_err: Exception | None = None
        while time.time() < deadline:
            try:
                self.sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
                return
            except OSError as e:
                last_err = e
                time.sleep(0.5)
        raise RuntimeError(f"could not connect to bridge at {self.host}:{self.port}: {last_err}")

    def close(self):
        if self.sock is not None:
            try:
                self.sock.close()
            finally:
                self.sock = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # ── RPC core ─────────────────────────────────────────────────────────────
    def rpc(self, method: str, params: dict | None = None) -> object:
        assert self.sock is not None, "call connect() first"
        rid = self._next_id
        self._next_id += 1
        req = {"id": rid, "method": method}
        if params is not None:
            req["params"] = params
        self.sock.sendall(json.dumps(req).encode("utf-8") + b"\n")

        deadline = time.time() + self.timeout
        while time.time() < deadline:
            nl = self.buf.find(b"\n")
            if nl != -1:
                line, self.buf = self.buf[:nl], self.buf[nl + 1:]
                resp = json.loads(line.decode("utf-8"))
                if resp.get("id") == rid:
                    if "error" in resp and resp["error"] is not None:
                        err = resp["error"]
                        raise BridgeError(err.get("code"), str(err.get("message")))
                    return resp.get("result")
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("bridge socket closed")
            self.buf += chunk
        raise TimeoutError(f"no response for {method!r} within {self.timeout}s")

    # ── typed wrappers (bridge handlers) ─────────────────────────────────────
    def ping(self) -> str:
        return self.rpc("ping")

    def get_info(self) -> dict:
        return self.rpc("get_info") or {}

    # Memory access accepts either an absolute `address` or a memory domain
    # (`domain` + offset; the bridge resolves base+offset, see TOOL.md §3.5).
    def _mem_params(self, address: int | None, domain: str | None, offset: int = 0) -> dict:
        if domain is not None:
            assert address is None, "provide exactly one of address or domain"
            return {"domain": domain, "offset": int(offset)}
        assert address is not None, "address required (or domain+offset)"
        return {"address": address}

    def read8(self, address: int = None, *, domain: str | None = None, offset: int = 0) -> int:
        return self.rpc("read8", self._mem_params(address, domain, offset))

    def read16(self, address: int = None, *, domain: str | None = None, offset: int = 0) -> int:
        return self.rpc("read16", self._mem_params(address, domain, offset))

    def read32(self, address: int = None, *, domain: str | None = None, offset: int = 0) -> int:
        return self.rpc("read32", self._mem_params(address, domain, offset))

    def write8(self, address: int = None, value: int = None, *, domain: str | None = None, offset: int = 0):
        assert value is not None, "value required"
        return self.rpc("write8", {**self._mem_params(address, domain, offset), "value": value & 0xFF})

    def write16(self, address: int = None, value: int = None, *, domain: str | None = None, offset: int = 0):
        assert value is not None, "value required"
        return self.rpc("write16", {**self._mem_params(address, domain, offset), "value": value & 0xFFFF})

    def write32(self, address: int = None, value: int = None, *, domain: str | None = None, offset: int = 0):
        assert value is not None, "value required"
        return self.rpc("write32", {**self._mem_params(address, domain, offset), "value": value & 0xFFFFFFFF})

    def read_range(self, address: int = None, length: int = 256, *, domain: str | None = None, offset: int = 0) -> list[int]:
        assert 1 <= length <= 4096, "bridge caps read_range at 4096 bytes"
        return self.rpc("read_range", {**self._mem_params(address, domain, offset), "length": length}) or []

    def write_range(self, address: int, data: bytes | list[int]):
        if isinstance(data, (bytes, bytearray)):
            data = list(data)
        assert 1 <= len(data) <= 4096, "bridge caps write_range at 4096 bytes"
        return self.rpc("write_range", {"address": address, "bytes": data})

    def press_buttons(self, buttons: list[str], frames: int = 5, release_frames: int = 1):
        """NOTE: dead on the FINAL build (V18: emu:setKeys 'invoking failed'). Kept for API parity."""
        return self.rpc("press_buttons", {"buttons": buttons, "frames": frames, "release_frames": release_frames})

    def screenshot(self, path: str) -> str:
        ap = assert_r1_path(path)
        res = self.rpc("screenshot", {"path": ap})
        return res if isinstance(res, str) else ap

    def save_state(self, slot: int | None = None, path: str | None = None):
        params = {}
        if slot is not None:
            params["slot"] = int(slot)
        if path is not None:
            params["path"] = assert_r1_path(path)
        return self.rpc("save_state", params)

    def load_state(self, slot: int | None = None, path: str | None = None):
        params = {}
        if slot is not None:
            params["slot"] = int(slot)
        if path is not None:
            params["path"] = assert_r1_path(path)
        return self.rpc("load_state", params)

    def dump_range(self, address: int = None, length: int = 256, path: str | None = None,
                   *, domain: str | None = None, offset: int = 0) -> dict:
        """New bridge command (bridge_ext.lua): dump [address, address+length) to a
        relative file path in mGBA's cwd; returns {'bytes_written': N, 'path': path}."""
        assert path is not None, "path required (relative to mGBA cwd)"
        return self.rpc("dump_range", {**self._mem_params(address, domain, offset),
                                       "length": length, "path": path})

    def advance_frames(self, count: int) -> object:
        """NOTE: dead on the FINAL build (V18: no working frame-advance API)."""
        return self.rpc("advance_frames", {"count": count})

    def pause(self):
        return self.rpc("pause")

    def unpause(self):
        return self.rpc("unpause")

    def reset(self):
        return self.rpc("reset")

    # ── Full API coverage (TOOL.md §3.5): one wrapper per documented Core method ───
    # All of these are pcall-guarded on the bridge: methods dead in this build raise
    # BridgeError with a "capability_unavailable:" message (structured capability error).

    def set_keys(self, keys: int):
        return self.rpc("set_keys", {"keys": keys})

    def get_keys(self) -> int:
        return self.rpc("get_keys")

    def get_key(self, key: int) -> int:
        return self.rpc("get_key", {"key": key})

    def add_key(self, key: int):
        return self.rpc("add_key", {"key": key})

    def add_keys(self, keys: int):
        return self.rpc("add_keys", {"keys": keys})

    def clear_key(self, key: int):
        return self.rpc("clear_key", {"key": key})

    def clear_keys(self, keys: int):
        return self.rpc("clear_keys", {"keys": keys})

    def run_frame(self):
        """NOTE: dead on the FINAL build (V18/V34). Also note that a synchronous
        runFrame() from inside the frame callback may deadlock on builds where it works."""
        return self.rpc("run_frame")

    def step(self):
        """NOTE: dead on the FINAL build (V34)."""
        return self.rpc("step")

    def current_frame(self) -> int:
        return self.rpc("current_frame")

    def frame_cycles(self) -> int:
        return self.rpc("frame_cycles")

    def frequency(self) -> int:
        return self.rpc("frequency")

    def get_game_title(self):
        return self.rpc("get_game_title")

    def get_game_code(self):
        return self.rpc("get_game_code")

    def platform(self) -> int:
        return self.rpc("platform")

    def rom_size(self) -> int:
        return self.rpc("rom_size")

    def checksum(self, ctype: int = 0):
        return self.rpc("checksum", {"type": ctype})

    def save_state_file(self, path: str, flags: int = 31):
        return self.rpc("save_state_file", {"path": assert_r1_path(path), "flags": flags})

    def load_state_file(self, path: str, flags: int = 29):
        return self.rpc("load_state_file", {"path": assert_r1_path(path), "flags": flags})

    def save_state_buffer(self, path: str, flags: int = 31):
        """Save state to a buffer; the buffer is written by the bridge to `path` (relative
        file in mGBA's cwd) because buffers are too large for MCP params. The server copies
        it out afterwards."""
        return self.rpc("save_state_buffer", {"path": path, "flags": flags})

    def load_state_buffer(self, path: str, flags: int = 29):
        """Load state from a buffer file (absolute R1-allowed path); the bridge reads it via io."""
        return self.rpc("load_state_buffer", {"path": assert_r1_path(path), "flags": flags})

    def load_save_file(self, path: str, temporary: bool = False):
        return self.rpc("load_save_file", {"path": assert_r1_path(path), "temporary": temporary})

    def autoload_save(self):
        return self.rpc("autoload_save")

    def load_file(self, path: str):
        return self.rpc("load_file", {"path": assert_r1_path(path)})

    def read_register(self, reg_name: str):
        return self.rpc("read_register", {"regName": reg_name})

    def write_register(self, reg_name: str, value: int):
        return self.rpc("write_register", {"regName": reg_name, "value": value & 0xFFFFFFFF})

    def console_log(self, msg: str):
        return self.rpc("console_log", {"msg": msg})

    def console_warn(self, msg: str):
        return self.rpc("console_warn", {"msg": msg})

    def console_error(self, msg: str):
        return self.rpc("console_error", {"msg": msg})

    def add_callback(self, callback: str, lua_handler: str) -> dict:
        """Register a user callback (Lua function body as string); returns {'cbid': int}."""
        return self.rpc("add_callback", {"callback": callback, "lua_handler": lua_handler})

    def remove_callback(self, cbid: int):
        return self.rpc("remove_callback", {"cbid": cbid})

    def list_domains(self) -> list[dict]:
        return self.rpc("list_domains") or []


def _parse_int(s: str) -> int:
    return int(s, 0)
