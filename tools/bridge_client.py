"""CLI client for lua/bridge.lua (mGBA scripting bridge, NDJSON-RPC over TCP).

The transport implementation lives in src/mgba_mcp/bridge_client.py (shared with
the MCP session layer); this CLI entry point delegates to it.

Path-B hygiene rules (PLAN.md §13.3) are enforced in the shared module:
  * every file-touching request (screenshot, save_state with path) MUST carry an
    absolute path under an R1-allowed dir (project root or D:\\tmp);
  * pre-flight port probe before launch is the CALLER's job.

CLI usage examples:
    python tools\\bridge_client.py ping
    python tools\\bridge_client.py get_info
    python tools\\bridge_client.py read8 0x3000100
    python tools\\bridge_client.py write8 0x3000100 42
    python tools\\bridge_client.py screenshot D:\\tmp\\mgba-mcp\\shot.png
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from mgba_mcp.bridge_client import BridgeClient
from mgba_mcp.utils import parse_int


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[1] in ("-h", "--help"):
        print(__doc__)
        return 0 if len(argv) >= 2 else 1

    cmd = argv[1]
    args = argv[2:]
    client = BridgeClient()
    client.connect(wait_s=30)
    try:
        if cmd == "ping":
            print(client.ping())
        elif cmd == "get_info":
            print(json.dumps(client.get_info(), indent=2))
        elif cmd in ("read8", "read16", "read32"):
            addr = parse_int(args[0], "addr")
            fn = getattr(client, cmd)
            v = fn(addr)
            print(f"0x{addr:X} = {v} (0x{v:02X})")
        elif cmd in ("write8", "write16", "write32"):
            addr, val = parse_int(args[0], "addr"), parse_int(args[1], "value")
            getattr(client, cmd)(addr, val)
            print("ok")
        elif cmd == "read_range":
            addr, n = parse_int(args[0], "addr"), int(args[1])
            data = client.read_range(addr, n)
            print(f"{len(data)} bytes from 0x{addr:X}: " +
                  " ".join(f"{b:02X}" for b in data[:64]) + (" ..." if len(data) > 64 else ""))
        elif cmd == "screenshot":
            p = client.screenshot(args[0])
            size = Path(p).stat().st_size if Path(p).exists() else -1
            print(f"ok {p} ({size} B)")
        elif cmd == "save_state_slot":
            res = client.save_state(slot=int(args[0]))
            print(json.dumps(res))
        elif cmd == "load_state_slot":
            res = client.load_state(slot=int(args[0]))
            print(json.dumps(res))
        elif cmd == "press_buttons":
            frames = int(args[-1]) if args and args[-1].isdigit() else 5
            btns = [a for a in args if not a.isdigit()] or ["A"]
            try:
                print(json.dumps(client.press_buttons(btns, frames)))
            except Exception as e:
                print(f"BRIDGE_ERROR: {e}")
        else:
            # generic: raw RPC method with JSON params (optional)
            params = json.loads(args[0]) if args else None
            try:
                res = client.rpc(cmd, params)
                print(json.dumps(res, indent=2))
            except Exception as e:
                print(f"BRIDGE_ERROR: {e}")
    finally:
        client.close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
