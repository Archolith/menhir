"""Actual REST drill-down handlers over a benign query recorder; no database."""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from menhir.api.routes import router
from menhir.domain.namespace import tenant_scope_params
from menhir.infrastructure.memory_graph_adapter_views import ViewMixin
from menhir.infrastructure.view_repository import ViewRepository


class _RecordedPage:
    def __init__(self, *, history: bool, item_count: int, count_total: int = 5) -> None:
        self.history = history
        self.item_count = item_count
        self.count_total = count_total
        self.calls: list[tuple[str, dict]] = []

    def execute(self, query, params=None):
        self.calls.append((query, params))
        count = "RETURN count(*) AS total" in query
        is_history = "[r:HISTORY_ENTRY]" in query
        selected = self.history == is_history
        if count:
            return [{"total": self.count_total if selected else 0}]
        key = "entries" if is_history else "contributors"
        rows = [
            {
                "assertion_id": f"assert-{n + params['offset']}",
                "relation": "CONTRIBUTED_TO",
                "operation": "delta",
                "value": n + 2,
                "stated_span": "Added two pantry items",
                "valid_at": "2026-07-02",
                "turn_text": "Internal turn text not part of the drill-down response",
            }
            for n in range(self.item_count if selected else 0)
        ]
        return [{key: rows}]


class _Repository(ViewRepository):
    def __init__(self, recording: _RecordedPage) -> None:
        self.neo4j = recording


class _Adapter(ViewMixin):
    counting_enabled = False

    def __init__(self, recording: _RecordedPage) -> None:
        self._views = _Repository(recording)


def _client(recording: _RecordedPage) -> TestClient:
    app = FastAPI()
    app.state.runtime_ctx = SimpleNamespace(
        built=SimpleNamespace(graph_adapter=_Adapter(recording)),
        capabilities=None,
    )
    app.include_router(router)
    return TestClient(app)


@pytest.mark.parametrize(
    "route,key,history",
    [
        ("/api/scalar-authority/view-1/contributors", "contributors", False),
        ("/api/scalar-views/view-1/items", "items", False),
        ("/api/scalar-views/view-1/items", "items", True),
    ],
)
@pytest.mark.parametrize(("item_count", "next_offset"), [(0, None), (1, None), (2, 4)])
def test_scalar_drilldown_uses_observed_page(route, key, history, item_count, next_offset):
    graph = _RecordedPage(history=history, item_count=item_count)
    response = _client(graph).get(
        route, params={"namespace": "ProjectNotes", "offset": 2, "limit": 2},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == 5
    assert body["next_offset"] == next_offset
    assert len(body[key]) == item_count
    if item_count:
        assert body[key][0]["assertion_id"] == "assert-2"
        assert body[key][0]["valid_at"] == "2026-07-02"
    assert all("turn_text" not in row for row in body[key])
    for query, params in graph.calls:
        assert params["include_occurrences"] is False
        assert {k: params[k] for k in tenant_scope_params("ProjectNotes")} == tenant_scope_params(
            "ProjectNotes"
        )
        if "SKIP $offset" in query:
            assert params["offset"] == 2 and params["limit"] == 2
            hydration = "[:ADMITTED_ON]" if "[r:HISTORY_ENTRY]" in query else "turn.text"
            assert query.index("LIMIT $limit") < query.index(hydration)


@pytest.mark.parametrize("history", [False, True])
def test_nonempty_page_is_not_discarded_when_earlier_count_was_zero(history):
    graph = _RecordedPage(history=history, item_count=1, count_total=0)
    response = _client(graph).get(
        "/api/scalar-views/view-1/items", params={"offset": 2, "limit": 2},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["kind"] == ("scalar_history" if history else "scalar_state")
    assert body["total"] == 3  # the observed row is a lower bound, not a new count
    assert body["items"][0]["assertion_id"] == "assert-2"
    assert body["next_offset"] is None


@pytest.mark.parametrize(
    "route",
    ["/api/scalar-authority/view-1/contributors", "/api/scalar-views/view-1/items"],
)
def test_scalar_drilldown_rejects_invalid_paging_before_repository(route):
    graph = _RecordedPage(history=False, item_count=0)
    with _client(graph) as client:
        assert client.get(route, params={"offset": -1}).status_code == 422
        assert client.get(route, params={"limit": 51}).status_code == 422
    assert graph.calls == []
