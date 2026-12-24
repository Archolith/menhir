"""Unmerge keeps native vector storage at the snapshot restore boundary."""

from typing import Any
from unittest.mock import Mock

import pytest

from tests._erasure_fence_fakes import EPOCH, admit_copies
from menhir.domain import merge_snapshot as ms
from menhir.infrastructure.correlation_queries import CorrelationRepository


def _restore(engine: str, properties: dict[str, Any]) -> Mock:
    execute = Mock(return_value=[{}])
    store = type("Store", (), {"cypher_engine": engine, "execute": execute})()
    admit_copies(store)
    repository = CorrelationRepository(store)
    assert repository.restore_merge_snapshot(
        survivor_uuid="survivor",
        absorbed_uuid="absorbed",
        absorbed_labels=["Entity"],
        absorbed_properties=properties,
        out_rels=[],
        in_rels=[],
        survivor_properties={},
        rebound_episodes=[],
        operation_id="restore-op",
        read_epoch=EPOCH,
        anchor_uuids=[],
    ) == {"restored": 1}
    execute.assert_called_once()
    return execute


def test_falkor_driver_decodes_a_vector_in_a_property_map_as_a_list() -> None:
    parser = pytest.importorskip("falkordb.query_result")
    kinds = parser.ResultSetScalarTypes
    props_from_driver = parser.parse_scalar(
        [kinds.VALUE_MAP.value, [b"name_embedding", [kinds.VALUE_VECTORF32.value, [b"0.25", b"0.75"]]]],
        None,
    )
    assert props_from_driver == {"name_embedding": [0.25, 0.75]}


def test_falkor_snapshot_restores_name_embedding_as_native_vector() -> None:
    original = {"uuid": "absorbed", "tags": ["kept"], "name_embedding": [0.25, 0.75]}
    survivor = ms.encode_node(uuid="survivor", labels=["Entity"], properties={}, relationships=[])
    absorbed = ms.encode_node(uuid="absorbed", labels=["Entity"], properties=original, relationships=[])
    snapshot = ms.build_snapshot(survivor=survivor, absorbed=absorbed)
    decoded = ms.decode_node(ms.load_snapshot(ms.loads(ms.dumps(snapshot)))["absorbed"])["properties"]
    assert decoded == original

    call = _restore("falkor", decoded).call_args
    assert "a.name_embedding = vecf32($absorbed_name_embedding)," in call.args[0]
    assert call.kwargs["params"]["absorbed_name_embedding"] == [0.25, 0.75]
    assert call.kwargs["params"]["absorbed_properties"] == {"uuid": "absorbed", "tags": ["kept"]}
    assert decoded == original


@pytest.mark.parametrize(
    ("engine", "properties"),
    [
        ("neo4j", {"uuid": "absorbed", "name_embedding": [0.25, 0.75]}),
        ("falkor", {"uuid": "absorbed"}),
        ("falkor", {"uuid": "absorbed", "name_embedding": []}),
        ("falkor", {"uuid": "absorbed", "name_embedding": "unknown legacy type"}),
    ],
)
def test_unmerge_keeps_other_property_shapes_unchanged(engine: str, properties: dict[str, Any]) -> None:
    call = _restore(engine, properties).call_args
    assert "vecf32(" not in call.args[0]
    assert "absorbed_name_embedding" not in call.kwargs["params"]
    assert call.kwargs["params"]["absorbed_properties"] == properties
