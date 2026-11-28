"""mGBA emulator wrapper for headless operation (Windows-first, GBA-focused).

Architecture (kept by design, D3 — see PLAN.md §3/§12.3):
  * Per-call cold boot: mGBA.exe <rom> [-b bios] --script script.lua -l 0
  * Generated Lua writes marker files; Python polls and then kills the process tree
    (emu:quit() is unreliable). mGBA prints nothing to console in any scenario (V11),
    so diagnostics are engineered via markers + timing + exit code.

Markers / classification (W2):
  SCRIPT_LOADED — script top level executed (first statement of every template).
                  Absent by deadline ⇒ "script-failed-silent" (silent load failure, V12/V19).
  DONE          — work complete (mgba_mcp_finish(), done-flag guarded, V5).
                  Script loaded but no DONE by timeout ⇒ "core-idle-or-timeout"
                  (bad/corrupt ROM leaves the core idle: frames never advance, V11).

Final-build API constraints honored in every template (V8/V17/V18 — IRON RULE D5):
  * WORKING: read8/16/32, write8/16/32, screenshot, reset, readRange(addr,len),
    saveStateSlot/loadStateSlot.
  * DEAD ("invoking failed" kills the callback SILENTLY — never called here): all input
    methods (setKeys/addKey/clearKeys/getKeys/getKey), step/runFrame, getGameTitle/
    getGameCode/platform/currentFrame.

Lua pitfalls baked into template style:
  * a function body may NOT begin with an expression statement (p2 lesson);
  * no chained comparisons — unary `not` binds tighter than comparison (p5 lesson);
  * done-flag guard on frame callbacks (V5);
  * JSON is emitted via the vendored json codec (lua/json.lua, copied into scratch),
    never by hand-rolled string concatenation.

Paths (R1): scratch runs under <root>\\tmp\\mgba-mcp-runs\\. mGBA writes slot states next
to the ROM (<rom>.ss<n>) — inside root for our default ROM (V20).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .games import resolve_rom

IS_WINDOWS = sys.platform == "win32"

PROJECT_ROOT = Path(__file__).resolve().parents[2]  # src/mgba_mcp/emulator.py → repo root
DEFAULT_MGBA_PATH = PROJECT_ROOT / "build-win64" / "mGBA.exe"
DEFAULT_BIOS_PATH = PROJECT_ROOT / "bios" / "gba_bios.bin"
JSON_CODEC = PROJECT_ROOT / "lua" / "json.lua"
SCRATCH_ROOT = Path(os.environ.get("MGBA_MCP_SCRATCH", str(PROJECT_ROOT / "tmp" / "mgba-mcp-runs")))

SCRIPT_LOADED_DEADLINE_S = 15.0  # top-level Lua normally precedes the first frame; observed startup
                                 # variance up to ~13 s (p3) ⇒ keep a margin above worst case
DEFAULT_TIMEOUT_S = 60
READ_RANGE_MAX = 8192            # readRange is fast (V18); per-byte era is over
DUMP_RAM_MAX = 1048576           # 1 MiB max region dump


def find_mgba() -> Path:
    """Binary discovery: env MGBA_PATH > <root>\\build-win64\\mGBA.exe > PATH candidates.

    MGBA_PATH is the supported way to point at the mGBA executable (v0.10.0+ required);
    the in-repo build and PATH are fallbacks for development checkouts.
    """
    env = os.environ.get("MGBA_PATH")
    if env:
        # Tolerate values quoted on the outside (common when set via Windows GUI).
        p = Path(env.strip().strip('"'))
        if not p.exists():
            raise FileNotFoundError(f"MGBA_PATH set but missing: {p}")
        return p
    if DEFAULT_MGBA_PATH.exists():
        return DEFAULT_MGBA_PATH
    for cand in ("mGBA.exe", "mgba-sdl.exe", "mgba-qt"):
        found = shutil.which(cand)
        if found:
            return Path(found)
    raise FileNotFoundError(
        f"no mGBA binary found (looked at {DEFAULT_MGBA_PATH} and PATH); set MGBA_PATH")


def find_bios() -> Optional[Path]:
    """V15 rule: pass -b <authentic BIOS> in all automated launches. Env override; 'off' disables."""
    env = os.environ.get("MGBA_MCP_BIOS")
    if env is not None:
        if env.lower() in ("off", "none", ""):
            return None
        p = Path(env)
        return p if p.exists() else None
    return DEFAULT_BIOS_PATH if DEFAULT_BIOS_PATH.exists() else None


def validate_and_normalize_png(data: bytes) -> tuple[bytes | None, str]:
    """Validate and normalize PNG data for LLM-API compatibility (unchanged from v0.1).

    Returns (normalized_png_bytes_or_None, error_message).
    Checks signature/IHDR/IEND, decodes via PIL, re-encodes as RGB PNG.
    """
    if len(data) < 57:  # Minimum PNG: 8 (sig) + 25 (IHDR) + 12 (IEND) + some IDAT
        return None, f"PNG too small: {len(data)} bytes"

    png_signature = b'\x89PNG\r\n\x1a\n'
    if data[:8] != png_signature:
        return None, "Invalid PNG signature"
    # IEND has length 0: last 12 bytes are 00 00 00 00 | IEND | <crc>
    if data[-12:-8] != b'\x00\x00\x00\x00' or data[-8:-4] != b'IEND':
        return None, "Missing or invalid IEND chunk"

    try:
        from io import BytesIO
        from PIL import Image

        img = Image.open(BytesIO(data))
        img.load()  # force full decode (catches corruption)

        width, height = img.size
        if width < 10 or height < 10:
            return None, f"Image too small: {width}x{height}"
        if width > 500 or height > 500:
            return None, f"Image too large: {width}x{height}"

        if img.mode != 'RGB':
            img = img.convert('RGB')
        output = BytesIO()
        img.save(output, format='PNG', optimize=True)
        return output.getvalue(), ""
    except ImportError:
        print("Warning: PIL not available for PNG normalization", file=sys.stderr)
        return data, ""
    except Exception as e:
        return None, f"PIL decode/normalize failed: {e}"


@dataclass
class EmulatorResult:
    """Result of one mGBA invocation (W2: rich diagnostics in `output` + `error_class`)."""
    success: bool
    screenshot: Optional[bytes] = None          # normalized PNG bytes, if the script captured one
    data: Optional[dict] = None                 # parsed output.json
    error: Optional[str] = None                 # human-readable failure text (None on success)
    error_class: Optional[str] = None           # rom-missing | bad-args | spawn-failed
                                                # | process-exited-early | script-failed-silent
                                                # | core-idle-or-timeout | png-invalid
    output: str = ""                            # diagnostics: cmd, markers, timings, exit code
    exit_code: Optional[int] = None             # post-kill code (informational; we always kill)
    duration_s: float = 0.0
    scratch_dir: Optional[str] = None           # run dir (script.lua; screenshot_N.png for seq)


# ── Lua template plumbing ────────────────────────────────────────────────────

def _lua_hex(x: int) -> str:
    """Render a Python int as a Lua hex literal (addresses are non-negative core addresses)."""
    if x < 0:
        raise ValueError(f"negative address not supported: {x}")
    return f"0x{x:X}"


_PREAMBLE = """\
-- generated by mgba_mcp __TOOL__ @ __TS__
local json = require("json")

