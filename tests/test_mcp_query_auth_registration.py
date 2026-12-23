"""The query-auth allowlist is derived from the registered tool classes, not an import.

``contracts_query_auth`` used to import ``menhir.mcp.tools`` inside
``_compute_query_auth_allowed_tools``, which closed an import cycle. The tool classes are now
pushed in by ``menhir.mcp.tools`` via ``register_query_auth_tools``; these tests pin both the
resulting allowlist and the registration semantics.
"""

from __future__ import annotations

from menhir.mcp import contracts_query_auth
from menhir.mcp.contracts import QUERY_AUTH_ALLOWED_TOOLS, _compute_query_auth_allowed_tools
from menhir.mcp.tools import ALL_TOOLS


def _readonly_tool_names(tools) -> set[str]:
    """The readonly predicate the allowlist is built from."""
    return {
        tool_cls.name
        for tool_cls in tools
        if hasattr(tool_cls, "name") and getattr(tool_cls, "required_tier", "agent") == "readonly"
    }


def test_query_auth_allowlist_matches_readonly_tools_plus_add_memory():
    """Importing menhir.mcp.tools registers ALL_TOOLS, so the allowlist is the real one."""
    expected = _readonly_tool_names(ALL_TOOLS) | {"add_memory"}

    assert set(QUERY_AUTH_ALLOWED_TOOLS) == expected
    assert _compute_query_auth_allowed_tools() == frozenset(expected)


def test_unregistered_state_allows_only_add_memory_and_is_not_cached(monkeypatch):
    """An allowlist computed before any registration must not freeze the process."""
    monkeypatch.setattr(contracts_query_auth, "_QUERY_AUTH_REGISTERED_TOOLS", ())
    monkeypatch.setattr(contracts_query_auth, "_QUERY_AUTH_ALLOWED_TOOLS_CACHE", None)

    assert _compute_query_auth_allowed_tools() == frozenset({"add_memory"})
    assert contracts_query_auth._QUERY_AUTH_ALLOWED_TOOLS_CACHE is None

    contracts_query_auth.register_query_auth_tools(ALL_TOOLS)

    expected = _readonly_tool_names(ALL_TOOLS) | {"add_memory"}
    assert _compute_query_auth_allowed_tools() == frozenset(expected)
    assert set(QUERY_AUTH_ALLOWED_TOOLS) == expected
