"""Shared utilities for mgba-mcp argument parsing.

All integer tool parameters accept BOTH JSON numbers and numeric strings so that
callers can use whichever format is most convenient:

    67108928        # JSON number (typical for LLM agents)
    "0x04001000"    # hex string with 0x prefix (human-friendly for emulation/disassembly)
    "67108928"      # plain decimal string
"""

from __future__ import annotations


def parse_int(value, name: str = "value") -> int:
    """Parse an integer argument that may be a JSON number or a numeric string.

    Accepts int, integral float, and strings (decimal or hex with 0x prefix).
    Raises ValueError with the parameter name in the message on bad input.
    """
    if isinstance(value, bool):
        raise ValueError(f"{name}: must be an integer or numeric string, got boolean {value!r}")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value.is_integer():
            return int(value)
        raise ValueError(f"{name}: must be an integer, got non-integral float {value!r}")
    if isinstance(value, str):
        s = value.strip()
        if not s:
            raise ValueError(f"{name}: empty string")
        try:
            # int(x, 0) parses "123", "0x7F", "-5" (and rejects junk)
            return int(s, 0)
        except ValueError as e:
            raise ValueError(f"{name}: cannot parse {value!r} as an integer") from e
    raise ValueError(f"{name}: must be an integer or numeric string, got {type(value).__name__}")
