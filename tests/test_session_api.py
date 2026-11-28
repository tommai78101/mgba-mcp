"""Session-based full API coverage tests (TOOL.md §3.5 / V35).

Drives BridgeSession directly (real mGBA + bridge fork on 127.0.0.1:8765), so one
test run launches the emulator once and exercises the whole session surface:

  * session start with slot load + capability map
  * memory read/write (absolute AND domain+offset) with read-backs
  * dead methods → structured `capability_unavailable` errors, never a hang
  * screenshot returns a valid PNG
  * list_domains = all 10 domains with documented static bases
  * console log/warn/error works in this build
  * callbacks: register (dofile-compiled handler), fire per frame, file output,
    collect_files, remove_callback; bad name / compile-error handled cleanly
  * reset changes state; slot restore round-trip
  * generated Lua templates never call dead APIs (IRON RULE D5)

Game-specific assertions (slot baselines, hint addresses) live in per-game
test folders. Test ROM/slot resolution follows the §4.5 resolver
in mgba_mcp.games: MGBA_MCP_TEST_ROM → registered game profile's default.

Run directly: .venv/Scripts/python.exe tests/test_session_api.py
"""

import re
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # console may be cp1252; messages contain —/→

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from mgba_mcp.bridge_client import BridgeError  # noqa: E402
from mgba_mcp.emulator import validate_and_normalize_png  # noqa: E402
from mgba_mcp.games import resolve_test_rom  # noqa: E402
from mgba_mcp.session import BridgeSession  # noqa: E402


def validate_png(data: bytes) -> bool:
    """Compat wrapper for the current validation API (returns (bytes|None, str))."""
    ok, _ = validate_and_normalize_png(data)
    return ok is not None

PROJECT_ROOT = Path(__file__).parent.parent
# §4.5 resolver: MGBA_MCP_TEST_ROM env var → registered game profile's default ROM + slot.
ROM_PATH, SLOT_NUMBER = resolve_test_rom()
SAVESTATE_PATH = None
if SLOT_NUMBER is not None:
    SAVESTATE_PATH = ROM_PATH.with_suffix(f".ss{SLOT_NUMBER}")
TMP_DIR = PROJECT_ROOT / "tmp"


class TestResult:
    def __init__(self, name: str):
        self.name = name
        self.passed = False
        self.message = ""

    def __str__(self):
        return f"{self.name}: {'PASS' if self.passed else 'FAIL'} - {self.message}"


_SESSION: BridgeSession | None = None


def _session() -> BridgeSession:
    """Lazily start (and reuse) the shared session for this test run."""
    global _SESSION
    if _SESSION is None or not _SESSION.active:
        _SESSION = BridgeSession()
        slot = SLOT_NUMBER if SAVESTATE_PATH and SAVESTATE_PATH.exists() else None
        _SESSION.start(rom_path=str(ROM_PATH), slot=slot)
    return _SESSION


def _expect_capability_unavailable(fn, name: str):
    """Call fn and require a structured capability_unavailable error (no hang)."""
    try:
        fn()
    except BridgeError as e:
        if "capability_unavailable" in str(e):
            return True, f"{name}: {e}"
        return False, f"{name}: wrong error kind: {e}"
    return False, f"{name}: no error raised"


def test_session_start():
    """Session starts with slot load; capability map present."""
    result = TestResult("session_start")
    try:
        sess = _session()
        info = sess._rpc(lambda: sess.client.get_info())
        caps = info.get("capabilities") or {}
        ok = (info.get("rom_loaded") is True and len(caps) == 37
              and caps.get("read8", {}).get("status") == "working"
              and caps.get("setKeys", {}).get("status") in ("dead", "present")
              and caps.get("step", {}).get("status") in ("dead", "present"))
        result.passed = ok
        result.message = (f"rom_loaded={info.get('rom_loaded')}, "
                          f"{len(caps)} capabilities, read8={caps.get('read8', {}).get('status')}, "
                          f"setKeys={caps.get('setKeys', {}).get('status')}")
    except Exception as e:
        result.message = f"Exception: {e}"
    return result


