"""Explorer backend delegations, redaction, and access guards.

Part of menhir.explorer.app; re-exported by that facade.
"""

from __future__ import annotations

from typing import Any
from fastapi import Request
from menhir.config import MemorySettings
from menhir.config.settings import is_loopback_host
from menhir.explorer.feature_taxonomy import classify, parent_order
from menhir.privacy import redact_mapping, redact_rows
from menhir.infrastructure.graph_backend import GraphBackend, build_graph_backend, open_graph_store
from menhir.mcp.telemetry import telemetry_store
from menhir.explorer.explorer_app_core import FEATURE_WINDOWS

def _settings_from_env() -> MemorySettings:
    return MemorySettings.from_env()


def _repo_from_settings(settings: MemorySettings) -> Any:
    return open_graph_store(settings)


def _scope_badge(scope: str | None) -> str:
    return (scope or "unknown").lower()


def _node_kind(labels: list[str]) -> str:
    if "Episodic" in labels:
        return "episode"
    if "Entity" in labels:
        return "entity"
    return (labels[0] if labels else "node").lower()


def _graph_node_class(labels: list[str], scope: str | None) -> str:
    return f"{_node_kind(labels)} {_scope_badge(scope)}"


def _explorer_backend(repo: Any) -> Any:
    if isinstance(repo, GraphBackend):
        return repo.explorer()
    return build_graph_backend(repo).explorer()


def _recent_episodes(repo: Any, limit: int = 12) -> list[dict[str, Any]]:
    return _explorer_backend(repo).recent_episodes(limit=limit)


def _queued_episodes(repo: Any, limit: int = 12) -> list[dict[str, Any]]:
    return _explorer_backend(repo).queued_episodes(limit=limit)


def _failed_episodes(repo: Any, limit: int = 12) -> list[dict[str, Any]]:
    return _explorer_backend(repo).failed_episodes(limit=limit)


def _recovered_episodes(repo: Any, limit: int = 12) -> list[dict[str, Any]]:
    return _explorer_backend(repo).recovered_episodes(limit=limit)


def _successful_episodes(repo: Any, limit: int = 12) -> list[dict[str, Any]]:
    return _explorer_backend(repo).successful_episodes(limit=limit)


def _recent_sessions(repo: Any, limit: int = 12) -> list[dict[str, Any]]:
    return _explorer_backend(repo).recent_sessions(limit=limit)


def _flagged_nodes(repo: Any, limit: int = 12) -> list[dict[str, Any]]:
    return _explorer_backend(repo).flagged_nodes(limit=limit)


def _candidates(repo: Any, limit: int = 50) -> list[dict[str, Any]]:
    return _explorer_backend(repo).candidates(limit=limit)


def _search_entities(repo: Any, query: str, limit: int = 25) -> list[dict[str, Any]]:
    return _explorer_backend(repo).search_entities(query, limit=limit)


def _node_detail(repo: Any, uuid: str) -> dict[str, Any] | None:
    return _explorer_backend(repo).node_detail(uuid)


def _session_detail(repo: Any, session_id: str) -> dict[str, Any] | None:
    return _explorer_backend(repo).session_detail(session_id)


def _graph_elements(repo: Any, uuid: str, depth: int) -> dict[str, list[dict[str, Any]]]:
    return _explorer_backend(repo).graph_elements(uuid, depth)


def _session_graph_elements(
    repo: Any,
    session_id: str,
) -> dict[str, list[dict[str, Any]]]:
    return _explorer_backend(repo).session_graph_elements(session_id)


def _feature_report(window: str) -> dict[str, Any]:
    """Assemble the feature usage/effectiveness report for a time window.

    Returns per-function rows (each tagged with its parent) plus per-parent
    rollups so the template can group by parent and sort by either dimension.
    """
    since_hours = FEATURE_WINDOWS.get(window, None)
    rows = telemetry_store.fetch_feature_stats(since_hours=since_hours)
    usefulness = telemetry_store.fetch_usefulness_stats(since_hours=since_hours)

    functions: list[dict[str, Any]] = []
    for row in rows:
        parent = classify(row["operation"], row["kind"])
        use = usefulness.get(row["operation"], {})
        functions.append(
            {
                **row,
                "parent": parent,
                "receipts": use.get("receipts", 0),
                "rated": use.get("rated", 0),
                "scored": use.get("scored", 0),
                "rated_pct": use.get("rated_pct", 0.0),
                "avg_score": use.get("avg_score"),
            }
        )

    # Roll up by parent. Latency percentiles do not aggregate cleanly across
    # operations, so the parent card reports a call-weighted typical p50 only.
    order = list(parent_order())
    buckets: dict[str, list[dict[str, Any]]] = {}
    for fn in functions:
        buckets.setdefault(fn["parent"], []).append(fn)

    parents: list[dict[str, Any]] = []
    for name in order:
        members = buckets.get(name)
        if not members:
            continue
        calls = sum(f["total_calls"] for f in members)
        successes = sum(f["successes"] for f in members)
        weighted_p50 = [
            f["p50_ms"] * f["total_calls"] for f in members if f["p50_ms"] is not None
        ]
        p50_calls = sum(f["total_calls"] for f in members if f["p50_ms"] is not None)
        receipts = sum(f["receipts"] for f in members)
        rated = sum(f["rated"] for f in members)
        scored = sum(f["scored"] for f in members)
        score_weight = sum(
            f["avg_score"] * f["scored"] for f in members if f["avg_score"] is not None
        )
        parents.append(
            {
                "name": name,
                "function_count": len(members),
                "total_calls": calls,
                "calls_per_day": round(sum(f["calls_per_day"] for f in members), 2),
                "errors": sum(f["errors"] for f in members),
                "success_rate_pct": round(successes / calls * 100, 1) if calls else 0.0,
                "typical_p50_ms": round(sum(weighted_p50) / p50_calls) if p50_calls else None,
                "receipts": receipts,
                "rated": rated,
                "rated_pct": round(rated / receipts * 100, 1) if receipts else 0.0,
                "avg_score": round(score_weight / scored, 2) if scored else None,
            }
        )

    total_calls = sum(f["total_calls"] for f in functions)
    return {
        "window": window,
        "windows": list(FEATURE_WINDOWS.keys()),
        "parents": parents,
        "functions": functions,
        "total_calls": total_calls,
        "total_functions": len(functions),
    }