local _mgba_mcp_done = false

function mgba_mcp_finish(msg)
  if _mgba_mcp_done then return end
  _mgba_mcp_done = true
  local f = io.open("DONE", "w")
  if f then
    f:write(msg or "OK")
    f:close()
  end
end

local function write_output(tbl)
  local f = io.open("output.json", "w")
  if not f then return false end
  local ok, enc = pcall(json.encode, tbl)
  if not ok then
    f:write('{"error": "json encode failed"}')
  else
    f:write(enc)
  end
  f:close()
  return true
end

do
  local f = io.open("SCRIPT_LOADED", "w")
  if f then
    f:write("1")
    f:close()
  end
end
"""


def _preamble(tool: str) -> str:
    # sentinel substitution (NOT str.format): the preamble contains literal { } Lua strings
    return _PREAMBLE.replace("__TOOL__", tool).replace("__TS__", _ts())


def _frame_head(target_frames_expr: str) -> str:
    """Standard guarded frame-counter callback header."""
    return (
        "local frameNo = 0\n"
        "callbacks:add(\"frame\", function()\n"
        "  if _mgba_mcp_done then return end\n"
        "  frameNo = frameNo + 1\n"
        f"  if frameNo == {target_frames_expr} then\n"
    )


def build_run_frames_lua(frames: int, screenshot: bool) -> str:
    shot = '    emu:screenshot("screenshot.png")\n' if screenshot else ''
    return _preamble("run") + _frame_head(str(int(frames))) + f"""
{shot}    mgba_mcp_finish()
  end
