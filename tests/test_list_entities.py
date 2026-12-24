"""Offline tests for the entity listing read API (E2d part 2).

The fake adapter exposes ONLY ``list_profile_entities``; any other attribute access
raises, so a write or an access touch would fail the test. Every test names the rule
it guards and fails if that rule is removed.
"""

from __future__ import annotations

import json

import pytest

from menhir.services import entity_profile_service as svc
from menhir.services.entity_profile_service import run_list_entities

NS = "ns"
D1 = "2026-01-01T00:00:00+00:00"
D2 = "2026-01-02T00:00:00+00:00"
SECRET = "AKIA" + "IOSFODNN7EXAMPLE"


def row(uuid, name, *, kind="person", is_self=False, mention_count=0, last_seen=None):
    return {
        "uuid": uuid, "name": name, "entity_kind": kind, "is_self": is_self,
        "mention_count": mention_count, "last_seen": last_seen,
    }


class FakeAdapter:
    """Only ``list_profile_entities`` exists; everything else raises.

    ``list_profile_entities`` orders by the same sort key the real query returns
    (``toLower(coalesce(name, ''))`` then uuid) and keysets on the anchor's uuid, exactly as the
    Cypher does. A vanished anchor makes the read raise ``ListCursorExpired`` (the real adapter
    raises it from its anchor query); there is no separate existence read. Both engines share this
    one ordering, so the service sees identical behavior offline and live.
    """

    def __init__(self, rows):
        self.rows = list(rows)
        self.calls: list[dict] = []

    def __getattr__(self, name):
        raise AssertionError(f"entity list touched {name}")

    @staticmethod
    def _sort_key(row):
        return (str(row["name"]).lower(), str(row["uuid"]))

    def list_profile_entities(self, *, namespace, kind, limit, after):
        from menhir.infrastructure.memory_queries_provenance import ListCursorExpired

        self.calls.append({"namespace": namespace, "kind": kind, "limit": limit, "after": after})
        rows = sorted(self.rows, key=self._sort_key)
        if kind is not None:
            rows = [r for r in rows if r["entity_kind"] == kind]
        if after is not None:
            anchor = next((r for r in rows if str(r["uuid"]) == after), None)
            if anchor is None:
                raise ListCursorExpired()
            anchor_key = self._sort_key(anchor)
            rows = [r for r in rows if self._sort_key(r) > anchor_key]
        return [json.loads(json.dumps(r)) for r in rows[:limit]]


async def listing(adapter, **kw):
    return await run_list_entities(adapter, namespace=NS, **kw)


# ---------------------------------------------------------------- paging

async def test_paging_returns_every_row_once():
    rows = [row(f"e{i}", f"Name {i:02d}") for i in range(5)]
    adapter = FakeAdapter(rows)
    seen: list[str] = []
    cursor = None
    pages = 0
    while True:
        page = await listing(adapter, limit=2, cursor=cursor)
        seen += [e["uuid"] for e in page["entities"]]
        pages += 1
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert seen == ["e0", "e1", "e2", "e3", "e4"]
    assert pages == 3


async def test_next_cursor_is_none_on_the_last_page():
    adapter = FakeAdapter([row("e0", "a"), row("e1", "b")])
    page = await listing(adapter, limit=2)
    assert page["next_cursor"] is None
    assert len(page["entities"]) == 2


async def test_next_cursor_present_when_more_remain():
    adapter = FakeAdapter([row("e0", "a"), row("e1", "b"), row("e2", "c")])
    page = await listing(adapter, limit=2)
    assert page["next_cursor"] is not None
    assert [e["uuid"] for e in page["entities"]] == ["e0", "e1"]
    # The read fetched limit + 1 to detect the extra row.
    assert adapter.calls[0]["limit"] == 3


