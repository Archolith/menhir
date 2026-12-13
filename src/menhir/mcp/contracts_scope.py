"""Tool-scope declaration and request-scope checks.

Part of menhir.mcp.contracts; re-exported by that facade.
"""

from __future__ import annotations

import inspect
from collections.abc import Mapping
from typing import Any
from menhir.core.request_context import get_request_tool_allowlist
from menhir.mcp.service_access import (
    get_client_tool_allowlist, get_pinned_namespace, get_request_tier, request_uses_query_auth,
)
from menhir.mcp.contracts_core import ToolScope, _tier_allows

def _declares_object_key(params: "Mapping[str, inspect.Parameter]") -> bool:
    """Whether an endpoint is actually addressed by an object identifier.

    OBJECT means "the pin cannot be injected as an argument because the caller names a specific
    object". A tool declaring OBJECT while naming no object is not making that claim -- it is
    the third row of CF-33's census, where genuinely-global tools and tenant-scoped tools that
    simply never got a `namespace` argument look identical from outside. Nine tools sat there,
    and CF-216, CF-217 and the four conflict tools all came out of it.

    The original check caught NAMESPACED-without-`namespace` and GLOBAL-with-`namespace` but not
    this, so the one declaration that meant "unexamined" was the one that stayed silent.
    """
    return any(
        "uuid" in name or name == "id" or name.endswith("_id")
        for name in params
        if name != "self"
    )


def assert_tool_scopes_declared(tool_classes: "list[type] | tuple[type, ...]") -> None:
    """Refuse to start when any tool has not declared its tenancy scope (CF-33).

    This is the load-bearing half of the ToolScope work. The enum alone documents; this is what
    makes an omission impossible to ship. Every finding in this cluster is an instance of one
    thing -- a tool was added and nobody decided how it relates to tenant data -- and that was
    invisible precisely because the consequence was silence.

    Also verifies the declaration matches the signature, because a wrong declaration is worse
    than none: a tool marked NAMESPACED whose endpoint has no `namespace` parameter would read
    as pinned in the audit list while the pin cannot actually reach it.

    Raises at import/registration time rather than logging, so a mistake stops a deploy instead
    of reaching production as a quiet gap.
    """

    undeclared: list[str] = []
    invalid: list[str] = []
    mismatched: list[str] = []

    for tool_cls in tool_classes:
        name = getattr(tool_cls, "name", tool_cls.__name__)
        scope = getattr(tool_cls, "scope", None)
        if scope is None:
            undeclared.append(name)
            continue
        if scope not in ToolScope.ALL:
            invalid.append(f"{name}={scope!r}")
            continue
        params = inspect.signature(tool_cls.endpoint).parameters
        declares_namespace = "namespace" in params
        if scope == ToolScope.NAMESPACED and not declares_namespace:
            mismatched.append(f"{name}: declared NAMESPACED but the endpoint takes no `namespace`")
        elif scope == ToolScope.GLOBAL and declares_namespace:
            mismatched.append(f"{name}: declared GLOBAL but the endpoint takes a `namespace`")
        elif scope == ToolScope.OBJECT and not _declares_object_key(params):
            mismatched.append(
                f"{name}: declared OBJECT but the endpoint takes no object identifier "
                "-- OBJECT means addressed by uuid, so a tool with neither a `namespace` nor "
                "an id is either tenant-scoped and missing its argument, or genuinely GLOBAL"
            )

    problems: list[str] = []
    if undeclared:
        problems.append(
            "tools with no `scope` declared: "
            + ", ".join(sorted(undeclared))
            + " -- set scope to one of "
            + ", ".join(sorted(ToolScope.ALL))
            + " (see ToolScope; NAMESPACED and OBJECT are tenant-scoped, GLOBAL is not)"
        )
    if invalid:
        problems.append("tools with an unrecognized `scope`: " + ", ".join(sorted(invalid)))
    if mismatched:
        problems.append("tools whose `scope` contradicts their signature: " + "; ".join(sorted(mismatched)))

    if problems:
        raise RuntimeError("MCP tool scope declarations are incomplete. " + " | ".join(problems))


def tool_allowed_for_request(tool: str) -> bool:
    """Whether the bound client policy (or, unbound, the env allowlist) permits ``tool``.

    A bound policy is authoritative, and an empty one denies everything. With no policy the
    MENHIR_CLIENT_TOOLS allowlist applies, and an empty one is unrestricted.
    """
    policy_allowlist = get_request_tool_allowlist()
    if policy_allowlist is not None:
        return tool in policy_allowlist
    allowlist = get_client_tool_allowlist()
    return (not allowlist) or tool in allowlist


def resource_listed_for_request(resource_type: Any) -> bool:
    """Whether a resource class should be advertised to the current caller.

    Mirrors the read gates in ``BaseJsonResource.execute`` so a listing never shows what a
    read would refuse. An empty tier applies no tier filter, matching ``tools/list``.
    """
    if request_uses_query_auth():
        return False  # every resource read refuses query auth
    governing = getattr(resource_type, "governing_tool", "")
    if not governing or not tool_allowed_for_request(governing):
        return False
    tier = get_request_tier()
    if tier and not _tier_allows(tier, getattr(resource_type, "required_tier", "readonly")):
        return False
    if getattr(resource_type, "refuse_when_pinned", False) and get_pinned_namespace():
        return False
    return True