def test_memory_read_write():
    """Read/write u8/u16/u32 by absolute address AND domain+offset; read-backs."""
    result = TestResult("memory_read_write")
    try:
        sess = _session()

        # baseline reads (any values OK — game-agnostic parity check)
        v0 = sess.read8(0x03000100)
        v1 = sess.read8(domain="iwram", offset=0x100)
        if v0 != v1:
            result.message = f"address 0x03000100 and iwram+0x100 disagree ({v0} vs {v1})"
            return result

        # u8/u16/u32 write + read-back at slot-verified addresses (0x02001000-11);
        # real-time pacing means the game can overwrite other WRAM between RPCs —
        # retry each pair up to 3 times in case of interference.
        def _write_read_back(write_fn, read_fn, value):
            for attempt in range(3):
                write_fn()
                if read_fn() == value:
                    return True
                import time
                time.sleep(0.1)
            return False

        if not _write_read_back(
                lambda: sess.write8(0x02001000, 0xAB),
                lambda: sess.read8(0x02001000), 0xAB):
            result.message = "write8/read8 mismatch after 3 attempts"
            return result

        if not _write_read_back(
                lambda: sess.write16(domain="wram", offset=0x1002, value=0xCD56),
                lambda: sess.read16(0x02001002), 0xCD56):
            result.message = "write16/read16 mismatch after 3 attempts"
            return result

        if not _write_read_back(
                lambda: sess.write32(domain="wram", offset=0x1008, value=0x11223344),
                lambda: sess.read32(0x02001008), 0x11223344):
            result.message = "write32/read32 mismatch after 3 attempts"
            return result

        # read_range absolute vs domain+offset agree
        r_abs = sess.read_range(0x03000100, length=16)
        r_dom = sess.read_range(domain="iwram", offset=0x100, length=16)
        if len(r_abs) != 16 or r_abs != r_dom:
            result.message = f"read_range mismatch: {r_abs} vs {r_dom}"
            return result

        result.passed = True
        result.message = "u8/u16/u32 read-backs + domain+offset parity OK"
    except Exception as e:
        result.message = f"Exception: {e}"
    return result


def test_dead_methods_structured_errors():
    """Every dead method returns capability_unavailable quickly (no hangs)."""
    result = TestResult("dead_methods")
    try:
        sess = _session()
        dead_calls = [
            ("set_keys", lambda: sess.set_keys(1)),
            ("get_keys", lambda: sess.get_keys()),
            ("get_key", lambda: sess.get_key(0)),
            ("add_key", lambda: sess.add_key(0)),
            ("add_keys", lambda: sess.add_keys(1)),
            ("clear_key", lambda: sess.clear_key(0)),
            ("clear_keys", lambda: sess.clear_keys(1)),
            ("run_frame", lambda: sess.run_frame()),
            ("step", lambda: sess.step()),
            ("current_frame", lambda: sess.current_frame()),
            ("frame_cycles", lambda: sess.frame_cycles()),
            ("frequency", lambda: sess.frequency()),
            ("get_game_title", lambda: sess.get_game_title()),
            ("get_game_code", lambda: sess.get_game_code()),
            ("platform", lambda: sess.platform()),
            ("rom_size", lambda: sess.rom_size()),
            ("checksum", lambda: sess.checksum(0)),
            ("read_register", lambda: sess.read_register("pc")),
        ]
        for name, fn in dead_calls:
            ok, msg = _expect_capability_unavailable(fn, name)
            if not ok:
                result.message = f"{name}: {msg}"
                return result
        result.passed = True
        result.message = f"all {len(dead_calls)} dead methods → capability_unavailable"
    except Exception as e:
        result.message = f"Exception: {e}"
    return result


def test_screenshot_valid_png():
    """Screenshot returns a valid PNG (validated, not just non-empty)."""
    result = TestResult("screenshot_valid_png")
    try:
        sess = _session()
        path = str(TMP_DIR / "eval_session_screenshot.png")
        out = sess.screenshot(path)
        data = Path(out).read_bytes()
        if not validate_png(data):
            result.message = f"screenshot failed PNG validation ({len(data)} bytes)"
            return result
        result.passed = True
        result.message = f"valid PNG ({len(data)} bytes) at {path}"
    except Exception as e:
        result.message = f"Exception: {e}"
    return result


