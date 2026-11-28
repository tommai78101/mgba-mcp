#!/usr/bin/env python3
"""Run all project test suites in one invocation.

Usage (from the project root):
    python tests/run_all_tests.py            # run everything (default)
    python tests/run_all_tests.py unit mcp_tools   # run a subset of named suites

Suites (run sequentially; each drives a live mGBA where applicable):
    unit         pytest tests/unit                 (~2 s)
    emulator     tests/test_emulator.py            (cold boots, ~30-60 s)
    mcp_tools    tests/test_mcp_tools.py           (cold boots, ~60 s)
    session_api  tests/test_session_api.py         (persistent session, ~120 s)
    rcrex        rcrex/tests/test_rcrex.py         (game-specific, ~120 s)

Test ROM/slot resolution is handled by each suite's own resolver
(MGBA_MCP_TEST_ROM env var -> registered game profile default). No arguments
needed for a standard checkout. Exit code 0 only if every selected suite passes.
"""

import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

# __file__ is tests/run_all_tests.py; project root is one level up.
ROOT = Path(__file__).resolve().parents[1]


def find_python() -> str:
    """Prefer the project venv; fall back to the interpreter running this script."""
    scripts_dir = "Scripts" if os.name == "nt" else "bin"
    exe = "python.exe" if os.name == "nt" else "python"
    venv_py = ROOT / ".venv" / scripts_dir / exe
    if venv_py.exists():
        return str(venv_py)
    return sys.executable


def format_duration(seconds: float) -> str:
    """123.4 s -> '2m 0s' (or '90s' for short runs)."""
    total = int(round(seconds))
    if total < 60:
        return f"{total}s"
    m, s = divmod(total, 60)
    if m < 60:
        return f"{m}m {s}s"
    h, m = divmod(m, 60)
    return f"{h}h {m}m {s}s"


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    start_ts = time.time()
    print(f"Started: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} (local time)")

    suites = [
        ("unit", ["-m", "pytest", "tests/unit", "-q"]),
        ("emulator", ["tests/test_emulator.py"]),
        ("mcp_tools", ["tests/test_mcp_tools.py"]),
        ("session_api", ["tests/test_session_api.py"]),
        ("rcrex", ["rcrex/tests/test_rcrex.py"]),
    ]

    wanted = set(sys.argv[1:])
    if wanted and not (wanted <= {name for name, _ in suites}):
        print(f"Unknown suite(s): {sorted(wanted - {n for n, _ in suites})}")
        print("Available:", ", ".join(n for n, _ in suites))
        return 2

    python = find_python()
    results: list[tuple[str, int, float]] = []

    for name, args in suites:
        if wanted and name not in wanted:
            continue
        print("=" * 60)
        print(f"SUITE: {name}")
        print("=" * 60)
        t0 = time.time()
        try:
            proc = subprocess.run(
                [python, *args], cwd=str(ROOT), env=dict(os.environ),
            )
            code = proc.returncode
        except Exception as e:  # noqa: BLE001 — report and continue to next suite
            print(f"ERROR running suite {name}: {e}")
            code = 1
        elapsed = time.time() - t0
        results.append((name, code, elapsed))

    print("=" * 60)
    print("SUMMARY")
    print("=" * 60)
    failed = []
    total_seconds = time.time() - start_ts
    for name, code, elapsed in results:
        status = "PASS" if code == 0 else "FAIL"
        print(f"  [{status}] {name} ({elapsed:5.1f} s)")
        if code != 0:
            failed.append(name)

    print(f"\nTotal time: {format_duration(total_seconds)}")
    if failed:
        print(f"FAILED suites: {', '.join(failed)}")
        return 1
    print("All suites passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
