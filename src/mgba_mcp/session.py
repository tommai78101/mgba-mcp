"""Persistent mGBA session.

Launches a single mGBA instance with lua/bridge_ext.lua (fork of the user's
bridge.lua: pcall-guarded get_info, defanged press_buttons, new dump_range
command, full API coverage — one bridge command per documented
Core/CoreAdapter method, domain-relative memory access, callbacks), keeps it
alive across MCP tool calls, and talks to its NDJSON-RPC endpoint on
127.0.0.1:8765.

Rules:
  * At most one active session per server process (enforced in server.py).
  * Port pre-flight + targeted kill of ONLY our mGBA build (C3, V20: a stale
    second instance double-binds silently and becomes an invisible ghost).
  * Memory access via absolute addresses + readRange; optional domain+offset
    (bridge resolves base — V28 static bases where emu.memory dispatch is dead).
  * Every tool that maps to a dead build method returns a structured
    "capability_unavailable" error, never a bare timeout or hang (§3.5 rule 3).
  * Dead mGBA mid-session ⇒ SessionLostError, never a hang.
  * mGBA cwd is the run scratch dir, so Lua file writes (dump_range) land there;
    the MCP layer copies artifacts into tmp/planA afterwards.

Note: real-time pacing applies (V18/A0f: no pause, no frame-advance in this
build). Slot-anchor + immediate read is the stable-state protocol.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Optional

from .emulator import MGBAEmulator, PROJECT_ROOT, DEFAULT_MGBA_PATH
from .bridge_client import BridgeClient, BridgeError
from .games import resolve_rom

BRIDGE_PORT = 8765
BRIDGE_EXT_LUA = PROJECT_ROOT / "lua" / "bridge_ext.lua"


class SessionLostError(RuntimeError):
    """The session's mGBA process died or the bridge connection was lost."""


def _port_in_use(port: int) -> bool:
    import socket
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def _find_mgba_processes() -> list[tuple[int, str]]:
    """Return (pid, image path) for every running mGBA.exe process.

    Note: on Windows Get-Process -Name matches the base name WITHOUT extension
    (ProcessName is 'mGBA', not 'mGBA.exe') — using 'mGBA' here."""
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-Process -Name mGBA -ErrorAction SilentlyContinue | "
             "ForEach-Object { '{0};{1}' -f $_.Id, $_.Path }"],
            capture_output=True, text=True, timeout=15)
        pids: list[tuple[int, str]] = []
        for line in out.stdout.splitlines():
            line = line.strip()
            if not line or ";" not in line:
                continue
            pid_s, path_s = line.split(";", 1)
            try:
                pids.append((int(pid_s), path_s))
            except ValueError:
                continue
        return pids
    except (subprocess.SubprocessError, OSError):
        return []


def _kill_stale_mgba() -> list[str]:
    """Kill only mGBA.exe processes whose image path is our build (C3). Returns descriptions."""
    killed: list[str] = []
    for pid, path in _find_mgba_processes():
        try:
            if Path(path).resolve() == DEFAULT_MGBA_PATH.resolve():
                subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                               capture_output=True, timeout=15)
                killed.append(f"pid={pid} path={path}")
        except (OSError, ValueError):
            continue
    return killed


