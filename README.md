# mgba-mcp

MCP (Model Context Protocol) server for the [mGBA](https://mgba.io/) emulator — programmatic control of Game Boy Advance emulation. Windows-first, GBA-focused.

## History

This project started as a fork of an mGBA MCP project that has been inactive for about a year. It has since been substantially rebuilt — multi-game profile architecture, persistent session bridge, game-neutral core — and is now a distinct project developed on its own terms.

### Architecture: game-neutral core + per-game folders

The code is split into two layers:

- **Core (`src/mgba_mcp/`)** — game-neutral: the mGBA launcher/emulator wrapper, session bridge, MCP tool registry, and offline ROM tools. It knows nothing about any specific game.
- **Game folders (for example, `games/rcrex/`)** — one folder per game under the `games/` directory, each containing a `profile.py` with a `GameProfile` subclass. Game-specific tools are auto-discovered from the profile's public methods (schema derived from type hints; override with a method-level `__mcp_schema__` for byte-exact schemas), and game-specific test assertions live in `<folder>/tests/`. Discovery happens at server startup: any directory under `games/` containing a `profile.py` is registered (`template/` is excluded); duplicate tool names or game IDs fail fast with a clear error.
- **`template/`** — a copy-and-modify starting point for adding your own game (never edit it in place; discovery skips it).

Note: all mentions of RCREX (`games/rcrex/`) in this README are game-specific. They refer to scripts built for River City Ransom EX, not to the core; the core has no dependency on them and works identically with any other registered game folder.

The server speaks MCP over **stdio** and exposes 65 tools in two modes:

1. **Per-call (cold boot)** — each call launches mGBA with a generated Lua script, runs N frames at real-time pace (~N/60 s wall clock), then kills the process tree.
2. **Persistent session** — one long-lived mGBA instance (with `lua/bridge_ext.lua`) reachable over an NDJSON-RPC socket on `127.0.0.1:8765`; no cold boot per call.

Failures return structured MCP errors with the emulator's classified diagnostics (`rom-missing`, `script-failed-silent`, `core-idle-or-timeout`, …) — never bare timeouts or hangs. Screenshots are validated and normalized to 240×160 RGB PNGs (via Pillow) before being returned as image content.

## Setup

### Install

Python 3.11+ required. Dependencies: `mcp>=1.0.0`, `pillow>=10.0.0`.

```bash
pip install -e .
```

This installs the `mgba-mcp` console script (equivalently: `python -m mgba_mcp.server`).

### What a working checkout needs

The public repository does **not** include the mGBA binary (it is gitignored). Before running, create the system environment variable `MGBA_PATH` pointing to your mGBA executable (version ≥ 0.10.0 required):

| Item | Where it comes from |
|---|---|
| mGBA executable | `MGBA_PATH` system environment variable |

Everything else the server needs (Lua bridge, JSON codec) ships with this repository. Adding a game only requires creating a folder in the project root — see [Adding a new game script](#adding-a-new-game-script).

Every automated cold-boot launch passes `-l 0` (no log window) and sets `SDL_AUDIODRIVER=dummy`.

## Configuration Setup

### Default-ROM resolution order

When a call omits `rom_path`, the server resolves the ROM in this order (first match wins):

1. **Explicit** — the call's `rom_path` argument.
2. **Active session's loaded ROM** — if a persistent session is active, its ROM is matched against each registered game profile's `DEFAULT_ROM` basename (lowercased, non-alphanumerics stripped); a match uses that profile's default.
3. **Single registered profile's default** — if exactly one game profile registers an existing `DEFAULT_ROM`, it is used.
4. **Error** — otherwise the call fails with a clear message asking for an explicit path. This is deliberate: no silent game switching when multiple games are registered.

Test harnesses (`tests/`) resolve their game via `mgba_mcp.games.resolve_test_rom`: the single registered profile's default plus its slot.

### Adding a new game script

1. Copy the `template/` folder into the `games/` directory and rename it (for example, `template` → `games/mygame`).
2. Edit `profile.py`: set `GAME_ID`, `DEFAULT_ROM`, and optionally `DEFAULT_SLOT`.
3. Add custom tools as public, fully-annotated methods of the profile class; return `CallToolResult`. Int parameters accept ints or `"0x…"` hex strings automatically. Override a tool's schema with a method-level `__mcp_schema__` dict if you need byte-exact compatibility.
4. Restart the server — tools are discovered at startup; duplicate names fail fast.

Game-specific tests go in `<game_id>/tests/`; they skip automatically when the resolved test ROM is not that game's registered default.

## MCP tools

All integer arguments accept either a JSON number or an `0x`-prefixed hex string (for example, `60` or `"0x3C"`), so callers can use whichever format is most convenient.

### Per-call tools (cold boot each time)

| Tool | Description |
|---|---|
| `mgba_run` | Run a ROM for N frames (default 60 ≈ 1 s) and capture one screenshot. `frames`, `screenshot` (default true), optional `rom_path`. |
| `mgba_read_memory` | Read individual bytes at GBA core addresses after N frames (up to 64 addresses). Returns a value per address plus a screenshot. |
| `mgba_read_range` | Read a contiguous core-memory range via the fast `readRange` API (max 8192 bytes, default 256; default 30 frames). Cartridge core addresses are ROM-file-linear (`0x08000000` = file offset 0). |
| `mgba_dump_oam` | Dump all 40 GBA OAM sprite objects (Y, X-char, tile id, attr0 flags, hidden/visible). Default OAM base `0x04001000`. Primary tool for verifying in-game movement. |
| `mgba_dump_entities` | Dump entity/actor hints from WRAM at a caller-supplied base (default `0x0300C200` — an unverified game-specific hint; cross-check with `mgba_read_range`). Optional `boss_flag_address`. **Game-specific: registered by the `games/rcrex/` profile, not core.** |
| `mgba_run_lua` | Run custom Lua inside the emulated process. The preamble provides the `json` codec, `write_output(tbl)` and `mgba_mcp_finish()` (which **must** be called when done or the run is classified as timed out). Frame-gated work via `callbacks:add('frame', …)`. Timeout default 30 s (min 10 s). |
| `mgba_run_sequence` | Capture a run: N frames with up to 5 periodic screenshots and GBA-OAM freeze detection (≥60 frames without OAM change). No timed inputs, no file savestates. |
| `mgba_save_slot` | Save core state to mGBA slot 0–9 after N frames. Slots persist as `<rom>.ss<n>` next to the ROM and can be loaded by a later, separate cold boot — use for step checkpointing. |
| `mgba_load_slot` | Load core state from a slot, with optional one-byte readback at a core address to verify the restore. |
| `mgba_dump_ram` | Bulk RAM dump: reads a region via chunked `readRange` (max 1 MiB) and writes an xxd-style hex file to `<root>/tmp/planA/dumps/`. Returns size + SHA-256 + path. Named regions: `wram_full`, `iram_full`; optional `slot` loads state before dumping. |

### Offline ROM tools (no emulator needed)

| Tool | Description |
|---|---|
| `mgba_xxd` | Hex dump of ROM file bytes. `disassemble=true` is GB/LR35902-only and auto-rejects GBA images (header byte 0x78). |
| `mgba_search_bytes` | Search a hex byte pattern in the ROM file; returns matching offsets with context. |

### Persistent session tools

Start with `mgba_session_start` (optionally loading a slot at start; at most one active session per server process) and stop with `mgba_session_stop` (idempotent). The port pre-flight kills only this project's mGBA build if the bridge port is already taken. Real-time pacing applies — there is no pause or frame-advance in this build.

| Tool | Description |
|---|---|
| `mgba_session_read8/16/32` | Read 8/16/32 bits (little-endian) at a core address from the session. Give either `address` (absolute) or `domain`+`offset`. |
| `mgba_session_write8/16/32` | Write to a core address in the session. **State-mutating.** Same address forms. |
| `mgba_session_read_range` | Read a range from the session (max 65536 bytes; chunked internally). |
| `mgba_session_dump_ram` | Bulk dump a region from the session via one bridge RPC into `<root>/tmp/planA/dumps/`; returns size + SHA-256 + path. Optional `slot`. |
| `mgba_session_save_slot` / `mgba_session_load_slot` | Save/load mGBA slot 0–9 on the active session (slots persist next to the ROM). |
| `mgba_screenshot` | Capture a screenshot from the active session and return it as a raw image content object. |
| `mgba_session_screenshot_path` | Same, but returns the absolute file path (under `<root>/tmp`). |
| `mgba_session_screenshot` | **Deprecated** — use `mgba_screenshot`. |
| `mgba_session_console_log/warn/error` | Log a message to the in-emulator console. Works in this build; useful for annotating runs and debugging callback handlers. |
| `mgba_session_add_callback` / `remove_callback` | Register/remove a user callback (`frame`, `start`, `stop`, `reset`, `keysRead`, `alarm`, `sleep`, `crashed`, `savedataUpdated`, `shutdown`). The handler is Lua function body code compiled in mGBA's environment; it may write files to mGBA's cwd — collect them with `mgba_session_collect_files`. Handler errors are pcall-guarded and never kill the bridge. |
| `mgba_session_collect_files` | Copy files written into mGBA's cwd into `<root>/tmp/planA/callbacks/`; returns each file's path, size and SHA-256. |
| `mgba_session_list_domains` | List GBA memory domains with base/size/bound. In this build member dispatch is broken, so values fall back to documented static bases (marked `verified=false`). |

**State-mutating / dead-in-this-build session tools.** All of these exist for full API coverage and return structured `[capability_unavailable]` errors when the underlying mGBA method is dead in this binary — they never hang:

- Key input (`set_keys`, `get_keys`, `get_key`, `add_key`, `add_keys`, `clear_key`, `clear_keys`) — **dead**; no input injection is possible in this build.
- Frame advance (`run_frame`, `step`), `current_frame`, `frame_cycles`, `frequency`, `get_game_title`, `get_game_code`, `platform`, `rom_size`, `checksum`, `read_register`, `write_register` — **dead**.
- `save_state_file` / `load_state_file` — the file API is broken in this build (saves write a PNG blob; loads silently no-op). Use slots instead.
- `save_state_buffer` / `load_state_buffer`, `load_save_file`, `autoload_save`, `load_file` — **dead**; use slots for checkpointing.
- `reset` — state-mutating (works); save to a slot before this call.

### Utility tools (no mGBA round trip)

| Tool | Description |
|---|---|
| `mgba_util_expand_bitmask` / `mgba_util_make_bitmask` | Expand/construct the C.GBA_KEY bitmask (A=0, B=1, Select=2, Start=3, Right=4, Left=5, Up=6, Down=7, R=8, L=9). |
| `mgba_ram_diff` | Diff two hex dump files (produced by the dump tools; both must live under `<root>/tmp`) and list changed offsets with old/new byte values. |
| `mgba_ram_search` | Search a byte pattern in a RAM dump file (under `<root>/tmp`); returns matching offsets relative to the region start, with context. |

### Example calls

**Argument conventions.** All integer arguments accept either a JSON number or an `0x`-prefixed hex string, so callers can use whichever format is most convenient (for example, `"start_address": 50381312` or `"start_address": "0x0300C200"`). All `rom_path` arguments are optional and resolve per the [default-ROM resolution order](#configuration-setup).

**Calling tools directly (without an LLM agent).** For Python code, use the built-in client — it handles server launch, the JSON-RPC handshake, and response parsing for you:

```python
from mgba_mcp import MCPClient

with MCPClient() as client:
    result = client.call("mgba_run", {"frames": 120})
    print(result.text)            # tool output text
    for img in result.images:     # screenshot PNG bytes, when present
        ...
```

`MCPClient()` starts the server itself; `client.call(name, arguments)` sends one call and returns a `ToolResult` with `.text`, `.images`, `.is_error`, and `.raw`. Any tool that drives mGBA requires `MGBA_PATH` to be set. A complete working example is in [`examples/direct_call.py`](examples/direct_call.py).

To drive the server from non-Python code, speak JSON-RPC over stdio: start it with `python -m mgba_mcp.server` (or the `mgba-mcp` console script), then send one request per line and read one response per line.

1. Initialize (required before any tool call):

```json
{ "jsonrpc": "2.0", "id": 1, "method": "initialize", "params": { "protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": { "name": "my-client", "version": "1.0" } } }
```

The server replies with a result; then send the `initialized` notification (no `id`, no response expected):

```json
{ "jsonrpc": "2.0", "method": "initialized" }
```

2. Call tools — one JSON-RPC request per call:

```json
{ "jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": { "name": "mgba_run", "arguments": { "frames": 120 } } }
```

The response's `result.content` carries the tool output as an array of content objects: `text` entries hold strings, and image entries (e.g. from screenshots) carry base64-encoded PNG data with a MIME type. The examples below show each call's `arguments` only; wrap them in the JSON-RPC object above to send them.

A complete working client (server launch, handshake, one tool call, shutdown) is provided as [`examples/direct_call.py`](examples/direct_call.py).

#### Run frames and capture a screenshot — `mgba_run` (cold boot)

mGBA starts, runs N frames at real-time pace (~N/60 s wall clock), captures one screenshot, then the process is killed.

```json
{ "rom_path": "/path/to/game.gba", "frames": 120, "screenshot": true }
```

Arguments:
- `frames` (int, default 60) — frames to run.
- `screenshot` (boolean, default true) — capture the final screen.
- `rom_path` (string, optional) — omitted here, it resolves per the [default-ROM resolution order](#configuration-setup).

#### Read a memory range — `mgba_read_range` (cold boot)

Reads a contiguous core-memory range after running N frames. Cartridge addresses are file-linear (`0x08000000` = offset 0 in the ROM file).

```json
{ "start_address": "0x0300C200", "length": 256, "frames": 30 }
```

Arguments:
- `start_address` (int or hex string, required) — starting core address.
- `length` (int, default 256, max 8192) — bytes to read.
- `frames` (int, default 30) — frames to run before reading.
- `rom_path` (string, optional).

#### Start a persistent session — `mgba_session_start`

Launches one mGBA instance with the Lua bridge and keeps it alive across calls (no cold boot per call). Real-time pacing applies.

Arguments:
- `rom_path` (string, optional).
- `slot` (int 0–9 or null, optional) — load this slot at start.

#### Write a byte in the session — `mgba_session_write8` (state-mutating)

```json
{ "address": "0x0300C200", "value": "0x42" }
```

Arguments:
- `address` (int or hex string) — absolute core address; alternatively use `domain` + `offset`.
- `value` (int 0–255, required) — byte to write.

#### Capture a screenshot from the session — `mgba_screenshot`

No arguments. The response returns the current screen as image content.

#### Stop the session — `mgba_session_stop`

No arguments. Kills the mGBA process tree and closes the bridge socket; idempotent. Do not leave sessions running across unrelated work.

Typical direct-usage sequence: `mgba_session_start` → several `mgba_session_*` calls → `mgba_screenshot` → `mgba_session_stop`.

## Known limitations (final build)

- **No input injection** — all `emu` key methods are dead in this binary. Use OS-level SendInput for gameplay.
- **No frame-advance API** (`step`/`runFrame` dead in this binary) — real-time pacing: N frames = N/60 s wall clock, always (including sessions). Frame advance, pause and unpause require mGBA 0.12.0 or later; the original mGBA author has confirmed these are planned for 0.12.0, so they may become available after an upgrade.
- **File-based state loading is broken** in this mGBA build (`mgba_session_load_state_file` silently no-ops — upstream issue); use mGBA slots for reliable save/restore.
- mGBA writes `<rom>.ss<n>` next to the ROM and its own config to `%APPDATA%\mGBA`.

## GBA memory addresses

Tools take **GBA core addresses** (not Game Boy 16-bit addresses). Domain bases, as resolved by the bridge:

| Domain | Base | Notes |
|---|---|---|
| `bios` | `0x00000000` | |
| `wram` | `0x02000000` | WRAM (512 KiB) |
| `iwram` | `0x03000000` | IWRAM / cartridge RAM (512 KiB) |
| `io` | `0x04000000` | OAM is hardware-mapped at `0x04001000` (default for OAM dumps) |
| `palette` | `0x05000000` | |
| `vram` | `0x06000000` | VRAM / tile data |
| `oam` | `0x07000000` | OAM in mGBA's virtual map (hardware address: `0x04001000`) |
| `cart0` | `0x08000000` | Cartridge/ROM — file-linear: core addr − `0x08000000` = offset in the ROM file |
| `cart1` | `0x0A000000` | |
| `cart2` | `0x0C000000` | |

Session read/write tools accept either an absolute address or `domain` + `offset`.

## Connecting an MCP client

The recommended client configuration is [`mcp-client-config.example.json`](mcp-client-config.example.json) — update the `%%…%%` placeholders for your local paths:

```json
{
  "mcpServers": {
    "mgba-mcp": {
      "command": "%%PYTHON_PATH%%",
      "args": ["-m", "mgba_mcp.server"],
      "cwd": "%%MGBA_MCP_DIRECTORY_PATH%%",
      "env": {
        "MGBA_PATH": "%%MGBA_EXE_PATH%%",
        "SDL_AUDIODRIVER": "dummy"
      }
    }
  }
}
```

`MGBA_PATH` is required; the rest are optional. Alternatively, with the package installed, any client can use `"command": "mgba-mcp"` with no args.

## Connecting an inference engine (LLM agent)

mGBA-mcp is a standard MCP server, so it works with any MCP-capable LLM client or coding agent — no glue code. The steps above are the whole integration:

1. Install the package in the Python environment your agent uses (`pip install -e .`).
2. Register the server in the agent's MCP configuration using [`mcp-client-config.example.json`](mcp-client-config.example.json) (fill in the `%%…%%` placeholders).
3. Talk to it in natural language. The model sees all 65 tools with their JSON schemas and calls them as needed, for example:

   - *"Run the ROM for 120 frames and screenshot."* → agent calls `mgba_run` with `frames: 120`; the returned image content is visible to vision-capable models, so game state can be inspected directly.
   - *"Check sprite positions after 120 frames."* → `mgba_dump_oam`, then reason about the OAM coordinates.
   - *"Dump 256 bytes of entity data at 0x0300C200."* → `mgba_read_range` (or `mgba_dump_entities` when the rcrex profile is active).
   - *"Start a session, write 0x42 to 0x0300C200, and screenshot the result."* → `mgba_session_start` + `mgba_session_write8` + `mgba_screenshot`.

Practical notes for agents using this server:

- **Real-time pacing**: N frames ≈ N/60 s wall clock (no frame-advance in this build). Plan multi-frame runs accordingly; prefer a persistent session when doing many short operations.
- **State-mutating calls** (`mgba_run` with `screenshot`, writes, slot saves, reset) are not reversible except via mGBA slots — the convention is to save to a slot before mutating work.
- **Game-specific tools** (like `mgba_dump_entities`) only appear when their game folder's profile is registered; if a tool you expect is missing, check which games are present in the project root.

### Screenshot image recognition

Tools such as `mgba_screenshot` (and `mgba_run` with `screenshot`) return game screenshots as image content in the tool result. For the LLM to recognize them, your inference engine must support vision: if you run the model locally with llama.cpp or another engine, it must be loaded with a multimodal projector (`mmproj`) alongside the model (for example, via the `--vision` flag pointing at the projector file). Without image support, the agent can still use all tools but cannot see screenshots — in that case reason about game state through memory reads instead (for example, `mgba_read_range`, `mgba_dump_oam`).

## Testing

**Run everything:**

```bash
python tests/run_all_tests.py                 # all suites (unit + integration + game-specific)
python tests/run_all_tests.py unit emulator   # run a subset of named suites
```

`tests/run_all_tests.py` runs the five suites sequentially and reports PASS/FAIL for each; it exits 0 only if every selected suite passes. Available suites: `unit`, `emulator`, `mcp_tools`, `session_api`, `rcrex`. Sequential execution is deliberate — the integration suites drive a live mGBA in real time (seconds per run) and share the session port, so they cannot run in parallel.

Each suite also has its own runner if you want to execute one directly:

```bash
python tests/test_emulator.py     # wrapper-level tests (PNG validation + emulator runs)
python tests/test_mcp_tools.py    # comprehensive eval tests of MCP tool functionality
python tests/test_session_api.py  # full session API coverage
python games/rcrex/tests/test_rcrex.py  # game-specific assertions (entity layout, hint addresses, slot baselines)
```

Test harnesses resolve their game via `mgba_mcp.games.resolve_test_rom`: the single registered game profile's default is used; if nothing is configured the harness fails fast with a clear message (no silent game switching). Game-specific assertions live in each game folder's `tests/` and skip automatically when the active game is not that profile's.

Emulation tests require a working checkout (mGBA binary).

> **Why pytest only for unit tests?** The pure-unit test files under `tests/unit/` are fast and side-effect-free, so they use standard `pytest`. The integration harnesses keep their self-contained runners: they drive a live mGBA in real time, where standard discovery and parallelism provide little benefit.
