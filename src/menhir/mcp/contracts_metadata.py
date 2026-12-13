"""Tool metadata validation.

Part of menhir.mcp.contracts; re-exported by that facade.
"""

from __future__ import annotations

_TIER_OAUTH_SCOPES: dict[str, tuple[str, ...]] = {
    "readonly": ("menhir:read",),
    "agent": ("menhir:write",),
    "operator": ("menhir:admin",),
}


_SAFETY_HINT_FIELDS: tuple[str, ...] = ("read_only_hint", "destructive_hint", "open_world_hint")


def validate_tool_metadata(tool_classes: "list[type] | tuple[type, ...]") -> None:
    """Refuse to start when any tool has incomplete or incoherent ChatGPT metadata.

    Complements :func:`assert_tool_scopes_declared`: tenancy is checked there, the
    client-facing contract here. Every field below reaches the model choosing a tool
    (title, description, safety hints) or the connector's authorization layer
    (oauth_scopes), so an omission is a silent downgrade exactly like an undeclared
    scope was -- and gets the same treatment: a loud startup failure.

    Raises RuntimeError aggregating every problem across every tool rather than
    failing on the first one, so one bad tool does not hide the rest.
    """

    missing_fields: list[str] = []
    invalid_fields: list[str] = []
    scope_mismatches: list[str] = []

    for tool_cls in tool_classes:
        name = getattr(tool_cls, "name", tool_cls.__name__)

        for field in ("title", "description"):
            value = getattr(tool_cls, field, None)
            if not isinstance(value, str) or not value.strip():
                missing_fields.append(f"{name}.{field}")

        for field in _SAFETY_HINT_FIELDS:
            value = getattr(tool_cls, field, None)
            if not isinstance(value, bool):
                invalid_fields.append(f"{name}.{field}={value!r} (must be bool)")

        scopes = getattr(tool_cls, "oauth_scopes", None)
        if not isinstance(scopes, tuple) or not scopes or not all(isinstance(s, str) and s for s in scopes):
            invalid_fields.append(f"{name}.oauth_scopes={scopes!r} (must be a non-empty tuple of strings)")
            continue

        required_tier = getattr(tool_cls, "required_tier", None)
        expected_scopes = _TIER_OAUTH_SCOPES.get(required_tier)
        if expected_scopes is None:
            invalid_fields.append(
                f"{name}.required_tier={required_tier!r} (must be one of "
                f"{sorted(_TIER_OAUTH_SCOPES)})"
            )
        elif tuple(scopes) != expected_scopes:
            scope_mismatches.append(
                f"{name}: required_tier={required_tier!r} requires oauth_scopes="
                f"{list(expected_scopes)} but declares {list(scopes)}"
            )

    problems: list[str] = []
    if missing_fields:
        problems.append("tools missing required text metadata: " + ", ".join(sorted(set(missing_fields))))
    if invalid_fields:
        problems.append("tools with invalid metadata fields: " + "; ".join(sorted(invalid_fields)))
    if scope_mismatches:
        problems.append("tools whose oauth_scopes contradict their required_tier: " + "; ".join(scope_mismatches))

    if problems:
        raise RuntimeError("MCP tool metadata contract violated. " + " | ".join(problems))