end)
"""


def build_read_memory_lua(addresses: list[int], frames: int) -> str:
    # labels precomputed in Python (avoids Lua-version-sensitive positional format args)
    entries = ", ".join(
        f"{{a={_lua_hex(a)}, label=\"{a:08X}\"}}" for a in addresses)
    return _preamble("read_memory") + _frame_head(str(int(frames))) + f"""
    local addrs = {{{entries}}}
    local result = {{}}
    for i, e in ipairs(addrs) do
      local ok, v = pcall(emu.read8, emu, e.a)
      result[e.label] = (ok and v >= 0) and v or -1
    end
    write_output(result)
    emu:screenshot("screenshot.png")
    mgba_mcp_finish()
  end
end)
"""


def build_read_range_lua(start_addr: int, length: int, frames: int) -> str:
    return _preamble("read_range") + _frame_head(str(int(frames))) + f"""
    local raw = emu:readRange({_lua_hex(start_addr)}, {int(length)})
    local data = {{}}
    for i = 1, #raw do
      data[i] = raw:byte(i)
    end
    write_output({{start = {_lua_hex(start_addr)}, length = {int(length)}, data = data}})
    emu:screenshot("screenshot.png")
    mgba_mcp_finish()
  end
end)
"""


def build_dump_ram_lua(start_addr: int, length: int, frames: int = 1,
                       slot: Optional[int] = None) -> str:
    """Bulk region dump: read via emu:readRange in 64 KB chunks and write xxd-style
    hex lines to dump.hex in the run scratch dir. Loads `slot` before dumping if given.
    Chunk size is a multiple of 16 so every chunk aligns with a hex line."""
    slot_block = ""
    if slot is not None:
        slot_block = f"""    local okslot, errslot = pcall(function()
      out.slot_loaded = emu:loadStateSlot({int(slot)})
    end)
    if not okslot then
      write_output({{error = "loadStateSlot({int(slot)}) failed: " .. tostring(errslot)}})
      mgba_mcp_finish()
      return
    end
"""
    return _preamble("dump_ram") + _frame_head(str(int(frames))) + f"""
{slot_block}    local out = {{}}
    local start_addr = {_lua_hex(start_addr)}
    local length = {int(length)}
    local f = io.open("dump.hex", "w")
    if not f then
      write_output({{error = "cannot open dump file"}})
      mgba_mcp_finish()
      return
    end
    local total = 0
    local offset = 0
    local chunk = 0x10000
    while offset < length do
      local len = math.min(chunk, length - offset)
      local raw = emu:readRange(start_addr + offset, len)
      for row = 0, #raw - 1, 16 do
        local prefix = string.format("%08X: ", start_addr + offset + row)
        local hexpart = ""
        local ascpart = ""
        for i = 1, 16 do
          local idx = row + i
          if idx <= #raw then
            local b = raw:byte(idx)
            hexpart = hexpart .. string.format("%02X", b) .. " "
            ascpart = ascpart .. (b >= 32 and b < 127 and string.char(b) or ".")
          else
            hexpart = hexpart .. "   "
          end
        end
        f:write(prefix .. hexpart .. "  " .. ascpart .. "\\n")
      end
      total = total + #raw
      offset = offset + len
    end
    f:close()
    out.start = start_addr
    out.length = length
    out.bytes_written = total
    write_output(out)
    mgba_mcp_finish()
  end
end)
"""


def build_dump_oam_lua(frames: int, oam_base: int = 0x04001000) -> str:
    """GBA OAM dump (D6 scope): 40 objects x 8 bytes; Y=byte0, X-char=byte1&0x3F, tile=byte2.
    attr0 bit 0x40 = hidden."""
    return _preamble("dump_oam") + _frame_head(str(int(frames))) + f"""
    local raw = emu:readRange({_lua_hex(oam_base)}, 320)
    local oam = {{}}
    for slot = 0, 39 do
      local y = raw:byte(slot * 8 + 1) or -1
      local xc = (raw:byte(slot * 8 + 2) or 64) % 64
      local tile = raw:byte(slot * 8 + 3) or -1
      local attr0 = raw:byte(slot * 8 + 4) or 0
      local hidden = math.floor(attr0 / 64) % 2 == 1
      oam[slot + 1] = {{slot = slot, y = y, x = xc, tile = tile,
        attr0 = string.format("0x%02X", attr0),
        hidden = hidden,
        visible = (not hidden) and (y >= 0) and (y < 160),
      }}
    end
    write_output({{oam = oam}})
    emu:screenshot("screenshot.png")
    mgba_mcp_finish()
  end