def test_list_domains():
    """list_domains returns all 10 documented domains with static bases."""
    result = TestResult("list_domains")
    try:
        sess = _session()
        domains = sess.list_domains()
        expected_keys = {"bios", "wram", "iwram", "io", "palette", "vram", "oam",
                         "cart0", "cart1", "cart2"}
        if len(domains) != 10 or set(d["key"] for d in domains) != expected_keys:
            result.message = f"expected 10 domains, got {len(domains)}: {[d['key'] for d in domains]}"
            return result
        static_bases = {"bios": 0x0, "wram": 0x02000000, "iwram": 0x03000000,
                        "io": 0x04000000, "palette": 0x05000000, "vram": 0x06000000,
                        "oam": 0x07000000, "cart0": 0x08000000, "cart1": 0x0a000000,
                        "cart2": 0x0c000000}
        for d in domains:
            if d["base"] != static_bases[d["key"]]:
                result.message = f"{d['key']}: base {d['base']:#x} != documented {static_bases[d['key']]:#x}"
                return result
        result.passed = True
        result.message = "10 domains, all with documented static bases"
    except Exception as e:
        result.message = f"Exception: {e}"
    return result


def test_console():
    """console:log/warn/error work in this build (V18)."""
    result = TestResult("console")
    try:
        sess = _session()
        sess.console_log("test-session-console: log")
        sess.console_warn("test-session-console: warn")
        sess.console_error("test-session-console: error")
        result.passed = True
        result.message = "log/warn/error all accepted"
    except Exception as e:
        result.message = f"Exception: {e}"
    return result


def test_callback_roundtrip():
    """Register frame callback, let it fire, collect its file output, remove it."""
    result = TestResult("callback_roundtrip")
    try:
        sess = _session()

        handler = ('local n = 0\n'
                   'local f = io.open("cb_test_out.txt", "a")\n'
                   'if f then f:write(n .. "\\n") f:close() end')
        info = sess.add_callback("frame", handler)
        cbid = info.get("cbid")
        if not isinstance(cbid, int):
            result.message = f"no cbid in response: {info}"
            return result

        import time
        time.sleep(1.5)  # real-time pacing: ~90 frames

        collected = sess.collect_files(["cb_test_out.txt"])
        if not collected or collected[0]["name"] != "cb_test_out.txt":
            result.message = f"collect_files failed to find cb_test_out.txt: {collected}"
            return result
        p = Path(collected[0]["path"])
        n_lines = len(p.read_text().splitlines()) if p.exists() else 0
        if n_lines < 5:
            result.message = f"callback fired too few times ({n_lines} lines)"
            return result

        sess.remove_callback(cbid)
        result.passed = True
        result.message = f"{n_lines} frames written by callback; file collected (sha256 present)"
    except Exception as e:
        result.message = f"Exception: {e}"
    return result


def test_callback_error_handling():
    """Bad callback name and compile-error handler both fail cleanly (no hang)."""
    result = TestResult("callback_error_handling")
    try:
        sess = _session()
        # Unknown callback name → clean RPC error (not a capability error).
        try:
            sess.add_callback("bogus", "return 1")
            ok1 = False
            msg1 = "no error raised for bad callback name"
        except BridgeError as e:
            ok1 = "unknown callback" in str(e)
            msg1 = str(e)[:100]
        # A compile error is not a capability error — it's an RPC error either way.
        try:
            sess.add_callback("frame", "this is not lua (((")
            ok2 = False
            msg2 = "no error raised for bad Lua"
        except BridgeError as e:
            ok2 = True
            msg2 = str(e)[:100]

        if not (ok1 and ok2):
            result.message = f"bad name: {msg1} | compile error: {msg2}"
            return result
        result.passed = True
        result.message = "both failure modes return structured errors"
    except Exception as e:
        result.message = f"Exception: {e}"
    return result


