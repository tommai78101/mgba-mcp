"""Unit tests for pure (no-mGBA) MCP tools via server.call_tool (C1 regression suite).

xxd/search_bytes are pure file tools, so tests use synthetic fixture data in a
temp dir — no repo files are needed.
"""
import asyncio

from mcp.types import CallToolResult

from mgba_mcp.server import call_tool as _call_tool


def call_tool(name: str, args: dict):
    """Call a registered tool via the server dispatch.

    Returns (is_error, text). The MCP handler maps exceptions to isError results;
    calling the module-level function directly lets parse errors surface as
    ValueError — treat either shape as an error result for assertions.
    """
    try:
        result: CallToolResult = asyncio.run(_call_tool(name, args))
    except Exception as e:  # noqa: BLE001 — mirrors the MCP handler's exception mapping
        return True, str(e)
    text = "".join(c.text for c in result.content if getattr(c, "type", "") == "text")
    return bool(result.isError), text


def test_make_bitmask_int():
    ok, text = call_tool("mgba_util_make_bitmask", {"bits": [0, 1]})
    assert not ok, text
    assert "bitmask 3 (0x3)" in text


def test_expand_bitmask_int():
    ok, text = call_tool("mgba_util_expand_bitmask", {"mask": 0b101})
    assert not ok, text
    assert '"A"' in text or "'A'" in text or " A " in text
    assert "Select" in text


def test_bitmask_int_and_hex_string_identical():
    ok1, t1 = call_tool("mgba_util_make_bitmask", {"bits": [0, 1]})
    ok2, t2 = call_tool("mgba_util_make_bitmask", {"bits": ["0x0", "0x1"]})
    assert not ok1 and not ok2
    assert t1 == t2

    ok3, t3 = call_tool("mgba_util_expand_bitmask", {"mask": 5})
    ok4, t4 = call_tool("mgba_util_expand_bitmask", {"mask": "0x5"})
    assert not ok3 and not ok4
    assert t3 == t4


def test_make_bitmask_bad_input_is_error():
    ok, text = call_tool("mgba_util_make_bitmask", {"bits": ["junk"]})
    assert ok, f"expected error, got: {text}"
    assert "cannot parse" in text


def test_expand_bitmask_out_of_range():
    ok, text = call_tool("mgba_util_expand_bitmask", {"mask": 2048})
    assert ok, text
    assert "must be in [0, 1023]" in text


def test_xxd_dump_matches_file_bytes(tmp_path: Path):
    data = bytes(range(32))
    path = tmp_path / "fixture.bin"
    path.write_bytes(data)
    ok, text = call_tool("mgba_xxd", {"rom_path": str(path), "offset": 0, "length": 32})
    assert not ok, text
    # xxd emits one line per 16 bytes; check both lines against the file content
    for i in (0, 16):
        expected_hex = " ".join(f"{b:02X}" for b in data[i:i + 16])
        assert expected_hex in text, f"line {i} missing"
    assert f"at 0x{0:06X} (32 bytes)" in text


def test_xxd_disassemble_rejects_gba_image(tmp_path: Path):
    # synthetic GBA image (header 0x78): LR35902 must be auto-rejected
    fake_gba = tmp_path / "fake_gba.rom"
    fake_gba.write_bytes(b"\x78" + b"\x00" * 31)
    ok, text = call_tool("mgba_xxd", {"rom_path": str(fake_gba), "offset": 0, "length": 16,
                                      "disassemble": True})
    assert ok, text
    assert "LR35902 does not apply" in text


def test_xxd_disassemble_allowed_for_non_gba(tmp_path: Path):
    path = tmp_path / "fixture.bin"
    path.write_bytes(bytes(range(16)))
    ok, text = call_tool("mgba_xxd", {"rom_path": str(path), "offset": 0, "length": 16,
                                      "disassemble": True})
    assert not ok, text
    assert "Hex dump" in text


def test_search_bytes_finds_pattern(tmp_path: Path):
    path = tmp_path / "fixture.bin"
    path.write_bytes(bytes(range(16)))
    pattern = bytes(range(4)).hex(" ")
    ok, text = call_tool("mgba_search_bytes", {"rom_path": str(path), "pattern": pattern})
    assert not ok, text
    assert "match(es)" in text
    assert "0x000000" in text


def test_search_bytes_no_match(tmp_path: Path):
    path = tmp_path / "fixture.bin"
    path.write_bytes(bytes(range(16)))
    ok, text = call_tool("mgba_search_bytes", {"rom_path": str(path),
                                               "pattern": "DE AD BE EF"})
    assert not ok, text
    assert "found 0 match(es)" in text


def test_search_bytes_bad_hex_pattern(tmp_path: Path):
    path = tmp_path / "fixture.bin"
    path.write_bytes(bytes(range(16)))
    ok, text = call_tool("mgba_search_bytes", {"rom_path": str(path), "pattern": "ZZ ZZ"})
    assert ok, text
    assert "Invalid hex pattern" in text
