"""Comprehensive eval tests for mgba-mcp tools (game-neutral core tests).

These tests verify the MCP tool functionality with actual ROM/savestate data.
Test ROM/slot resolution follows the §4.5 resolver in mgba_mcp.games.
Game-specific assertions (entity-table layout, hint addresses) live in
per-game test folders.
"""

import json
import sys
from pathlib import Path

# Add parent to path for imports
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from mgba_mcp.emulator import MGBAEmulator  # noqa: E402
from mgba_mcp.games import resolve_test_rom  # noqa: E402

# Paths relative to project root
PROJECT_ROOT = Path(__file__).parent.parent
ROM_PATH, SLOT_NUMBER = resolve_test_rom()
# Slot savestates are named <rom>.ss<N> next to the ROM (mGBA convention).
SAVESTATE_PATH = None
if SLOT_NUMBER is not None:
    SAVESTATE_PATH = ROM_PATH.with_suffix(f".ss{SLOT_NUMBER}")
TMP_DIR = PROJECT_ROOT / "tmp"


class TestResult:
    """Test result container."""
    def __init__(self, name: str):
        self.name = name
        self.passed = False
        self.message = ""
        self.details = {}

    def __str__(self):
        status = "PASS" if self.passed else "FAIL"
        return f"{self.name}: {status} - {self.message}"


def setup():
    """Verify test prerequisites."""
    TMP_DIR.mkdir(exist_ok=True)

    if not ROM_PATH.exists():
        print(f"ERROR: ROM not found at {ROM_PATH}")
        return False
    if SAVESTATE_PATH is not None and not SAVESTATE_PATH.exists():
        print(f"WARNING: Savestate not found at {SAVESTATE_PATH}, some tests will be limited")

    return True


def test_run_frames_cold_start():
    """Test running from cold start (no savestate)."""
    result = TestResult("run_frames_cold_start")
    emu = MGBAEmulator()

    try:
        r = emu.run_frames(str(ROM_PATH), frames=60, screenshot=True)

        if not r.success:
            result.message = f"Failed: {r.error}"
            return result

        if not r.screenshot:
            result.message = "No screenshot captured"
            return result

        # Save screenshot
        out = TMP_DIR / "eval_cold_start.png"
        out.write_bytes(r.screenshot)

        result.passed = True
        result.message = f"Screenshot saved ({len(r.screenshot)} bytes)"
        result.details["screenshot_size"] = len(r.screenshot)

    finally:
        pass  # MGBAEmulator cleans up each cold-boot run internally

    return result


def test_run_frames_with_savestate():
    """Test running from savestate (actual gameplay)."""
    result = TestResult("run_frames_with_savestate")

    if SAVESTATE_PATH is None or not SAVESTATE_PATH.exists():
        result.message = "Skipped: no savestate available"
        result.passed = True  # Skip is OK
        return result

    emu = MGBAEmulator()

    try:
        # Current API has no savestate_path on run_frames: a cold-boot slot load is the
        # equivalent slot-anchored starting point (state_slot_load).
        r = emu.state_slot_load(str(ROM_PATH), slot=SLOT_NUMBER, frames_before=30)

        if not r.success:
            result.message = f"Failed: {r.error}"
            return result

        result.passed = True
        result.message = "state_slot_load succeeded (slot-anchored cold start)"

    finally:
        pass  # MGBAEmulator cleans up each cold-boot run internally

    return result


def test_dump_oam_gameplay():
    """Test OAM dump during actual gameplay."""
    result = TestResult("dump_oam_gameplay")

    if SAVESTATE_PATH is None or not SAVESTATE_PATH.exists():
        result.message = "Skipped: no savestate available"
        result.passed = True
        return result

    emu = MGBAEmulator()

    try:
        r = emu.dump_oam(str(ROM_PATH), frames=30)

        if not r.success:
            result.message = f"Failed: {r.error}"
            return result

        if not r.data or "oam" not in r.data:
            result.message = "No OAM data returned"
            return result

        oam = r.data["oam"]
        if len(oam) != 40:
            result.message = f"Expected 40 OAM entries, got {len(oam)}"
            return result

        # Count visible sprites
        visible = [s for s in oam if s["visible"]]
        result.details["total_sprites"] = len(oam)
        result.details["visible_sprites"] = len(visible)

        # Verify sprite data structure
        sample = oam[0]
        required_keys = ["slot", "y", "x", "tile", "attr0", "hidden", "visible"]
        for key in required_keys:
            if key not in sample:
                result.message = f"Missing key in sprite data: {key}"
                return result

        result.passed = True
        result.message = f"{len(visible)} visible sprites"

        # Save OAM data for inspection
        out = TMP_DIR / "eval_oam.json"
        out.write_text(json.dumps(r.data, indent=2))

    finally:
        pass  # MGBAEmulator cleans up each cold-boot run internally

    return result


