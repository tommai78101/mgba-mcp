"""Game profile discovery & registration.

The core is game-neutral: this module scans the project root for game folders
(each containing a ``profile.py`` with exactly one ``GameProfile`` subclass),
validates them at startup, derives MCP tool schemas from their public methods,
and provides the single default-ROM resolution helper (§4.4) used by
server.py / emulator.py / session.py.

This module depends only on stdlib + mcp.types — it must never import
server.py (callers that need the emulator use lazy imports inside method bodies).
"""
from __future__ import annotations

import importlib
import inspect
import os
import re
import sys
import types as _types
from abc import ABC
from pathlib import Path
from typing import Any, Union, get_args, get_origin, get_type_hints

from mcp.types import Tool, CallToolResult

PROJECT_ROOT = Path(__file__).resolve().parents[2]  # src/mgba_mcp/games.py → repo root

# Example/documentation folders are never loaded as active profiles.
IGNORED_PROFILE_DIRS = {"template"}


class GameProfile(ABC):
    """Interface every game folder implements.

    This class doubles as the template for adding a new game (see template/ and
    README.md). A constants-only subclass (no tools) is valid; public methods
    that conform to the tool-signature convention (§4.2) are auto-registered as
    MCP tools at server startup.
    """

    GAME_ID: str = ""                     # unique slug per game; used in errors and duplicate checks
    DEFAULT_ROM: Path | None = None       # optional default ROM for this game; only usable if it exists
    DEFAULT_SLOT: int | None = None       # optional default slot for the test harness (§4.5)


def _normalize_name(name: str) -> str:
    """Lowercase and strip all non-alphanumeric characters (§4.4 rule 3)."""
    return re.sub(r"[^a-z0-9]", "", name.lower())


class ProfileStartupError(RuntimeError):
    """Raised when a game folder's profile fails validation at startup."""


def load_profiles(root: Path | None = None) -> dict[str, GameProfile]:
    """Scan *root* for game folders and return ``{GAME_ID: profile_class}``.

    Raises ProfileStartupError on: zero or multiple subclasses in one
    profile.py, duplicate GAME_IDs, or non-unique tool names (across core +
    profiles — core names are checked by the caller).
    """
    root = Path(root) if root is not None else PROJECT_ROOT
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))

    profiles: dict[str, GameProfile] = {}
    if not root.is_dir():
        return profiles
    for entry in sorted(root.iterdir()):
        if not entry.is_dir() or entry.name in IGNORED_PROFILE_DIRS:
            continue
        profile_file = entry / "profile.py"
        if not profile_file.is_file():
            continue
        module = importlib.import_module(f"{entry.name}.profile")
        subclasses = [
            obj for obj in vars(module).values()
            if isinstance(obj, type) and issubclass(obj, GameProfile) and obj is not GameProfile
        ]
        if len(subclasses) != 1:
            raise ProfileStartupError(
                f"profile {entry.name}/profile.py: expected exactly one GameProfile "
                f"subclass, found {len(subclasses)}")
        cls = subclasses[0]
        if not cls.GAME_ID:
            raise ProfileStartupError(f"profile {entry.name}: GAME_ID must be set")
        if cls.GAME_ID in profiles:
            raise ProfileStartupError(
                f"duplicate GAME_ID {cls.GAME_ID!r} (already registered by "
                f"{profiles[cls.GAME_ID].__name__})")
        # Tool names within one profile must be unique against the core —
        # cross-profile duplication is checked by the caller with core names.
        profiles[cls.GAME_ID] = cls
    return profiles


_profiles: dict[str, GameProfile] | None = None


def get_profiles() -> dict[str, GameProfile]:
    """Lazy singleton view of registered profiles (discovered at first use)."""
    global _profiles
    if _profiles is None:
        _profiles = load_profiles()
    return _profiles


def _test_slot_env() -> int | None:
    """MGBA_MCP_TEST_SLOT env var → optional slot for slot-anchored tests (§4.5)."""
    raw = os.environ.get("MGBA_MCP_TEST_SLOT")
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        raise RuntimeError(f"MGBA_MCP_TEST_SLOT must be an integer slot (0-9): {raw!r}")