end)
"""


def build_dump_entities_lua(frames: int, base: int, size: int, count: int,
                            boss_flag_addr: Optional[int]) -> str:
    """Dump entity/actor hints from WRAM. Params are GAME-SPECIFIC HINTS (§12.4): the base
    address is supplied by the caller (each game profile supplies its own); boss flag
    optional, OFF when not provided."""
    boss_block = ""
    if boss_flag_addr is not None:
        boss_block = f"""
    local okb, bval = pcall(emu.read8, emu, {_lua_hex(boss_flag_addr)})
    out["boss_flag"] = (okb and bval >= 0) and string.format("0x%02X", bval) or "ERR"
"""
    return _preamble("dump_entities") + _frame_head(str(int(frames))) + f"""
    local out = {{}}
{boss_block}    local entities = {{}}
    for ent = 0, {int(count) - 1} do
      local addr = {_lua_hex(base)} + ent * {int(size)}
      local raw = emu:readRange(addr, {int(size)})
      local bytes = {{}}
      for i = 1, #raw do
        bytes[i] = raw:byte(i)
      end
      entities[ent + 1] = {{index = ent, address = string.format("0x%08X", addr), bytes = bytes}}
    end
    out["entities"] = entities
    write_output(out)
    emu:screenshot("screenshot.png")
    mgba_mcp_finish()
  end
end)
"""


def build_run_lua_wrap(user_script: str) -> str:
    """Wrap a custom user script (mgba_run_lua).

    The preamble exposes json, write_output(tbl), and mgba_mcp_finish(). The user script is
    appended verbatim; it must call mgba_mcp_finish() when done (else timeout classification
    applies via markers). User scripts share one Lua state with the preamble — no isolation.
    """
    return _preamble("run_lua") + "\n" + user_script


def build_run_sequence_lua(frames: int, capture_every: int, max_shots: int) -> str:
    """Capture run (§12.4 redesign): periodic screenshots (≤max_shots) + GBA-OAM freeze
    detection. NO timed inputs (input methods dead in final build, V8/V18), NO file
    savestates (V4/V9)."""
    return _preamble("run_sequence") + f"""
local target_frames = {int(frames)}
local capture_every = math.max({int(capture_every)}, 5)
local max_shots = {int(max_shots)}

local function oam_visible_list()
  local raw = emu:readRange(0x04001000, 320)
  local parts = {{}}
  for slot = 0, 39 do
    local y = raw:byte(slot * 8 + 1) or -1
    local xc = (raw:byte(slot * 8 + 2) or 64) % 64
    local attr0 = raw:byte(slot * 8 + 4) or 0
    if y >= 0 and y < 160 and math.floor(attr0 / 64) % 2 == 0 then
      table.insert(parts, {{y = y, x = xc}})
    end
  end
  return parts
end

local last_hash = nil
local frames_without_change = 0
local shots = {{}}
local oam_snaps = {{}}
local frameNo = 0

callbacks:add("frame", function()
  if _mgba_mcp_done then return end
  frameNo = frameNo + 1

  local vis = oam_visible_list()
  local hash = table.concat((function()
    local h = {{}}
    for _, s in ipairs(vis) do
      table.insert(h, string.format("%d_%d", s.y, s.x))
    end
    return h
  end)(), "|")

  if last_hash == nil or hash ~= last_hash then
    frames_without_change = 0
    last_hash = hash
  else
    frames_without_change = frames_without_change + 1
  end

  if (frameNo % capture_every) == 0 and #shots < max_shots then
    local idx = #shots + 1
    emu:screenshot("screenshot_" .. idx .. ".png")
    shots[idx] = idx
    oam_snaps[idx] = vis
  end

  if frameNo >= target_frames then
    local shot_list = {{}}
    for k, v in pairs(shots) do table.insert(shot_list, v) end
    table.sort(shot_list)
    write_output({{
      frame_count = frameNo,
      freeze_detected = frames_without_change >= 60,
      frames_without_change = frames_without_change,
      screenshot_indices = shot_list,
      oam_snapshots = oam_snaps,
    }})
    emu:screenshot("screenshot.png")
    mgba_mcp_finish()
  end
end)
"""


def build_state_slot_lua(slot: int, mode: str, frames_before: int,
                         readback_addr: Optional[int] = None) -> str:
    """Slot-based savestates (V18/V20: WORKING; file API dead V4/V9). mode: 'save'|'load'."""
    call = "emu.saveStateSlot" if mode == "save" else "emu.loadStateSlot"
    rb = ""
    if mode == "load" and readback_addr is not None:
        rb = f"""
    local okv, v = pcall(emu.read8, emu, {_lua_hex(readback_addr)})
    out["readback"] = {{address = string.format("0x%08X", {int(readback_addr)}), value = (okv and v >= 0) and v or -1}}