def test_read_memory_range():
    """Test reading a contiguous memory range."""
    result = TestResult("read_memory_range")

    if SAVESTATE_PATH is None or not SAVESTATE_PATH.exists():
        result.message = "Skipped: no savestate available"
        result.passed = True
        return result

    emu = MGBAEmulator()

    try:
        # Read a 24-byte range from WRAM (address choice is ROM-agnostic)
        r = emu.read_range(
            str(ROM_PATH),
            start_addr=0x03000100,
            length=24,
            frames=30
        )

        if not r.success:
            result.message = f"Failed: {r.error}"
            return result

        if not r.data or "data" not in r.data:
            result.message = "No range data returned"
            return result

        data = r.data["data"]
        if len(data) != 24:
            result.message = f"Expected 24 bytes, got {len(data)}"
            return result

        result.details["start"] = r.data.get("start")
        result.details["length"] = r.data.get("length")
        result.details["sample_bytes"] = data[:8]

        result.passed = True
        result.message = "Read 24 bytes from 0x100 (WRAM)"

    finally:
        pass  # MGBAEmulator cleans up each cold-boot run internally

    return result


def test_custom_lua_script():
    """Test running a custom Lua script."""
    result = TestResult("custom_lua_script")

    emu = MGBAEmulator()

    try:
        # Custom script that reads game title from ROM header
        script = """
local frame = 0
callbacks:add("frame", function()
    frame = frame + 1
    if frame >= 10 then
        local f = io.open("output.json", "w")
        if f then
            -- Read game title from ROM header (0x0134-0x0143)
            local title = ""
            for i = 0, 15 do
                local byte = emu:read8(0x0134 + i)
                if byte >= 32 and byte < 127 then
                    title = title .. string.char(byte)
                end
            end
            f:write('{"title":"' .. title .. '","frame":' .. frame .. '}')
            f:close()
        end
        local done = io.open("DONE", "w")
        if done then done:write("OK"); done:close() end
    end
end)
"""
        r = emu.run_lua_script(str(ROM_PATH), script=script, timeout=15)

        if not r.success:
            result.message = f"Failed: {r.error}"
            return result

        if not r.data:
            result.message = "No output data"
            return result

        title = r.data.get("title", "")
        result.details["game_title"] = title
        result.details["frame"] = r.data.get("frame")

        result.passed = True
        result.message = f"Title: '{title}'"

    finally:
        pass  # MGBAEmulator cleans up each cold-boot run internally

    return result


def run_all_tests():
    """Run all eval tests."""
    if not setup():
        return []

    tests = [
        test_run_frames_cold_start,
        test_run_frames_with_savestate,
        test_dump_oam_gameplay,
        test_read_memory_range,
        test_custom_lua_script,
    ]

    results = []
    for test_fn in tests:
        print(f"\nRunning: {test_fn.__name__}...")
        try:
            r = test_fn()
            results.append(r)
            print(f"  {r}")
            if r.details:
                for k, v in r.details.items():
                    print(f"    {k}: {v}")
        except Exception as e:
            result = TestResult(test_fn.__name__)
            result.message = f"Exception: {e}"
            results.append(result)
            print(f"  EXCEPTION: {e}")

    return results


if __name__ == "__main__":
    print("=" * 60)
    print("mgba-mcp Comprehensive Eval Tests (core)")
    print("=" * 60)

    results = run_all_tests()

    print("\n" + "=" * 60)
    print("Summary:")
    print("=" * 60)

    passed = sum(1 for r in results if r.passed)
    total = len(results)

    for r in results:
        status = "PASS" if r.passed else "FAIL"
        print(f"  [{status}] {r.name}: {r.message}")

    print(f"\nTotal: {passed}/{total} passed")

    sys.exit(0 if passed == total else 1)
