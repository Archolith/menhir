"""``write_approved_candidate``: the one fenced statement that writes an approved candidate.

Design ``design-e3-approval-saga.md`` Revision 2; spec ``spec-e3b.md`` sections 1-2. Approving a
structured candidate is ONE Cypher statement run under the erasure copy fence
(:func:`menhir.infrastructure.publish_fence.execute_copy_fenced`): it matches the candidate by
``approval_token``, matches the subject as an ordinary entity, creates the single evidence
fresh-insert MERGE semantics, and marks the candidate approved: it keeps ``scope='CANDIDATE'``
and sets ``approval_state='done'``, so the node stays hidden from lists and recall. One statement
is atomic on both engines, so the rows appear exactly when the candidate is marked done.

``services/candidate_approval.py`` runs the state machine that calls this.

The statement is built once by :func:`_write_candidate_cypher`, which renders the engine-specific
fragments the same way ``_record_cypher`` in ``typed_assertion_models`` does (``now``, the
``valid_at``/``learned_at`` wrapping, the embedding, and the marker check). The per-row query
parameters come from the SHARED ``_to_params`` builder ``record_assertion`` uses, so the two write
paths cannot drift.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from menhir.domain.candidate_write import CandidateWrite, turn_evidence_metadata
from menhir.domain.namespace import (
    normalize_namespace,
    stamped_namespace,
    tenant_scope_cypher,
    tenant_scope_params,
)
from menhir.domain.secret_scrub import ensure_scrubbed
from menhir.domain.structural_memory import non_structural_memory_cypher
from menhir.infrastructure.cypher import non_derived_view_cypher
from menhir.infrastructure.cypher_dialect import CypherDialect, dialect_for
from menhir.infrastructure.erasure_fence_cypher import marker_absent_for_param_cypher
from menhir.infrastructure.falkor_instant import encode_instant
from menhir.infrastructure.publish_fence import CopyFenced, execute_copy_fenced
from menhir.infrastructure.turn_evidence_repository_core import (
    _namespace_scoped_key,
    derive_prompt_hash,
)
from menhir.infrastructure.typed_assertion_repair_repository import (
    TypedAssertionRepairMixin,
)

__all__ = ["write_approved_candidate"]

#: The evidence role/declarant the approval's ``:TurnEvidence`` carries (the approver's approved
#: quote), matching ``record_turn_evidence``'s default producer.
_EVIDENCE_ROLE = "user"
#: The evidence ``source_kind`` for an approval: the text is a quote the agent captured, approved by
#: a human. Mirrors the ``agent_quoted`` kind ``record_turn_evidence`` stores.
_EVIDENCE_SOURCE_KIND = "agent_quoted"


def _marker_prefix(*, turn_id_param: str, dialect: CypherDialect, carry: str) -> str:
    """The no-ErasureMarker-on-the-evidence-turn guard, dialect-correct.

    On Neo4j it is the shared ``marker_absent_for_param_cypher`` predicate. FalkorDB has no
    existential subquery, so an ``OPTIONAL MATCH`` of the marker is projected with ``count`` and filtered,
    exactly like ``_record_cypher``'s native ``marker_prefix``. ``carry`` names the variables kept
    across the ``WITH``.
    """
    if dialect.native:
        return (
            f"OPTIONAL MATCH (_em:ErasureMarker {{subject_uuid: ${turn_id_param}}})\n"
            f"WITH {carry}, count(_em) AS _em_cnt\n"
            "WHERE _em_cnt = 0\n"
        )
    return (
        f"WITH {carry}\n"
        f"WHERE {marker_absent_for_param_cypher(turn_id_param)}\n"
    )


#: The binding compare-and-set the candidate must pass (spec-e3c1 step 2): state, token, and the
#: subject and epoch the claim stored.
_BINDING_CHECK = """c.approval_state = 'binding'
  AND c.approval_token = $approval_token
  AND c.approval_subject_uuid = $subject_uuid
  AND c.approval_erasure_epoch = $read_epoch"""


def _candidate_guard(dialect: CypherDialect) -> str:
    """The binding re-check, dialect-correct.

    Neo4j does not re-check a WHERE after waiting for a lock, so it takes the candidate lock first
    (``_REVIEW_LOCK`` idiom) and re-checks scope and binding state under it. FalkorDB statements
    are atomic on their own: the same checks go in the candidate WHERE.
    """
    if dialect.native:
        return "\n  AND " + _BINDING_CHECK
    return (
        "\nSET c._candidate_review_lock = true\nREMOVE c._candidate_review_lock\nWITH c\n"
        "WHERE c.scope = 'CANDIDATE'\n  AND " + _BINDING_CHECK
    )


def _row_params(write: CandidateWrite, dialect: CypherDialect) -> list[dict[str, Any]]:
    """Per-row query parameters from the SHARED builder ``record_assertion`` uses.

    Never recomputes keys, ``value_norm``/``value_json``, metadata JSON, ranks or embeddings by hand:
    every row goes through :meth:`TypedAssertionRepairMixin.to_params`, so this path and
    ``record_assertion`` cannot drift. FalkorDB stores instants as strings, so they are encoded
    here, as ``record_assertion`` does.
    """
    rows = [TypedAssertionRepairMixin.to_params(assertion) for assertion in write.rows]
    if dialect.native:
        for row in rows:
            for name in ("valid_at", "learned_at"):
                if row.get(name) is not None:
                    row[name] = encode_instant(row[name])
    return rows


def write_approved_candidate(
    neo4j: object,
    *,
    candidate_uuid: str,
    approval_token: str,
    namespace: str | None,
    subject_uuid: str,
    write: CandidateWrite,
    read_epoch: int | None,
    extra_source_uuids: Sequence[str] = (),
) -> dict[str, Any]:
    """Write an approved candidate's rows and flip it, in ONE fenced statement.

    Runs under :func:`execute_copy_fenced` (fence lock, epoch vs ``read_epoch``, no ErasureMarker on
    the candidate, the subject or the evidence turn, and no ``rederive_pending`` on the candidate or
    the extra sources). The subject is an anchor, so its flag does not refuse. Its name is copied
    into ``subject_display``: that is safe because the name is read after the claim's epoch, a
    flagged or erased subject is hidden from that read, and an erase keeps entity names. Returns
    ``{"status": "written", "assertion_ids": [...]}``, ``{"status": "not_written"}`` when there is
    no stored epoch or the statement matched nothing (a retry after success, a wrong token, a
    non-``binding`` state, or a merged-away subject), or
    ``{"status": "fenced", "reason": <CopyFenced reason>}``.

    The statement is rendered for the repository's dialect the way ``_record_cypher`` does: on
    FalkorDB ``now`` is a bound ``$assertion_now`` param, ``valid_at``/``learned_at`` are encoded
    by :func:`_row_params`, the embedding goes through ``vecf32`` and the marker check
    uses the projected-count form. The statement lives in this function so the erasure writer lint
    sees it next to ``execute_copy_fenced``.
    """
    if read_epoch is None:
        # A claim row with no stored epoch can never satisfy the statement's epoch guard.
        return {"status": "not_written"}
    dialect = dialect_for(neo4j)
    now = dialect.now("assertion_now")
    valid_at = dialect.instant_expression("row.valid_at")
    learned_at = dialect.instant_expression("row.learned_at")
    embedding = (
        "CASE WHEN row.name_embedding IS NULL THEN null ELSE vecf32(row.name_embedding) END"
        if dialect.native else "row.name_embedding"
    )
    marker = _marker_prefix(turn_id_param="turn_id", dialect=dialect, carry="c, n")
    candidate_guard = _candidate_guard(dialect)
    query = f"""
