"""Unit tests for src/mgba_mcp/games.py (PLAN_C C3).

Discovery scan, tool auto-discovery, and duplicate-name detection — using fake
profile directories under a temp root.
"""
import sys
from pathlib import Path

import pytest

from mgba_mcp.games import (GameProfile, ProfileStartupError, all_profile_tools,
                            derive_tool_schema, load_profiles)


@pytest.fixture(autouse=True)
def _clean_fake_modules():
    """Drop fake profile modules between tests (sys.modules caches by module name)."""
    yield
    for m in [m for m in list(sys.modules) if m.startswith("game_") or m == "template.profile"]:
        del sys.modules[m]


def _make_profile(tmp: Path, dir_name: str, body: str) -> None:
    d = tmp / dir_name
    d.mkdir(parents=True, exist_ok=True)
    (d / "profile.py").write_text(body, encoding="utf-8")


# ── discovery scan ───────────────────────────────────────────────────────────

def test_discovery_registers_single_subclass(tmp_path: Path):
    _make_profile(tmp_path, "game_a", """
from mgba_mcp.games import GameProfile
class A(GameProfile):
    GAME_ID = "fakea"
""")
    p = load_profiles(root=tmp_path)
    assert set(p) == {"fakea"}
    assert issubclass(p["fakea"], GameProfile)


def test_discovery_rejects_zero_subclasses(tmp_path: Path):
    _make_profile(tmp_path, "game_a", "X = 1\n")
    with pytest.raises(ProfileStartupError, match="expected exactly one GameProfile subclass"):
        load_profiles(root=tmp_path)


def test_discovery_rejects_multiple_subclasses(tmp_path: Path):
    _make_profile(tmp_path, "game_a", """
from mgba_mcp.games import GameProfile
class A(GameProfile):
    GAME_ID = "fakea"
class B(GameProfile):
    GAME_ID = "fakeb"
""")
    with pytest.raises(ProfileStartupError, match="expected exactly one GameProfile subclass"):
        load_profiles(root=tmp_path)


def test_discovery_rejects_duplicate_game_ids(tmp_path: Path):
    body = 'from mgba_mcp.games import GameProfile\nclass P(GameProfile):\n    GAME_ID = "dup"\n'
    _make_profile(tmp_path, "game_a", body)
    _make_profile(tmp_path, "game_b", body)
    with pytest.raises(ProfileStartupError, match="duplicate GAME_ID"):
        load_profiles(root=tmp_path)


def test_discovery_ignores_dirs_without_profile_py_and_template(tmp_path: Path):
    (tmp_path / "no_profile").mkdir()
    (tmp_path / "template").mkdir()
    _make_profile(tmp_path, "game_a", """
from mgba_mcp.games import GameProfile
class A(GameProfile):
    GAME_ID = "fakea"
""")
    p = load_profiles(root=tmp_path)
    assert set(p) == {"fakea"}


# ── tool auto-discovery ──────────────────────────────────────────────────────

def _profile_with_tool(tmp_path: Path, dir_name: str = "game_t"):
    _make_profile(tmp_path, dir_name, """
from mcp.types import CallToolResult
from mgba_mcp.games import GameProfile

class T(GameProfile):
    GAME_ID = "fact"

    async def mgba_fake_tool(self, frames: int = 30, rom_path: str | None = None) -> CallToolResult:
        from mgba_mcp.server import _result_content
        return _result_content("ok")

    def _private_method(self) -> None:
        pass

    def unannotated_method(self):
        pass
""")


def test_auto_discovery_annotated_method_becomes_tool(tmp_path: Path):
    _profile_with_tool(tmp_path)
    p = load_profiles(root=tmp_path)
    cls = p["fact"]
    tool = derive_tool_schema(cls, "mgba_fake_tool")
    assert tool is not None
    assert tool.name == "mgba_fake_tool"
    props = tool.inputSchema["properties"]
    # int param accepts integer or hex string; defaults preserved
    assert props["frames"]["type"] == ["integer", "string"]
    assert props["frames"]["default"] == 30
    assert props["rom_path"]["type"] == ["string", "null"]
    assert "required" not in tool.inputSchema  # both params optional


def test_auto_discovery_ignores_unannotated_and_private(tmp_path: Path):
    _profile_with_tool(tmp_path)
    p = load_profiles(root=tmp_path)
    cls = p["fact"]
    assert derive_tool_schema(cls, "unannotated_method") is None
    assert derive_tool_schema(cls, "_private_method") is None


def test_all_profile_tools_no_duplicates_and_core_collision(tmp_path: Path):
    _profile_with_tool(tmp_path)
    p = load_profiles(root=tmp_path)
    tools = all_profile_tools(set(), profiles=p)
    assert [t.name for t in tools] == ["mgba_fake_tool"]
    # a profile tool named like a core tool → startup error, no silent shadowing
    with pytest.raises(ProfileStartupError, match="duplicate tool name"):
        all_profile_tools({"mgba_fake_tool"}, profiles=p)
