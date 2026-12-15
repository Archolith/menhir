"""S1 wave-2 lane 7: extraction policy payload sanitation, self-binding quarantine/rollback,
self-identity predicates and the eager repair-context load (W37-W42)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from menhir.domain.namespace import namespace_to_group_id
from menhir.domain.self_identity import (
    INFERRED_ENDPOINT_MARKER_PREFIX,
    INFERRED_SELF_TIER,
    inferred_self_uuid_for_namespace,
    inferred_subject_endpoint_for_claim,
    is_inferred_self_attributes,
)
from menhir.infrastructure import graphiti_extraction_policy as patches
from menhir.infrastructure.edge_containment import fact_markers
from menhir.infrastructure.graphiti_extraction_policy_endpoints import (
    _sanitize_combined_edge,
)
from menhir.infrastructure.graphiti_extraction_policy_payload import (
    _sanitize_combined_payload,
)
from menhir.infrastructure.graphiti_extraction_policy_self_binding import (
    _quarantine_inferred_markers,
)
from menhir.infrastructure.self_binding import (
    AmbiguousSelfBindingError,
    bind_inferred_self,
)

pytestmark = pytest.mark.unit

_MARKER = f"{INFERRED_ENDPOINT_MARKER_PREFIX}abc"


@pytest.fixture(autouse=True)
def _clear_receipt():
    """Receipts live in a ContextVar, so one left set leaks into later test files."""
    yield
    patches.clear_extraction_receipt()


def test_fact_markers_ignores_standalone_t_but_keeps_contractions() -> None:
    assert fact_markers("User bought a blue T-shirt") == frozenset()
    assert fact_markers("The user works at AT&T") == frozenset()
    assert fact_markers("The user can't swim") == {"can", "not"}
    assert fact_markers("The user won’t go") == {"not"}


def test_inferred_self_attributes_reject_unknown_tier() -> None:
    assert is_inferred_self_attributes({"self_tier": "anchored"}) is False
    assert is_inferred_self_attributes({"self_tier": ""}) is False
    assert is_inferred_self_attributes({"self_tier": INFERRED_SELF_TIER}) is True
    assert is_inferred_self_attributes({"entity_role": "inferred_self"}) is True


def test_inferred_endpoint_refused_by_turn_evidence_role() -> None:
    claimed = {"uuid": "ep-1", "content": "I like tea", "source": "message", "namespace": "n"}
    assert inferred_subject_endpoint_for_claim(
        claimed, turn_role="unknown", anchored_endpoint=None
    ) is not None
    assert inferred_subject_endpoint_for_claim(
        {**claimed, "turn_evidence_role": "assistant"}, turn_role="unknown", anchored_endpoint=None
    ) is None


def test_edge_sanitizer_strips_fields() -> None:
    edge = _sanitize_combined_edge(
        {
            "source_entity_name": f"  {_MARKER} ",
            "target_entity_name": " tea ",
            "relation_type": " LIKES ",
            "fact": "  likes tea ",
        }
    )
    assert edge is not None
    assert edge["source_entity_name"] == _MARKER
    assert edge["target_entity_name"] == "tea"
    assert edge["relation_type"] == "LIKES"
    assert edge["fact"] == "likes tea"


@pytest.mark.parametrize("field", ["extracted_entities", "edges"])
def test_non_list_payload_field_is_a_shape_error(field: str) -> None:
    from menhir.infrastructure.graphiti_extraction_policy_core import (
        CombinedExtractionShapeError,
    )

    data: dict[str, Any] = {"extracted_entities": [], "edges": []}
    data[field] = {"oops": 1}
    with pytest.raises(CombinedExtractionShapeError):
        _sanitize_combined_payload(data, None, "hello")
    # A missing or null field stays an ordinary empty list.
    assert _sanitize_combined_payload({"edges": None}, None, "hello")["edges"] == []


def test_titled_list_cannot_mint_pronoun_or_marker_names() -> None:
    """End to end: a list titled with a pronoun (or marker) mints no container entity."""
    episode = "Them:\nTea\nCoffee\nMilk"
    entities = [{"name": n, "entity_type_id": 0} for n in ("Tea", "Coffee", "Milk")]
    out = _sanitize_combined_payload({"extracted_entities": entities, "edges": []}, None, episode)
    assert not any(e["name"].casefold() == "them" for e in out["extracted_entities"])
    assert out["edges"] == []
    ok = _sanitize_combined_payload(
        {"extracted_entities": entities, "edges": []}, None, "Drinks:\nTea\nCoffee\nMilk"
    )
    assert len(ok["edges"]) == 3


def test_unresolved_author_empty_reason_needs_a_suppressed_edge() -> None:
    from menhir.infrastructure.graphiti_extraction_policy_receipt import policy_empty_reason

    receipt = patches.begin_extraction_receipt("ep-1", "user: hi", source_description="user")
    receipt.unresolved_author_nodes_suppressed = 1
    receipt.raw_edge_count = 0
    receipt.unresolved_author_edges_suppressed = 0
    assert policy_empty_reason(receipt) is None
    receipt.raw_edge_count = 1
    receipt.unresolved_author_edges_suppressed = 1
    assert policy_empty_reason(receipt) == "unresolved_author_suppressed"


def _node(uuid: str, name: str, attributes: Any = None) -> Any:
    return SimpleNamespace(
        uuid=uuid, name=name, group_id=namespace_to_group_id("default"), attributes=attributes
    )


def _edge(source: str, target: str, fact: str = "f", name: str = "REL") -> Any:
    return SimpleNamespace(
        source_node_uuid=source, target_node_uuid=target, fact=fact, name=name, episodes=["e"]
    )


def test_quarantine_removes_only_marker_nodes_on_blank_uuids() -> None:
    marker = _node("", _MARKER)
    bystander = _node("", "tea")
    other = _node("u2", "coffee")
    nodes = [marker, bystander, other]
    edges = [_edge("u2", "u2", fact="plain")]
    removed = _quarantine_inferred_markers(nodes, edges, {})
    assert nodes == [bystander, other]
    assert edges and removed == 1


def test_quarantine_drops_edges_carrying_marker_text_anywhere() -> None:
    marker = _node("m1", _MARKER)
    other = _node("u2", "coffee")
    leaking = _edge("u2", "u2", fact=f"{_MARKER} drinks coffee")
    clean = _edge("u2", "u2", fact="drinks coffee")
    nodes, edges = [marker, other], [leaking, clean]
    removed = _quarantine_inferred_markers(nodes, edges, {"m1": [0]})
    assert edges == [clean]
    assert nodes == [other]
    assert removed == 2


class _FailingIndexMap(dict):
    def pop(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("index map exploded")


def test_bind_inferred_rollback_restores_none_attributes() -> None:
    keeper = _node("k1", _MARKER, attributes=None)
    edge = _edge("k1", "k1", fact=f"{_MARKER} likes tea")
    index_map = _FailingIndexMap({"k1": [0]})
    with pytest.raises(AmbiguousSelfBindingError):
        bind_inferred_self(
            [keeper],
            [edge],
            index_map,
            namespace="default",
            keeper_uuid="k1",
            marker=_MARKER,
        )
    assert keeper.attributes is None
    assert keeper.uuid == "k1"
    assert keeper.name == _MARKER
    assert edge.source_node_uuid == "k1"
    assert inferred_self_uuid_for_namespace("default") != keeper.uuid


@pytest.mark.asyncio
async def test_repair_context_is_not_loaded_when_no_repair_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """W38: a happy-path pass on a self-subject episode must not load repair context or record
    READ_CONTEXT turn ids."""
    from tests.test_graphiti_combined_extraction_closure import _build, _FakeClients

    loads = 0

    def load_context() -> tuple[tuple[str, str], ...]:
        nonlocal loads
        loads += 1
        return (("turn-1", "user: earlier"),)

    receipt = patches.begin_extraction_receipt(
        "ep-w38", "user: I bought a bike.", source_description="user",
        relationless_repair_context_loader=load_context,
    )
    receipt.self_subject_endpoint = SimpleNamespace(marker="__menhir_self_subject__x")  # type: ignore[assignment]

    async def fake_extract(*args: Any, **kwargs: Any) -> Any:
        obj = _build(
            {
                "extracted_entities": [
                    {"name": "user", "entity_type_id": 0},
                    {"name": "bike", "entity_type_id": 0},
                ],
                "edges": [
                    {
                        "source_entity_name": "user",
                        "target_entity_name": "bike",
                        "relation_type": "BOUGHT",
                        "fact": "The user bought a bike.",
                        "episode_indices": [0],
                    }
                ],
            }
        )
        return obj.extracted_entities, obj.edges, {}

    monkeypatch.setattr(
        "menhir.infrastructure.graphiti_extraction_policy_clients.extract_nodes_and_edges",
        fake_extract,
    )
    monkeypatch.setattr(
        "menhir.infrastructure.graphiti_extraction_policy_clients._unresolved_author_aliases",
        lambda nodes, receipt: [],
    )
    await patches._run_graphiti_combined_extraction(
        clients=_FakeClients(),
        episode=SimpleNamespace(uuid="ep-w38"),
        previous_episodes=[],
        entity_types=None,
        excluded_entity_types=None,
        custom_extraction_instructions=None,
        receipt=receipt,
    )
    assert loads == 0
    assert receipt.repair_turn_ids == []


def test_inferred_tier_producer_census_is_closed() -> None:
    """Each inferred-tier producer has exactly one production call site; a new one needs review."""
    import ast
    from collections import Counter
    from pathlib import Path

    repo = Path(__file__).resolve().parents[1]
    names = {
        "InferredSubjectEndpointEnvelope",
        "inferred_subject_endpoint_for_claim",
        "bind_inferred_self",
    }
    found: Counter[tuple[str, str]] = Counter()
    for path in (repo / "src").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call):
                func = node.func
                called = (
                    func.id if isinstance(func, ast.Name)
                    else func.attr if isinstance(func, ast.Attribute) else ""
                )
                if called in names:
                    found[(called, path.relative_to(repo).as_posix())] += 1
    assert found == Counter(
        {
            ("InferredSubjectEndpointEnvelope", "src/menhir/domain/self_identity.py"): 1,
            (
                "bind_inferred_self",
                "src/menhir/infrastructure/graphiti_extraction_policy_self_binding.py",
            ): 1,
            (
                "inferred_subject_endpoint_for_claim",
                "src/menhir/services/enrichment_steps_extraction.py",
            ): 1,
        }
    )


def test_model_profile_falls_back_to_llm_config_model() -> None:
    from menhir.infrastructure.graphiti_extraction_policy_repair_context import (
        _model_profile_for_clients,
    )
    from menhir.infrastructure.model_profiles import resolve_model_profile

    clients = SimpleNamespace(
        llm_client=SimpleNamespace(model=None, config=SimpleNamespace(model="gpt-6", base_url=None))
    )
    assert _model_profile_for_clients(clients) is resolve_model_profile("gpt-6")
    assert resolve_model_profile("gpt-6") is not resolve_model_profile(None)


def test_mixed_suppression_is_a_registered_policy_empty_reason() -> None:
    from menhir.infrastructure.graphiti_extraction_policy_receipt import (
        POLICY_EMPTY_REASONS,
        policy_empty_reason,
    )

    receipt = patches.begin_extraction_receipt("ep-mixed", "user: hi", source_description="user")
    receipt.raw_edge_count = 3
    receipt.self_echo_edges_suppressed = 1
    receipt.context_unsupported_edges_suppressed = 1
    receipt.unresolved_author_edges_suppressed = 1
    assert policy_empty_reason(receipt) == "mixed_policy_suppression"
    assert "mixed_policy_suppression" in POLICY_EMPTY_REASONS
    receipt.unresolved_author_edges_suppressed = 0
    assert policy_empty_reason(receipt) is None


@pytest.mark.asyncio
async def test_repair_context_loader_runs_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import threading

    from tests.test_graphiti_combined_extraction_closure import _build, _FakeClients

    loop_thread = threading.get_ident()
    seen: list[int] = []

    def load_context() -> tuple[tuple[str, str], ...]:
        seen.append(threading.get_ident())
        return (("t1", "user: earlier"),)

    receipt = patches.begin_extraction_receipt(
        "ep-offloop", "user: ok", source_description="user",
        relationless_repair_context_loader=load_context,
    )
    calls = 0

    async def fake_extract(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0)
        obj = _build({"extracted_entities": [{"name": "user", "entity_type_id": 0}], "edges": []})
        return obj.extracted_entities, obj.edges, {}

    monkeypatch.setattr(
        "menhir.infrastructure.graphiti_extraction_policy_clients.extract_nodes_and_edges",
        fake_extract,
    )
    await patches._run_graphiti_combined_extraction(
        clients=_FakeClients(),
        episode=SimpleNamespace(uuid="ep-offloop"),
        previous_episodes=[],
        entity_types=None,
        excluded_entity_types=None,
        custom_extraction_instructions=None,
        receipt=receipt,
    )
    assert calls == 2 and len(seen) == 1
    assert seen[0] != loop_thread
