"""MCP server for mGBA emulator control â€” GBA-focused, Windows-first (PLAN.md Â§12.4).

Design notes:
  * Every emulator-backed call runs in a worker thread via asyncio.to_thread so the MCP
    event loop stays responsive and two concurrent requests truly interleave (W4 acceptance).
  * Failures return CallToolResult(isError=True) with the emulator's classified diagnostics
    (error_class + markers), not bare error strings disguised as success.
  * Schema surface per Â§12.4: no savestate_file params anywhere; mgba_run_sequence has no
    inputs/savestates (final-build input methods are dead â€” V8/V17/V18). Slot-based state
    (V18/V20: WORKING, cross-process) is exposed as two thin tools: mgba_save_slot /
    mgba_load_slot â€” added after Â§12.4 was written, on the strength of that evidence.
  * All cold boots pass -l 0 and -b <BIOS> (D4/V15); real-time pacing: N frames â‰ˆ N/60 s.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import Tool, TextContent, ImageContent, CallToolResult

from .emulator import MGBAEmulator, validate_and_normalize_png, PROJECT_ROOT
from .bridge_client import BridgeError
from .games import (ProfileStartupError, all_profile_tools, get_profiles,
                    invoke_profile_tool, profile_dispatch_table, resolve_rom)
from .session import BridgeSession, SessionLostError
from .utils import parse_int

server = Server("mgba-mcp")

_emulator: MGBAEmulator | None = None


def get_emulator() -> MGBAEmulator:
    global _emulator
    if _emulator is None:
        _emulator = MGBAEmulator()
    return _emulator

# ── persistent session — single instance per server process ─────
_session: BridgeSession | None = None
_session_lock = asyncio.Lock()   # serialize all session RPCs
PLAN_A_DUMP_DIR = PROJECT_ROOT / "tmp" / "planA" / "dumps"

# Named dump regions for mgba_dump_ram / mgba_session_dump_ram.
_REGION_TABLE = {
    "wram_full": (0x02000000, 524288),
    "iram_full": (0x03000000, 524288),
}

# Static GBA domain bases (Appendix A) — used only for display; the bridge resolves
# bases at runtime (V28: member dispatch is dead in this build, so these are what it uses too).
_DOMAIN_BASES = {"bios": 0x00000000, "wram": 0x02000000, "iwram": 0x03000000, "io": 0x04000000,
                 "palette": 0x05000000, "vram": 0x06000000, "oam": 0x07000000,
                 "cart0": 0x08000000, "cart1": 0x0a000000, "cart2": 0x0c000000}

# GBA memory domains. The bridge resolves domain+offset;
# these names are what clients may pass.
DOMAINS = ["bios", "wram", "iwram", "io", "palette", "vram", "oam", "cart0", "cart1", "cart2"]
_DOMAIN_PROP = {
    "type": "string",
    "enum": DOMAINS,
    "description": ("Memory domain (appendix A). Resolves to a base address in the bridge; "
                    "use instead of an absolute address, with `offset` within the domain."),
}

# Where session-produced buffers land (state-state buffer saves, §3.5).
PLAN_A_STATE_DIR = PROJECT_ROOT / "tmp" / "planA" / "state_buffers"


def _bridge_error_result(e: BridgeError) -> CallToolResult:
    """Map a bridge error to a tool result; capability failures get structured output."""
    msg = str(e)
    if "capability_unavailable:" in msg:
        reason = msg.split("capability_unavailable:", 1)[1].strip()
        text = f"[capability_unavailable] {reason}"
    else:
        text = f"bridge: {msg}"
    return CallToolResult(content=[TextContent(type="text", text=text)], isError=True)


async def _session_call(fn) -> tuple[object, CallToolResult | None]:
    """Run fn(sess) in a worker thread under the session lock.

    Returns (result, None) on success or (None, error_result) on failure —
    session-lost and bridge errors are mapped to CallToolResults here so every
    session tool reports uniformly (no hangs, structured capability errors)."""
    async with _session_lock:
        sess = _get_session()
        if not sess.active:
            return None, _no_session_error("No active session — call mgba_session_start first.")
        try:
            return await asyncio.to_thread(fn, sess), None
        except SessionLostError as e:
            return None, CallToolResult(content=[TextContent(type="text", text=f"[session-lost] {e}")], isError=True)
        except BridgeError as e:
            return None, _bridge_error_result(e)


def _get_session() -> BridgeSession:
    global _session
    if _session is None:
        _session = BridgeSession()
    return _session


def _no_session_error(text: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=text)], isError=True)


def _assert_scratch_path(p: str) -> Path:
    """R1 hygiene for dump files: must be absolute and under <root>/tmp."""
    ap = Path(os.path.normpath(p))
    if not ap.is_absolute():
        raise ValueError(f"path must be absolute (R1 hygiene): {p!r}")
    try:
        ap.relative_to(PROJECT_ROOT / "tmp")
        return ap
    except ValueError as e:
        raise ValueError(f"path not under {PROJECT_ROOT}/tmp: {p!r}") from e


# â”€â”€ tool schemas (W4) â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

_ROM_PROP = {
    "type": ["string", "null"],
    "description": ("Path to a ROM file. When omitted/null, resolved by the default-ROM rule: "
                    "active session's loaded ROM (if it matches a registered game profile) → "
                    "single registered profile's default. Pass an explicit rom_path to be "
                    "unambiguous."),
}


def _list_tools() -> list[Tool]:
    tools = [
        Tool(
            name="mgba_run",
            description=("Run a ROM for N frames and capture one screenshot (cold boot per call; "
                         "N frames â‰ˆ N/60 s real time). Returns normalized 240x160 PNG plus run diagnostics."),
            inputSchema={
                "type": "object",
                "properties": {
                    "rom_path": _ROM_PROP,
                    "frames": {"type": ["integer", "string"], "minimum": 1, "description": "Frames to run (default 60 â‰ˆ 1 s).", "default": 60},
                    "screenshot": {"type": "boolean", "description": "Capture the final screen (default true).", "default": True},
                },
            },
        ),
        Tool(
            name="mgba_screenshot",
            description=("Capture a screenshot from the active session and return it as an image content object (no text description)."),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="mgba_read_memory",
            description=("Read specific bytes at GBA core addresses after N frames of emulation. "
                         "Example addresses: WRAM 0x03000000, OAM 0x04001000, cartridge 0x08000000+. "
                         "Returns one hex-labeled value per address plus a screenshot."),
            inputSchema={
                "type": "object",
                "properties": {
                    "rom_path": _ROM_PROP,
                    "addresses": {"type": "array", "items": {"type": ["integer", "string"]},
                                  "description": "GBA core addresses as ints or '0x'-prefixed hex strings (e.g. [4294967296] or [\"0x10000000\"]).",
                                  "minItems": 1, "maxItems": 64},
                    "frames": {"type": ["integer", "string"], "minimum": 0, "default": 60,
                               "description": "Frames to run before reading (N/60 s real time)."},
                },
                "required": ["addresses"],
            },
        ),
        Tool(
            name="mgba_read_range",
            description=("Read a contiguous GBA core memory range via the fast emu:readRange API. "
                         "Cartridge core addresses are ROM-file-linear (0x08000000 = file offset 0)."),
            inputSchema={
                "type": "object",
                "properties": {
                    "rom_path": _ROM_PROP,
                    "start_address": {"type": ["integer", "string"], "description": "Starting GBA core address (int or '0x'-prefixed hex string)."},
                    "length": {"type": ["integer", "string"], "minimum": 1, "maximum": 8192,
                               "default": 256, "description": "Bytes to read (max 8192)."},
                    "frames": {"type": ["integer", "string"], "minimum": 0, "default": 30,
                               "description": "Frames to run before reading."},
                },
                "required": ["start_address"],
            },
        ),
        Tool(
            name="mgba_dump_oam",
            description=("Dump all 40 GBA OAM sprite objects (Y, X-char, tile id, attr0 flags, hidden/visible). "
                         "Primary tool for verifying in-game movement (PLAN Â§13.7)."),
            inputSchema={
                "type": "object",
                "properties": {
                    "rom_path": _ROM_PROP,
                    "frames": {"type": ["integer", "string"], "minimum": 0, "default": 60},
                    "oam_base": {"type": ["integer", "string"], "description": "OAM core address (GBA default 0x04001000, int or '0x'-prefixed hex string)."},
                },
            },
        ),
        Tool(
            name="mgba_run_lua",
            description=("Run a custom Lua script inside the emulated process. The preamble provides: json codec "
                         "(require('json') already loaded as `json`), write_output(tbl) (writes output.json), and "
                         "mgba_mcp_finish() which MUST be called when done (else timeout). Use callbacks:add('frame', ...) "
                         "for frame-gated work. NOTE: emu input methods, step/runFrame, and game-title/platform calls are "
                         "DEAD in this build â€” calling them kills your callback silently."),
            inputSchema={
                "type": "object",
                "properties": {
                    "rom_path": _ROM_PROP,
                    "script": {"type": "string", "description": "Lua code appended after the mgba-mcp preamble."},
                    "timeout": {"type": ["integer", "string"], "default": 30, "minimum": 10,
                                "description": "Max wall seconds for this cold-boot run."},
                },
                "required": ["script"],
            },
        ),
        Tool(
            name="mgba_xxd",
            description=("Hex dump of ROM file bytes (offline; no emulator). 'disassemble' is GB/LR35902-only and "
                         "auto-rejected for GBA images (header byte 0x78) â€” use Ghidra for ARM."),
            inputSchema={
                "type": "object",
                "properties": {
                    "rom_path": _ROM_PROP,
                    "offset": {"type": ["integer", "string"], "default": 0},
                    "length": {"type": ["integer", "string"], "default": 256, "maximum": 4096},
                    "disassemble": {"type": "boolean", "default": False,
                                    "description": "LR35902 (Game Boy only) disassembly."},
                },
            },
        ),
        Tool(
            name="mgba_search_bytes",
            description="Search a byte pattern in the ROM file (offline). Returns matching offsets with context.",
            inputSchema={
                "type": "object",
                "properties": {
                    "rom_path": _ROM_PROP,
                    "pattern": {"type": "string", "description": "Hex string ('CD 96 42' or 'CD9642')."},
                    "start_offset": {"type": ["integer", "string"], "default": 0},
                    "max_results": {"type": ["integer", "string"], "default": 50, "maximum": 1000},
                },
                "required": ["pattern"],
            },
        ),
        Tool(
            name="mgba_run_sequence",
            description=("Capture run: N frames with up to 5 periodic screenshots + GBA-OAM freeze detection. "
                         "NO timed inputs and NO file savestates (final build cannot inject input; slots are separate tools)."),
            inputSchema={
                "type": "object",
                "properties": {
                    "rom_path": _ROM_PROP,
                    "frames": {"type": ["integer", "string"], "default": 300, "description": "Total frames (N/60 s real time)."},
                    "capture_every": {"type": ["integer", "string"], "default": 30},
                    "max_screenshots": {"type": ["integer", "string"], "default": 5, "maximum": 8},
                    "timeout": {"type": ["integer", "string"], "description": "Wall seconds; default derived from frames."},
                },
            },
        ),
        Tool(
            name="mgba_save_slot",
            description=("Save the core state to an mGBA slot (0-9) after N frames. Slot persists as <rom>.ss<n> next "
                         "to the ROM and can be loaded by a later, separate cold boot â€” use for step checkpointing."),
            inputSchema={
                "type": "object",
                "properties": {
                    "rom_path": _ROM_PROP,
                    "slot": {"type": ["integer", "string"], "minimum": 0, "maximum": 9},
                    "frames_before": {"type": ["integer", "string"], "default": 60,
                                      "description": "Frames to run before saving."},
                },
                "required": ["slot"],
            },
        ),
        Tool(
            name="mgba_load_slot",
            description=("Load core state from an mGBA slot (0-9) after N frames, with optional 8-bit readback at a "
                         "core address to verify the restore."),
            inputSchema={
                "type": "object",
                "properties": {
                    "rom_path": _ROM_PROP,
                    "slot": {"type": ["integer", "string"], "minimum": 0, "maximum": 9},
                    "frames_before": {"type": ["integer", "string"], "default": 30},
                    "readback_address": {"type": ["integer", "null"],
                                         "description": "Optional GBA core address to read one byte after loading."},
                },
                "required": ["slot"],
            },
        ),
        Tool(
            name="mgba_dump_ram",
            description=("Bulk RAM dump (cold boot): read a region via emu:readRange in chunks and write an xxd-style hex file to tmp/planA/dumps/. Optional `slot` loads that slot before dumping. Returns size + SHA-256 + path."),
            inputSchema={
                "type": "object",
                "properties": {
                    "rom_path": _ROM_PROP,
                    "start_address": {"type": ["integer", "string"], "description": "Region start (GBA core address, int or '0x'-prefixed hex string)."},
                    "length": {"type": ["integer", "string"], "default": 256, "maximum": 1048576},
                    "region": {"type": "string", "enum": ["wram_full", "iram_full"],
                               "description": "Named region (overrides start_address+length)."},
                    "frames": {"type": ["integer", "string"], "default": 60, "description": "Frames to run before dumping."},
                    "slot": {"type": ["integer", "null"], "minimum": 0, "maximum": 9,
                             "description": "Load this slot's state before dumping (slot-anchored dump)."},
                },
            },
        ),
        Tool(
            name="mgba_session_start",
            description=("Start a persistent mGBA session: launches one mGBA instance with lua/bridge_ext.lua and keeps it alive across tool calls (no cold boot per call). Port pre-flight kills only this project's mGBA build (C3/V20). Optional `slot` loads at start. Real-time pacing applies (V18: no pause/frame-advance in this build)."),
            inputSchema={
                "type": "object",
                "properties": {
                    "rom_path": _ROM_PROP,
                    "slot": {"type": ["integer", "null"], "minimum": 0, "maximum": 9},
                },
            },
        ),
        Tool(
            name="mgba_session_stop",
            description=("Stop the persistent mGBA session (kills the mGBA process tree, closes the bridge socket). Idempotent. Use when done — do not leave sessions running across unrelated work."),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="mgba_session_read8",
            description=("Read 8 bits at a GBA core address from the active session (no cold boot). "
                         "Give either `address` (absolute) or `domain`+`offset`."),
            inputSchema={
                "type": "object",
                "properties": {
                    "address": {"type": ["integer", "string"], "minimum": 0, "description": "Absolute GBA core address (int or '0x'-prefixed hex string)."},
                    "domain": _DOMAIN_PROP,
                    "offset": {"type": ["integer", "string"], "minimum": 0, "description": "Offset within domain (int or '0x'-prefixed hex string; required with `domain`)"},
                },
            },
        ),
        Tool(
            name="mgba_session_read16",
            description=("Read 16 bits (little-endian) at a GBA core address from the active session. "
                         "Give either `address` (absolute) or `domain`+`offset`."),
            inputSchema={
                "type": "object",
                "properties": {
                    "address": {"type": ["integer", "string"], "minimum": 0, "description": "Absolute GBA core address (int or '0x'-prefixed hex string)."},
                    "domain": _DOMAIN_PROP,
                    "offset": {"type": ["integer", "string"], "minimum": 0, "description": "Offset within domain (int or '0x'-prefixed hex string; required with `domain`)"},
                },
            },
        ),
        Tool(
            name="mgba_session_read32",
            description=("Read 32 bits (little-endian) at a GBA core address from the active session. "
                         "Give either `address` (absolute) or `domain`+`offset`."),
            inputSchema={
                "type": "object",
                "properties": {
                    "address": {"type": ["integer", "string"], "minimum": 0, "description": "Absolute GBA core address (int or '0x'-prefixed hex string)."},
                    "domain": _DOMAIN_PROP,
                    "offset": {"type": ["integer", "string"], "minimum": 0, "description": "Offset within domain (int or '0x'-prefixed hex string; required with `domain`)"},
                },
            },
        ),
        Tool(
            name="mgba_session_write8",
            description=("Write one byte to a GBA core address in the active session. STATE-MUTATING. "
                         "Give either `address` (absolute) or `domain`+`offset`."),
            inputSchema={
                "type": "object",
                "properties": {
                    "address": {"type": ["integer", "string"], "minimum": 0, "description": "Absolute GBA core address (int or '0x'-prefixed hex string)."},
                    "domain": _DOMAIN_PROP,
                    "offset": {"type": ["integer", "string"], "minimum": 0, "description": "Offset within domain (int or '0x'-prefixed hex string; required with `domain`)"},
                    "value": {"type": ["integer", "string"], "minimum": 0, "maximum": 255},
                },
                "required": ["value"],
            },
        ),
        Tool(
            name="mgba_session_write16",
            description=("Write 16 bits (little-endian) to a GBA core address in the active session. STATE-MUTATING. "
                         "Give either `address` (absolute) or `domain`+`offset`."),
            inputSchema={
                "type": "object",
                "properties": {
                    "address": {"type": ["integer", "string"], "minimum": 0, "description": "Absolute GBA core address (int or '0x'-prefixed hex string)."},
                    "domain": _DOMAIN_PROP,
                    "offset": {"type": ["integer", "string"], "minimum": 0, "description": "Offset within domain (int or '0x'-prefixed hex string; required with `domain`)"},
                    "value": {"type": ["integer", "string"], "minimum": 0, "maximum": 65535},
                },
                "required": ["value"],
            },
        ),
        Tool(
            name="mgba_session_write32",
            description=("Write 32 bits (little-endian) to a GBA core address in the active session. STATE-MUTATING. "
                         "Give either `address` (absolute) or `domain`+`offset`."),
            inputSchema={
                "type": "object",
                "properties": {
                    "address": {"type": ["integer", "string"], "minimum": 0, "description": "Absolute GBA core address (int or '0x'-prefixed hex string)."},
                    "domain": _DOMAIN_PROP,
                    "offset": {"type": ["integer", "string"], "minimum": 0, "description": "Offset within domain (int or '0x'-prefixed hex string; required with `domain`)"},
                    "value": {"type": ["integer", "string"], "minimum": 0, "maximum": 4294967295},
                },
                "required": ["value"],
            },
        ),
        Tool(
            name="mgba_session_read_range",
            description=("Read a range from the active session (no cold boot). Give either `start_address` (absolute) "
                         "or `domain`+`offset`. Chunked internally; max 65536 bytes."),
            inputSchema={
                "type": "object",
                "properties": {
                    "start_address": {"type": ["integer", "string"], "minimum": 0, "description": "Starting GBA core address (absolute; int or '0x'-prefixed hex string)."},
                    "domain": _DOMAIN_PROP,
                    "offset": {"type": ["integer", "string"], "minimum": 0, "description": "Offset within domain (int or '0x'-prefixed hex string; required with `domain`)"},
                    "length": {"type": ["integer", "string"], "default": 256, "maximum": 65536},
                },
            },
        ),
        Tool(
            name="mgba_session_dump_ram",
            description=("Bulk dump a region from the active session via one bridge RPC (Lua writes xxd-style hex file in mGBA cwd; copied to tmp/planA/dumps/). Returns size + SHA-256 + path. Optional `slot` loads before dumping (slot-anchored snapshot)."),
            inputSchema={
                "type": "object",
                "properties": {
                    "region": {"type": "string", "enum": ["wram_full", "iram_full"]},
                    "start_address": {"type": ["integer", "string"], "minimum": 0},
                    "length": {"type": ["integer", "string"], "default": 256, "maximum": 1048576},
                    "slot": {"type": ["integer", "null"], "minimum": 0, "maximum": 9},
                },
            },
        ),
        Tool(
            name="mgba_session_save_slot",
            description=("Save the active session's state to an mGBA slot (0-9). Slot persists next to the ROM."),
            inputSchema={
                "type": "object",
                "properties": {"slot": {"type": ["integer", "string"], "minimum": 0, "maximum": 9}},
                "required": ["slot"],
            },
        ),
        Tool(
            name="mgba_session_load_slot",
            description=("Load an mGBA slot (0-9) into the active session (replaces current state)."),
            inputSchema={
                "type": "object",
                "properties": {"slot": {"type": ["integer", "string"], "minimum": 0, "maximum": 9}},
                "required": ["slot"],
            },
        ),
        Tool(
            name="mgba_session_screenshot",
            description=("DEPRECATED — use mgba_screenshot instead (returns a raw ImageContent, no text description; better for LLM agents). Capture a screenshot from the active session and return it as an image."),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="mgba_session_screenshot_path",
            description=("Capture a screenshot from the active session and return its absolute path (under <root>/tmp)."),
            inputSchema={"type": "object", "properties": {}},
        ),
        # ── full API coverage: one tool per documented Core method ─────
        # Methods dead in this build still exist as tools; they return
        # [capability_unavailable] errors, never hangs (rule 3).
        Tool(
            name="mgba_session_set_keys",
            description=("Set the active key bitmask (emu:setKeys). DEAD in this build — returns "
                         "capability_unavailable (V18/V34); input goes through SendInput externally (ECR-3)."),
            inputSchema={
                "type": "object",
                "properties": {"keys": {"type": ["integer", "string"], "minimum": 0, "maximum": 1023,
                                         "description": "Bitmask of C.GBA_KEY bits (A=0..L=9)."}},
                "required": ["keys"],
            },
        ),
        Tool(
            name="mgba_session_get_keys",
            description=("Return the active key bitmask (emu:getKeys). DEAD in this build — returns capability_unavailable."),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="mgba_session_get_key",
            description=("Return whether one key is pressed (emu:getKey, 0/1). DEAD in this build — returns capability_unavailable."),
            inputSchema={
                "type": "object",
                "properties": {"key": {"type": ["integer", "string"], "minimum": 0, "maximum": 9,
                                      "description": "C.GBA_KEY index (A=0..L=9)."}},
                "required": ["key"],
            },
        ),
        Tool(
            name="mgba_session_add_key",
            description=("Press one key (emu:addKey). DEAD in this build — returns capability_unavailable (V18/V34)."),
            inputSchema={
                "type": "object",
                "properties": {"key": {"type": ["integer", "string"], "minimum": 0, "maximum": 9,
                                      "description": "C.GBA_KEY index (A=0..L=9)."}},
                "required": ["key"],
            },
        ),
        Tool(
            name="mgba_session_add_keys",
            description=("Press multiple keys at once (emu:addKeys, bitmask). DEAD in this build — returns capability_unavailable."),
            inputSchema={
                "type": "object",
                "properties": {"keys": {"type": ["integer", "string"], "minimum": 0, "maximum": 1023,
                                         "description": "Bitmask of C.GBA_KEY bits (A=0..L=9)."}},
                "required": ["keys"],
            },
        ),
        Tool(
            name="mgba_session_clear_key",
            description=("Release one key (emu:clearKey). DEAD in this build — returns capability_unavailable."),
            inputSchema={
                "type": "object",
                "properties": {"key": {"type": ["integer", "string"], "minimum": 0, "maximum": 9,
                                      "description": "C.GBA_KEY index (A=0..L=9)."}},
                "required": ["key"],
            },
        ),
        Tool(
            name="mgba_session_clear_keys",
            description=("Release multiple keys (emu:clearKeys, bitmask). DEAD in this build — returns capability_unavailable."),
            inputSchema={
                "type": "object",
                "properties": {"keys": {"type": ["integer", "string"], "minimum": 0, "maximum": 1023,
                                         "description": "Bitmask of C.GBA_KEY bits (A=0..L=9)."}},
                "required": ["keys"],
            },
        ),
        Tool(
            name="mgba_session_run_frame",
            description=("Advance exactly one frame (emu:runFrame). DEAD in this build — returns capability_unavailable "
                         "(V34); real-time pacing applies. On builds where it works, calling from the frame-callback "
                         "context may deadlock."),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="mgba_session_step",
            description=("Advance one step (emu:step). DEAD in this build — returns capability_unavailable (V34)."),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="mgba_session_current_frame",
            description=("Current frame counter (emu:currentFrame). DEAD in this build — returns capability_unavailable (V18/V34)."),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="mgba_session_frame_cycles",
            description=("Current frame cycle count (emu:frameCycles). DEAD in this build — returns capability_unavailable."),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="mgba_session_frequency",
            description=("Emulator frame frequency (emu:frequency). DEAD in this build — returns capability_unavailable."),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="mgba_session_get_game_title",
            description=("Game title from the ROM header (emu:getGameTitle). DEAD in this build — returns capability_unavailable."),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="mgba_session_get_game_code",
            description=("Game code from the ROM header (emu:getGameCode). DEAD in this build — returns capability_unavailable."),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="mgba_session_platform",
            description=("Platform ID (0=GBA, 1=NES, …; emu:platform). DEAD in this build — returns capability_unavailable."),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="mgba_session_rom_size",
            description=("Loaded ROM size in bytes (emu:romSize). DEAD in this build — returns capability_unavailable."),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="mgba_session_checksum",
            description=("ROM checksum (emu:checksum; type 0=none, 1=CRC16, 2=CRC32). DEAD in this build — returns capability_unavailable."),
            inputSchema={
                "type": "object",
                "properties": {"type": {"type": ["integer", "string"], "default": 0,
                                     "description": "Checksum type (0=none, 1=CRC16, 2=CRC32)."}},
            },
        ),
        Tool(
            name="mgba_session_reset",
            description=("Reset the emulation (emu:reset; fires the reset callback via CoreAdapter). STATE-MUTATING — "
                         "save to a slot before this call (D22, no confirm flag)."),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="mgba_session_save_state_file",
            description=("Save core state to a file (emu:saveStateFile). On this build flag bit 0 (1) makes mGBA "
                         "write a PNG screenshot instead of the savestate — use flags=0 for state only. Loading is "
                         "broken in this mGBA build; use mgba_session_save_slot for reliable save/restore. "
                         "Path under <root>/tmp."),
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Absolute path under <root>/tmp (R1)."},
                    "flags": {"type": ["integer", "string"], "default": 0, "description": "Save flags; bit 0 (1) requests a PNG screenshot instead of the state. Use 0 for state only."},
                },
                "required": ["path"],
            },
        ),
        Tool(
            name="mgba_session_load_state_file",
            description=("Load core state from a file (emu:loadStateFile). Broken in this mGBA build — it silently "
                         "no-ops for every flag value (verified across sessions); use mgba_session_load_slot instead. "
                         "Path under <root>/tmp."),
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Absolute path under <root>/tmp (R1)."},
                    "flags": {"type": ["integer", "string"], "default": 29, "description": "Load flags (1=state, 2=screenshot, 8=audio)."},
                },
                "required": ["path"],
            },
        ),
        Tool(
            name="mgba_session_save_state_buffer",
            description=("Save core state to a buffer (emu:saveStateBuffer); the buffer is too large for MCP params, so it "
                         "is written to `path` in mGBA's cwd and copied to tmp/planA/state_buffers/. DEAD in this build — "
                         "returns capability_unavailable (V34)."),
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative filename in mGBA's cwd (no separators)."},
                    "flags": {"type": ["integer", "string"], "default": 31, "description": "Save flags (1=state, 2=screenshot, 4=audio)."},
                },
                "required": ["path"],
            },
        ),
        Tool(
            name="mgba_session_load_state_buffer",
            description=("Load core state from a buffer file (emu:loadStateBuffer); the buffer is read from `path` via io. "
                         "DEAD in this build — returns capability_unavailable (V34). Path under <root>/tmp."),
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Absolute path under <root>/tmp (R1) with the buffer bytes."},
                    "flags": {"type": ["integer", "string"], "default": 29, "description": "Load flags (1=state, 2=screenshot, 8=audio)."},
                },
                "required": ["path"],
            },
        ),
        Tool(
            name="mgba_session_load_save_file",
            description=("Load the game's in-game save file (emu:loadSaveFile); `temporary` keeps a copy instead of replacing. "
                         "STATE-MUTATING — save to a slot before this call (D22). DEAD in this build — returns capability_unavailable (V9)."),
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Absolute path under <root>/tmp (R1) with the .sav file."},
                    "temporary": {"type": "boolean", "default": False, "description": "Keep a temporary copy of the old save."},
                },
                "required": ["path"],
            },
        ),
        Tool(
            name="mgba_session_autoload_save",
            description=("Auto-load the game's save (emu:autoloadSave). STATE-MUTATING — save to a slot before this call (D22). "
                         "DEAD in this build — returns capability_unavailable (V9)."),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="mgba_session_load_file",
            description=("Replace the currently loaded ROM (emu:loadFile). STATE-MUTATING — rollback = reload same path or "
                         "restore a slot (D22, no confirm flag). DEAD in this build — returns capability_unavailable."),
            inputSchema={
                "type": "object",
                "properties": {"path": {"type": "string", "description": "Absolute ROM path under <root>/tmp (R1)."}},
                "required": ["path"],
            },
        ),
        Tool(
            name="mgba_session_read_register",
            description=("Read an emulator register by name (emu:readRegister, e.g. 'pc', 'sp', 'a'). DEAD in this build — "
                         "returns capability_unavailable (probed 2026-11-26)."),
            inputSchema={
                "type": "object",
                "properties": {"regName": {"type": "string", "description": "Register name (e.g. 'pc', 'sp', 'a')."}},
                "required": ["regName"],
            },
        ),
        Tool(
            name="mgba_session_write_register",
            description=("Write an emulator register by name (emu:writeRegister). STATE-MUTATING — save to a slot before "
                         "this call (D22). DEAD in this build — returns capability_unavailable."),
            inputSchema={
                "type": "object",
                "properties": {
                    "regName": {"type": "string", "description": "Register name (e.g. 'pc', 'sp', 'a')."},
                    "value": {"type": ["integer", "string"], "minimum": 0, "maximum": 4294967295},
                },
                "required": ["regName", "value"],
            },
        ),
        Tool(
            name="mgba_session_console_log",
            description=("Log a message via the in-emulator console (console:log). Works in this build (V18); useful for "
                         "annotating runs and debugging callback handlers."),
            inputSchema={
                "type": "object",
                "properties": {"msg": {"type": "string", "description": "Message to log."}},
                "required": ["msg"],
            },
        ),
        Tool(
            name="mgba_session_console_warn",
            description=("Warn via the in-emulator console (console:warn). Works in this build (V18)."),
            inputSchema={
                "type": "object",
                "properties": {"msg": {"type": "string", "description": "Message to warn."}},
                "required": ["msg"],
            },
        ),
        Tool(
            name="mgba_session_console_error",
            description=("Error via the in-emulator console (console:error). Works in this build (V18)."),
            inputSchema={
                "type": "object",
                "properties": {"msg": {"type": "string", "description": "Message to error."}},
                "required": ["msg"],
            },
        ),
        Tool(
            name="mgba_session_add_callback",
            description=("Register a user callback (callbacks:add). `lua_handler` is the Lua function BODY as a string, "
                         "compiled in mGBA's environment; it can use emu/console/io and writes files to mGBA's cwd — collect "
                         "them with mgba_session_collect_files. Handler errors are pcall-guarded (never kill the bridge). "
                         "Returns the cbid for removal."),
            inputSchema={
                "type": "object",
                "properties": {
                    "callback": {"type": "string", "enum": ["alarm", "crashed", "frame", "keysRead", "reset",
                                                         "savedataUpdated", "sleep", "shutdown", "start", "stop"],
                                "description": "Callback name (see mGBA docs)."},
                    "lua_handler": {"type": "string",
                                    "description": "Lua function body, e.g. 'io.open(\"log.txt\", \"a\").write(frameNo)'."},
                },
                "required": ["callback", "lua_handler"],
            },
        ),
        Tool(
            name="mgba_session_remove_callback",
            description=("Remove a previously registered callback by cbid (callbacks:remove)."),
            inputSchema={
                "type": "object",
                "properties": {"cbid": {"type": ["integer", "string"], "description": "Callback id from mgba_session_add_callback."}},
                "required": ["cbid"],
            },
        ),
        Tool(
            name="mgba_session_collect_files",
            description=("Copy files written into mGBA's cwd (e.g. by a registered callback handler) into "
                         "tmp/planA/callbacks/. Returns each file's path, size and SHA-256."),
            inputSchema={
                "type": "object",
                "properties": {"files": {"type": "array", "items": {"type": "string"},
                                         "description": "Relative filenames in mGBA's cwd (no separators).", "minItems": 1}},
                "required": ["files"],
            },
        ),
        Tool(
            name="mgba_session_list_domains",
            description=("List GBA memory domains (emu.memory) with base/size/bound. In this build member dispatch is "
                         "broken (V28) so values fall back to documented static bases and are marked verified=false; use "
                         "the absolute-address tools or domain+offset parameters for access."),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="mgba_util_expand_bitmask",
            description=("Pure utility (no mGBA round trip): expand a key bitmask into the list of set bit indices "
                         "(C.GBA_KEY: A=0, B=1, Select=2, Start=3, Right=4, Left=5, Up=6, Down=7, R=8, L=9)."),
            inputSchema={
                "type": "object",
                "properties": {"mask": {"type": ["integer", "string"], "minimum": 0, "maximum": 1023}},
                "required": ["mask"],
            },
        ),
        Tool(
            name="mgba_util_make_bitmask",
            description=("Pure utility (no mGBA round trip): build a key bitmask from bit indices "
                         "(C.GBA_KEY: A=0, B=1, Select=2, Start=3, Right=4, Left=5, Up=6, Down=7, R=8, L=9)."),
            inputSchema={
                "type": "object",
                "properties": {"bits": {"type": "array", "items": {"type": ["integer", "string"], "minimum": 0, "maximum": 9},
                                     "description": "Bit indices to set.", "minItems": 1}},
                "required": ["bits"],
            },
        ),
        Tool(
            name="mgba_ram_diff",
            description=("Diff two hex dump files (produced by mgba_dump_ram / mgba_session_dump_ram) and list changed offsets with old/new byte values. Both files must live under <root>/tmp."),
            inputSchema={
                "type": "object",
                "properties": {
                    "file_a": {"type": "string", "description": "Path to first dump file (absolute, under <root>/tmp)."},
                    "file_b": {"type": "string", "description": "Path to second dump file (absolute, under <root>/tmp)."},
                },
                "required": ["file_a", "file_b"],
            },
        ),
        Tool(
            name="mgba_ram_search",
            description=("Search a byte pattern in a RAM dump file (under <root>/tmp). Returns matching offsets relative to the region start, with context."),
            inputSchema={
                "type": "object",
                "properties": {
                    "dump_file": {"type": "string", "description": "Path to dump file (absolute, under <root>/tmp)."},
                    "pattern": {"type": "string", "description": "Hex string ('CD 96 42' or 'CD9642')."},
                    "max_results": {"type": ["integer", "string"], "default": 50, "maximum": 1000},
                },
                "required": ["dump_file", "pattern"],
            },
        ),
    ]
    # Game profiles register additional tools; fail fast on name collisions.
    try:
        tools.extend(all_profile_tools({t.name for t in tools}))
    except ProfileStartupError as e:
        raise SystemExit(f"game profile error at startup: {e}")
    return tools


@server.list_tools()
async def list_tools() -> list[Tool]:
    return _list_tools()


# â”€â”€ LR35902 (Game Boy CPU) disassembler â€” GB images only (Â§12.4: clearly labeled) â”€â”€

_LR35902_OPCODES = {
    0x00: ("NOP", 1), 0x01: ("LD BC,nn", 3), 0x02: ("LD [BC],A", 1), 0x03: ("INC BC", 1),
    0x04: ("INC B", 1), 0x05: ("DEC B", 1), 0x06: ("LD B,n", 2), 0x07: ("RLCA", 1),
    0x08: ("LD [nn],SP", 3), 0x09: ("ADD HL,BC", 1), 0x0A: ("LD A,[BC]", 1), 0x0B: ("DEC BC", 1),
    0x0C: ("INC C", 1), 0x0D: ("DEC C", 1), 0x0E: ("LD C,n", 2), 0x0F: ("RRCA", 1),
    0x10: ("STOP", 1), 0x11: ("LD DE,nn", 3), 0x12: ("LD [DE],A", 1), 0x13: ("INC DE", 1),
    0x14: ("INC D", 1), 0x15: ("DEC D", 1), 0x16: ("LD D,n", 2), 0x17: ("RLA", 1),
    0x18: ("JR n", 2), 0x19: ("ADD HL,DE", 1), 0x1A: ("LD A,[DE]", 1), 0x1B: ("DEC DE", 1),
    0x1C: ("INC E", 1), 0x1D: ("DEC E", 1), 0x1E: ("LD E,n", 2), 0x1F: ("RRA", 1),
    0x20: ("JR NZ,n", 2), 0x21: ("LD HL,nn", 3), 0x22: ("LD [HL+],A", 1), 0x23: ("INC HL", 1),
    0x24: ("INC H", 1), 0x25: ("DEC H", 1), 0x26: ("LD H,n", 2), 0x27: ("DAA", 1),
    0x28: ("JR Z,n", 2), 0x29: ("ADD HL,HL", 1), 0x2A: ("LD A,[HL+]", 1), 0x2B: ("DEC HL", 1),
    0x2C: ("INC L", 1), 0x2D: ("DEC L", 1), 0x2E: ("LD L,n", 2), 0x2F: ("CPL", 1),
    0x30: ("JR NC,n", 2), 0x31: ("LD SP,nn", 3), 0x32: ("LD [HL-],A", 1), 0x33: ("INC SP", 1),
    0x34: ("INC [HL]", 1), 0x35: ("DEC [HL]", 1), 0x36: ("LD [HL],n", 2), 0x37: ("SCF", 1),
    0x38: ("JR C,n", 2), 0x39: ("ADD HL,SP", 1), 0x3A: ("LD A,[HL-]", 1), 0x3B: ("DEC SP", 1),
    0x3C: ("INC A", 1), 0x3D: ("DEC A", 1), 0x3E: ("LD A,n", 2), 0x3F: ("CCF", 1),
}


def _disassemble_lr35902(data: bytes, base_addr: int) -> list[str]:
    lines = []
    i = 0
    while i < len(data):
        addr = base_addr + i
        opcode = data[i]
        info = _LR35902_OPCODES.get(opcode)
        if not info:
            lines.append(f"{addr:04X}: {opcode:02X}           DB 0x{opcode:02X}")
            i += 1
            continue
        mnemonic, size = info
        hex_bytes = f"{opcode:02X}"
        if size == 2 and i + 1 < len(data):
            operand = data[i + 1]
            hex_bytes = f"{opcode:02X} {operand:02X}"
            if "JR" in mnemonic:
                target = addr + 2 + (operand if operand < 128 else operand - 256)
                mnemonic = mnemonic.replace("n", f"0x{target:04X}")
            elif " n" in mnemonic or ",n" in mnemonic:
                mnemonic = mnemonic.replace("n", f"0x{operand:02X}", 1)
        elif size == 3 and i + 2 < len(data):
            operand = (data[i + 2] << 8) | data[i + 1]
            hex_bytes = f"{opcode:02X} {data[i+1]:02X} {data[i+2]:02X}"
            mnemonic = mnemonic.replace("nn", f"0x{operand:04X}")
        lines.append(f"{addr:04X}: {hex_bytes:<12} {mnemonic}")
        i += size if (size == 2 and i + 1 < len(data)) or (size == 3 and i + 2 < len(data)) else 1
    return lines


# â”€â”€ result shaping helpers â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

def _result_content(text: str, screenshots: list[bytes] | None = None) -> CallToolResult:
    content: list = [TextContent(type="text", text=text)]
    for png in screenshots or []:
        normalized, err = validate_and_normalize_png(png)
        if not normalized:
            continue
        content.append(ImageContent(type="image", data=base64.b64encode(normalized).decode(),
                                    mimeType="image/png"))
    return CallToolResult(content=content, isError=False)


def _error_result(result) -> CallToolResult:
    text = (f"[{result.error_class or 'error'}] {result.error}\n"
            + (f"\ndiagnostics:\n{result.output}" if result.output else ""))
    return CallToolResult(content=[TextContent(type="text", text=text)], isError=True)


def _shot(result, name: str = "screenshot.png") -> bytes | None:
    if name == "screenshot.png":
        return result.screenshot  # already normalized by the emulator layer
    d = Path(result.scratch_dir) if result.scratch_dir else None
    p = (d / name) if d else None
    if p and p.exists():
        return p.read_bytes()
    return None


# ── RAM dump file helpers (mgba_ram_diff / mgba_ram_search) ──────

def _parse_dump_file(path: Path) -> tuple[int, bytes]:
    """Parse an xxd-style dump file (our format: '<ADDR>: <16 hex bytes>  <ascii>').
    Returns (region start address, concatenated bytes)."""
    rows = []
    start_addr = None
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.rstrip("\n")
            if not line.strip():
                continue
            addr_part, rest = line.split(": ", 1)
            try:
                addr = int(addr_part, 16)
            except ValueError:
                continue
            if start_addr is None:
                start_addr = addr
            hex_bytes = re.findall(r"[0-9A-Fa-f]{2}", rest[:48])
            rows.append(bytes(int(h, 16) for h in hex_bytes))
    if not rows:
        raise ValueError(f"no dump lines parsed from {path}")
    return (start_addr or 0), b"".join(rows)


def _ram_diff_text(file_a: Path, file_b: Path) -> str:
    start_a, data_a = _parse_dump_file(file_a)
    start_b, data_b = _parse_dump_file(file_b)
    lines = [f"Diff {file_a.name} vs {file_b.name}:"]
    if start_a != start_b:
        lines.append(f"  WARNING: different base addresses (0x{start_a:08X} vs 0x{start_b:08X}) — "
                     f"offsets compared in file order")
    n = min(len(data_a), len(data_b))
    if len(data_a) != len(data_b):
        lines.append(f"  size mismatch: {len(data_a)} bytes vs {len(data_b)} bytes (compared over first {n})")
    changes = []
    for i in range(n):
        if data_a[i] != data_b[i]:
            changes.append((start_a + i, data_a[i], data_b[i]))
    lines.append(f"  changed bytes: {len(changes)} of {n}")
    for off, old, new in changes[:200]:
        lines.append(f"  0x{off:08X}: 0x{old:02X} -> 0x{new:02X}")
    if len(changes) > 200:
        lines.append(f"  ... ({len(changes) - 200} more, not shown)")
    return "\n".join(lines)


def _ram_search_text(file: Path, pattern: str, max_results: int) -> str:
    start_addr, data = _parse_dump_file(file)
    pattern_str = pattern.replace(" ", "").upper()
    try:
        pat = bytes.fromhex(pattern_str)
    except ValueError as e:
        raise ValueError(f"invalid hex pattern {pattern!r}: {e}")
    matches: list[int] = []
    pos = 0
    while len(matches) < max_results:
        pos = data.find(pat, pos)
        if pos == -1:
            break
        matches.append(pos)
        pos += 1
    limit_note = " (limited to " + str(max_results) + ")" if len(matches) >= max_results else ""
    lines = [f"Search '{pattern_str}' in {file.name} (region starts at 0x{start_addr:08X}): "
             f"found {len(matches)} match(es)" + limit_note, ""]
    for m in matches[:200]:
        ctx_start = max(0, m - 4)
        ctx = data[ctx_start:m + len(pat)]
        lines.append(f"  0x{start_addr + m:08X}: {' '.join(f'{b:02X}' for b in ctx)}")
    if len(matches) > 200:
        lines.append("  ... (truncated to 200)")
    return "\n".join(lines)


# â”€â”€ tool implementations (offline ones are sync; emulator ones go to a thread) â”€â”€

@server.call_tool()
async def call_tool(name: str, arguments: dict[str, Any]) -> CallToolResult:
    """Dispatch a tool call. Emulator-backed tools run in worker threads (W4)."""
    emu = get_emulator()

    # Default-ROM resolution (§4.4): explicit arg > active session's loaded ROM
    # (profile basename match) > single profile default.
    session = _get_session()
    resolved_rom = resolve_rom(arguments.get("rom_path"), active_rom=session.loaded_rom)
    if resolved_rom is not None:
        arguments["rom_path"] = str(resolved_rom)

    if name == "mgba_run":
        frames = parse_int(arguments.get("frames", 60), "frames")
        result = await asyncio.to_thread(
            emu.run_frames, arguments.get("rom_path"),
            frames=frames,
            screenshot=bool(arguments.get("screenshot", True)))
        if not result.success:
            return _error_result(result)
        text = (f"Ran {frames} frames (~{frames/60:.1f}s). "
                f"Wall time {result.duration_s:.1f}s incl. cold boot.\n{result.output}")
        return _result_content(text, [result.screenshot] if result.screenshot else [])

    elif name == "mgba_read_memory":
        addrs = [parse_int(a, "address") for a in arguments["addresses"]]
        result = await asyncio.to_thread(emu.read_memory, arguments.get("rom_path"), addrs,
                                         frames=parse_int(arguments.get("frames", 60), "frames"))
        if not (result.success and result.data):
            return _error_result(result)
        lines = ["Memory reads (GBA core addresses):"]
        for label, value in result.data.items():
            v = int(value)
            lines.append(f"  {label}: 0x{v & 0xFF:02X} ({max(v, 0)})" if v >= 0 else f"  {label}: ERR")
        return _result_content("\n".join(lines) + "\n" + result.output,
                               [result.screenshot] if result.screenshot else [])

    elif name == "mgba_read_range":
        start = parse_int(arguments["start_address"], "start_address")
        length = parse_int(arguments.get("length", 256), "length")
        result = await asyncio.to_thread(emu.read_range, arguments.get("rom_path"), start, length,
                                         frames=parse_int(arguments.get("frames", 30), "frames"))
        if not (result.success and result.data):
            return _error_result(result)
        data: list[int] = result.data["data"]
        lines = [f"Range 0x{start:08X} .. +{len(data)} bytes:"]
        for i in range(0, len(data), 16):
            addr = start + i
            chunk = data[i:i + 16]
            hex_part = " ".join(f"{b:02X}" for b in chunk)
            ascii_part = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
            lines.append(f"  {addr:08X}: {hex_part:<48}  {ascii_part}")
        return _result_content("\n".join(lines), [result.screenshot] if result.screenshot else [])

    elif name == "mgba_dump_oam":
        oam_base = parse_int(arguments.get("oam_base", 0x04001000), "oam_base")
        result = await asyncio.to_thread(emu.dump_oam, arguments.get("rom_path"),
                                         frames=parse_int(arguments.get("frames", 60), "frames"), oam_base=oam_base)
        if not (result.success and result.data):
            return _error_result(result)
        lines = [f"OAM @ 0x{oam_base:08X} â€” 40 slots (GBA layout):",
                 "Slot   Y    X   Tile Attr0 Hidden Vis"]
        rows = []
        for s in result.data["oam"]:
            rows.append(f"{s['slot']:4d} {s['y']:3d} {s['x']:3d} 0x{s['tile']:02X}   "
                        f"{s['attr0']}    {'yes' if s['hidden'] else 'no '}{'*' if s['visible'] else ' '}")
        text = "\n".join(lines + rows)
        return _result_content(text + "\n" + result.output, [result.screenshot] if result.screenshot else [])

    elif name == "mgba_run_lua":
        result = await asyncio.to_thread(emu.run_lua_script, arguments.get("rom_path"),
                                         arguments["script"], timeout=parse_int(arguments.get("timeout", 30), "timeout"))
        lines = []
        if result.success:
            lines.append("Lua script completed.")
            if result.data is not None:
                lines.append(f"Output data: {json.dumps(result.data, indent=2)}")
            return _result_content("\n".join(lines) + "\n\n" + result.output,
                                   [result.screenshot] if result.screenshot else [])
        return _error_result(result)

    elif name == "mgba_xxd":
        # ROM resolved at dispatch top (§4.4); None means no default configured.
        rom = arguments.get("rom_path")
        if not rom:
            return CallToolResult(content=[TextContent(type="text", text=(
                "no ROM given and no default configured; pass rom_path or register a game profile with a default"))], isError=True)
        rom = Path(rom)
        offset = parse_int(arguments.get("offset", 0), "offset")
        length = min(parse_int(arguments.get("length", 256), "length"), 4096)
        disassemble = bool(arguments.get("disassemble", False))
        try:
            with open(rom, "rb") as f:
                head = f.read(1)
                f.seek(offset)
                data = f.read(length)
            if disassemble and head[:1] == b"\x78":
                return CallToolResult(content=[TextContent(type="text", text=
                    "disassemble requested but ROM is a GBA image (header 0x78): LR35902 does not apply. "
                    "Use Ghidra for ARM disassembly of this ROM.")], isError=True)
            lines = [f"Hex dump of {rom.name} at 0x{offset:06X} ({len(data)} bytes):", ""]
            if disassemble:
                lines.extend(_disassemble_lr35902(data, offset))
            else:
                for i in range(0, len(data), 16):
                    chunk = data[i:i + 16]
                    hex_part = " ".join(f"{b:02X}" for b in chunk)
                    ascii_part = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
                    lines.append(f"{offset + i:08X}: {hex_part:<48}  {ascii_part}")
            return _result_content("\n".join(lines))
        except Exception as e:  # noqa: BLE001
            return CallToolResult(content=[TextContent(type="text", text=f"Error: {e}")], isError=True)

    elif name == "mgba_search_bytes":
        rom = arguments.get("rom_path")
        if not rom:
            return CallToolResult(content=[TextContent(type="text", text=(
                "no ROM given and no default configured; pass rom_path or register a game profile with a default"))], isError=True)
        rom = Path(rom)
        pattern_str = arguments["pattern"].replace(" ", "").upper()
        start_offset = parse_int(arguments.get("start_offset", 0), "start_offset")
        max_results = min(parse_int(arguments.get("max_results", 50), "max_results"), 1000)
        try:
            pattern = bytes.fromhex(pattern_str)
            rom_data = rom.read_bytes()
            results: list[int] = []
            pos = start_offset
            while len(results) < max_results:
                pos = rom_data.find(pattern, pos)
                if pos == -1:
                    break
                results.append(pos)
                pos += 1
            lines = [f"Search for '{pattern_str}' in {rom.name}: found {len(results)} match(es)"
                     + (f" (limited to {max_results})" if len(results) >= max_results else ""), ""]
            for m in results:
                ctx = rom_data[max(0, m - 8):m + len(pattern) + 8]
                lines.append(f"  0x{m:06X}: {' '.join(f'{b:02X}' for b in ctx)}")
            return _result_content("\n".join(lines))
        except ValueError as e:
            return CallToolResult(content=[TextContent(type="text", text=f"Invalid hex pattern: {e}")], isError=True)
        except Exception as e:  # noqa: BLE001
            return CallToolResult(content=[TextContent(type="text", text=f"Error: {e}")], isError=True)

    elif name == "mgba_run_sequence":
        frames = parse_int(arguments.get("frames", 300), "frames")
        timeout = arguments.get("timeout")
        result = await asyncio.to_thread(
            emu.run_sequence, arguments.get("rom_path"), frames=frames,
            capture_every=parse_int(arguments.get("capture_every", 30), "capture_every"),
            max_screenshots=min(parse_int(arguments.get("max_screenshots", 5), "max_screenshots"), 8),
            timeout=(float(parse_int(timeout, "timeout")) if timeout is not None else None))
        if not (result.success and result.data):
            return _error_result(result)
        d = result.data
        lines = ["Capture run completed:",
                 f"  Frames run: {d.get('frame_count')} (~{frames/60:.1f}s)",
                 f"  Freeze detected (>=60 frames no OAM change): {d.get('freeze_detected')}",
                 f"  Frames without change at end: {d.get('frames_without_change')}",
                 f"  Screenshots captured: {len(d.get('screenshot_indices', []))}"]
        snaps = d.get("oam_snapshots", [])
        if snaps:
            lines.append(f"\nOAM snapshots ({len(snaps)} captures, visible sprites):")
            for i, oam in enumerate(snaps[:3]):
                lines.append(f"  Capture {i+1}: {len(oam)} visible â€” "
                             + ", ".join(f"(y={s['y']},x={s['x']})" for s in oam[:6]))
        text = "\n".join(lines) + "\n\n" + result.output
        shots: list[bytes] = []
        if result.screenshot:
            shots.append(result.screenshot)
        for idx in d.get("screenshot_indices", [])[:5]:
            b = _shot(result, f"screenshot_{idx}.png")
            if b:
                shots.append(b)
        return _result_content(text, shots)

    elif name == "mgba_save_slot":
        result = await asyncio.to_thread(emu.state_slot_save, arguments.get("rom_path"),
                                         slot=parse_int(arguments["slot"], "slot"),
                                         frames_before=parse_int(arguments.get("frames_before", 60), "frames_before"))
        if not (result.success and result.data):
            return _error_result(result)
        rom_note = ""
        if arguments.get("rom_path"):
            rom_note = f" (file: {Path(arguments['rom_path']).name}.ss{arguments['slot']})"
        else:
            rom_note = " (default ROM; file <rom>.ss{n} next to the ROM)"
        text = f"Slot {arguments['slot']} saved ({result.data.get('saved')}). Persists across cold boots{rom_note}."
        return _result_content(text, [result.screenshot] if result.screenshot else [])

    elif name == "mgba_load_slot":
        rb = arguments.get("readback_address")
        result = await asyncio.to_thread(emu.state_slot_load, arguments.get("rom_path"),
                                         slot=parse_int(arguments["slot"], "slot"),
                                         frames_before=parse_int(arguments.get("frames_before", 30), "frames_before"),
                                         readback_addr=(parse_int(rb, "readback_address") if rb is not None else None))
        if not (result.success and result.data):
            return _error_result(result)
        lines = [f"Slot {arguments['slot']} loaded: {result.data.get('loaded')}"]
        if "readback" in result.data:
            v = int(result.data["readback"]["value"])
            lines.append(f"  readback @ {result.data['readback']['address']}: 0x{v & 0xFF:02X} ({max(v,0)})")
        return _result_content("\n".join(lines), [result.screenshot] if result.screenshot else [])

    elif name == "mgba_dump_ram":
        region = arguments.get("region")
        start_address = arguments.get("start_address")
        length = arguments.get("length")
        slot = arguments.get("slot")
        if region:
            if region not in _REGION_TABLE:
                return CallToolResult(content=[TextContent(type="text",
                                                           text=f"unknown region '{region}' (use wram_full or iram_full)")], isError=True)
            start_address, length = _REGION_TABLE[region]
        elif start_address is not None and length is not None:
            pass
        else:
            return CallToolResult(content=[TextContent(type="text",
                                                        text="provide `region` or both `start_address` + `length`")],
                                  isError=True)
        try:
            start_address = parse_int(start_address, "start_address")
            length = parse_int(length, "length")
            slot = parse_int(slot, "slot") if slot is not None else None
        except (TypeError, ValueError) as e:
            return CallToolResult(content=[TextContent(type="text", text=f"bad argument: {e}")], isError=True)
        if not (1 <= length <= 1048576):
            return CallToolResult(content=[TextContent(type="text",
                                                        text="length must be in [1, 1048576]")], isError=True)
        result = await asyncio.to_thread(emu.dump_ram, arguments.get("rom_path"), start_address,
                                         length, frames=parse_int(arguments.get("frames", 60), "frames"), slot=slot)
        if not (result.success and result.data):
            return _error_result(result)
        # Lua wrote dump.hex in the run scratch dir — move it into tmp/planA/dumps.
        os.makedirs(PLAN_A_DUMP_DIR, exist_ok=True)
        src = Path(result.scratch_dir) / "dump.hex" if result.scratch_dir else None
        if not (src and src.exists()):
            return CallToolResult(content=[TextContent(type="text",
                                                        text="dump file missing in scratch dir after run")],
                                  isError=True)
        dst = PLAN_A_DUMP_DIR / f"dump_{start_address:08X}_{length}_{int(time.time())}.hex"
        shutil.copyfile(src, dst)
        sha = hashlib.sha256(dst.read_bytes()).hexdigest()
        lines = [f"Dumped region 0x{start_address:08X} ({length} bytes) to {dst}",
                 f"  size: {length} bytes, SHA-256: {sha}"]
        first = dst.read_text(encoding="utf-8").splitlines()
        lines.append(f"  first line: {first[0] if first else ''}")
        lines.append(f"  last line:  {first[-1] if len(first) > 1 else ''}")
        return _result_content("\n".join(lines))

    elif name == "mgba_session_start":
        rom_path = arguments.get("rom_path")
        slot = arguments.get("slot")
        slot = int(slot) if slot is not None else None
        async with _session_lock:
            sess = _get_session()
            if sess.active:
                return _no_session_error("Session already active — call mgba_session_stop first.")
            try:
                info = await asyncio.to_thread(sess.start, rom_path=rom_path, slot=slot)
            except Exception as e:  # noqa: BLE001
                return CallToolResult(content=[TextContent(type="text",
                                                            text=f"[session-start] failed: {e}")], isError=True)
        lines = ["Session started (mGBA + lua/bridge_ext.lua on 127.0.0.1:8765)."]
        if isinstance(info, dict):
            caps = info.get("capabilities") or {}
            lines.append(f"Capabilities ({len(caps)} methods probed at session start; state-changing ones are "
                         f"'present' (unprobed — the tool call itself reports the outcome):")
            for status in ("working", "present", "dead", "absent"):
                names = sorted(k for k, v in caps.items() if isinstance(v, dict) and v.get("status") == status)
                lines.append(f"  {status}: {', '.join(names) if names else '-'}")
            paused = info.get("paused")
            if paused is not None:
                lines.append(f"  emu.paused property: {paused}")
        if slot is not None:
            lines.append(f"Slot {slot} loaded at start.")
        return _result_content("\n".join(lines))

    elif name == "mgba_session_stop":
        async with _session_lock:
            sess = _get_session()
            if not sess.active:
                return _result_content("Session already stopped (idempotent).")
            try:
                await asyncio.to_thread(sess.stop)
            except Exception as e:  # noqa: BLE001
                return CallToolResult(content=[TextContent(type="text", text=f"[session-stop] error: {e}")],
                                      isError=True)
        return _result_content("Session stopped (mGBA tree killed, socket closed).")

    elif name in ("mgba_session_read8", "mgba_session_read16", "mgba_session_read32"):
        m = re.match(r"mgba_session_(read|write)(\d+)$", name)
        width = int(m.group(2))
        address_arg = arguments.get("address")
        address = parse_int(address_arg, "address") if address_arg is not None else None
        domain = arguments.get("domain")
        offset = parse_int(arguments.get("offset", 0), "offset")
        if (address is not None) == (domain is not None):
            return CallToolResult(content=[TextContent(type="text",
                                                        text="provide exactly one of `address` or `domain`+`offset`")],
                                  isError=True)
        res, err = await _session_call(lambda s: getattr(s, f"read{width}")(address, domain=domain, offset=offset))
        if err is not None:
            return err
        mask = (1 << (width * 8)) - 1
        loc = f"0x{int(address):08X}" if address is not None else f"{domain}+{offset:08X}"
        lines = [f"Read {width * 8} bits @ {loc} (session):"]
        lines.append(f"  value: {res & mask} (0x{(res & mask):X})")
        return _result_content("\n".join(lines))

    elif name in ("mgba_session_write8", "mgba_session_write16", "mgba_session_write32"):
        m = re.match(r"mgba_session_(read|write)(\d+)$", name)
        width = int(m.group(2))
        address_arg = arguments.get("address")
        address = parse_int(address_arg, "address") if address_arg is not None else None
        domain = arguments.get("domain")
        offset = parse_int(arguments.get("offset", 0), "offset")
        value = parse_int(arguments["value"], "value")
        mask = (1 << (width * 8)) - 1
        if not (0 <= value <= mask):
            return CallToolResult(content=[TextContent(type="text",
                                                        text=f"value out of range for u{width * 8}: {value}")],
                                  isError=True)
        if (address is not None) == (domain is not None):
            return CallToolResult(content=[TextContent(type="text",
                                                        text="provide exactly one of `address` or `domain`+`offset`")],
                                  isError=True)
        res, err = await _session_call(lambda s: getattr(s, f"write{width}")(address, value, domain=domain, offset=offset))
        if err is not None:
            return err
        loc = f"0x{int(address):08X}" if address is not None else f"{domain}+{offset:08X}"
        return _result_content(f"Wrote {value} (0x{value:X}) to {loc} (session). [state-changing]")

    elif name == "mgba_session_read_range":
        start_arg = arguments.get("start_address")
        start = parse_int(start_arg, "start_address") if start_arg is not None else None
        domain = arguments.get("domain")
        offset = parse_int(arguments.get("offset", 0), "offset")
        length = parse_int(arguments.get("length", 256), "length")
        if not (1 <= length <= 65536):
            return CallToolResult(content=[TextContent(type="text",
                                                        text="length must be in [1, 65536]")], isError=True)
        if (start is not None) == (domain is not None):
            return CallToolResult(content=[TextContent(type="text",
                                                        text="provide exactly one of `start_address` or `domain`+`offset`")],
                                  isError=True)
        res, err = await _session_call(lambda s: s.read_range(start, length, domain=domain, offset=offset))
        if err is not None:
            return err
        data = res
        base = int(start) if start is not None else (_DOMAIN_BASES[domain] + offset)
        lines = [f"Range 0x{base:08X} .. +{len(data)} bytes (session):"]
        for i in range(0, len(data), 16):
            addr = base + i
            chunk = data[i:i + 16]
            hex_part = " ".join(f"{b:02X}" for b in chunk)
            ascii_part = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
            lines.append(f"  {addr:08X}: {hex_part:<48}  {ascii_part}")
        return _result_content("\n".join(lines))

    elif name == "mgba_session_dump_ram":
        region = arguments.get("region")
        start_address = arguments.get("start_address")
        length = arguments.get("length")
        slot = arguments.get("slot")
        if region:
            if region not in _REGION_TABLE:
                return CallToolResult(content=[TextContent(type="text",
                                                           text=f"unknown region '{region}' (use wram_full or iram_full)")],
                                      isError=True)
            start_address, length = _REGION_TABLE[region]
        elif start_address is not None and length is not None:
            pass
        else:
            return CallToolResult(content=[TextContent(type="text",
                                                        text="provide `region` or both `start_address` + `length`")],
                                  isError=True)
        try:
            start_address = parse_int(start_address, "start_address")
            length = parse_int(length, "length")
            slot = parse_int(slot, "slot") if slot is not None else None
        except (TypeError, ValueError) as e:
            return CallToolResult(content=[TextContent(type="text", text=f"bad argument: {e}")], isError=True)
        if not (1 <= length <= 1048576):
            return CallToolResult(content=[TextContent(type="text",
                                                        text="length must be in [1, 1048576]")], isError=True)
        async with _session_lock:
            sess = _get_session()
            if not sess.active:
                return _no_session_error("No active session — call mgba_session_start first.")
            try:
                src = await asyncio.to_thread(sess.dump_ram, start_address, length, slot)
            except SessionLostError as e:
                return CallToolResult(content=[TextContent(type="text", text=f"[session-lost] {e}")], isError=True)
            except BridgeError as e:
                return CallToolResult(content=[TextContent(type="text", text=f"bridge: {e}")], isError=True)
        os.makedirs(PLAN_A_DUMP_DIR, exist_ok=True)
        dst = PLAN_A_DUMP_DIR / f"session_{start_address:08X}_{length}_{int(time.time())}.hex"
        shutil.copyfile(src, dst)
        sha = hashlib.sha256(dst.read_bytes()).hexdigest()
        lines = [f"Dumped region 0x{start_address:08X} ({length} bytes) to {dst}",
                 f"  size: {length} bytes, SHA-256: {sha}"]
        first = dst.read_text(encoding="utf-8").splitlines()
        lines.append(f"  first line: {first[0] if first else ''}")
        lines.append(f"  last line:  {first[-1] if len(first) > 1 else ''}")
        return _result_content("\n".join(lines))

    elif name in ("mgba_session_save_slot", "mgba_session_load_slot"):
        slot = parse_int(arguments["slot"], "slot")
        is_save = "save" in name
        async with _session_lock:
            sess = _get_session()
            if not sess.active:
                return _no_session_error("No active session — call mgba_session_start first.")
            try:
                res = await asyncio.to_thread(sess.save_slot if is_save else sess.load_slot, slot)
            except SessionLostError as e:
                return CallToolResult(content=[TextContent(type="text", text=f"[session-lost] {e}")], isError=True)
            except BridgeError as e:
                return CallToolResult(content=[TextContent(type="text", text=f"bridge: {e}")], isError=True)
        lines = [f"Slot {slot} {'saved' if is_save else 'loaded'} (session). "
                 + f"Persists as <rom>.ss{slot} next to the ROM."]
        return _result_content("\n".join(lines))

    elif name == "mgba_session_screenshot":
        async with _session_lock:
            sess = _get_session()
            if not sess.active:
                return _no_session_error("No active session — call mgba_session_start first.")
            shot_path = sess.scratch_dir / f"screenshot_{int(time.time())}.png"
            try:
                path_str = await asyncio.to_thread(sess.screenshot, str(shot_path))
                png = Path(path_str).read_bytes()
            except SessionLostError as e:
                return CallToolResult(content=[TextContent(type="text", text=f"[session-lost] {e}")], isError=True)
            except BridgeError as e:
                return CallToolResult(content=[TextContent(type="text", text=f"bridge: {e}")], isError=True)
        return _result_content("DEPRECATED: use mgba_screenshot instead.\nScreenshot (session):", [png])

    elif name == "mgba_screenshot":
        async with _session_lock:
            sess = _get_session()
            if not sess.active:
                return _no_session_error("No active session — call mgba_session_start first.")
            shot_path = sess.scratch_dir / f"screenshot_{int(time.time())}.png"
            try:
                path_str = await asyncio.to_thread(sess.screenshot, str(shot_path))
                png = Path(path_str).read_bytes()
            except SessionLostError as e:
                return CallToolResult(content=[TextContent(type="text", text=f"[session-lost] {e}")], isError=True)
            except BridgeError as e:
                return CallToolResult(content=[TextContent(type="text", text=f"bridge: {e}")], isError=True)
        normalized, err = validate_and_normalize_png(png)
        if not normalized:
            return CallToolResult(content=[TextContent(type="text", text=f"screenshot invalid PNG: {err}")], isError=True)
        return CallToolResult(content=[ImageContent(type="image", data=base64.b64encode(normalized).decode(), mimeType="image/png")])

    elif name == "mgba_session_screenshot_path":
        async with _session_lock:
            sess = _get_session()
            if not sess.active:
                return _no_session_error("No active session — call mgba_session_start first.")
            shot_path = sess.scratch_dir / f"screenshot_{int(time.time())}.png"
            try:
                path_str = await asyncio.to_thread(sess.screenshot, str(shot_path))
                return CallToolResult(content=[TextContent(type="text", text=f"Screenshot path (session): {path_str}")])
            except SessionLostError as e:
                return CallToolResult(content=[TextContent(type="text", text=f"[session-lost] {e}")], isError=True)
            except BridgeError as e:
                return CallToolResult(content=[TextContent(type="text", text=f"bridge: {e}")], isError=True)

    # ── full API coverage: one tool per documented Core method ─────

    elif name == "mgba_session_set_keys":
        keys = parse_int(arguments["keys"], "keys")
        if not (0 <= keys <= 1023):
            return CallToolResult(content=[TextContent(type="text", text="keys must be in [0, 1023]")], isError=True)
        res, err = await _session_call(lambda s: s.set_keys(keys))
        if err is not None:
            return err
        return _result_content(f"set_keys({keys}) (session).")

    elif name == "mgba_session_get_keys":
        res, err = await _session_call(lambda s: s.get_keys())
        if err is not None:
            return err
        bits = [i for i in range(10) if (int(res) >> i) & 1] if isinstance(res, int) else []
        return _result_content(f"get_keys (session): {res} (0x{int(res):X}); set keys: {bits or 'none'}")

    elif name == "mgba_session_get_key":
        key = parse_int(arguments["key"], "key")
        res, err = await _session_call(lambda s: s.get_key(key))
        if err is not None:
            return err
        return _result_content(f"get_key({key}) (session): {res}")

    elif name in ("mgba_session_add_key", "mgba_session_clear_key"):
        key = parse_int(arguments["key"], "key")
        if not (0 <= key <= 9):
            return CallToolResult(content=[TextContent(type="text", text=f"key index out of range (0-9): {key}")],
                                  isError=True)
        res, err = await _session_call(lambda s: getattr(s, name.replace("mgba_session_", ""))(key))
        if err is not None:
            return err
        return _result_content(f"{name.replace('mgba_session_', '')}({key}) (session).")

    elif name in ("mgba_session_add_keys", "mgba_session_clear_keys"):
        keys = parse_int(arguments["keys"], "keys")
        if not (0 <= keys <= 1023):
            return CallToolResult(content=[TextContent(type="text", text="keys must be in [0, 1023]")], isError=True)
        res, err = await _session_call(lambda s: getattr(s, name.replace("mgba_session_", ""))(keys))
        if err is not None:
            return err
        return _result_content(f"{name.replace('mgba_session_', '')}({keys}) (session).")

    elif name in ("mgba_session_run_frame", "mgba_session_step"):
        res, err = await _session_call(lambda s: getattr(s, name.replace("mgba_session_", ""))())
        if err is not None:
            return err
        return _result_content(f"{name.replace('mgba_session_', '')} (session). [state-changing]")

    elif name in ("mgba_session_current_frame", "mgba_session_frame_cycles", "mgba_session_frequency",
                  "mgba_session_get_game_title", "mgba_session_get_game_code", "mgba_session_platform",
                  "mgba_session_rom_size"):
        res, err = await _session_call(lambda s: getattr(s, name.replace("mgba_session_", ""))())
        if err is not None:
            return err
        return _result_content(f"{name.replace('mgba_session_', '')} (session): {res}")

    elif name == "mgba_session_checksum":
        ctype = parse_int(arguments.get("type", 0), "type")
        res, err = await _session_call(lambda s: s.checksum(ctype))
        if err is not None:
            return err
        return _result_content(f"checksum(type={ctype}) (session): {res}")

    elif name == "mgba_session_reset":
        res, err = await _session_call(lambda s: s.reset())
        if err is not None:
            return err
        return _result_content("reset (session). [state-changing — save to a slot before this call]")

    elif name in ("mgba_session_save_state_file", "mgba_session_load_state_file"):
        path = arguments.get("path")
        # save defaults to 0 (state only — bit 0 requests a PNG screenshot on this build);
        # load flags are ignored by mGBA here but kept for API completeness
        flags = parse_int(arguments.get("flags", 0 if "save" in name else 29), "flags")
        res, err = await _session_call(lambda s: getattr(s, name.replace("mgba_session_", ""))(path, flags))
        if err is not None:
            return err
        return _result_content(f"{name.replace('mgba_session_', '')}({path}) (session). [state-changing]")

    elif name == "mgba_session_save_state_buffer":
        path = arguments.get("path")
        flags = parse_int(arguments.get("flags", 31), "flags")
        if not path:
            return CallToolResult(content=[TextContent(type="text", text="path required (relative to mGBA cwd)")],
                                  isError=True)
        res, err = await _session_call(lambda s: s.save_state_buffer(path, flags))
        if err is not None:
            return err
        os.makedirs(PLAN_A_STATE_DIR, exist_ok=True)
        src = Path(res)
        dst = PLAN_A_STATE_DIR / f"{path}_{int(time.time())}.bin"
        shutil.copyfile(src, dst)
        sha = hashlib.sha256(dst.read_bytes()).hexdigest()
        return _result_content(f"State buffer saved to {dst} (size {dst.stat().st_size} B, SHA-256: {sha})")

    elif name == "mgba_session_load_state_buffer":
        path = arguments.get("path")
        flags = parse_int(arguments.get("flags", 29), "flags")
        res, err = await _session_call(lambda s: s.load_state_buffer(path, flags))
        if err is not None:
            return err
        return _result_content(f"State buffer loaded from {path} (session). [state-changing]")

    elif name == "mgba_session_load_save_file":
        path = arguments.get("path")
        temporary = bool(arguments.get("temporary", False))
        res, err = await _session_call(lambda s: s.load_save_file(path, temporary))
        if err is not None:
            return err
        return _result_content(f"load_save_file({path}, temporary={temporary}) (session). [state-changing]")

    elif name == "mgba_session_autoload_save":
        res, err = await _session_call(lambda s: s.autoload_save())
        if err is not None:
            return err
        return _result_content("autoload_save (session). [state-changing — save to a slot before this call]")

    elif name == "mgba_session_load_file":
        path = arguments.get("path")
        res, err = await _session_call(lambda s: s.load_file(path))
        if err is not None:
            return err
        return _result_content(f"load_file({path}) (session). [state-changing — rollback: reload or restore a slot]")

    elif name == "mgba_session_read_register":
        reg = arguments.get("regName")
        res, err = await _session_call(lambda s: s.read_register(reg))
        if err is not None:
            return err
        return _result_content(f"read_register('{reg}') (session): {res}")

    elif name == "mgba_session_write_register":
        reg = arguments.get("regName")
        value = parse_int(arguments["value"], "value")
        res, err = await _session_call(lambda s: s.write_register(reg, value))
        if err is not None:
            return err
        return _result_content(f"write_register('{reg}', {value}) (session). [state-changing]")

    elif name in ("mgba_session_console_log", "mgba_session_console_warn", "mgba_session_console_error"):
        msg = arguments.get("msg")
        if not msg:
            return CallToolResult(content=[TextContent(type="text", text="msg required")], isError=True)
        res, err = await _session_call(lambda s: getattr(s, name.replace("mgba_session_", ""))(msg))
        if err is not None:
            return err
        return _result_content(f"{name.replace('mgba_session_', '')}('{msg}') logged to the in-emulator console.")

    elif name == "mgba_session_add_callback":
        callback = arguments.get("callback")
        handler = arguments.get("lua_handler")
        if not callback or not handler:
            return CallToolResult(content=[TextContent(type="text", text="callback and lua_handler required")],
                                  isError=True)
        res, err = await _session_call(lambda s: s.add_callback(callback, handler))
        if err is not None:
            return err
        return _result_content(f"Callback '{callback}' registered (cbid={res['cbid']}). "
                               "Handler runs per-event in mGBA's Lua environment; it may write files to mGBA's cwd — "
                               "collect them with mgba_session_collect_files.")

    elif name == "mgba_session_remove_callback":
        cbid = parse_int(arguments["cbid"], "cbid")
        res, err = await _session_call(lambda s: s.remove_callback(cbid))
        if err is not None:
            return err
        return _result_content(f"Callback {cbid} removed (session).")

    elif name == "mgba_session_collect_files":
        names = arguments.get("files") or []
        if not isinstance(names, list) or not names:
            return CallToolResult(content=[TextContent(type="text", text="files must be a non-empty list")],
                                  isError=True)
        res, err = await _session_call(lambda s: s.collect_files(names))
        if err is not None:
            return err
        lines = ["Collected files (→ tmp/planA/callbacks/):"]
        for f in res:
            lines.append(f"  {f['name']}: {f['path']} ({f['size']} B, SHA-256 {f['sha256']})")
        return _result_content("\n".join(lines))

    elif name == "mgba_session_list_domains":
        res, err = await _session_call(lambda s: s.list_domains())
        if err is not None:
            return err
        lines = ["Memory domains (session):"]
        for d in res:
            size_s = str(d.get("size")) if d.get("size") is not None else "unknown"
            bound_s = f"0x{d['bound']:08X}" if d.get("bound") is not None else "-"
            lines.append(f"  {d['key']}: base=0x{d['base']:08X} size={size_s} bound={bound_s} verified={d['verified']}")
        return _result_content("\n".join(lines))

    elif name == "mgba_util_expand_bitmask":
        mask = parse_int(arguments["mask"], "mask")
        if not (0 <= mask <= 1023):
            return CallToolResult(content=[TextContent(type="text", text="mask must be in [0, 1023]")], isError=True)
        bits = [i for i in range(10) if (mask >> i) & 1]
        names = {0: "A", 1: "B", 2: "Select", 3: "Start", 4: "Right", 5: "Left",
                 6: "Up", 7: "Down", 8: "R", 9: "L"}
        return _result_content(f"Bitmask {mask} (0x{mask:X}) = set bits {[f'{names[b]}' for b in bits] or 'none'}")

    elif name == "mgba_util_make_bitmask":
        bits = [parse_int(b, "bit") for b in arguments.get("bits", [])]
        if not bits:
            return CallToolResult(content=[TextContent(type="text", text="bits must be a non-empty list")], isError=True)
        for b in bits:
            if not (0 <= b <= 9):
                return CallToolResult(content=[TextContent(type="text", text=f"bit index out of range (0-9): {b}")],
                                      isError=True)
        mask = 0
        for b in bits:
            mask |= 1 << b
        names = {0: "A", 1: "B", 2: "Select", 3: "Start", 4: "Right", 5: "Left",
                 6: "Up", 7: "Down", 8: "R", 9: "L"}
        return _result_content(f"Bits {[names[b] for b in bits]} → bitmask {mask} (0x{mask:X})")

    elif name == "mgba_ram_diff":
        try:
            pa, pb = _assert_scratch_path(arguments["file_a"]), _assert_scratch_path(arguments["file_b"])
            text = _ram_diff_text(pa, pb)
        except (OSError, ValueError) as e:
            return CallToolResult(content=[TextContent(type="text", text=f"Error: {e}")], isError=True)
        return _result_content(text)

    elif name == "mgba_ram_search":
        try:
            pf = _assert_scratch_path(arguments["dump_file"])
            max_results = min(parse_int(arguments.get("max_results", 50), "max_results"), 1000)
            text = _ram_search_text(pf, arguments["pattern"], max_results)
        except (OSError, ValueError) as e:
            return CallToolResult(content=[TextContent(type="text", text=f"Error: {e}")], isError=True)
        return _result_content(text)

    elif name in profile_dispatch_table():
        # Game-profile tools: name → (profile instance, bound method).
        profile_cls, _ = profile_dispatch_table()[name]
        return await invoke_profile_tool(profile_cls, name, arguments)

    else:
        return CallToolResult(content=[TextContent(type="text", text=f"Unknown tool: {name}")], isError=True)


def main() -> None:
    # Fail fast on malformed game profiles before serving.
    try:
        get_profiles()
    except ProfileStartupError as e:
        raise SystemExit(f"game profile error at startup: {e}")

    async def run():
        async with stdio_server() as (read_stream, write_stream):
            try:
                await server.run(read_stream, write_stream, server.create_initialization_options())
            finally:
                # Best effort: don't leave the session's mGBA tree running after exit.
                if _session is not None and _session.active:
                    try:
                        _session.stop()
                    except Exception:  # noqa: BLE001
                        pass

    asyncio.run(run())


if __name__ == "__main__":
    main()
