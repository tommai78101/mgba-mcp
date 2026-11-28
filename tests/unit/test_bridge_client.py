"""Unit tests for assert_r1_path (R1 hygiene; C1 regression suite)."""
import pytest

from mgba_mcp.bridge_client import assert_r1_path, ROOT


def test_root_path_passes():
    p = str(ROOT / "tmp" / "planA" / "dumps" / "dump.hex")
    assert assert_r1_path(p) == p


def test_d_tmp_path_passes():
    p = r"D:\tmp\mgba-mcp\shot.png"
    assert assert_r1_path(p) == p


def test_relative_path_rejected():
    with pytest.raises(ValueError, match="must be absolute") as exc_info:
        assert_r1_path("relative/path.png")
    assert "R1 hygiene" in str(exc_info.value)


def test_outside_path_rejected():
    # a path ABOVE the project root is not under ROOT nor under D:\tmp
    p = str(ROOT.parent.parent / "outside.png")
    with pytest.raises(ValueError, match="not under an R1-allowed dir"):
        assert_r1_path(p)