def test_reset_and_slot_restore():
    """Reset changes state; load_slot restores the anchor."""
    result = TestResult("reset_and_slot_restore")
    try:
        sess = _session()

        # snapshot an OAM-region range before reset (any base that changes)
        oam_before = sess.read_range(domain="oam", offset=0, length=128)
        sess.reset()
        import time
        time.sleep(2.0)  # let the game boot after reset
        oam_after = sess.read_range(domain="oam", offset=0, length=128)

        if oam_before == oam_after:
            result.message = "OAM region unchanged after reset — reset may be a no-op"
            return result

        # restore the slot anchor
        sess.load_slot(SLOT_NUMBER)
        time.sleep(1.0)
        oam_restored = sess.read_range(domain="oam", offset=0, length=128)
        if oam_restored == oam_after:
            result.message = "slot restore did not change state back"
            return result

        result.passed = True
        result.message = f"reset changes state; slot {SLOT_NUMBER} restores it"
    except Exception as e:
        result.message = f"Exception: {e}"
    return result


def test_templates_do_not_call_dead_apis():
    """Generated cold-boot Lua templates never call dead APIs (IRON RULE D5).

    Scans every Lua template in emulator.py for references to the known-dead
    emu methods — their presence would silently kill a cold-boot script.
    """
    result = TestResult("templates_no_dead_apis")
    try:
        import mgba_mcp.emulator as emulator_mod
        src = Path(emulator_mod.__file__).read_text()
        # Only scan template string content: find all triple-quoted / long strings
        # and check for dead-API call sites (method calls, not comments).
        dead_patterns = [
            r"emu\s*:\s*(setKeys|getKeys|getKey|addKey|clearKey)\b",
            r"emu\s*:\s*(runFrame|frameAdvance|step)\b",
            r"emu\s*:\s*(getGameTitle|getGameCode|currentFrame|platform|romSize|checksum)\b",
            r"emu\s*:\s*readRegister\b",
        ]
        # crude but effective: strip comments, then search the whole module source
        stripped = re.sub(r"--+[^\n]*", "", src)
        violations = []
        for pat in dead_patterns:
            for m in re.finditer(pat, stripped):
                line_no = stripped[:m.start()].count("\n") + 1
                violations.append(f"{pat}: line {line_no}")
        if violations:
            result.message = f"dead-API references in emulator.py: {violations}"
            return result
        # Also assert the working API is actually used by templates
        if "readRange" not in src or "read8" not in src:
            result.message = "expected readRange/read8 usage in templates missing?"
            return result
        result.passed = True
        result.message = "no dead-API calls in generated Lua templates"
    except Exception as e:
        result.message = f"Exception: {e}"
    return result


def run_all_tests():
    if not ROM_PATH.exists():
        print("ERROR: no test ROM configured (see MGBA_MCP_TEST_ROM or a registered game profile)")
        return []
    if SAVESTATE_PATH is not None and not SAVESTATE_PATH.exists():
        print(f"WARNING: savestate missing ({SAVESTATE_PATH}); slot load will be skipped")

    tests = [
        test_session_start,
        test_memory_read_write,
        test_dead_methods_structured_errors,
        test_screenshot_valid_png,
        test_list_domains,
        test_console,
        test_callback_roundtrip,
        test_callback_error_handling,
        test_reset_and_slot_restore,
        test_templates_do_not_call_dead_apis,
    ]

    results = []
    try:
        for test_fn in tests:
            print(f"\nRunning: {test_fn.__name__}...")
            try:
                r = test_fn()
                results.append(r)
                print(f"  {r}")
            except Exception as e:
                result = TestResult(test_fn.__name__)
                result.message = f"Exception: {e}"
                results.append(result)
                print(f"  EXCEPTION: {e}")
    finally:
        if _SESSION is not None and _SESSION.active:
            try:
                _SESSION.stop()
            except Exception as e:
                print(f"  session stop failed: {e}")

    return results


if __name__ == "__main__":
    print("=" * 60)
    print("mgba-mcp Session API Coverage Tests (core, V35)")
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
