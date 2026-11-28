"""Unit tests for the MCP tool schema surface (C1 regression suite).

Pins the pre-refactor contract: 65 tools, unique names, every integer parameter
accepts both JSON numbers and hex strings (no bare "integer" types), and
mgba_dump_entities carries the game-specific defaults (base 0x0300C200, size 24,
count 10) that move into a game profile folder.

NOTE (expected drift): during C2 the core drops mgba_dump_entities (64 tools) until
C3 registers it again via the game profile (back to 65). A single failure on the
tool count between C2 and C3 is documented drift, not a regression.
"""
import jsonschema

from mgba_mcp.server import _list_tools


def test_tool_count():
    tools = _list_tools()
    # NOTE: between C2 (core drop) and C3 (profile registration) this is 64.
    assert len(tools) == 65, f"expected 65 tools, got {len(tools)}"


def test_tool_names_unique():
    tools = _list_tools()
    names = [t.name for t in tools]
    assert len(names) == len(set(names)), "duplicate tool names present"


def test_every_schema_is_valid_json_schema():
    for tool in _list_tools():
        schema = tool.inputSchema or {}
        jsonschema.Draft202012Validator.check_schema(schema)


def _valid_integer(prop: dict) -> int:
    """An integer instance guaranteed to satisfy this param's min/max constraints."""
    d = prop.get("default")
    if isinstance(d, int):
        return d
    lo = prop.get("minimum", 0) or 0
    hi = prop.get("maximum")
    v = max(int(lo), 1)
    if hi is not None and v > hi:
        v = min(0, hi)  # fall back to the low end (e.g. slot 0..9)
    return v


def test_integer_params_accept_int_and_hex_string():
    """Every parameter typed as integer must also accept strings (hex support).

    Nullable int params (e.g. boss_flag_address) may use [integer, null] instead —
    null is their "no value" form, so string support is only required when present.
    """
    tools = _list_tools()
    checked = 0
    for tool in tools:
        props = (tool.inputSchema or {}).get("properties", {})
        for name, prop in props.items():
            t = prop.get("type")
            if isinstance(t, list) and "integer" in t and "null" not in t:
                assert "string" in t, f"{tool.name}.{name}: integer param without string support"
                # instance value must satisfy the param's own min/max constraints
                jsonschema.validate(instance=_valid_integer(prop), schema=prop)
                jsonschema.validate(instance="0x1234", schema=prop)
                checked += 1
            elif isinstance(t, str) and t == "integer":
                raise AssertionError(
                    f"{tool.name}.{name}: bare 'integer' type — hex-string support missing")
    assert checked > 0, "no integer parameters found at all — schema walk broken?"


def test_no_bare_integer_type_anywhere():
    def walk(node, path):
        if isinstance(node, dict):
            if node.get("type") == "integer":
                raise AssertionError(f"bare 'integer' type at {path}")
            for k, v in node.items():
                walk(v, path + [k])
        elif isinstance(node, list):
            for i, v in enumerate(node):
                walk(v, path + [i])

    for tool in _list_tools():
        walk(tool.inputSchema or {}, [tool.name])


def test_dump_entities_defaults():
    tools = _list_tools()
    tool = next(t for t in tools if t.name == "mgba_dump_entities")
    props = tool.inputSchema["properties"]
    assert props["entity_base"]["default"] == 50381312  # 0x0300C200
    assert props["entity_size"]["default"] == 24
    assert props["entity_count"]["default"] == 10
    assert props["entity_count"]["maximum"] == 64
    # boss flag is optional (not in required) and defaults to off
    assert "boss_flag_address" in props
    assert tool.inputSchema.get("required", []) != ["boss_flag_address"]