MATCH (c:Entity {{uuid: $candidate_uuid}})
WHERE c.scope = 'CANDIDATE'
  AND {tenant_scope_cypher("c")}{candidate_guard}
MATCH (n:Entity {{uuid: $subject_uuid}})
WHERE {tenant_scope_cypher("n")}
  AND coalesce(n.scope, 'PERSISTENT') IN ['SESSION', 'PERSISTENT']
  AND coalesce(n.freshness, 'ACTIVE') <> 'GONE'
  AND {non_derived_view_cypher("n")}
  AND {non_structural_memory_cypher("n")}
{marker}OPTIONAL MATCH (_ef:EvidenceNamespaceFence {{namespace_key: $namespace_key}})
WITH c, n, _ef
MERGE (te:TurnEvidence {{turn_key: $turn_key}})
  ON CREATE SET
    te.turn_id = $turn_id,
    te.recorded_at = {now},
    te.occurred_at = null,
    te.role = $role,
    te.declarant = $declarant,
    te.text = $evidence_text,
    te.session_id = $session_id,
    te.namespace = $namespace_stamped,
    te.source_kind = $source_kind,
    te.source_id = null,
    te.origin = 'candidate_approval',
    te.source_client = null,
    te.hook_version = null,
    te.cwd = null,
    te.transcript_path = null,
    te.triage_reason = [],
    te.triage_version = null,
    te.prompt_length = $prompt_length,
    te.prompt_hash = $prompt_hash,
    te.prompt_id = null,
    te.metadata = $metadata_json,
    te.evidence_finalized = true,
    te.evidence_generation = coalesce(_ef.generation, 0),
    te._created = true
WITH c, n, te
UNWIND $rows AS row
MERGE (h:TypedAssertionHead {{source_key: row.source_key}})
  ON CREATE SET
    h.created_at = {now}, h.namespace = row.namespace,
    h.subject_uuid = row.subject_uuid, h.claim_key = row.claim_key,
    h.identity_version = row.identity_version
