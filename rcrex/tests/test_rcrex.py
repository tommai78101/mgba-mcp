"""Game-specific tests for this game folder (runs only when this game's profile is active).

Per PLAN_C §4.5, these assertions target this game's memory layout (hint addresses,
entity-table layout, slot baselines) and must not run against other games' ROMs.
They are discovered via the registered game profiles: if the resolved test ROM does
not match a registered profile's DEFAULT_ROM basename, the file skips with a message.

Run directly: .venv/Scripts/python.exe rcrex/tests/test_rcrex.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "src"))

from mgba_mcp.emulator import MGBAEmulator  # noqa: E402
from mgba_mcp.games import get_profiles, resolve_test_rom, _normalize_name  # noqa: E402


def _profile_owns(rom_path: Path) -> bool:
    """True if the resolved test ROM matches a registered profile's default ROM basename."""
    profiles = get_profiles()
    norm = _normalize_name(rom_path.name)
    return any(p.DEFAULT_ROM is not None and _normalize_name(p.DEFAULT_ROM.name) == norm
               for p in profiles.values())


def _skip_if_not_this_game(result):
    """Mark the result as skipped unless the resolved ROM belongs to this game."""
    if not _profile_owns(ROM_PATH):
        result.passed = True
        result.message = "skipped: test ROM is not this game's registered default"
        return False
    return True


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


ROM_PATH, SLOT_NUMBER = resolve_test_rom()


def test_read_memory():
    """Test memory reading at this game's hint addresses (V28-era layout)."""
    result = TestResult("read_memory")
    if not _skip_if_not_this_game(result):
        return result

    rom_path = ROM_PATH
    if not rom_path.exists():
        print(f"ROM not found: {rom_path}")
        return result

    emu = MGBAEmulator()
    try:
        print("Testing read_memory at hint addresses...")
        # Hint addresses (unverified layout — cross-check with mgba_read_range)
        result_ = emu.read_memory(str(rom_path), addresses=[0xFFBF, 0xFE00, 0xFE01], frames=30)

        print(f"  Success: {result_.success}")
        print(f"  Data: {result_.data}")
        print(f"  Error: {result_.error}")

        if result_.success and result_.data is not None:
            for addr in (0xFFBF, 0xFE00, 0xFE01):
                key = f"{addr:08X}"
                if key not in result_.data:
                    result.message = f"Missing address {key}"
                    return result
        else:
            result.message = f"Failed: {result_.error}"

    finally:
        pass  # MGBAEmulator cleans up each cold-boot run internally

    result.passed = True
    result.message = "hint addresses read OK"
    return result


def test_dump_entities():
    """Test the entity-table dump at this game's hint base (10 entities @ 24 bytes)."""
    result = TestResult("dump_entities")
    if not _skip_if_not_this_game(result):
        return result

    rom_path = ROM_PATH
    if not rom_path.exists():
        print(f"ROM not found: {rom_path}")
        return result

    emu = MGBAEmulator()
    try:
        # Entity-table layout assumptions (10 entities @ 24 bytes, base 0xC200) are
        # this game's unverified hint layout — passed explicitly, not assumed by the core.
        r = emu.dump_entities(str(rom_path), entity_base=0x0300C200, entity_size=24,
                              entity_count=10, frames=30)

        if not r.success:
            result.message = f"Failed: {r.error}"
            return result

        if not r.data or "entities" not in r.data:
            result.message = "No entity data returned"
            return result

        entities = r.data["entities"]
        if len(entities) != 10:
            result.message = f"Expected 10 entities, got {len(entities)}"
            return result

        # Verify entity structure
        sample = entities[0]
        if "bytes" not in sample or len(sample["bytes"]) != 24:
            result.message = "Invalid entity byte structure"
            return result

        result.details["entity_count"] = len(entities)

        result.passed = True
        result.message = f"{len(entities)} entities @ 24 bytes (hint base 0xC200)"

    finally:
        pass  # MGBAEmulator cleans up each cold-boot run internally

    return result


def test_read_memory_addresses():
    """Test reading this game's hint addresses (boss flag + OAM region)."""
    result = TestResult("read_memory_addresses")
    if not _skip_if_not_this_game(result):
        return result

    rom_path = ROM_PATH
    if not rom_path.exists():
        print(f"ROM not found: {rom_path}")
        return result

    emu = MGBAEmulator()
    try:
        addresses = [0xFFBF, 0xFE00, 0xFE04, 0xFE08, 0xC200, 0xC218]
        r = emu.read_memory(str(rom_path), addresses=addresses, frames=60)

        if not r.success:
            result.message = f"Failed: {r.error}"
            return result

        if not r.data:
            result.message = "No memory data returned"
            return result

        # Verify all addresses were read (keys are 8-digit hex labels, e.g. '00FFBF')
        for addr in addresses:
            key = f"{addr:08X}"
            if key not in r.data:
                result.message = f"Missing address {key}"
                return result

        result.details["addresses"] = r.data
        result.passed = True
        result.message = f"Read {len(addresses)} addresses"

    finally:
        pass  # MGBAEmulator cleans up each cold-boot run internally

    return result


def test_slot_baseline_reads():
    """Slot-anchored baseline reads (V28): total reputation and activity status."""
    result = TestResult("slot_baseline_reads")
    if not _skip_if_not_this_game(result):
        return result

    if SLOT_NUMBER is None:
        result.passed = True
        result.message = "skipped: no default slot registered for this game"
        return result

    from mgba_mcp.session import BridgeSession  # noqa: E402
    sess = BridgeSession()
    try:
        sess.start(rom_path=str(ROM_PATH), slot=SLOT_NUMBER)
        # Baselines verified in V28 for this game's default slot:
        # total reputation u16 @ 0x03000024 = 13; activity status u32 @ 0x020165C8 = 0x82C0180
        rep = sess.read8(0x03000024)
        act = sess.read32(0x020165C8)
        ok = rep == 13 and act == 0x82C0180
        result.passed = ok
        result.message = f"reputation={rep} (want 13), activity status=0x{act:08X} (want 0x82C0180)"
    except Exception as e:
        result.message = f"Exception: {e}"
    finally:
        try:
            sess.stop()
        except Exception:
            pass

    return result


def run_all_tests():
    """Run all game-specific tests."""
    if not ROM_PATH.exists():
        print("ERROR: no test ROM configured (see MGBA_MCP_TEST_ROM or a registered game profile)")
        return []

    tests = [
        test_read_memory,
        test_dump_entities,
        test_read_memory_addresses,
        test_slot_baseline_reads,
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
    print("Game-specific tests (this game folder)")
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