def _reveal(request: Request) -> bool:
    """Resolve whether memory content should be shown (True) or redacted (False).

    Baseline comes from ``settings.privacy_redact`` (redact when True). A per-browser
    ``menhir_reveal`` cookie can override: ``"1"`` reveals but ONLY on a loopback bind
    (privacy must not be defeatable by a cookie on a remote bind); ``"0"`` forces redaction.
    """
    settings = getattr(request.app.state, "settings", None)
    base_redact = bool(getattr(settings, "privacy_redact", False))
    reveal = not base_redact
    cookie = request.cookies.get("menhir_reveal")
    loopback = is_loopback_host(getattr(settings, "api_host", "127.0.0.1"))
    if cookie == "1" and loopback:
        reveal = True
    elif cookie == "0":
        reveal = False
    return reveal


def _redact_detail(detail: dict[str, Any] | None, *, reveal: bool) -> dict[str, Any] | None:
    """Redact a node-detail mapping, including nested neighbor/episode names."""
    if reveal or not detail:
        return detail
    out = redact_mapping(detail, reveal=False)
    if isinstance(out.get("neighbors"), list):
        out["neighbors"] = redact_rows(out["neighbors"], reveal=False)
    if isinstance(out.get("episodes"), list):
        out["episodes"] = redact_rows(out["episodes"], reveal=False)
    return out


def _redact_session(session: dict[str, Any] | None, *, reveal: bool) -> dict[str, Any] | None:
    """Redact a session-detail mapping's node names."""
    if reveal or not session:
        return session
    out = dict(session)
    if isinstance(out.get("nodes"), list):
        out["nodes"] = redact_rows(out["nodes"], reveal=False)
    return out


def _redact_graph_elements(
    elements: dict[str, list[dict[str, Any]]], *, reveal: bool
) -> dict[str, list[dict[str, Any]]]:
    """Mask node display labels in a cytoscape elements payload.

    Node ``data.label`` is the memory name (redacted). Edge ``data.label`` is the
    relationship type (structural) and is preserved so the graph stays readable.
    """
    if reveal:
        return elements
    from menhir.privacy import MASK

    for node in elements.get("nodes", []):
        data = node.get("data")
        if isinstance(data, dict) and isinstance(data.get("label"), str) and data["label"].strip():
            data["label"] = MASK
    return elements


def _runtime_recall_service(request: Request) -> object | None:
    """Return the canonical runtime RecallService, never a dashboard-owned copy."""
    direct = getattr(request.app.state, "recall_service", None)
    if direct is not None:
        return direct
    runtime_ctx = getattr(request.app.state, "runtime_ctx", None)
    built = getattr(runtime_ctx, "built", None)
    return getattr(built, "recall_service", None)


def _runtime_llm(request: Request) -> object | None:
    direct = getattr(request.app.state, "llm", None)
    if direct is not None:
        return direct
    runtime_ctx = getattr(request.app.state, "runtime_ctx", None)
    built = getattr(runtime_ctx, "built", None)
    return getattr(built, "llm", None)


def _recall_lab_store(request: Request) -> object:
    return getattr(request.app.state, "recall_lab_store", None) or telemetry_store


def _extraction_lab_store(request: Request) -> object:
    return getattr(request.app.state, "extraction_lab_store", None) or telemetry_store


def _require_explorer_readonly() -> None:
    """Router-level floor for every explorer route.

    The explorer mounts into the SAME FastAPI app as the API and sits behind the same bearer
    middleware, so a caller needed a valid token -- but tier was never consulted, so any
    authenticated token reached all 36 routes regardless of its rank. Reuses the API's own
    `_require_tier` so the two surfaces cannot drift apart in how they rank tiers or shape the
    403.
    """
    from menhir.api.route_tools import refuse_pinned_client, refuse_restricted_client
    from menhir.api.routes_support import _require_tier

    _require_tier("readonly")
    # Explorer routes map to no single tool, so a client with a tool allowlist is refused
    # the whole explorer (fail closed, as for unmapped /api routes).
    refuse_restricted_client("explorer")
    # Explorer reads take no namespace, so a pinned client is refused rather than scoped (#1562).
    # A direct loopback request has no bound session (auth_dispatch), so no pin applies to it.
    refuse_pinned_client("explorer")


def _require_explorer_agent() -> None:
    """Floor for explorer routes that MUTATE or spend real resources.

    Applied in the route body rather than as a second router dependency, because it applies to
    six routes rather than to the router. Read the individual routes for why each one is here.
    """
    from menhir.api.routes_support import _require_tier

    _require_tier("agent")


def _request_graph_backend(request: Request) -> Any:
    return getattr(request.app.state, "graph_backend", None)