def resolve_test_rom() -> tuple[Path, int | None]:
    """Resolve the test ROM + optional slot for test harnesses (§4.5).

    1. env var MGBA_MCP_TEST_ROM (explicit override; pair with MGBA_MCP_TEST_SLOT);
    2. otherwise the single registered profile's DEFAULT_ROM + its DEFAULT_SLOT —
       multiple profiles registering defaults fails fast (user must set the env var);
    3. otherwise fail fast. No silent game switching.

    Returns (rom_path, slot_or_None). Raises RuntimeError with a clear message on failure.
    """
    env_rom = os.environ.get("MGBA_MCP_TEST_ROM")
    if env_rom:
        rom = Path(env_rom)
        if not rom.exists():
            raise RuntimeError(f"MGBA_MCP_TEST_ROM points to a missing file: {env_rom}")
        return rom, _test_slot_env()
    profiles = get_profiles()
    defaults = [p for p in profiles.values() if p.DEFAULT_ROM is not None and p.DEFAULT_ROM.exists()]
    if len(defaults) > 1:
        names = ", ".join(p.GAME_ID for p in defaults)
        raise RuntimeError(
            f"multiple game profiles register default ROMs ({names}); "
            "set MGBA_MCP_TEST_ROM to pick one")
    if not defaults:
        raise RuntimeError(
            "no test ROM configured; set MGBA_MCP_TEST_ROM or register a game profile "
            "with DEFAULT_ROM")
    return defaults[0].DEFAULT_ROM, defaults[0].DEFAULT_SLOT


def resolve_rom(requested: str | Path | None = None, active_rom: str | Path | None = None,
                profiles: dict[str, GameProfile] | None = None) -> Path | None:
    """Default-ROM resolution (§4.4). Returns a Path or None (caller must error).

    Order:
      1. explicit ``requested`` argument (wins always);
      2. loaded-ROM source of truth: an active session's ROM matched against
         registered profile DEFAULT_ROM basenames (normalized, §4.4 rule 2);
      3. the single registered profile's DEFAULT_ROM (if exactly one registers
         one and it exists);
      4. None — caller reports "no ROM provided and no default configured".
    """
    if requested:
        return Path(requested)
    profiles = get_profiles() if profiles is None else profiles
    if active_rom:
        norm = _normalize_name(Path(active_rom).name)
        for profile in profiles.values():
            if profile.DEFAULT_ROM is not None and \
                    _normalize_name(profile.DEFAULT_ROM.name) == norm:
                return profile.DEFAULT_ROM
    defaults = [p.DEFAULT_ROM for p in profiles.values() if p.DEFAULT_ROM is not None]
    if len(defaults) == 1 and defaults[0].exists():
        return defaults[0]
    return None


# ── tool auto-discovery (§4.6) ───────────────────────────────────────────────

def _is_union(annotation: Any) -> bool:
    """True for X | None / typing.Optional[X] style unions."""
    origin = get_origin(annotation)
    return origin is _types.UnionType or (origin is not None and str(origin) == "typing.Union")


def _type_names(annotation: Any) -> list[str] | None:
    """Map a type annotation to a JSON Schema type list (None = unsupported)."""
    if _is_union(annotation):
        types_ = []
        for arg in get_args(annotation):
            if arg is type(None):
                types_.append("null")
            else:
                sub = _type_names(arg)
                if sub is None:
                    return None
                # primitives come back as a plain string; unions as a list
                (types_.extend(sub) if isinstance(sub, list) else types_.append(sub))
        # dedupe preserving order
        seen: set[str] = set()
        out = [t for t in types_ if not (t in seen or seen.add(t))]
        return out if len(out) > 1 else out[0]
    if annotation is bool:
        return "boolean"
    if annotation is int:
        # core parses ints via parse_int, which also accepts "0x…" hex strings
        return ["integer", "string"]
    if annotation is str:
        return "string"
    if annotation is float:
        return "number"
    return None


