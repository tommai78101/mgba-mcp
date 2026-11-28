"""River City Ransom EX (RCR-EX) game profile — PLAN_C §4.3.

The core is game-neutral; this folder holds everything RCR-EX specific:
  * DEFAULT_ROM / DEFAULT_SLOT — used by the default-ROM resolution (§4.4);
  * custom tools that are not generic (`mgba_dump_entities`).

Adding a new game: copy `template/`, rename it, fill in constants, add tools as
public methods (see template/profile.py and README.md). This folder is tracked in
the public repo so profiles ship with the server.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

from mcp.types import CallToolResult

from mgba_mcp.games import GameProfile

# rcrex/profile.py is one level below the repo root (unlike src/mgba_mcp/games.py).
PROJECT_ROOT = Path(__file__).resolve().parents[1]


class RCREXProfile(GameProfile):
    GAME_ID = "rcrex"
    DEFAULT_ROM = PROJECT_ROOT / "rom" / "River City Ransom EX (USA).gba"
    DEFAULT_SLOT = 6

    async def mgba_dump_entities(self, rom_path: str | None = None,
                                 entity_base: int = 0x0300C200,
                                 entity_size: int = 24,
                                 entity_count: int = 10,
                                 boss_flag_address: int | None = None,
                                 frames: int = 60) -> CallToolResult:
        """Dump the RCR-EX entity table (base/size/count are unverified hints)."""
        # Lazy import: server → games → profile must not create a cycle (§4.6).
        from mgba_mcp.server import get_emulator, _error_result, _result_content

        emu = get_emulator()
        result = await asyncio.to_thread(
            emu.dump_entities, rom_path,
            entity_base=entity_base, entity_size=entity_size,
            entity_count=min(entity_count, 64),
            boss_flag_address=boss_flag_address, frames=frames)
        if not (result.success and result.data):
            return _error_result(result)
        lines = []
        if "boss_flag" in result.data:
            lines.append(f"Boss flag: {result.data['boss_flag']}")
        for ent in result.data["entities"]:
            b = [int(x) for x in ent["bytes"]]
            if any(x != 0 for x in b):
                hex_str = " ".join(f"{x:02X}" for x in b[:16])
                lines.append(f"  Entity {ent['index']} @ {ent['address']}: {hex_str}")
        text = "\n".join(lines) if lines else "(all entity slots zero at the given base — it's a hint address)"
        return _result_content(text + "\n" + result.output, [result.screenshot] if result.screenshot else [])

    # Byte-exact copy of the pre-refactor core schema so the tool's appearance to clients is
    # unchanged by the move to this profile (C3 acceptance). Set on the method per §4.6.
    mgba_dump_entities.__mcp_schema__ = {
        "name": "mgba_dump_entities",
        "description": ("Dump entity/actor hints from WRAM at a caller-supplied base. Addresses are "
                        "GAME-SPECIFIC HINTS, not verified layout — cross-check with mgba_read_range."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "rom_path": {"type": ["string", "null"],
                             "description": ("Path to a ROM file. Defaults to the in-repo RCR EX copy at "
                                             "<root>/rom/River City Ransom EX (USA).gba when omitted/null.")},
                "entity_base": {"type": ["integer", "string"], "default": 50381312,
                                "description": ("Base address (GBA core, int or '0x'-prefixed hex string; "
                                                "default 0x0300C200 — unverified RCR-EX-era hint).")},
                "entity_size": {"type": ["integer", "string"], "default": 24},
                "entity_count": {"type": ["integer", "string"], "default": 10, "maximum": 64},
                "boss_flag_address": {"type": ["integer", "null"],
                                      "description": ("Optional byte holding a boss-active flag; dumped when set. "
                                                      "Default: off.")},
                "frames": {"type": ["integer", "string"], "minimum": 0, "default": 60},
            },
        },
    }
