"""The Explorer refuses a client pinned to one namespace (#1562).

Explorer reads take no namespace, so a pinned client that reached any of them read every silo.
Requests go through the real auth middleware on a network bind with a non-loopback host: the
credential-free loopback path binds no client identity and would not exercise the pin.
"""

from __future__ import annotations

import re

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from menhir.api.auth import BearerAuthMiddleware
from menhir.api.client_token_store import ClientTokenStore
from menhir.explorer import explorer_app_router
from menhir.explorer.app import create_explorer_router

pytestmark = pytest.mark.unit

PINNED = "pinned-bot"
DEFAULT_PINNED = "default-bot"
UNPINNED = "claude-code"
KEYS = {"readonly": "test-readonly", "agent": "test-agent", "operator": "test-operator"}
BENCH_PACKET = "/explorer/api/recall-lab/bench-runs/run/tasks/other-silo/recall-packet"
PIN_REFUSAL = "pinned to one"

ROUTES = sorted(
    (method, route.path)
    for route in create_explorer_router().routes
    if isinstance(route, APIRoute)
    for method in route.methods
)


@pytest.fixture(autouse=True)
def pins(monkeypatch):
    monkeypatch.setenv(
        "MENHIR_CLIENT_NAMESPACES", f"{PINNED}=silo-a,{DEFAULT_PINNED}=default"
    )
    monkeypatch.setenv("MENHIR_CLIENT_TOOLS", "")
    monkeypatch.setenv("MENHIR_KNOWN_CLIENTS", UNPINNED)


@pytest.fixture
def reads(monkeypatch) -> list[str]:
    """Record node reads that reach the backend, returning another silo's node."""
    seen: list[str] = []

    def _node_detail(_repo, uuid):
        seen.append(uuid)
        return {"uuid": uuid}

    monkeypatch.setattr(explorer_app_router, "_node_detail", _node_detail)
    monkeypatch.setattr(
        explorer_app_router,
        "_graph_elements",
        lambda _repo, uuid, _depth: {"nodes": [{"data": {"id": uuid}}], "edges": []},
    )
    return seen


def _client(**auth) -> TestClient:
    app = FastAPI()
    app.include_router(create_explorer_router())
    auth = auth or {f"{tier}_key": key for tier, key in KEYS.items()}
    return TestClient(
        BearerAuthMiddleware(app, loopback_bound=False, **auth),
        base_url="http://menhir.example",
        raise_server_exceptions=False,
    )


def _headers(name: str, tier: str) -> dict[str, str]:
    return {"authorization": f"Bearer {KEYS[tier]}", "x-menhir-client-name": name}


@pytest.mark.parametrize("name", [PINNED, DEFAULT_PINNED])
def test_a_pinned_client_cannot_read_a_node_by_uuid(reads, name) -> None:
    response = _client().get("/explorer/api/graph/foreign", headers=_headers(name, "readonly"))
    assert response.status_code == 403, response.text
    assert PIN_REFUSAL in response.json()["detail"]
    assert reads == []


def test_an_unpinned_client_still_reads(reads) -> None:
    response = _client().get(
        "/explorer/api/graph/foreign", headers=_headers(UNPINNED, "readonly")
    )
    assert response.status_code == 200, response.text
    assert reads == ["foreign"]


def test_a_pinned_agent_cannot_request_another_silos_bench_packet() -> None:
    # Agent tier: a readonly token is refused by the route's own tier check, which proves nothing.
    response = _client().post(
        BENCH_PACKET, json={"query": "anything"}, headers=_headers(PINNED, "agent")
    )
    assert response.status_code == 403, response.text
    assert PIN_REFUSAL in response.json()["detail"]


@pytest.mark.parametrize("method,path", ROUTES)
def test_every_explorer_route_refuses_a_pinned_client(method, path) -> None:
    url = re.sub(r"\{[^}]+\}", "1", path)
    response = _client().request(method, url, headers=_headers(PINNED, "operator"))
    assert response.status_code == 403, response.text
    assert PIN_REFUSAL in response.json()["detail"]


def test_a_minted_token_carries_its_pin_whatever_name_the_caller_sends(tmp_path, reads) -> None:
    store = ClientTokenStore(tmp_path / "tokens.db")
    token, _ = store.mint(PINNED, "readonly")
    response = _client(client_token_store=store).get(
        "/explorer/api/graph/foreign",
        headers={"authorization": f"Bearer {token}", "x-menhir-client-name": UNPINNED},
    )
    assert response.status_code == 403, response.text
    assert PIN_REFUSAL in response.json()["detail"]
    assert reads == []