class BridgeSession:
    """One persistent mGBA + bridge instance. Owned by the MCP server process."""

    def __init__(self):
        self.proc: Optional[subprocess.Popen] = None
        self.scratch_dir: Optional[Path] = None
        self.client: Optional[BridgeClient] = None
        self.loaded_rom: Optional[str] = None  # resolved ROM path of the active session (§4.4 rule 3)
        self._lock = threading.Lock()  # serialize RPCs on the shared socket

    @property
    def active(self) -> bool:
        return self.proc is not None and self.proc.poll() is None and self.client is not None

    # ── lifecycle ────────────────────────────────────────────────────────────
    def start(self, rom_path: Optional[str] = None, slot: Optional[int] = None) -> dict:
        """Launch mGBA + bridge fork, connect, report capabilities. Load `slot` if given."""
        if self.active:
            raise RuntimeError("session already active")

        # 1. Port pre-flight (C3): a stale second mGBA double-binds the port and
        #    becomes an invisible ghost (V20) — kill ours, never others.
        if _port_in_use(BRIDGE_PORT):
            killed = _kill_stale_mgba()
            time.sleep(0.5)
            if _port_in_use(BRIDGE_PORT):
                raise RuntimeError(
                    f"port {BRIDGE_PORT} still occupied after killing our mGBA build "
                    f"(killed: {killed or 'nothing'}) — a non-mGBA process owns the port; "
                    f"fix manually (C3)")

        # 2. Launch (D4: -l 0; V15: -b BIOS). cwd = scratch dir so Lua writes land there.
        emulator = MGBAEmulator()
        scratch = emulator._make_scratch("bridge")
        if rom_path:
            rp = Path(rom_path).resolve()
            if not (rp.exists() and rp.stat().st_size > 0):
                raise RuntimeError(f"ROM file missing or empty: {rom_path}")
            rom_arg = str(rp)
        else:
            # §4.4: env var → single registered profile's default (session starts have no
            # active session yet, so the loaded-ROM rule does not apply here).
            resolved_rom = resolve_rom(None)
            if resolved_rom is None or not resolved_rom.exists():
                raise RuntimeError("no ROM given and no default configured; "
                                   "pass rom_path or register a game profile with a default")
            rom_arg = str(resolved_rom)

        self.loaded_rom = rom_arg  # for §4.4 rule 3 (loaded-ROM source of truth)

        cmd = [str(emulator.mgba_path), rom_arg]
        if emulator.bios_path and emulator.bios_path.exists():
            cmd += ["-b", str(emulator.bios_path.resolve())]
        cmd += ["--script", str(BRIDGE_EXT_LUA.resolve()), "-l", "0"]

        env = dict(os.environ)
        env["SDL_AUDIODRIVER"] = "dummy"  # no audio in headless runs

        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     cwd=str(scratch), env=env)
        self.scratch_dir = scratch

        # 3. Connect — bridge's accept loop only runs per frame; usable ~2.5–13 s after
        #    launch (V19/V22). Retry loop handles the variance.
        self.client = BridgeClient()
        self.client.connect(wait_s=30)

        # 4. Capabilities (get_info is pcall-guarded in bridge_ext.lua, V19).
        info = self.client.get_info()

        # 5. Optional slot load (slot-anchored start, V26).
        if slot is not None:
            self.load_slot(slot)
        return info

    def stop(self) -> None:
        """Kill the session's mGBA tree and close the socket. Idempotent."""
        if self.client is not None:
            try:
                self.client.close()
            except OSError:
                pass
        if self.proc is not None:
            MGBAEmulator._kill_tree(self.proc)  # static; taskkill /F /T on Windows
        # Scratch holds only intermediates (dumps/screenshot already copied by tools).
        if self.scratch_dir is not None:
            shutil.rmtree(self.scratch_dir, ignore_errors=True)
        self.client = None
        self.proc = None
        self.scratch_dir = None

    # ── RPC helpers (serialized on the shared socket) ───────────────────────
    def _rpc(self, fn):
        with self._lock:
            try:
                return fn()
            except ConnectionError as e:
                raise SessionLostError(f"session-lost: bridge connection lost ({e})") from e
            except TimeoutError:
                if not self.active:
                    raise SessionLostError("session-lost: mGBA process died")
                raise

    # ── typed wrappers (bridge handlers) ─────────────────────────────────────
    def read8(self, address: int = None, *, domain: str | None = None, offset: int = 0) -> int:
        return self._rpc(lambda: self.client.read8(address, domain=domain, offset=offset))

    def read16(self, address: int = None, *, domain: str | None = None, offset: int = 0) -> int:
        return self._rpc(lambda: self.client.read16(address, domain=domain, offset=offset))

    def read32(self, address: int = None, *, domain: str | None = None, offset: int = 0) -> int:
        return self._rpc(lambda: self.client.read32(address, domain=domain, offset=offset))

    def write8(self, address: int = None, value: int = None, *, domain: str | None = None, offset: int = 0):
        return self._rpc(lambda: self.client.write8(address, value, domain=domain, offset=offset))

    def write16(self, address: int = None, value: int = None, *, domain: str | None = None, offset: int = 0):
        return self._rpc(lambda: self.client.write16(address, value, domain=domain, offset=offset))

    def write32(self, address: int = None, value: int = None, *, domain: str | None = None, offset: int = 0):
        return self._rpc(lambda: self.client.write32(address, value, domain=domain, offset=offset))

    def read_range(self, address: int = None, length: int = 256, *, domain: str | None = None,
                   offset: int = 0) -> list[int]:
        """Chunked (bridge caps at 4096 B/RPC). Either address or domain+offset."""
        out: list[int] = []
        off = 0
        while off < length:
            n = min(4096, length - off)
            if domain is not None:
                out.extend(self._rpc(lambda o=off, l=n: self.client.read_range(
                    None, l, domain=domain, offset=offset + o)))
            else:
                assert address is not None, "address or domain required"
                out.extend(self._rpc(lambda a=address + off, l=n: self.client.read_range(a, l)))
            off += n
        return out

    def dump_ram(self, address: int, length: int, slot: Optional[int] = None) -> Path:
        """Dump [address, address+length) via the bridge's dump_range command (one RPC,
        Lua writes the hex file in mGBA's cwd). Load `slot` first if given. Returns
        the scratch path of the written file."""
        if slot is not None:
            self.load_slot(slot)
        rel_name = f"dump_{address:08X}_{length}.hex"
        res = self._rpc(lambda: self.client.dump_range(address, length, rel_name))
        src = self.scratch_dir / rel_name
        if not src.exists():
            raise RuntimeError(f"dump file missing after RPC (bridge reported {res!r})")
        return src

    def load_slot(self, slot: int) -> dict:
        return self._rpc(lambda: self.client.load_state(slot=slot))

    def save_slot(self, slot: int) -> dict:
        return self._rpc(lambda: self.client.save_state(slot=slot))

    def screenshot(self, path: str) -> str:
        """path must be absolute under an R1-allowed dir (enforced by the client)."""
        return self._rpc(lambda: self.client.screenshot(path))

    # ── full API coverage wrappers ────────────────────────────
    def set_keys(self, keys: int):
        return self._rpc(lambda: self.client.set_keys(keys))

    def get_keys(self) -> int:
        return self._rpc(lambda: self.client.get_keys())

    def get_key(self, key: int) -> int:
        return self._rpc(lambda: self.client.get_key(key))

    def add_key(self, key: int):
        return self._rpc(lambda: self.client.add_key(key))

    def add_keys(self, keys: int):
        return self._rpc(lambda: self.client.add_keys(keys))

    def clear_key(self, key: int):
        return self._rpc(lambda: self.client.clear_key(key))

    def clear_keys(self, keys: int):
        return self._rpc(lambda: self.client.clear_keys(keys))

    def run_frame(self):
        return self._rpc(lambda: self.client.run_frame())

    def step(self):
        return self._rpc(lambda: self.client.step())

    def current_frame(self) -> int:
        return self._rpc(lambda: self.client.current_frame())

    def frame_cycles(self) -> int:
        return self._rpc(lambda: self.client.frame_cycles())

    def frequency(self) -> int:
        return self._rpc(lambda: self.client.frequency())

    def get_game_title(self):
        return self._rpc(lambda: self.client.get_game_title())

    def get_game_code(self):
        return self._rpc(lambda: self.client.get_game_code())

    def platform(self) -> int:
        return self._rpc(lambda: self.client.platform())

    def rom_size(self) -> int:
        return self._rpc(lambda: self.client.rom_size())

    def checksum(self, ctype: int = 0):
        return self._rpc(lambda: self.client.checksum(ctype))

    def reset(self):
        return self._rpc(lambda: self.client.reset())

    def save_state_file(self, path: str, flags: int = 31):
        return self._rpc(lambda: self.client.save_state_file(path, flags))

    def load_state_file(self, path: str, flags: int = 29):
        return self._rpc(lambda: self.client.load_state_file(path, flags))

    def save_state_buffer(self, path: str, flags: int = 31) -> Path:
        """Buffer is written by the bridge to `path` (relative in mGBA cwd); returns scratch path."""
        res = self._rpc(lambda: self.client.save_state_buffer(path, flags))
        src = self.scratch_dir / str(res["path"])
        if not src.exists():
            raise RuntimeError(f"buffer file missing after RPC (bridge reported {res!r})")
        return src

    def load_state_buffer(self, path: str, flags: int = 29):
        return self._rpc(lambda: self.client.load_state_buffer(path, flags))

    def load_save_file(self, path: str, temporary: bool = False):
        return self._rpc(lambda: self.client.load_save_file(path, temporary))

    def autoload_save(self):
        return self._rpc(lambda: self.client.autoload_save())

    def load_file(self, path: str):
        return self._rpc(lambda: self.client.load_file(path))

    def read_register(self, reg_name: str):
        return self._rpc(lambda: self.client.read_register(reg_name))

    def write_register(self, reg_name: str, value: int):
        return self._rpc(lambda: self.client.write_register(reg_name, value))

    def console_log(self, msg: str):
        return self._rpc(lambda: self.client.console_log(msg))

    def console_warn(self, msg: str):
        return self._rpc(lambda: self.client.console_warn(msg))

    def console_error(self, msg: str):
        return self._rpc(lambda: self.client.console_error(msg))

    def add_callback(self, callback: str, lua_handler: str) -> dict:
        return self._rpc(lambda: self.client.add_callback(callback, lua_handler))

    def remove_callback(self, cbid: int):
        return self._rpc(lambda: self.client.remove_callback(cbid))

    def list_domains(self) -> list[dict]:
        return self._rpc(lambda: self.client.list_domains())

    # ── artifact collection ───────────────────────────────────────────────────
    def collect_files(self, names: list[str]) -> list[dict]:
        """Copy files written into mGBA's cwd (e.g. by user-registered callback handlers)
        into tmp/planA/callbacks/. Returns [{name, path, size, sha256}]."""
        if self.scratch_dir is None:
            raise RuntimeError("no active session")
        out: list[dict] = []
        for name in names:
            if not re.match(r"^[\w._-]+$", name):
                raise ValueError(f"invalid file name (relative, no separators): {name!r}")
            src = self.scratch_dir / name
            if not src.exists():
                raise RuntimeError(f"file not found in mGBA cwd: {name!r}")
            dst_root = PROJECT_ROOT / "tmp" / "planA" / "callbacks"
            dst_root.mkdir(parents=True, exist_ok=True)
            dst = dst_root / name
            n = 1
            while dst.exists():
                stem, suffix = os.path.splitext(name)
                dst = dst_root / f"{stem}_{n}{suffix}"
                n += 1
            shutil.copyfile(src, dst)
            data = dst.read_bytes()
            out.append({
                "name": name,
                "path": str(dst),
                "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            })
        return out
