"""S1 lane "lifecycle" W11: the episode admin ops enforce the caller's namespace scope themselves.

A uuid outside the scope answers exactly like a missing uuid (None / False), and the graph is never
touched. ``namespace=None`` with no pin is the explicit unscoped operator/scheduler call.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.core import backend_runtime_admin_ops as admin_ops
from menhir.core.backend_runtime_admin_ops import RuntimeProviderAdminOpsMixin
from menhir.core.backend_runtime_data_ops_delete import NamespaceDeleteMixin
from menhir.domain.namespace import EPISODE_RECALL_NAMESPACE_FIELD

pytestmark = pytest.mark.unit

MINE, THEIRS, MISSING = "ep-mine", "ep-theirs", "ep-missing"


class _Graph:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def fetch_node_namespaces(self, uuids: list[str]) -> dict[str, str]:
        owners = {MINE: "team-a", THEIRS: "team-b"}
        return {u: owners[u] for u in uuids if u in owners}

    def fetch_episode_processing(self, uuid: str) -> dict[str, Any]:
        self.calls.append(("fetch", uuid))
        return {"uuid": uuid, "processing_state": "FAILED", EPISODE_RECALL_NAMESPACE_FIELD: "team-a"}

    def force_reset_failed_episode(self, uuid: str) -> bool:
        self.calls.append(("reset", uuid))
        return True

    def force_release_episode_lease(self, uuid: str, *, max_attempts: int) -> bool:
        self.calls.append(("release", uuid))
        return True


class _Ingest:
    def __init__(self) -> None:
        self.enqueued: list[str] = []

    async def enqueue_pending_episode(self, uuid: str) -> bool:
        self.enqueued.append(uuid)
        return True

    def get_max_enrichment_attempts(self) -> int:
        return 3


class _Provider(RuntimeProviderAdminOpsMixin, NamespaceDeleteMixin):
    def __init__(self) -> None:
        self.graph = _Graph()
        self.ingest = _Ingest()
        self.built = SimpleNamespace(
            graph_adapter=self.graph, ingest_service=self.ingest, settings=SimpleNamespace(),
            graphiti_client=None,
        )

    async def _off_loop(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        return fn(*args, **kwargs)


@pytest.fixture
def provider() -> _Provider:
    return _Provider()


def _all_ops(p: _Provider, uuid: str, **scope: Any) -> tuple[Any, bool, bool, bool]:
    async def run() -> tuple[Any, bool, bool, bool]:
        return (
            await p.fetch_episode_processing(uuid, **scope),
            await p.force_reset_failed_episode(uuid, **scope),
            await p.force_release_episode_lease(uuid, **scope),
            await p.enqueue_pending_episode(uuid, **scope),
        )

    return asyncio.run(run())


def test_foreign_uuid_answers_like_a_missing_uuid_and_touches_nothing(provider: _Provider) -> None:
    foreign = _all_ops(provider, THEIRS, namespace="team-a")
    missing = _all_ops(provider, MISSING, namespace="team-a")

    assert foreign == missing == (None, False, False, False)
    assert provider.graph.calls == [] and provider.ingest.enqueued == []


def test_own_uuid_succeeds_in_scope(provider: _Provider) -> None:
    row, reset, released, queued = _all_ops(provider, MINE, namespace="team-a")

    assert row == {"uuid": MINE, "processing_state": "FAILED"}
    assert (reset, released, queued) == (True, True, True)


def test_unscoped_operator_call_is_explicit_and_still_succeeds(provider: _Provider) -> None:
    row, reset, released, queued = _all_ops(provider, THEIRS, namespace=None)

    assert row is not None and (reset, released, queued) == (True, True, True)


def test_pin_wins_over_a_wider_or_missing_namespace(
    provider: _Provider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pinned caller is scoped by the server-side pin whatever the call passes."""
    monkeypatch.setattr(admin_ops, "pinned_namespace", lambda settings=None: "team-a")

    unscoped = _all_ops(provider, THEIRS)
    lying = _all_ops(provider, THEIRS, namespace="team-b")

    assert unscoped == lying == (None, False, False, False)
    assert provider.graph.calls == []