async def test_cursor_round_trips_through_the_service():
    adapter = FakeAdapter([row("e0", "a"), row("e1", "b"), row("e2", "c")])
    first = await listing(adapter, limit=2)
    second = await listing(adapter, limit=2, cursor=first["next_cursor"])
    assert [e["uuid"] for e in second["entities"]] == ["e2"]
    # The cursor carries only the last row's uuid, never its name; it is not a raw offset.
    assert adapter.calls[1]["after"] == "e1"


def _decode(token: str) -> dict:
    import base64

    return json.loads(base64.urlsafe_b64decode(token.encode("ascii")).decode("utf-8"))


async def test_cursor_token_carries_only_the_uuid_and_never_the_name():
    """The cursor must be opaque and name-free: names are scrubbed text, and base64 is not a scrub."""
    adapter = FakeAdapter([row("e0", "a"), row("e1", "b"), row("e2", "c")])
    page = await listing(adapter, limit=2)
    payload = _decode(page["next_cursor"])
    assert set(payload) == {"u"}
    assert payload["u"] == "e1"
    assert "b" not in json.dumps(payload)


async def test_a_cursor_whose_anchor_was_deleted_is_an_expired_error():
    """The anchor uuid no longer exists: the read raises the adapter's expired-cursor error."""
    from menhir.infrastructure.memory_queries_provenance import ListCursorExpired

    adapter = FakeAdapter([row("e0", "a"), row("e1", "b"), row("e2", "c")])
    first = await listing(adapter, limit=2)
    adapter.rows = [r for r in adapter.rows if r["uuid"] != "e1"]
    with pytest.raises(ListCursorExpired, match="cursor expired"):
        await listing(adapter, limit=2, cursor=first["next_cursor"])


async def test_an_empty_page_with_a_live_anchor_is_a_normal_end():
    """The anchor still exists but is the last row: the page is empty without an error."""
    adapter = FakeAdapter([row("e0", "a"), row("e1", "b")])
    # A cursor whose anchor is the last row (as the service would mint for the final page).
    token = svc._encode_list_cursor("e1")
    page = await listing(adapter, limit=1, cursor=token)
    assert page["entities"] == [] and page["next_cursor"] is None


