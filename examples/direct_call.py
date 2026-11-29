"""Call mGBA-mcp directly (no LLM agent) — using the built-in client.

Run from anywhere:  python examples/direct_call.py

The MCPClient handles the server launch, the JSON-RPC handshake, and the
response parsing; you only name tools and pass arguments. Replace the demo
call with any other tool to use it:

    result = client.call("mgba_run", {"frames": 120})   # cold boot + screenshot
    result = client.call("mgba_read_range", {
        "start_address": "0x0300C200", "length": 256, "frames": 30})

Any tool that drives mGBA requires MGBA_PATH to be set (see README.md).
"""
from mgba_mcp import MCPClient


def main() -> None:
    with MCPClient() as client:
        result = client.call("mgba_util_make_bitmask", {"bits": [0, 1]})
        if result.is_error:
            print("Tool error:", result.text)
            return
        print(result.text)

        # Example session workflow (uncomment to try; takes a few seconds
        # while mGBA launches):
        # start = client.call("mgba_session_start", {})
        # print(start.text)
        # client.call("mgba_session_write8", {"address": "0x0300C200", "value": "0x42"})
        # shot = client.call("mgba_screenshot")
        # for png in shot.images:
        #     print(f"screenshot: {len(png)} bytes (PNG)")
        # client.call("mgba_session_stop", {})


if __name__ == "__main__":
    main()
