"""Minimal MCP client for mGBA-mcp (raw JSON-RPC over stdio).

The ``mcp`` library's stdio client is broken on Windows/Python 3.14 in this
project, so this client speaks the protocol directly: one JSON message per
line on stdin/stdout, no envelope boilerplate for callers.

Usage::

    from mgba_mcp import MCPClient

    with MCPClient() as client:
        result = client.call("mgba_run", {"frames": 120})
        print(result.text)           # tool output text
        for img in result.images:    # screenshot PNG bytes, when present
            ...

``MCPClient()`` starts the server itself (``python -m mgba_mcp.server``),
performs the initialize handshake lazily on the first call, and shuts the
server down cleanly on context-exit or ``close()``. Any tool that drives mGBA
requires ``MGBA_PATH`` to be set (see README.md).
"""
import base64
import json
import queue
import subprocess
import sys
import threading
import time

try:
    from mgba_mcp import __version__
except ImportError:  # pragma: no cover — client.py imported standalone
    __version__ = "unknown"

__all__ = ["MCPClient", "ToolResult"]


class ToolResult:
    """Parsed result of a tool call.

    Attributes:
        is_error: True when the tool returned an error result.
        text: All ``text`` content parts joined with newlines.
        images: Decoded bytes of all ``image`` content parts (e.g. screenshots).
        raw: The original ``result`` object (unparsed) for power users.
    """

    __slots__ = ("is_error", "text", "images", "raw")

    def __init__(self, raw: dict):
        self.raw = raw
        self.is_error = bool(raw.get("isError"))
        content = raw.get("content") or []
        self.text = "\n".join(
            c.get("text", "") for c in content if c.get("type") == "text"
        )
        self.images = [
            base64.b64decode(c["data"])
            for c in content if c.get("type") == "image" and c.get("data")
        ]


class MCPClient:
    """A minimal MCP client for the mGBA-mcp server.

    Args:
        server_command: Command list to launch the server. Defaults to
            ``[sys.executable, "-m", "mgba_mcp.server"]`` (run from the project
            root or with the package installed).
        cwd: Working directory for the server process (defaults to the caller's).
    """

    def __init__(self, server_command=None, cwd=None):
        self._server_command = server_command or [sys.executable, "-m", "mgba_mcp.server"]
        self._cwd = cwd
        self._proc: subprocess.Popen | None = None
        self._reader: threading.Thread | None = None
        self._lines: queue.Queue[str] = queue.Queue()
        self._id = 0
        self._initialized = False

    # ── context manager ───────────────────────────────────────────────────────
    def __enter__(self) -> "MCPClient":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ── public API ────────────────────────────────────────────────────────────
    def call(self, name: str, arguments: dict | None = None, timeout: float = 60.0) -> ToolResult:
        """Call a tool by name with an arguments dict. Returns a ``ToolResult``."""
        self._ensure_started()
        self._id += 1
        self._send({
            "jsonrpc": "2.0",
            "id": self._id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments or {}},
        })
        msg = self._recv(self._id, timeout=timeout)
        if "error" in msg:
            raise RuntimeError(f"MCP protocol error for {name}: {msg['error']}")
        return ToolResult(msg["result"])

    def close(self) -> None:
        """Shut down the server process (if started) and release resources."""
        if self._proc is not None and self._initialized:
            try:
                self._id += 1
                self._send({"jsonrpc": "2.0", "id": self._id, "method": "shutdown"})
            except Exception:  # noqa: BLE001 — best effort during shutdown
                pass
        if self._proc is not None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        self._proc = None
        self._initialized = False

    # ── internals ─────────────────────────────────────────────────────────────
    def _start(self) -> None:
        if self._proc is not None:
            return
        self._proc = subprocess.Popen(
            self._server_command,
            cwd=self._cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    def _read_loop(self) -> None:
        assert self._proc is not None
        while True:
            line = self._proc.stdout.readline()
            if not line:
                break
            self._lines.put(line)

    def _send(self, message: dict) -> None:
        assert self._proc is not None
        self._proc.stdin.write(json.dumps(message) + "\n")
        self._proc.stdin.flush()

    def _recv(self, expected_id: int, timeout: float = 60.0) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            try:
                line = self._lines.get(timeout=1.0)
            except queue.Empty:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"no MCP response within {timeout}s")
                continue
            msg = json.loads(line)
            if msg.get("id") == expected_id:
                return msg

    def _ensure_started(self) -> None:
        self._start()
        if not self._initialized:
            self._id += 1
            self._send({
                "jsonrpc": "2.0",
                "id": self._id,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "mgba-mcp-client", "version": __version__},
                },
            })
            msg = self._recv(self._id, timeout=30)
            if "error" in msg:
                raise RuntimeError(f"server initialize failed: {msg['error']}")
            self._send({"jsonrpc": "2.0", "method": "initialized"})
            self._initialized = True