@pytest.mark.parametrize(
    "names",
    [
        ["Zoe", "zoe"],
        ["Ölaf", "Ångström", "Zoe", "zoe"],
        ["Ångström", "ölaf", "Ölaf"],
    ],
)
async def test_paging_over_case_only_and_non_ascii_names_returns_every_row_once(names):
    """Case-only and non-ASCII names must page by the same sort key the query uses, once each."""
    rows = [row(f"e{i}", name) for i, name in enumerate(names)]
    adapter = FakeAdapter(rows)
    seen: list[str] = []
    cursor = None
    while True:
        page = await listing(adapter, limit=1, cursor=cursor)
        seen += [e["uuid"] for e in page["entities"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert sorted(seen) == sorted(r["uuid"] for r in rows)
    assert len(seen) == len(set(seen)) == len(rows)


# ---------------------------------------------------------------- validation

@pytest.mark.parametrize("limit", [0, 201, -1, 1000])
async def test_bad_limit_is_a_value_error(limit):
    with pytest.raises(ValueError, match="limit"):
        await listing(FakeAdapter([]), limit=limit)


async def test_bad_kind_is_a_value_error():
    with pytest.raises(ValueError, match="kind"):
        await listing(FakeAdapter([]), kind="wizard")


@pytest.mark.parametrize("kind", ["Person", "Organization", "Place"])
async def test_known_kinds_are_accepted(kind):
    adapter = FakeAdapter([row("e0", "a", kind=kind)])
    page = await listing(adapter, kind=kind)
    assert adapter.calls[0]["kind"] == kind
    assert page["entities"][0]["entity_kind"] == kind


@pytest.mark.parametrize("cursor", ["not-base64!!", "", "YWJj"])
async def test_bad_cursor_is_a_value_error(cursor):
    with pytest.raises(ValueError, match="cursor"):
        await listing(FakeAdapter([]), cursor=cursor)


async def test_a_cursor_with_the_wrong_keys_is_rejected():
    import base64

    token = base64.urlsafe_b64encode(json.dumps({"x": "y"}).encode()).decode()
    with pytest.raises(ValueError, match="cursor"):
        await listing(FakeAdapter([]), cursor=token)


# ---------------------------------------------------------------- scrub

async def test_names_are_scrubbed():
    adapter = FakeAdapter([row("e0", f"leaked {SECRET} key")])
    page = await listing(adapter)
    assert SECRET not in json.dumps(page)
    assert "leaked" in page["entities"][0]["name"]


# ---------------------------------------------------------------- fake isolation

async def test_fake_adapter_raises_on_any_other_method():
    adapter = FakeAdapter([])
    with pytest.raises(AssertionError, match="touched"):
        adapter.fetch_profile_facts(node_uuids=["x"], namespace=NS, limit=1)


# ---------------------------------------------------------------- REST route

LIST_RESULT = {
    "entities": [
        {"uuid": "ent-1", "name": "Rachel", "entity_kind": "person", "is_self": False,
         "mention_count": 3, "last_seen": D2},
    ],
    "next_cursor": "opaque-token",
}


class _ListBackend:
    def __init__(self, result=None, error=None):
        self._result = result
        self._error = error
        self.calls: list[dict] = []

    async def list_entities(self, **kwargs):
        self.calls.append(kwargs)
        if self._error is not None:
            raise self._error
        return self._result


def _list_app(backend, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from menhir.api import routes_recall
    from menhir.api.routes import router

    app = FastAPI()
    app.include_router(router)
    monkeypatch.setattr(routes_recall, "_get_backend", lambda _request: backend)
    return TestClient(app)


def test_rest_list_happy_path_returns_entities_json(monkeypatch):
    backend = _ListBackend(result=LIST_RESULT)
    resp = _list_app(backend, monkeypatch).post(
        "/api/entities/list", json={"namespace": "ns"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["entities"][0]["uuid"] == "ent-1"
    assert body["entities"][0]["mention_count"] == 3
    assert body["next_cursor"] == "opaque-token"
    assert backend.calls[0]["limit"] == 50 and backend.calls[0]["kind"] is None


def test_rest_list_bad_limit_is_a_client_error(monkeypatch):
    backend = _ListBackend(result=LIST_RESULT)
    resp = _list_app(backend, monkeypatch).post(
        "/api/entities/list", json={"limit": 0})
    # Rejected by the request model before the backend is reached.
    assert resp.status_code == 422 and not backend.calls


def test_rest_list_value_error_is_a_client_error(monkeypatch):
    backend = _ListBackend(error=ValueError("kind must be one of ..."))
    resp = _list_app(backend, monkeypatch).post(
        "/api/entities/list", json={"kind": "wizard"})
    assert resp.status_code == 422 and "kind must be" in resp.json()["detail"]


def test_rest_list_namespace_pin_overrides_caller_namespace(monkeypatch):
    backend = _ListBackend(result=LIST_RESULT)
    monkeypatch.setattr(
        "menhir.api.routes_support_core.get_pinned_namespace", lambda _settings=None: "pinned-ns")
    resp = _list_app(backend, monkeypatch).post(
        "/api/entities/list", json={"namespace": "caller-ns"})
    assert resp.status_code == 200
    assert backend.calls[0]["namespace"] == "pinned-ns"


def test_rest_list_without_pin_uses_caller_namespace(monkeypatch):
    backend = _ListBackend(result=LIST_RESULT)
    monkeypatch.setattr(
        "menhir.api.routes_support_core.get_pinned_namespace", lambda _settings=None: "")
    resp = _list_app(backend, monkeypatch).post(
        "/api/entities/list", json={"namespace": "caller-ns"})
    assert resp.status_code == 200 and backend.calls[0]["namespace"] == "caller-ns"


def test_rest_list_pin_cannot_read_another_namespace(monkeypatch):
    """The same containment over REST: the route resolves the namespace through
    _resolve_namespace, so the server-side pin overrides the request body."""
    from menhir.api import routes_support_core as routes_support

    monkeypatch.setattr(routes_support, "get_pinned_namespace", lambda: "pinned-ns")

    class _Req:
        headers: dict = {}

    assert routes_support._resolve_namespace(_Req(), "other-ns") == "pinned-ns"
    assert routes_support._resolve_namespace(_Req(), None) == "pinned-ns"


# ---------------------------------------------------------------- MCP tool

class _ToolBackend:
    def __init__(self, result=None, error=None):
        self._result = result
        self._error = error
        self.calls: list[dict] = []

    async def list_entities(self, **kwargs):
        self.calls.append(kwargs)
        if self._error is not None:
            raise self._error
        return self._result


async def test_mcp_list_payload_is_the_entities_json(monkeypatch):
    from menhir.mcp.tools.recall.list_entities import ListEntitiesTool

    backend = _ToolBackend(result=LIST_RESULT)
    tool = ListEntitiesTool()
    monkeypatch.setattr(tool, "get_backend", lambda: backend)
    payload = json.loads(await tool.endpoint(namespace="ns"))
    assert payload["entities"][0]["uuid"] == "ent-1"
    assert payload["next_cursor"] == "opaque-token"
    # An empty namespace/kind/cursor is normalized to None before the backend sees it.
    assert backend.calls[0]["namespace"] == "ns"
    assert backend.calls[0]["kind"] is None and backend.calls[0]["cursor"] is None


async def test_mcp_list_value_error_is_a_client_error(monkeypatch):
    from menhir.mcp.tools.recall.list_entities import ListEntitiesTool
    from tests.mcp.error_contract import error_of

    backend = _ToolBackend(error=ValueError("kind must be one of ..."))
    tool = ListEntitiesTool()
    monkeypatch.setattr(tool, "get_backend", lambda: backend)
    error = error_of(await tool.execute(kind="wizard"),
                     code="invalid_argument", tool="list_entities")
    assert "kind must be" in error["message"]


def test_mcp_list_pin_cannot_read_another_namespace(monkeypatch):
    """A client pinned to one namespace cannot list another namespace's entities through MCP:
    the pin is forced onto the tool call before the endpoint runs."""
    monkeypatch.setattr("menhir.mcp.contracts_tool.get_pinned_namespace", lambda: "pinned-ns")
    monkeypatch.setattr("menhir.mcp.contracts_resource.get_pinned_namespace", lambda: "pinned-ns")
    monkeypatch.setattr("menhir.mcp.contracts_scope.get_pinned_namespace", lambda: "pinned-ns")

    from menhir.mcp.tools.recall.list_entities import ListEntitiesTool

    tool = ListEntitiesTool()
    assert tool._apply_pinned_namespace({"namespace": ""})["namespace"] == "pinned-ns"
    forced = tool._apply_pinned_namespace({"namespace": "other-ns"})
    assert forced["namespace"] == "pinned-ns"


# ---------------------------------------------------------------- registries

def test_registered_in_recall_tools():
    from menhir.mcp.tools.recall import RECALL_TOOLS

    assert any(getattr(t, "name", "") == "list_entities" for t in RECALL_TOOLS)


def test_tool_policy_attributes():
    from menhir.mcp.contracts import ToolScope
    from menhir.mcp.tools.recall.list_entities import ListEntitiesTool

    tool = ListEntitiesTool()
    assert tool.scope == ToolScope.NAMESPACED
    assert tool.required_tier == "readonly"
    assert tool.oauth_scopes == ("menhir:read",)
    assert tool.read_only_hint is True
    assert tool.destructive_hint is False


def test_in_agent_allowed_tools():
    from menhir.access_contract import AGENT_ALLOWED_TOOLS

    assert "list_entities" in AGENT_ALLOWED_TOOLS


def test_in_feature_taxonomy():
    from menhir.explorer.feature_taxonomy import PARENTS

    assert "list_entities" in PARENTS["retrieve"]


def test_in_backend_methods():
    from menhir.api.routes_support import _BACKEND_METHODS

    assert "list_entities" in _BACKEND_METHODS


def test_route_is_mapped_to_the_tool():
    from menhir.api.route_tools import REST_ROUTE_TOOLS

    assert REST_ROUTE_TOOLS[("POST", "/api/entities/list")] == "list_entities"


def test_core_at_catalog_six():
    from menhir.mcp.tool_profiles import CATALOG_VERSION, CORE, TOOL_PROFILE

    assert CATALOG_VERSION >= 6
    assert TOOL_PROFILE["list_entities"] == (CORE, 6)


def test_a_policy_pinned_to_catalog_five_withholds_list_entities():
    """The committed v3 fixture is pinned below the build catalog: the new tool is withheld."""
    from pathlib import Path

    from menhir.api.client_policy import load_client_policy
    from menhir.mcp.tool_profiles import CATALOG_VERSION, production_tool_tiers

    if CATALOG_VERSION <= 5:
        pytest.skip("build catalog is not newer than 5")
    v3 = Path(__file__).resolve().parent / "fixtures" / "client-policy.v3.synthetic.json"
    payload = json.loads(v3.read_text(encoding="utf-8"))
    assert payload["profile_catalog"] == 5
    authority = load_client_policy(
        str(v3), payload["canonical_digest"], tool_catalog=frozenset(production_tool_tiers()))
    codex = "https://menhir.example.com/oauth/client-metadata/agent-smith.json?client=codex"
    policy = authority.clients[codex]
    assert "list_entities" not in policy.allowed_tools
    assert "list_entities" in policy.denied_tools


# ---------------------------------------------------------------- namespace resolution

def _runtime_for_list(adapter):
    from types import SimpleNamespace

    from menhir.core.backend_runtime import RuntimeProvider
    from menhir.domain.session import new_session

    return RuntimeProvider(SimpleNamespace(graph_adapter=adapter), new_session("u"))


async def _list_namespace_seen(monkeypatch, namespace):
    """Call RuntimeProvider.list_entities and capture the namespace run_list_entities saw."""

    class _Captured(Exception):
        def __init__(self, ns):
            self.namespace = ns

    async def fake_run(adapter, *, namespace, kind=None, limit=50, cursor=None, **_kw):
        raise _Captured(namespace)

    monkeypatch.setattr(svc, "run_list_entities", fake_run)
    backend = _runtime_for_list(object())
    try:
        await backend.list_entities(namespace=namespace)
    except _Captured as exc:
        return exc.namespace
    raise AssertionError("run_list_entities was not called")


@pytest.mark.parametrize("namespace", [None, "", "default", "my-silo"])
async def test_none_namespace_reads_the_namespace_get_entity_profile_would_use(monkeypatch, namespace):
    """list_entities must resolve the namespace through the same function as get_entity_profile
    (optional_recall_namespace), so an omitted or alias namespace means the same silo on both."""
    from menhir.domain.namespace import optional_recall_namespace

    assert await _list_namespace_seen(monkeypatch, namespace) == optional_recall_namespace(
        namespace
    )


async def test_none_namespace_stays_global_not_default(monkeypatch):
    """Omission keeps the opt-in isolation contract: None is not silently scoped to 'default'."""
    assert await _list_namespace_seen(monkeypatch, None) is None


async def test_default_alias_resolves_to_the_default_namespace(monkeypatch):
    """An explicit default alias ('default' or '') names the default silo."""
    from menhir.domain.namespace import DEFAULT_NAMESPACE

    assert await _list_namespace_seen(monkeypatch, "default") == DEFAULT_NAMESPACE
    assert await _list_namespace_seen(monkeypatch, "") == DEFAULT_NAMESPACE