WITH c, n, te, h, row
FOREACH (_ IN CASE WHEN coalesce(row.claim_ordinal, 0) = 0 AND coalesce(row.episode_uuid, '') <> ''
                   THEN [1] ELSE [] END |
    MERGE (rm:TypedReadMarker {{marker_key: 'scalar:' + $turn_id}})
      ON CREATE SET rm.rank = -1, rm.turn_id = $turn_id
    SET rm.write_at = {now})
WITH c, n, te, h, row
MERGE (a:TypedAssertion {{assertion_key: row.assertion_key}})
  ON CREATE SET
    a.assertion_id = randomUuid(), a.recorded_at = {now},
    a.identity_version = row.identity_version,
    a.claim_key = row.claim_key, a.source_key = row.source_key,
    a.subject_uuid = row.subject_uuid, a.subject_display = row.subject_display,
    a.attribute = row.attribute, a.scope = row.scope,
    a.value_kind = row.value_kind, a.unit = row.unit,
    a.operation = row.operation,
    a.value = row.value_norm, a.value_json = row.value_json,
    a.stated_span = row.stated_span, a.span_start = row.span_start, a.span_end = row.span_end,
    a.claim_ordinal = row.claim_ordinal,
    a.episode_uuid = row.episode_uuid,
    a.valid_at = {valid_at}, a.learned_at = {learned_at},
    a.time_basis = row.time_basis,
    a.evidence_tier = row.evidence_tier, a.evidence_rank = row.evidence_rank,
    a.perceiver_version = row.perceiver_version, a.perceiver_rank = row.perceiver_rank,
    a.namespace = row.namespace, a.metadata = row.metadata_json,
    a.absolute_semantics = row.absolute_semantics,
    a.importance = CASE WHEN row.importance = '' THEN null ELSE row.importance END,
    a.count_object = CASE WHEN row.count_object = '' THEN null ELSE row.count_object END,
    a.count_item = CASE WHEN row.count_item = '' THEN null ELSE row.count_item END,
    a.count_action = CASE WHEN row.count_action = '' THEN null ELSE row.count_action END,
    a.activation_pending = {valid_at} > {now},
    a.name_embedding = {embedding}, a.embed_version = row.embed_version,
    a.superseded = false, a.binding_pending = false, a.projection_pending = true,
    a._created = true
MERGE (h)-[:HAS_VERSION]->(a)
MERGE (h)-[:CURRENT]->(a)
MERGE (te)-[:FOUNDS]->(a)
MERGE (n)-[:HAS_ASSERTION]->(a)
WITH c, collect(a.assertion_id) AS ids
SET c.freshness = 'ACTIVE',
    c.approval_state = 'done',
    c.promoted_at = {now}
RETURN ids AS ids
"""
    evidence_text = ensure_scrubbed(write.evidence_text)
    metadata_json = json.dumps(turn_evidence_metadata(candidate_uuid), ensure_ascii=False)
    params: dict[str, Any] = {
        "candidate_uuid": candidate_uuid,
        "approval_token": approval_token,
        "read_epoch": read_epoch,
        "subject_uuid": subject_uuid,
        "turn_key": _namespace_scoped_key(write.turn_key, namespace),
        "namespace_key": normalize_namespace(namespace),
        "turn_id": write.turn_id,
        "role": _EVIDENCE_ROLE,
        "declarant": _EVIDENCE_ROLE,
        "evidence_text": evidence_text[:8000],
        "session_id": "candidate:" + candidate_uuid,
        "namespace_stamped": stamped_namespace(namespace),
        "source_kind": _EVIDENCE_SOURCE_KIND,
        "prompt_length": len(evidence_text),
        "prompt_hash": derive_prompt_hash(evidence_text),
        "metadata_json": metadata_json,
        "rows": _row_params(write, dialect),
        **tenant_scope_params(namespace),
    }
    params.update(dialect.now_params("assertion_now"))

    def work(tx: object) -> list[dict[str, Any]]:
        """Exactly ONE statement via ``tx.execute``; its rows come back on both engines."""
        return list(tx.execute(query, params))

    try:
        rows = execute_copy_fenced(
            neo4j,
            namespace_key=normalize_namespace(namespace),
            read_epoch=read_epoch,
            source_uuids=[candidate_uuid, write.turn_id, *extra_source_uuids],
            anchor_uuids=[subject_uuid],
            work=work,
        )
    except CopyFenced as fenced:
        return {"status": "fenced", "reason": fenced.reason}

    if not rows:
        return {"status": "not_written"}
    assertion_ids = [str(value) for value in (rows[0].get("ids") or []) if value]
    return {"status": "written", "assertion_ids": assertion_ids}
