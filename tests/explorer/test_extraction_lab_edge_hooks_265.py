"""#265: the Extraction Lab resolves edges with the production Graphiti's hooks, so with the
anchored-time flags on its results match ingest (expiry hook, invalidation hook, preserved
attributes, batch edge dedupe)."""

from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from graphiti_core.nodes import EntityNode

from menhir.explorer import extraction_lab as lab
from tests._graphiti_clients import make_clients

pytestmark = pytest.mark.unit

EXPIRY = object()
INVALIDATION = object()
PRESERVED = frozenset({"time_expiry", "time_world_end"})


def lab_node(uuid: str, name: str) -> EntityNode:
    return EntityNode(uuid=uuid, name=name, group_id="extraction-lab")


def _graphiti_client(**attrs) -> SimpleNamespace:
    return SimpleNamespace(
        client=SimpleNamespace(clients=make_clients(), close=AsyncMock(), **attrs)
    )


async def _run(
    graphiti_client, *, extract_edges_result=([], []), resolved_nodes=(), pointers=None
) -> tuple[AsyncMock, AsyncMock]:
    resolve_edges = AsyncMock(return_value=([], [], []))
    resolve_nodes = AsyncMock(return_value=(list(resolved_nodes), {}, []))
    pointers = pointers or Mock(return_value=[])
    score = lab.ExtractionGoldScore(
        mention_recall=0.0, mention_precision=0.0, proposition_recall=0.0,
        proposition_precision=0.0, update_capture_rate=0.0, unsupported_inference_rate=0.0,
    )
    targets = {
        "menhir.config.MemorySettings.from_env": dict(return_value=None),
        "menhir.infrastructure.graphiti_client.GraphitiClient.from_settings": dict(
            return_value=graphiti_client
        ),
        "graphiti_core.utils.maintenance.node_operations.extract_nodes": dict(
            new=AsyncMock(return_value=([], {}))
        ),
        "graphiti_core.utils.maintenance.node_operations.resolve_extracted_nodes": dict(
            new=resolve_nodes
        ),
        "graphiti_core.utils.maintenance.edge_operations.extract_edges": dict(
            new=AsyncMock(return_value=extract_edges_result)
        ),
        "graphiti_core.utils.maintenance.edge_operations.resolve_extracted_edges": dict(
            new=resolve_edges
        ),
        "graphiti_core.utils.bulk_utils.resolve_edge_pointers": dict(new=pointers),
        "menhir.explorer.extraction_lab._score_extraction": dict(new=AsyncMock(return_value=score)),
    }
    arm = lab.ExtractionLabArm(id="a", label="a", tuning=lab.ExtractionLabTuning())
    request = lab.ExtractionLabRequest(current_message="Rachel moved to the suburbs.", arms=[arm])
    with ExitStack() as stack:
        for target, kwargs in targets.items():
            stack.enter_context(patch(target, **kwargs))
        result = await lab._run_extraction_arm(arm, request)
    assert not getattr(result, "error", None), result
    return resolve_edges, resolve_nodes


async def test_lab_passes_the_production_hooks_to_edge_resolution() -> None:
    resolve, _ = await _run(_graphiti_client(
        edge_expiry_hook=EXPIRY, edge_invalidation_hook=INVALIDATION,
        preserved_edge_attributes=PRESERVED, batch_edge_dedupe=True,
    ))
    assert resolve.await_count == 1
    kwargs = resolve.await_args.kwargs
    assert kwargs["edge_expiry_hook"] is EXPIRY
    assert kwargs["edge_invalidation_hook"] is INVALIDATION
    assert kwargs["preserved_attributes"] == PRESERVED
    assert kwargs["batch_edge_dedupe"] is True


async def test_flags_off_keeps_the_legacy_call_shape() -> None:
    resolve, _ = await _run(_graphiti_client(
        edge_expiry_hook=None, edge_invalidation_hook=None, preserved_edge_attributes=frozenset(),
        batch_edge_dedupe=False,
    ))
    assert resolve.await_count == 1
    kwargs = resolve.await_args.kwargs
    assert not {
        "edge_expiry_hook", "edge_invalidation_hook", "preserved_attributes", "batch_edge_dedupe",
    } & set(kwargs)


async def test_extract_edges_materialized_nodes_are_resolved_a_second_time() -> None:
    node = SimpleNamespace(uuid="materialized-node", name="Chicago")
    resolve, resolve_nodes = await _run(
        _graphiti_client(), extract_edges_result=([], [node])
    )
    assert resolve.await_count == 1
    assert resolve_nodes.await_count == 2
    assert resolve_nodes.await_args_list[1].args[1] == [node]


async def test_a_materialized_node_named_like_a_resolved_one_reuses_it() -> None:
    resolved = lab_node("resolved-node", "Chicago")
    created = lab_node("materialized-node", " chicago ")
    pointers = Mock(return_value=[])
    _, resolve_nodes = await _run(
        _graphiti_client(), extract_edges_result=([], [created]),
        resolved_nodes=[resolved], pointers=pointers,
    )
    assert resolve_nodes.await_count == 1
    assert pointers.call_args.args[1] == {"materialized-node": "resolved-node"}
