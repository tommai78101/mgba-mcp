"""Template game profile — how to add a new game (PLAN_C §4.3).

To add a game:
  1. Copy this folder to the project root and rename it, e.g. `template` → `penta`.
  2. Set GAME_ID / DEFAULT_ROM / DEFAULT_SLOT in profile.py below (DEFAULT_ROM must be
     a ROM file that actually exists when the server starts).
  3. Add custom tools as public methods with typed parameters and a CallToolResult
     return (schema derived automatically, or set __mcp_schema__ for an exact schema).
  4. The folder is auto-discovered at server startup — no other registration needed.

NOTE: this folder itself is skipped by discovery (IGNORED_PROFILE_DIRS) so it never
registers a tool; the copy you make gets registered instead.
"""
from __future__ import annotations

from mcp.types import CallToolResult

from mgba_mcp.games import GameProfile


class ExampleProfile(GameProfile):
    GAME_ID = "example"   # unique slug, e.g. "penta", "rcrex"
    DEFAULT_ROM = None    # Path to the game's default ROM (must exist at startup)
    DEFAULT_SLOT = None   # optional default slot for test-harness starts

    async def mgba_example_tool(self, rom_path: str | None = None, frames: int = 30) -> CallToolResult:
        """Example custom tool. Int params accept ints or "0x…" hex strings."""
        # Lazy import to avoid server → games → profile cycles (§4.6).
        from mgba_mcp.server import _result_content

        text = f"example tool ran for {frames} frames"
        return _result_content(text)
