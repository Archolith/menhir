"""#469 hold-lift criterion 2: the replay digest covers the Graphiti stage's output only."""

from __future__ import annotations

import copy
from datetime import datetime, timezone
from typing import Any

import pytest

from menhir.cli.ingest_replay import semantic_digest

NS = "lme-x"
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


class _Graph:
    """Answers ``semantic_rows``' two queries from in-memory nodes and edges."""

    def __init__(self, nodes: list[tuple[list[str], dict[str, Any]]], edges: list[tuple]):
        self.nodes, self.edges = nodes, edges

    def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        if "labels(n)" in query:
            return [{"labels": labels, "node": props} for labels, props in self.nodes]
        return [{"type": t, "a": a, "b": b, "rel": rel} for t, a, b, rel in self.edges]


def _source() -> _Graph:
    entity = {"uuid": "e1", "group_id": "g", "name": "Ana", "summary": "s", "created_at": T0,
              "scope": "PERSISTENT", "conflict_group_id": "c-1", "namespace": NS}
    other = {"uuid": "e2", "group_id": "g", "name": "Bo", "summary": "t", "created_at": T0,
             "scope": "PERSISTENT", "namespace": NS}
    twin = {"uuid": "t1", "group_id": "g", "content": "hi", "valid_at": T0, "namespace": NS,
            "ingest_graphiti_publish_seq": 1}
    queue = {"uuid": "q1", "content": "hi", "processing_state": "READY", "namespace": NS,
             "created_epoch": 0, "resolved_episode_uuid": "t1"}
    skipped = {"uuid": "q2", "content": "dup", "extraction_skipped_for": "q1", "namespace": NS}
    turn = {"uuid": "te1", "namespace": NS}
    return _Graph(
        [(["Entity"], entity), (["Entity"], other), (["Episodic"], twin), (["Episodic"], queue),
         (["Episodic"], skipped), (["TurnEvidence"], turn)],
        [("RELATES_TO", "e1", "e2", {"uuid": "r1", "fact": "f", "valid_at": T0, "expired_at": None}),
         ("MENTIONS", "t1", "e1", {"uuid": "m1"}),
         ("RETENTION_SOURCE", "q1", "t1", {}),
         ("ADMITTED_ON", "q1", "te1", {}), ("ADMITTED_ON", "q2", "te1", {})],
    )


def _node(g: _Graph, uuid: str) -> dict[str, Any]:
    return next(p for _, p in g.nodes if p["uuid"] == uuid)


def _replayed() -> _Graph:
    """What a correct replay into an empty target looks like: other stages' state differs."""
    g = copy.deepcopy(_source())
    for uuid in ("e1", "e2"):
        _node(g, uuid)["scope"] = "SESSION"  # not promoted
    _node(g, "e1")["conflict_group_id"] = "c-other"  # the flagger mints a fresh random id
    _node(g, "e1")["created_at"] = datetime(2026, 6, 1, tzinfo=timezone.utc)
    q = _node(g, "q1")
    q.pop("created_epoch")
    q["ingest_source_capture_version"] = 1
    g.nodes = [(labels, p) for labels, p in g.nodes if p["uuid"] != "q2"]  # never reached Graphiti
    g.edges = [e for e in g.edges if e[1] != "q2"]
    return g


def test_other_stages_state_does_not_count():
    assert semantic_digest(_source(), NS) == semantic_digest(_replayed(), NS)


def _change_summary(g):
    _node(g, "e1")["summary"] = "other"


def _change_fact(g):
    g.edges[0][3]["fact"] = "other"


def _change_edge_uuid(g):
    g.edges[0][3]["uuid"] = "r9"


def _add_entity(g):
    g.nodes.append((["Entity"], {"uuid": "e3", "group_id": "g", "name": "Cy", "namespace": NS}))


def _drop_mention(g):
    g.edges = [e for e in g.edges if e[0] != "MENTIONS"]


def _expire_edge(g):
    g.edges[0][3]["expired_at"] = T0