def derive_tool_schema(profile_cls: type, method_name: str) -> Tool | None:
    """Derive an MCP Tool from a profile method per §4.2/§4.6.

    Returns None for methods that do not conform to the tool-signature
    convention (caller logs a startup warning). A method carrying an
    ``__mcp_schema__`` dict is used as-is (byte-exact override).
    """
    method = getattr(profile_cls, method_name)
    if not callable(method):
        return None
    schema_override = getattr(method, "__mcp_schema__", None)
    if isinstance(schema_override, dict) and "name" in schema_override:
        # use the override as-is; name must match the method name
        if schema_override.get("name") != method_name:
            raise ProfileStartupError(
                f"{profile_cls.__name__}.{method_name}: __mcp_schema__ name "
                f"{schema_override['name']!r} does not match method name")
        return Tool(name=method_name, description=schema_override.get("description", ""),
                    inputSchema=schema_override.get("inputSchema", {}))

    sig = inspect.signature(method)
    try:
        hints = get_type_hints(method)  # resolve PEP-563 string annotations
    except Exception:
        return None  # unresolvable annotation → non-conforming
    props: dict[str, Any] = {}
    required: list[str] = []
    for param in sig.parameters.values():
        if param.name == "self":
            continue
        ann = hints.get(param.name)
        if ann is None:
            return None  # non-conforming → ignored with warning at startup
        t = _type_names(ann)
        if t is None:
            return None
        prop: dict[str, Any] = {"type": t}
        if param.default is not inspect.Parameter.empty and param.default is not None:
            prop["default"] = param.default
        props[param.name] = prop
        if param.default is inspect.Parameter.empty:
            required.append(param.name)

    # return annotation must be CallToolResult
    ret = hints.get("return")
    if ret not in (CallToolResult, "CallToolResult"):
        return None

    description = inspect.getdoc(method) or ""
    return Tool(
        name=method_name,
        description=description,
        inputSchema={"type": "object", "properties": props,
                     **({"required": required} if required else {})},
    )


def profile_tools(profile_cls: type) -> list[Tool]:
    """All conforming public methods of a profile class as MCP Tools."""
    tools = []
    for name in dir(profile_cls):
        if name.startswith("_"):
            continue
        try:
            tool = derive_tool_schema(profile_cls, name)
        except ProfileStartupError:
            raise
        if tool is None:
            continue
        tools.append(tool)
    # dedupe by method (a subclass may inherit nothing here; keep order stable)
    seen_names = set()
    out = []
    for t in tools:
        if t.name in seen_names:
            continue
        seen_names.add(t.name)
        out.append(t)
    return out


def all_profile_tools(core_tool_names: set[str],
                      profiles: dict[str, GameProfile] | None = None) -> list[Tool]:
    """All profile tools across registered profiles, with cross-profile + core uniqueness.

    Raises ProfileStartupError on duplicate tool names (no silent shadowing).
    """
    tools = []
    seen = set(core_tool_names)
    for profile_cls in (get_profiles() if profiles is None else profiles).values():
        for tool in profile_tools(profile_cls):
            if tool.name in seen:
                raise ProfileStartupError(
                    f"duplicate tool name {tool.name!r} (already registered by core or "
                    f"another profile; no silent shadowing)")
            seen.add(tool.name)
            tools.append(tool)
    return tools


_profile_dispatch: dict[str, tuple[type, Any]] | None = None


def profile_dispatch_table() -> dict[str, tuple[Any, Any]]:
    """Map tool name → (profile instance, bound method) for all registered profile tools.

    Profiles are stateless; one instance per class is created at discovery time and
    cached. Methods are bound so `self` handling stays with the profile code.
    """
    global _profile_dispatch
    if _profile_dispatch is None:
        table: dict[str, tuple[Any, Any]] = {}
        for profile_cls in get_profiles().values():
            instance = profile_cls()
            for name in dir(instance):
                if name.startswith("_"):
                    continue
                if derive_tool_schema(profile_cls, name) is not None:
                    table[name] = (instance, getattr(instance, name))
        _profile_dispatch = table
    return _profile_dispatch


async def invoke_profile_tool(profile: Any, method_name: str,
                              arguments: dict[str, Any]) -> CallToolResult:
    """Call a profile tool method with the MCP arguments.

    int-annotated parameters are parsed via utils.parse_int (int or "0x…"
    string). Unknown argument keys are ignored; missing optional params use
    signature defaults. Async methods (e.g. those awaiting emulator calls) are awaited.
    """
    from mgba_mcp.utils import parse_int

    method = getattr(profile, method_name)
    sig = inspect.signature(method)
    try:
        hints = get_type_hints(method)  # resolve PEP-563 string annotations
    except Exception:
        hints = {}
    kwargs: dict[str, Any] = {}
    for name, value in arguments.items():
        param = sig.parameters.get(name)
        if param is None or param.name == "self":
            continue
        ann = hints.get(name)
        is_int = isinstance(ann, type) and ann is int
        if not is_int and _is_union(ann):
            is_int = any(a is int for a in get_args(ann))
        if is_int:
            kwargs[name] = parse_int(value, name) if value is not None else None
        else:
            kwargs[name] = value
    result = method(**kwargs)
    if inspect.isawaitable(result):
        return await result
    return result