"""
    return _preamble(f"state_{mode}") + f"""
local frameNo = 0
callbacks:add("frame", function()
  if _mgba_mcp_done then return end
  frameNo = frameNo + 1
  if frameNo == {int(frames_before)} then
    local ok, err = pcall({call}, emu, {int(slot)})
    local out = {{slot = {int(slot)}, {"saved" if mode == "save" else "loaded"} = ok}}
{rb}    write_output(out)
    emu:screenshot("screenshot.png")
    mgba_mcp_finish()
  end
end)
"""


def _ts() -> str:
    return time.strftime("%Y%m%d-%H%M%S")


# ── The runner ───────────────────────────────────────────────────────────────

class MGBAEmulator:
    """Windows-first mGBA cold-boot runner (W1) with marker-based diagnostics (W2)."""

    def __init__(self, mgba_path: Optional[str | Path] = None,
                 bios: Optional[str | Path | str] = "auto"):
        self.mgba_path = Path(mgba_path) if mgba_path else find_mgba()
        if not self.mgba_path.exists():
            raise FileNotFoundError(f"mGBA binary missing: {self.mgba_path}")
        if bios is None or (isinstance(bios, str) and bios.lower() in ("off", "none")):
            self.bios_path = None
        elif isinstance(bios, str):
            p = Path(bios)
            self.bios_path = p if p.exists() else None
        else:
            self.bios_path = Path(bios)

    # ── internals ────────────────────────────────────────────────────────────
    def _make_scratch(self, tag: str) -> Path:
        # NOTE: concurrent runs share one PID — include a random suffix so two cold boots
        # started in the same second never collide on the run-directory name.
        import secrets
        SCRATCH_ROOT.mkdir(parents=True, exist_ok=True)
        name = f"{tag}-{int(time.time())}-{'%04x' % (os.getpid() & 0xFFFF)}-{secrets.token_hex(2)}"
        d = SCRATCH_ROOT / name
        d.mkdir(exist_ok=False)
        # vendored JSON codec next to the generated script (V18: require resolves from
        # the script's directory; V19: a missing dep kills the whole script silently)
        if JSON_CODEC.exists():
            shutil.copyfile(JSON_CODEC, d / "json.lua")
        else:
            raise FileNotFoundError(f"JSON codec missing (required by templates): {JSON_CODEC}")
        return d

    @staticmethod
    def _cleanup_old_scratch(keep_failures: int = 5, max_age_s: float = 3600.0,
                             young_guard_s: float = 90.0) -> None:
        """Remove old successful run dirs; keep the most recent N failures for diagnosis.

        SAFETY: never touch directories modified within young_guard_s — a concurrent cold-boot
        run is still writing its markers (concurrent MCP calls share this process).
        BUGFIX history: an earlier version kept the OLDEST failures and deleted the newest,
        which removed in-flight run dirs mid-execution under concurrency.
        """
        if not SCRATCH_ROOT.exists():
            return
        now = time.time()

        def age(p: Path) -> float:
            try:
                return now - p.stat().st_mtime
            except OSError:
                return young_guard_s + 1.0  # unknown mtime → treat as protected

        entries = [p for p in SCRATCH_ROOT.iterdir()
                   if p.is_dir() and age(p) > young_guard_s]
        failures = sorted((p for p in entries if not (p / "DONE").exists()), key=age)
        # age ascending ⇒ newest first; keep the most recent N failures, delete older ones
        for p in failures[keep_failures:]:
            shutil.rmtree(p, ignore_errors=True)
        for p in entries:
            if (p / "DONE").exists() is False or age(p) <= max_age_s:
                continue
            shutil.rmtree(p, ignore_errors=True)

    @staticmethod
    def _kill_tree(proc: subprocess.Popen) -> None:
        try:
            if IS_WINDOWS:
                # verified V2: taskkill /F /T kills the Qt process tree reliably
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                               capture_output=True, timeout=15)
            else:  # POSIX portability branch (not exercised on this machine)
                import signal as _sig
                try:
                    os.killpg(os.getpgid(proc.pid), _sig.SIGTERM)
                except (ProcessLookupError, PermissionError):
                    pass
                time.sleep(0.2)
                try:
                    os.killpg(os.getpgid(proc.pid), _sig.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
        except Exception as e:  # noqa: BLE001 — diagnostics over exceptions
            print(f"warning: tree kill hiccup: {e}", file=sys.stderr)
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                pass

    def _run_with_lua(self, tag: str, lua_script: str, rom_path: Optional[str],
                      timeout: float = DEFAULT_TIMEOUT_S) -> EmulatorResult:
        """Cold-boot one mGBA run with the given Lua script; classify via markers (W2)."""
        t_start = time.time()

        # ROM pre-flight: distinct fast error for a missing/empty ROM (no launch at all)
        if rom_path:
            rp = Path(rom_path).resolve()
            if not (rp.exists() and rp.stat().st_size > 0):
                return EmulatorResult(success=False, error_class="rom-missing",
                                      error=f"ROM file missing or empty: {rom_path}",
                                      output=f"pre-flight: ROM check failed for {rom_path}")
            rom_arg = str(rp)
        else:
            # §4.4: loaded-ROM match (active session) → single profile default.
            resolved_rom = resolve_rom(None)
            if resolved_rom is None or not resolved_rom.exists():
                return EmulatorResult(success=False, error_class="rom-missing",
                                      error=("no ROM given and no default configured; "
                                             "pass rom_path or register a game profile with a default"))
            rom_arg = str(resolved_rom)

        scratch = self._make_scratch(tag)
        lua_file = scratch / "script.lua"
        lua_file.write_text(lua_script, encoding="utf-8")

        cmd = [str(self.mgba_path), rom_arg]
        if self.bios_path and self.bios_path.exists():
            cmd += ["-b", str(self.bios_path.resolve())]
        cmd += ["--script", str(lua_file.resolve()), "-l", "0"]  # D4: always -l 0

        env = dict(os.environ)
        env["SDL_AUDIODRIVER"] = "dummy"  # no audio in headless runs

        done_file = scratch / "DONE"
        loaded_file = scratch / "SCRIPT_LOADED"
        timeout_cap = max(float(timeout), SCRIPT_LOADED_DEADLINE_S + 2.0)

        proc: Optional[subprocess.Popen] = None
        stdout_b, stderr_b = b"", b""
        try:
            if IS_WINDOWS:
                # B1 fix: no start_new_session on Windows; no xvfb; window flash accepted (D7)
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        cwd=str(scratch), env=env)
            else:
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        cwd=str(scratch), env=env, start_new_session=True)

            t_loaded: Optional[float] = None
            exit_early_code: Optional[int] = None
            while True:
                now = time.time()
                if done_file.exists():
                    break
                if t_loaded is None and loaded_file.exists():
                    t_loaded = now
                r = proc.poll()
                if r is not None:
                    exit_early_code = r
                    break  # process died on its own — classify with its code below
                if t_loaded is None and (now - t_start) > SCRIPT_LOADED_DEADLINE_S:
                    break  # script never reported loaded → silent load failure class
                if (now - t_start) > timeout_cap:
                    break  # overall budget exceeded
                time.sleep(0.1)

            success = done_file.exists() and exit_early_code is None
            loop_end = time.time()

            self._kill_tree(proc)
            try:
                stdout_b, stderr_b = proc.communicate(timeout=5)
            except (subprocess.TimeoutExpired, OSError):
                pass
            exit_code = proc.returncode if proc.returncode is not None else exit_early_code

        except FileNotFoundError as e:
            return EmulatorResult(success=False, error_class="spawn-failed",
                                  error=f"could not spawn mGBA ({self.mgba_path}): {e}",
                                  output=" ".join(cmd), duration_s=time.time() - t_start)
        except Exception as e:  # noqa: BLE001
            if proc is not None:
                self._kill_tree(proc)
            return EmulatorResult(success=False, error_class="spawn-failed",
                                  error=f"run failed unexpectedly: {e}", output=" ".join(cmd),
                                  duration_s=time.time() - t_start)

        markers = {
            "SCRIPT_LOADED": loaded_file.exists(),
            "DONE": done_file.exists(),
            "t_loaded_s": round(t_loaded - t_start, 2) if t_loaded is not None else None,
            "duration_s": round(loop_end - t_start, 2),
            "exit_code": exit_code,
        }

        # ── classification (W2) ───────────────────────────────────────────────
        result = EmulatorResult(success=False, duration_s=time.time() - t_start, exit_code=exit_code)

        if success:
            error_class: Optional[str] = None
            error: Optional[str] = None
        elif exit_early_code is not None:
            # mGBA died before any marker (or right after) — surface whatever it said
            error_class = "process-exited-early"
            error = (f"mGBA exited early with code {exit_early_code} before DONE appeared. "
                     f"stdout={stdout_b[:400]!r} stderr={stderr_b[:400]!r}")
        elif not loaded_file.exists():
            error_class = "script-failed-silent"
            error = (f"script did not report SCRIPT_LOADED within {SCRIPT_LOADED_DEADLINE_S:.0f}s — "
                     f"mGBA kept running without executing the Lua (silent script-load failure, "
                     f"V12/V19; e.g. a Lua syntax error or failed require). Generated script: {lua_file}")
        else:
            # NOTE (W2 honesty): mGBA exposes NO Lua error channel (V19 silence), so a
            # top-level runtime failure of the script AFTER SCRIPT_LOADED is written — e.g.
            # a failed require or bad call in user code appended by mgba_run_lua — looks
            # exactly like an idle core. Both are reported here; inspect scratch/script.lua.
            error_class = "core-idle-or-timeout"
            error = (f"script loaded but no DONE marker by {loop_end - t_start:.1f}s — either the core is "
                     f"idle (a bad/corrupt ROM leaves frames unadvanced, V11), the run exceeded its budget, "
                     f"or the script hit a top-level runtime error after SCRIPT_LOADED (Lua errors are "
                     f"invisible to us here, V19). Generated script: {lua_file}. Markers: {markers}")

        result.error_class = error_class
        result.error = error
        result.scratch_dir = str(scratch)

        # ── collect outputs (best-effort; meaningful on success) ───────────────
        shot_path = scratch / "screenshot.png"
        if shot_path.exists():
            raw_png = shot_path.read_bytes()
            normalized, png_err = validate_and_normalize_png(raw_png)
            if normalized:
                result.screenshot = normalized
            else:
                if success:
                    result.success = False
                    result.error_class = "png-invalid"
                    result.error = f"screenshot present but invalid PNG ({len(raw_png)} B): {png_err}"

        out_path = scratch / "output.json"
        if out_path.exists():
            try:
                result.data = json.loads(out_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError) as e:
                result.data = None
                if success:
                    result.output += f"\n[output.json unparseable: {e}]"

        diag_lines = [f"run tag={tag}", f"cmd={' '.join(cmd)}", f"markers={markers}", f"scratch={scratch}"]
        if stderr_b:
            diag_lines.append(f"stderr={stderr_b[:800]!r}")
        result.output = "\n".join(diag_lines)

        # D3 watchdog tail: after DONE the files should be settled; verify stability once.
        if success and shot_path.exists():
            time.sleep(0.3)
            s1 = shot_path.stat().st_size
            time.sleep(0.15)
            try:
                s2 = shot_path.stat().st_size
            except OSError:
                s2 = s1
            if s1 != s2 and s2 > 0:
                try:
                    normalized, _ = validate_and_normalize_png(shot_path.read_bytes())
                    if normalized:
                        result.screenshot = normalized
                except OSError:
                    pass

        result.success = success
        self._cleanup_old_scratch()
        return result

    # ── public tool-level API (used by server.py) ────────────────────────────

    def run_frames(self, rom_path: Optional[str], frames: int = 60, screenshot: bool = True,
                   timeout: float = DEFAULT_TIMEOUT_S) -> EmulatorResult:
        return self._run_with_lua("run", build_run_frames_lua(frames, screenshot), rom_path, timeout)

    def read_memory(self, rom_path: Optional[str], addresses: list[int], frames: int = 60,
                    timeout: float = DEFAULT_TIMEOUT_S) -> EmulatorResult:
        return self._run_with_lua("readmem", build_read_memory_lua(addresses, frames), rom_path, timeout)

    def read_range(self, rom_path: Optional[str], start_addr: int, length: int, frames: int = 60,
                   timeout: float = DEFAULT_TIMEOUT_S) -> EmulatorResult:
        if not (1 <= length <= READ_RANGE_MAX):
            return EmulatorResult(success=False, error_class="bad-args",
                                  error=f"length must be in [1, {READ_RANGE_MAX}]")
        to = max(timeout, 12.0 + frames / 60.0 * 1.3)
        return self._run_with_lua("readrange", build_read_range_lua(start_addr, length, frames),
                                  rom_path, to)

    def dump_ram(self, rom_path: Optional[str], start_addr: int, length: int, frames: int = 60,
                 slot: Optional[int] = None, timeout: float = DEFAULT_TIMEOUT_S) -> EmulatorResult:
        """Bulk region dump: Lua reads via readRange in chunks and writes an
        xxd-style hex file (dump.hex) to scratch. Loads `slot` before dumping if given."""
        if not (1 <= length <= DUMP_RAM_MAX):
            return EmulatorResult(success=False, error_class="bad-args",
                                  error=f"length must be in [1, {DUMP_RAM_MAX}]")
        to = max(timeout, 12.0 + frames / 60.0 * 1.3)
        return self._run_with_lua("dumpram", build_dump_ram_lua(start_addr, length, frames, slot),
                                  rom_path, to)

    def dump_oam(self, rom_path: Optional[str], frames: int = 60, oam_base: int = 0x04001000,
                 timeout: float = DEFAULT_TIMEOUT_S) -> EmulatorResult:
        return self._run_with_lua("oam", build_dump_oam_lua(frames, oam_base), rom_path, timeout)

    def dump_entities(self, rom_path: Optional[str], entity_base: int, entity_size: int,
                      entity_count: int, boss_flag_address: Optional[int] = None, frames: int = 60,
                      timeout: float = DEFAULT_TIMEOUT_S) -> EmulatorResult:
        return self._run_with_lua("entities",
                                  build_dump_entities_lua(frames, entity_base, entity_size,
                                                          entity_count, boss_flag_address),
                                  rom_path, timeout)

    def run_lua_script(self, rom_path: Optional[str], script: str,
                       timeout: float = DEFAULT_TIMEOUT_S) -> EmulatorResult:
        return self._run_with_lua("runlua", build_run_lua_wrap(script), rom_path, timeout)

    def run_sequence(self, rom_path: Optional[str], frames: int = 300, capture_every: int = 30,
                     max_screenshots: int = 5, timeout: Optional[float] = None) -> EmulatorResult:
        to = timeout or max(DEFAULT_TIMEOUT_S, 12.0 + frames / 60.0 * 1.3)
        return self._run_with_lua("seq",
                                  build_run_sequence_lua(frames, capture_every, max_screenshots),
                                  rom_path, to)

    def state_slot_save(self, rom_path: Optional[str], slot: int, frames_before: int = 60,
                        timeout: float = DEFAULT_TIMEOUT_S) -> EmulatorResult:
        """Save core state to mGBA slot n (V18/V20: slots WORK; file API dead V4/V9)."""
        if not (0 <= int(slot) <= 9):
            return EmulatorResult(success=False, error_class="bad-args", error="slot must be 0..9")
        return self._run_with_lua(f"ss{int(slot)}",
                                  build_state_slot_lua(int(slot), "save", frames_before),
                                  rom_path, timeout)

    def state_slot_load(self, rom_path: Optional[str], slot: int, frames_before: int = 30,
                        readback_addr: Optional[int] = None,
                        timeout: float = DEFAULT_TIMEOUT_S) -> EmulatorResult:
        """Load core state from mGBA slot n (cross-process persistence proven by p5)."""
        if not (0 <= int(slot) <= 9):
            return EmulatorResult(success=False, error_class="bad-args", error="slot must be 0..9")
        return self._run_with_lua(f"sl{int(slot)}",
                                  build_state_slot_lua(int(slot), "load", frames_before, readback_addr),
                                  rom_path, timeout)