def _clear_world_time(g):
    g.edges[0][3]["valid_at"] = None


def _clear_conflict(g):
    _node(g, "e1")["conflict_group_id"] = None


def _change_twin(g):
    _node(g, "t1")["content"] = "other"


def _change_labels(g):
    g.nodes[0] = (["Entity", "Person"], g.nodes[0][1])


@pytest.mark.parametrize(
    "change",
    [_change_summary, _change_fact, _change_edge_uuid, _add_entity, _drop_mention, _expire_edge,
     _clear_world_time, _clear_conflict, _change_twin, _change_labels],
)
def test_a_graphiti_output_difference_still_counts(change):
    target = _replayed()
    change(target)
    assert semantic_digest(_source(), NS) != semantic_digest(target, NS)


def test_falkor_iso8601_instants_match_neo4j_datetimes():
    """Falkor's ISO-8601 instants normalize like Neo4j datetimes; a non-instant does not."""
    t1 = datetime(2026, 6, 1, tzinfo=timezone.utc)
    stamps = {T0: "2026-01-01T00:00:00Z", t1: "2026-06-01T00:00:00+00:00"}

    def iso8601(value: Any) -> Any:
        if isinstance(value, datetime):
            return stamps[value]
        if isinstance(value, dict):
            return {key: iso8601(item) for key, item in value.items()}
        if isinstance(value, list):
            return [iso8601(item) for item in value]
        return value

    g = copy.deepcopy(_source())
    _node(g, "e1")["created_at"] = t1
    falkor_like = _Graph(
        [(labels, iso8601(props)) for labels, props in g.nodes],
        [(kind, a, b, iso8601(rel)) for kind, a, b, rel in g.edges],
    )
    assert _node(falkor_like, "e1")["created_at"] == "2026-06-01T00:00:00+00:00"
    assert semantic_digest(falkor_like, NS) == semantic_digest(_source(), NS)
    for valid_at in ("not-an-instant", None):
        changed = copy.deepcopy(falkor_like)
        assert changed.edges[0][0] == "RELATES_TO"
        changed.edges[0][3]["valid_at"] = valid_at
        assert semantic_digest(changed, NS) != semantic_digest(_source(), NS)


def test_replay_digest_preserves_timestamp_like_text_and_real_label_differences():
    source = _source()
    target = copy.deepcopy(source)
    _node(source, "t1")["content"] = "2026-01-01T00:00:00Z"
    _node(target, "t1")["content"] = "2026-06-01T00:00:00Z"
    assert semantic_digest(source, NS) != semantic_digest(target, NS)

    _node(target, "t1")["content"] = _node(source, "t1")["content"]
    _node(target, "e1")["labels"] = ["Entity"]
    _node(source, "t1")["ingest_graphiti_source_revision_sha256"] = "a" * 64
    _node(target, "t1")["ingest_graphiti_source_revision_sha256"] = "b" * 64
    assert semantic_digest(source, NS) == semantic_digest(target, NS)

    _node(target, "e1")["labels"] = ["Person"]
    assert semantic_digest(source, NS) != semantic_digest(target, NS)


def test_replay_digest_matches_edge_score_precision_and_traversal_stamp_across_engines():
    source = _source()
    target = copy.deepcopy(source)
    source.edges[0][3].update(similarity=0.8333333333333333, weight=0.8333333333333333, last_traversed=T0)
    target.edges[0][3].update(
        similarity=0.833333333333333, weight=0.833333333333333, last_traversed="2026-01-01T00:00:00Z"
    )
    assert semantic_digest(source, NS) == semantic_digest(target, NS)
    target.edges[0][3]["similarity"] = 0.83
    assert semantic_digest(source, NS) != semantic_digest(target, NS)
    target.edges[0][3]["similarity"] = 0.833333333333333
    del target.edges[0][3]["last_traversed"]
    assert semantic_digest(source, NS) != semantic_digest(target, NS)
