"""The client namespace pin, resolved and enforced below transport-specific code.

**Naming.** This module predates the owner decision of 2026-11-15 that namespace is not tenancy.
What it enforces is the namespace a client is pinned to (``MENHIR_CLIENT_NAMESPACES``), not a
tenant: Menhir has no tenant model yet (parked; see ``menhir.domain.namespace``). "Tenant" below
means "the caller's pinned namespace".

The invariant this module exists to hold:

    No caller holding a valid credential may escape its configured namespace by changing
    `client_name`, choosing another namespace, omitting namespace, switching between the REST
    and MCP surfaces, or addressing another tenant's object by UUID.

Every previous fix in this cluster enforced that at ONE transport and left the others open --
CF-16 at resources, CF-30 at named REST routes, CF-33 at MCP tools, CF-221 at the internal
backend dispatch. Each was correct. Each exempted whatever came next, because the boundary was
being drawn per-entry-point rather than under all of them.

This module lives in `core` precisely so it sits BELOW both transports. `core` does not import
from `mcp` or `api`, so a guard placed here cannot be bypassed by choosing a different surface:
REST handlers, the internal backend dispatch, and MCP tools all funnel into the same backend
methods, and the check runs there.

**Two guards: one for reads, one for writes.** `foreign_object_refusal` asks whether the caller
may SEE an object, and is what the next two paragraphs describe. `foreign_object_write_refusal`
asks whether the caller may CHANGE it: one unscoped lookup, and the stored namespace must be
exactly the caller's, so it also refuses shared default-silo objects (#941). Artifact and todo
reads widen to the shared silo, so the read guard admits every shared object; a write must not.

**Two lookups, and the second one is the point** (the read guard). Refusing whenever an object
is not found IN the caller's namespace would also refuse when it is not in the graph AT ALL --
and absent is not an ownership violation. `delete_memory` proves it has to work that way:
`graph_already_absent` is how a merge leaves the node it absorbed, whose stored content must
still be erasable. So absent-everywhere proceeds, and only an object that demonstrably belongs
to another silo is refused.

**What this does not claim.** `group_id` remains the load-bearing isolation boundary at the
engine layer; this is defense-in-depth at the service boundary, the same standing as the
`namespace` node property it reads. It is also two round trips, leaving a narrow window where an
object's namespace could change between them (the read guard; the write guard has one lookup).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Awaitable, Callable

from menhir.config import MemorySettings
from menhir.domain.namespace import DEFAULT_NAMESPACE, normalize_namespace

from .request_context import get_request_session


def _active_namespace_pin_for(client_name: str | None, settings: MemorySettings) -> str | None:
    """Resolve the active configured pin, keeping absence outside the namespace value.

    This is a policy lookup, not request-input or storage normalization. An empty
    setting remains inactive under the existing config contract. The literal
    default pin and named pins are returned unchanged.
    """
    key = (client_name or "").strip().lower()
    if not key:
        return None
    configured = (settings.client_namespaces or {}).get(key)
    return None if configured == "" else configured


def pinned_namespace_for(client_name: str | None, settings: MemorySettings) -> str:
    """Return the client's pin, or the legacy empty-string marker when unpinned.

    This also serves callers without a request session, such as the Claude Code
    hooks acting for the client named by MENHIR_CLIENT_NAME.
    """
    pin = _active_namespace_pin_for(client_name, settings)
    return "" if pin is None else pin


def pinned_namespace(settings: MemorySettings | None = None) -> str:
    """The namespace this caller is pinned to, or "" when it is not pinned.

    Pinning is server-side config (`MENHIR_CLIENT_NAMESPACES`) keyed on the caller's client name.
    It exists because a caller cannot always be trusted to scope its own writes -- a game-chat
    bot driven by a small model will not reliably pass the right namespace argument.

    `pinned_namespace_for` is the single lookup; this resolves the caller from the request session
    and `mcp.service_access.get_pinned_namespace` delegates here. Two copies of "which silo is this
    caller in" would agree until someone edited one of them.
    """
    session = get_request_session()
    if session is None:
        return ""
    client_name = (getattr(session, "client_name", "") or "").strip()
    if not client_name:
        return ""
    return pinned_namespace_for(client_name, settings or MemorySettings.from_env())


async def foreign_object_refusal(
    *,
    uuid: str,
    namespace: str,
    lookup: Callable[..., Awaitable[Any]],
    label: str,
) -> str | None:
    """Return a refusal message when *uuid* belongs to another silo, else ``None``.

    ``None`` means proceed -- the caller is unscoped (isolation is opt-in), the object is
    theirs, or it does not exist anywhere.

    Args:
        uuid: The object identifier the caller named.
        namespace: The caller's silo. Empty means no scoping was requested.
        lookup: ``await lookup(uuid, namespace=...)`` -> object or None.
        label: What to call the object in the refusal, e.g. "memory", "artifact".
    """
    ns = (namespace or "").strip()
    if not ns:
        return None
    if await lookup(uuid, namespace=ns) is not None:
        return None
    if await lookup(uuid) is None:
        # Absent everywhere. Not an ownership violation -- see the module docstring.
        return None
    return f"Refused: {label} {uuid} exists but is outside namespace {ns}."


async def foreign_object_write_refusal(
    *,
    uuid: str,
    namespace: str,
    lookup: Callable[..., Awaitable[Any]],
    label: str,
) -> str | None:
    """The MUTATION form of :func:`foreign_object_refusal`: the object must be exactly the caller's.

    `foreign_object_refusal` asks "may this caller see it", and for families whose reads widen to
    the shared default silo (artifacts and todos: ``lookup(uuid, namespace=ns)`` matches ``ns``
    OR ``default``) the answer includes every shared object. That is right for a read and wrong
    for a write: a client pinned to ``a`` that supersedes a shared artifact moves its status for
    every client (#941). The repositories already state the write rule, in artifact
    ``transition_status`` and todo ``close_stale_todos``: scoped exactly, not
    requested-plus-default.

    So this does one UNSCOPED lookup and compares the stored namespace itself, rather than trusting
    a scoped lookup whose widening it cannot see. One round trip removes the gap between
    `foreign_object_refusal`'s two lookups, but not the gap between this check and the write it
    guards: the artifact writes do not re-check the namespace in their own query, so a namespace
    change between the two is not caught (``transition_status`` does match it in the query).

    The lookup should return the object's ``namespace``. A missing, NULL or blank value reads as
    the default silo, through ``normalize_namespace``: ``''`` is a spelling of the default silo
    (``namespace_spellings``), and todo readers already treat an absent property as default. So
    such an object is refused for every caller scoped elsewhere, and is the own object of a
    caller scoped to ``default``, never admitted to anyone else. The scoped reads and
    ``transition_status`` compare the raw value instead, so they miss such a row; that only
    matters for rows no current writer makes (artifact and todo writes stamp
    ``normalize_namespace``'s value, and the 2026-08 migration rewrote NULL to ``default``).

    A shared object's refusal uses the same ``outside_namespace`` code as another silo's: for a
    write, both mean "not yours to change". Its message names the shared namespace, so a caller
    can tell the two apart.

    **Where the lookup is not unscoped.** In remote mode `BackendClient.get_artifact` goes through
    `/api/internal/backend`, which forces a pinned caller's namespace onto it, so the lookup comes
    back as the widened read. A shared object is still found and refused; another silo's object
    reads as absent and passes this guard. It does not reach the write: the same route refuses a
    pinned caller every operation without a ``namespace`` parameter, which includes each write
    this guard protects, and the backend methods behind those writes check again with a lookup
    that no route re-pins (``require_own_object(exact=True)``).

    ``None`` means proceed: the caller is unscoped, the object is exactly theirs, or it does not
    exist anywhere (absent is not an ownership violation, as above).
    """
    ns = (namespace or "").strip()
    if not ns:
        return None
    found = await lookup(uuid)
    if found is None:
        return None
    stored = (
        found.get("namespace") if isinstance(found, Mapping)
        else getattr(found, "namespace", None)
    )
    mine = normalize_namespace(ns)
    owner = normalize_namespace(stored)
    if owner == mine:
        return None
    if owner == DEFAULT_NAMESPACE:
        return (
            f"Refused: {label} {uuid} is in the shared default namespace, and a caller scoped "
            f"to namespace {mine} cannot change it. Nothing was changed. {_UNSCOPED_NEXT_STEP}"
        )
    # The owner is deliberately not named: a pinned client must not learn another silo's name
    # by probing uuids, and the read guard's refusal never named it either.
    return (
        f"Refused: {label} {uuid} exists but is outside namespace {mine}. Nothing was changed. "
        "Change it from a client in the namespace that owns it, or ask an operator."
    )


#: The next step for a write refused only because the caller is scoped (docs/usability Must).
_UNSCOPED_NEXT_STEP = (
    "To change it, call without a namespace from a client that is not pinned to one, or ask an "
    "operator."
)


def read_only_for_scope(stored_namespace: object, scope: str | None) -> bool:
    """Whether a caller scoped to *scope* can see this object but not change it (#941).

    True only for a scoped caller and an object stored in another namespace: in a scoped read
    that is a shared default-silo object, which :func:`foreign_object_write_refusal` refuses to
    change. Listings use it to mark such rows, so an agent is not offered a write it will be
    refused. The same normalization as that guard, so the two cannot disagree.
    """
    target = (scope or "").strip()
    if not target:
        return False
    return normalize_namespace(stored_namespace) != normalize_namespace(target)


#: The mark a listing puts on a row :func:`read_only_for_scope` is true for.
SHARED_READ_ONLY_MARK = "[shared: read-only here]"


async def require_own_object(
    *,
    uuid: str,
    lookup: Callable[..., Awaitable[Any]],
    label: str = "object",
    settings: MemorySettings | None = None,
    exact: bool = False,
) -> None:
    """Raise ``PermissionError`` when the PINNED caller named another silo's object.

    The backend-boundary form of the guard, and the difference from the MCP-tool form is where
    the namespace comes from. A tool takes it as an argument, because the pin is injected into
    that argument. A backend method has no such argument and must not grow one for this: it is
    reached from REST handlers and the internal dispatch as well, and any parameter they forget
    to pass becomes the next bypass. So the pin is resolved from the request context here,
    where no caller can decline to supply it.

    An unpinned deployment resolves to "" and this returns immediately, so behaviour is
    unchanged for anyone not using per-client namespaces.

    ``exact`` selects :func:`foreign_object_write_refusal`, the rule for a write: the object must
    be in the pinned namespace itself, not the shared default silo the family's reads widen to
    (#941). Artifact and todo writes use it.
    """
    ns = pinned_namespace(settings)
    if not ns:
        return
    guard = foreign_object_write_refusal if exact else foreign_object_refusal
    refusal = await guard(
        uuid=uuid, namespace=ns, lookup=lookup, label=label
    )
    if refusal:
        raise PermissionError(refusal)


#: Operations whose `namespace` is the TARGET of a whole-silo mutation, with the verb each uses
#: in its refusal. Every surface that injects the pin -- the MCP tool contract and the internal
#: backend dispatch -- must refuse a foreign value for these instead of forcing the pin onto it
#: (#1380, #1642). The backend methods refuse too, but only the caller's ORIGINAL value can be
#: checked, and a surface that rewrites it first hands the backend the caller's own silo.
NAMESPACE_TARGET_OPERATIONS: dict[str, str] = {
    "delete_namespace": "delete",
    "reset_namespace": "reset",
    "promote_namespace_scope": "promote",
}


def namespace_target_refusal(requested: str | None, *, pin: str, action: str) -> str | None:
    """The refusal for a pinned caller that named another namespace as a mutation target.

    Returns None when the target is allowed: unpinned, unnamed, or the caller's own silo. Takes
    the pin as an argument so each surface can resolve it the way the rest of that surface does.
    """
    target = (requested or "").strip()
    if pin and target and target != pin:
        return (
            f"Refused: this client is pinned to namespace {pin!r} and cannot {action} "
            f"namespace {target!r}."
        )
    return None


def require_namespace_target(requested: str | None, *, action: str,
                             settings: MemorySettings | None = None) -> str:
    """Refuse a pinned caller that named a namespace other than its own, and return the target.

    **Why refuse here when the pin FORCES everywhere else.** Forcing is right when the namespace
    is a FILTER: the caller asked to read something, and narrowing what it sees to its own silo
    gives it a correct answer to a smaller question. It is wrong when the namespace is the
    TARGET of a mutation. Silently rewriting `reset namespace=B` into `reset namespace=A`
    destroys the caller's own data while it believes it acted on someone else's -- turning an
    attempted cross-tenant action into a successful self-inflicted one.

    So: filters force, targets refuse. `action` names the operation in the error, because the
    caller needs to know which of its requests was rejected.

    An unpinned caller gets its requested namespace back unchanged.
    """
    target = (requested or "").strip()
    pin = pinned_namespace(settings)
    refusal = namespace_target_refusal(target, pin=pin, action=action)
    if refusal:
        raise PermissionError(refusal)
    # A pinned caller that named nothing gets its own silo rather than a server-wide default.
    return target or pin


def resolve_namespace_filter(requested: str | None,
                             settings: MemorySettings | None = None) -> str | None:
    """The FILTER counterpart: the pin wins, silently, and an unpinned caller is untouched.

    Mirrors `api.routes_support._resolve_namespace` and `BaseTool._apply_pinned_namespace` so the
    three surfaces cannot disagree about what a pinned caller's read means.
    """
    pin = pinned_namespace(settings)
    if pin:
        return pin
    value = (requested or "").strip()
    return value or None
