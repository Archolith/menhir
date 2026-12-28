"""Self-contained FalkorDBLite query/write helpers for memory reads and structural dirtying.

Pure FalkorDB 4.22.1 Cypher: no ``datetime()``/``duration()`` temporal functions and no
``CALL () { ... }`` or ``EXISTS { MATCH ... }`` subqueries. Instants are canonical UTC
ISO-8601 strings (``encode_instant`` / ``falkor_now``), so every temporal comparison here is
a plain lexicographic string comparison and every "now + delta" is computed in Python.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from menhir.domain.episode_nodes import menhir_queue_episode_cypher
from menhir.domain.namespace import (
    namespace_spellings,
    same_memory_scope_cypher,
    same_memory_scope_params,
    tenant_scope_cypher,
    tenant_scope_params,
    tenant_scope_prefilter_cypher,
    verified_memory_scope_cypher,
)
from menhir.domain.recall_visibility import memory_retired_cypher
from menhir.domain.structural_memory import non_structural_memory_cypher
from menhir.domain.timeline import timeline_instant
from menhir.domain.verbatim_skip_status import effective_state_cypher
from menhir.infrastructure.base.graph_reads import (
    entity_not_tombstoned_cypher,
    entity_not_withheld_cypher,
)
from menhir.infrastructure.cypher import EPISODE_NOT_ERASED, non_derived_view_cypher
from menhir.infrastructure.cypher_dialect import FALKOR
from menhir.infrastructure.erasure_fence_cypher import episode_erasure_filter_cypher
from menhir.infrastructure.falkor import encode_instant
from menhir.infrastructure.falkor_backend.clock import falkor_cutoff, falkor_now
from menhir.infrastructure.memory_queries import (
    STALE_PENDING_CONFLICT_SECONDS,
    admission_provenance_state,
)
from menhir.infrastructure.timeline_read_guards import (
    timeline_anchor_prefix_cypher,
    timeline_page_admission_cypher,
    timeline_return_cypher,
    timeline_subject_where_cypher,
)

if TYPE_CHECKING:
    from menhir.infrastructure.falkor import FalkorLiteRepository

# Timeline cursor keys are normalized with encode_instant (_canonical_timeline_instant).
# Use its stored-time spelling for missing created_at so a cursor taken from that row
# compares equal.
_EPOCH = encode_instant("1970-01-01T00:00:00Z")

_NEIGHBOR_RETURN = (
    "n.uuid AS uuid, n.content AS content, n.source AS source, n.session_id AS session_id, "
    "toString(coalesce(n.reference_time, n.created_at)) AS reference_time, 0.0 AS cosine"
)

def _episode_retired(variable: str) -> str:
    return memory_retired_cypher(
        variable, protection_checked_by_caller=True, native=True, mentioning_episodes="[]"
    )


def _canonical_instant(value: Any) -> str | None:
    """Normalise an ISO-8601 instant to the canonical FalkorDBLite string form."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return encode_instant(parsed.astimezone(UTC))


def _iso_or_none(value: Any) -> str | None:
    """Pass an already-canonical stored instant through, mapping blank/absent to None."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _shift_instant(value: Any, delta: timedelta) -> str | None:
    """Return ``value + delta`` as a canonical instant string, or None when absent."""
    canonical = _canonical_instant(value)
    if canonical is None:
        return None
    try:
        parsed = datetime.fromisoformat(canonical.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return encode_instant(parsed.astimezone(UTC) + delta)


def _latest_instant(values: list[str | None]) -> str | None:
    """The lexicographically greatest of the given canonical instants, ignoring None."""
    present = [value for value in values if value]
    return max(present) if present else None


def _timeline_match(subject_uuid: str | None) -> str:
    """MENTIONS join when a subject thread is requested, plain episodes otherwise."""
    if subject_uuid:
        return "(s:Entity {uuid:$subject_uuid})<-[:MENTIONS]-(n:Episodic)"
    return "(n:Episodic)"


def _episodic_visibility_falkor(variable: str = "n", *, include_retired: bool = False) -> str:
    """FalkorDB-native recall visibility for :Episodic nodes (no EXISTS or pattern comprehension)."""
    retired = "" if include_retired else f"AND NOT {_episode_retired(variable)} "
    return (
        f"coalesce({variable}.scope, 'PERSISTENT') <> 'CANDIDATE' "
        f"AND coalesce({variable}.freshness, 'ACTIVE') <> 'GONE' "
        f"{retired}"
        f"AND NOT coalesce({variable}.is_view, false)"
    )


def _timeline_episode_where(*, namespace: str | None, params: dict[str, Any]) -> list[str]:
    """The visible-episode predicates shared by `timeline_page_falkor` and `timeline_anchor_falkor`."""
    where = [
        "n.valid_at IS NOT NULL",
        "coalesce(n.processing_state, '') <> 'FAILED'",
        non_structural_memory_cypher("n"),
        _episodic_visibility_falkor("n", include_retired=True),
        entity_not_withheld_cypher("n"),
    ]
    params.update(tenant_scope_params(namespace))
    params.update(same_memory_scope_params())
    if namespace_spellings(namespace) is not None:
        where.insert(0, tenant_scope_prefilter_cypher("n"))
    where.append(verified_memory_scope_cypher("n"))
    return where


def mark_structure_files_dirty_falkor_detail(
    repo: FalkorLiteRepository,
    paths: list[str],
    project: str | None,
    op: str,
    after_hash: str | None,
    mtime: str | None,
    source_client: str | None,
) -> tuple[int, str | None]:
    """Flag structural file entities for ``paths`` as dirty and return ``(matched, matched_project)``.

    When ``project`` is ``None``, the ambiguity check and dirty write run in a single atomic
    Cypher statement so matching files are marked only when they all belong to one project.
    """
    if not paths:
        return 0, None
    if project is None:
        rows = repo.execute(
            """
            MATCH (f:Entity {structure_role: 'file'})
            WHERE f.structure_path IN $paths
            WITH collect(f) AS files,
                 collect(DISTINCT f.structure_project) AS projects,
                 count(DISTINCT coalesce(f.structure_project, '')) AS nproj
            WHERE nproj = 1
            UNWIND files AS f
            SET f.structure_dirty = true,
                f.dirty_at = $dirty_at,
                f.last_event_op = $op,
                f.last_event_after_hash = $after_hash,
                f.last_event_mtime = $mtime,
                f.last_event_source_client = $source_client
            RETURN count(f) AS matched, head(projects) AS matched_project
            """,
            params={
                "paths": list(paths),
                "op": op,
                "after_hash": after_hash,
                "mtime": mtime,
                "source_client": source_client,
                "dirty_at": falkor_now(),
            },
        )
        if not rows:
            return 0, None
        matched = int(rows[0].get("matched") or 0)
        matched_project = rows[0].get("matched_project") if matched > 0 else None
        return matched, (str(matched_project) if matched_project else None)

    rows = repo.execute(
        """
        UNWIND $paths AS p
        MATCH (f:Entity {structure_role: 'file', structure_path: p})
        WHERE f.structure_project = $project
        SET f.structure_dirty = true,
            f.dirty_at = $dirty_at,
            f.last_event_op = $op,
            f.last_event_after_hash = $after_hash,
            f.last_event_mtime = $mtime,
            f.last_event_source_client = $source_client
        RETURN count(f) AS matched
        """,
        params={
            "paths": list(paths),
            "project": project,
            "op": op,
            "after_hash": after_hash,
            "mtime": mtime,
            "source_client": source_client,
            "dirty_at": falkor_now(),
        },
    )
    matched = int(rows[0]["matched"]) if rows else 0
    return matched, (project if matched > 0 else None)


def mark_structure_files_dirty_falkor(
    repo: FalkorLiteRepository,
    paths: list[str],
    project: str | None,
    op: str,
    after_hash: str | None,
    mtime: str | None,
    source_client: str | None,
) -> int:
    """Flag the structural file entities for ``paths`` as dirty after a filesystem event."""
    return mark_structure_files_dirty_falkor_detail(
        repo, paths, project, op, after_hash, mtime, source_client
    )[0]


def mark_structure_files_dirty_unknown_project_falkor_detail(
    repo: FalkorLiteRepository,
    paths: list[str],
    project: str,
    op: str,
    after_hash: str | None,
    mtime: str | None,
    source_client: str | None,
) -> tuple[bool, int, str | None]:
    """Dirty files for ``project`` only when that project has no structural entities yet.

    Returns ``(project_known, matched, matched_project)``: ``project_known`` is True when the
    project already owns structural entities (nothing is written). Eligibility, ambiguity,
    and the dirty write are evaluated together in a single native command.
    """
    rows = repo.execute(
        """
        MATCH (k:Entity {structure_project: $project})
        WHERE k.structure_path IS NOT NULL
        WITH count(k) > 0 AS known
        OPTIONAL MATCH (f:Entity {structure_role: 'file'})
        WHERE NOT known AND f.structure_path IN $paths
        WITH known, collect(f) AS files,
             collect(DISTINCT f.structure_project) AS projects,
             count(DISTINCT coalesce(f.structure_project, '')) AS nproj
        WITH known, files, projects, NOT known AND nproj = 1 AS can_mark
        FOREACH (f IN CASE WHEN can_mark THEN files ELSE [] END |
            SET f.structure_dirty = true,
                f.dirty_at = $dirty_at,
                f.last_event_op = $op,
                f.last_event_after_hash = $after_hash,
                f.last_event_mtime = $mtime,
                f.last_event_source_client = $source_client
        )
        RETURN known,
               CASE WHEN can_mark THEN size(files) ELSE 0 END AS matched,
               CASE WHEN can_mark THEN head(projects) ELSE null END AS matched_project
        """,
        params={
            "project": project,
            "paths": list(paths),
            "op": op,
            "after_hash": after_hash,
            "mtime": mtime,
            "source_client": source_client,
            "dirty_at": falkor_now(),
        },
    )
    if not rows:
        return False, 0, None
    row = rows[0]
    known = bool(row.get("known"))
    matched = int(row.get("matched") or 0)
    matched_project = row.get("matched_project") if matched > 0 else None
    return known, matched, (str(matched_project) if matched_project else None)


def mark_structure_files_dirty_unknown_project_falkor(
    repo: FalkorLiteRepository,
    paths: list[str],
    project: str,
    op: str,
    after_hash: str | None,
    mtime: str | None,
    source_client: str | None,
) -> tuple[bool, int]:
    """Dirty files for ``project`` only when that project has no structural entities yet."""
    known, matched, _ = mark_structure_files_dirty_unknown_project_falkor_detail(
        repo, paths, project, op, after_hash, mtime, source_client
    )
    return (known, matched)


def get_session_episode_neighbors_falkor(
    repo: Any,
    session_id: str,
    anchor_uuid: str,
    *,
    window: int = 2,
    namespace: str | None = None,
    sources: Sequence[str] | None = None,
) -> list[dict[str, object]]:
    """Up to ``+-window`` adjacent queue :Episodic turns around the anchor in ``session_id``.

    Two bounded queries (one per side of the anchor) replace the ``CALL (anchor, anchor_ts)
    { ... }`` subqueries of the Neo4j shape, so long sessions never transfer whole.
    """
    safe_window = max(0, min(int(window), 5))
    if not session_id or not anchor_uuid or safe_window <= 0:
        return []

    where = [
        "n.session_id = $session_id",
        menhir_queue_episode_cypher("n"),
        "n.processing_state IS NOT NULL",
        "n.processing_state <> 'FAILED'",
        EPISODE_NOT_ERASED,
        non_structural_memory_cypher("n"),
        _episodic_visibility_falkor("n"),
    ]
    params: dict[str, Any] = {
        "session_id": session_id,
        "anchor_uuid": anchor_uuid,
        "window": safe_window,
        **tenant_scope_params(namespace),
    }
    if sources is not None:
        where.append("n.source IN $sources")
        params["sources"] = list(sources)
    if namespace_spellings(namespace) is not None:
        where.insert(0, tenant_scope_prefilter_cypher("n"))
    where.append(verified_memory_scope_cypher("n"))
    base_where = " AND ".join(where)

    anchor_where = [
        "anchor.uuid = $anchor_uuid",
        "anchor.session_id = $session_id",
        entity_not_tombstoned_cypher("anchor"),
    ]
    if namespace_spellings(namespace) is not None:
        anchor_where.insert(0, tenant_scope_prefilter_cypher("anchor"))
    anchor_where.append(verified_memory_scope_cypher("anchor"))

    anchor_rows = repo.execute(
        f"""
        MATCH (anchor:Episodic)
        WHERE {" AND ".join(anchor_where)}
        {episode_erasure_filter_cypher("anchor")}
        RETURN coalesce(anchor.created_at, anchor.reference_time) AS anchor_ts
        LIMIT 1
        """,
        params=params,
    )
    anchor_ts = anchor_rows[0].get("anchor_ts") if anchor_rows else None
    if anchor_ts is None:
        return []
    params["anchor_ts"] = anchor_ts

    before_rows = repo.execute(
        f"""
        MATCH (n:Episodic)
        WHERE {base_where}
          AND (coalesce(n.created_at, n.reference_time) < $anchor_ts
               OR (coalesce(n.created_at, n.reference_time) = $anchor_ts
                   AND toString(n.uuid) < $anchor_uuid))
        {episode_erasure_filter_cypher("n")}
        WITH n
        ORDER BY coalesce(n.created_at, n.reference_time) DESC, n.uuid DESC
        LIMIT $window
        RETURN {_NEIGHBOR_RETURN}
        """,
        params=params,
    )
    after_rows = repo.execute(
        f"""
        MATCH (n:Episodic)
        WHERE {base_where}
          AND (coalesce(n.created_at, n.reference_time) > $anchor_ts
               OR (coalesce(n.created_at, n.reference_time) = $anchor_ts
                   AND toString(n.uuid) > $anchor_uuid))
        {episode_erasure_filter_cypher("n")}
        WITH n
        ORDER BY coalesce(n.created_at, n.reference_time) ASC, n.uuid ASC
        LIMIT $window
        RETURN {_NEIGHBOR_RETURN}
        """,
        params=params,
    )
    return list(reversed(before_rows)) + list(after_rows)


def _canonical_timeline_instant(value: str | None) -> str | None:
    return encode_instant(timeline_instant("timeline boundary", value)) if value is not None else None


def timeline_page_falkor(
    repo: Any,
    *,
    namespace: str | None,
    subject_uuid: str | None = None,
    after: tuple[str, str | None, str] | None = None,
    before: tuple[str, str | None, str] | None = None,
    window_from: str | None = None,
    window_to: str | None = None,
    limit: int,
) -> list[dict[str, Any]]:
    """One page of the recorded-time total order over visible episodes.

    Order key is ``(n.valid_at, coalesce(n.created_at, epoch), n.uuid)`` compared as canonical
    instant strings. ``before`` queries DESC with LIMIT and the rows are reversed so the caller
    always receives ASC. Read-only.
    """
    safe_limit = max(1, min(int(limit), 50))
    params: dict[str, Any] = {
        "limit": safe_limit,
        "epoch": _EPOCH,
        "subject_uuid": subject_uuid,
    }
    where = _timeline_episode_where(namespace=namespace, params=params)
    if subject_uuid:
        where.extend((
            non_derived_view_cypher("s"), timeline_subject_where_cypher(FALKOR),
        ))
    if after is not None:
        where.append(
            "(toString(n.valid_at) > $after_valid_at "
            "OR (n.valid_at = $after_valid_at AND "
            "(coalesce(n.created_at, $epoch) > coalesce($after_created_at, $epoch) OR "
            "(coalesce(n.created_at, $epoch) = coalesce($after_created_at, $epoch) AND "
            "toString(n.uuid) > $after_uuid))))"
        )
        params["after_valid_at"] = _canonical_timeline_instant(after[0])
        params["after_created_at"] = _canonical_timeline_instant(after[1])
        params["after_uuid"] = after[2]
    if before is not None:
        where.append(
            "(toString(n.valid_at) < $before_valid_at "
            "OR (n.valid_at = $before_valid_at AND "
            "(coalesce(n.created_at, $epoch) < coalesce($before_created_at, $epoch) OR "
            "(coalesce(n.created_at, $epoch) = coalesce($before_created_at, $epoch) AND "
            "toString(n.uuid) < $before_uuid))))"
        )
        params["before_valid_at"] = _canonical_timeline_instant(before[0])
        params["before_created_at"] = _canonical_timeline_instant(before[1])
        params["before_uuid"] = before[2]
    if window_from is not None:
        where.append("toString(n.valid_at) >= $window_from")
        params["window_from"] = _canonical_timeline_instant(window_from)
    if window_to is not None:
        where.append("toString(n.valid_at) <= $window_to")
        params["window_to"] = _canonical_timeline_instant(window_to)
    desc = before is not None
    direction = "DESC" if desc else "ASC"
    query = f"""
        MATCH {_timeline_match(subject_uuid)}
        WHERE {" AND ".join(where)}
        {timeline_page_admission_cypher(FALKOR, subject=bool(subject_uuid), retired_cypher=_episode_retired)}
        RETURN {timeline_return_cypher(_episode_retired)}
        ORDER BY n.valid_at {direction},
                 coalesce(n.created_at, $epoch) {direction},
                 n.uuid {direction}
        LIMIT $limit
    """
    rows = repo.execute(query, params=params)
    if desc:
        rows.reverse()
    return rows


def timeline_anchor_falkor(
    repo: Any,
    *,
    uuid: str,
    namespace: str | None,
    subject_uuid: str | None = None,
) -> dict[str, Any] | None:
    """The anchor episode for ``around`` navigation, only if it is visible.

    ``uuid`` may be the Graphiti episode uuid or the memory's receipt uuid; a receipt resolves
    through ``resolved_episode_uuid`` only when that queue node is itself visible, non-FAILED
    and in the caller's silo. Read-only.
    """
    params: dict[str, Any] = {
        "anchor_uuid": uuid,
        "epoch": _EPOCH,
        "subject_uuid": subject_uuid,
    }
    where = _timeline_episode_where(namespace=namespace, params=params)
    if subject_uuid:
        where.extend((
            non_derived_view_cypher("s"), timeline_subject_where_cypher(FALKOR),
        ))
    where.append("n.uuid = target_uuid")
    where.append(
        f"(a.resolved_episode_uuid IS NULL OR {same_memory_scope_cypher('a', 'n', dialect=FALKOR)})"
    )
    query = f"""
        {timeline_anchor_prefix_cypher()}
        MATCH {_timeline_match(subject_uuid)}
        WHERE {" AND ".join(where)}
        {timeline_page_admission_cypher(FALKOR, subject=bool(subject_uuid), retired_cypher=_episode_retired)}
        RETURN {timeline_return_cypher(_episode_retired)}
        LIMIT 1
    """
    rows = repo.execute(query, params=params)
    return rows[0] if rows else None


def fetch_memory_overview_falkor(repo: Any, namespace: str | None = None) -> dict[str, Any]:
    """High-level graph counts, optionally scoped to one silo.

    FalkorDBLite shape of ``MemoryQueryRepository.fetch_memory_overview``: the skip-projection
    lookup is a plain ``OPTIONAL MATCH`` + ``head(collect(...))``, the stale-pending cutoff is a
    canonical instant parameter instead of ``datetime() - duration(...)``, and the two
    ``:TurnEvidence`` counts run as separate simple statements instead of ``CALL () { ... }``.
    ``latest_conflict_attention_at`` is assembled in Python from the unresolved and stale-pending
    maxima, because FalkorDBLite has no instant arithmetic.
    """
    params: dict[str, Any] = {
        "stale_cutoff": falkor_cutoff(seconds=STALE_PENDING_CONFLICT_SECONDS),
    }
    node_filter = ""
    if namespace_spellings(namespace) is not None:
        node_filter = f" AND {tenant_scope_cypher('n')}"
        params.update(tenant_scope_params(namespace))

    rows = repo.execute(
        f"""
        MATCH (n)
        WHERE (n:Entity OR n:Episodic){node_filter}
        OPTIONAL MATCH (p:Episodic)
        WHERE n.extraction_skipped_for IS NOT NULL AND p.uuid = n.extraction_skipped_for
        WITH n, head(collect(p)) AS p
        OPTIONAL MATCH (n)-[:MENTIONS]->(rv:Entity)
        WHERE coalesce(rv.is_view, false)
          AND coalesce(rv.view_current, rv.qs_current, true)
          AND NOT coalesce(rv.retired, false)
        WITH n, p, count(rv) AS retaining_views
        WITH n, {effective_state_cypher("n", "p")} AS effective_state,
             CASE WHEN n:Entity AND n.conflict_group_id IS NOT NULL
                  THEN ({non_derived_view_cypher("n")} AND retaining_views = 0)
                  ELSE false END AS conflict_live,
             coalesce(n.conflict_pending_since, n.conflict_created_at) AS pending_since
        RETURN count(n) AS total_memories,
               count(CASE WHEN n:Entity THEN 1 END) AS entity_count,
               count(CASE WHEN n:Episodic THEN 1 END) AS episode_count,
               count(CASE WHEN coalesce(n.user_flagged, false) THEN 1 END) AS flagged_count,
               count(CASE WHEN n.scope = 'SESSION' THEN 1 END) AS session_count,
               count(CASE WHEN n.scope = 'PERSISTENT' THEN 1 END) AS persistent_count,
               count(CASE WHEN n.scope = 'PROMOTED' THEN 1 END) AS promoted_count,
               count(CASE WHEN n:Episodic AND effective_state = 'PENDING' THEN 1 END)
                   AS pending_count,
               count(CASE WHEN n:Episodic AND effective_state = 'ENRICHING' THEN 1 END)
                   AS enriching_count,
               count(CASE WHEN n:Episodic AND effective_state = 'READY'
                              AND {menhir_queue_episode_cypher("n")} THEN 1 END)
                   AS ready_count,
               count(CASE WHEN n:Episodic AND effective_state = 'FAILED' THEN 1 END)
                   AS failed_count,
               max(CASE WHEN n:Episodic AND effective_state = 'FAILED'
                        THEN n.processing_completed_at END) AS latest_failed_at,
               count(DISTINCT CASE WHEN conflict_live
                                    AND n.conflict_status = 'pending_llm_review'
                                   THEN n.conflict_group_id END) AS pending_conflict_groups,
               min(CASE WHEN conflict_live AND n.conflict_status = 'pending_llm_review'
                        THEN pending_since END) AS oldest_pending_conflict_at,
               count(DISTINCT CASE WHEN conflict_live AND n.conflict_status = 'unresolved'
                                   THEN n.conflict_group_id END) AS unresolved_conflict_groups,
               count(DISTINCT CASE WHEN conflict_live
                                    AND n.conflict_status = 'pending_llm_review'
                                    AND pending_since < $stale_cutoff
                                   THEN n.conflict_group_id END) AS stale_pending_conflict_groups,
               max(CASE WHEN conflict_live AND n.conflict_status = 'unresolved'
                        THEN CASE WHEN n.conflict_confirmed_at IS NOT NULL
                                       AND (n.conflict_created_at IS NULL
                                            OR toString(n.conflict_confirmed_at) > toString(n.conflict_created_at))
                                  THEN n.conflict_confirmed_at ELSE n.conflict_created_at END
                    END) AS latest_unresolved_at,
               max(CASE WHEN conflict_live AND n.conflict_status = 'pending_llm_review'
                        AND pending_since < $stale_cutoff
                        THEN pending_since END) AS latest_stale_pending_since
        """,
        params=params,
    )

    # :TurnEvidence is neither :Entity nor :Episodic, so it cannot be folded into the CASE
    # aggregation above. :TurnEvidence carries no group_id, so the shared predicate reads only its
    # `namespace`; a turn stored with none (pre-#170) belongs to the default silo.
    admission_params = tenant_scope_params(namespace)
    turn_scope = tenant_scope_cypher("t")
    turn_rows = repo.execute(
        f"MATCH (t:TurnEvidence) WHERE {turn_scope} RETURN count(t) AS cnt",
        params=admission_params,
    )
    edge_rows = repo.execute(
        f"MATCH ()-[r:ADMITTED_ON]->(t:TurnEvidence) WHERE {turn_scope} RETURN count(r) AS cnt",
        params=admission_params,
    )
    turn_evidence_count = int(turn_rows[0]["cnt"]) if turn_rows else 0
    admission_edge_count = int(edge_rows[0]["cnt"]) if edge_rows else 0

    overview = dict(rows[0]) if rows else {
        "total_memories": 0,
        "entity_count": 0,
        "episode_count": 0,
        "flagged_count": 0,
        "session_count": 0,
        "persistent_count": 0,
        "promoted_count": 0,
        "pending_count": 0,
        "enriching_count": 0,
        "ready_count": 0,
        "failed_count": 0,
        "latest_failed_at": None,
        "pending_conflict_groups": 0,
        "oldest_pending_conflict_at": None,
        "unresolved_conflict_groups": 0,
        "stale_pending_conflict_groups": 0,
        "latest_conflict_attention_at": None,
    }
    overview["latest_failed_at"] = _iso_or_none(overview.get("latest_failed_at"))
    overview["pending_conflict_groups"] = int(overview.get("pending_conflict_groups") or 0)
    overview["oldest_pending_conflict_at"] = _iso_or_none(
        overview.get("oldest_pending_conflict_at")
    )
    overview["unresolved_conflict_groups"] = int(overview.get("unresolved_conflict_groups") or 0)
    overview["stale_pending_conflict_groups"] = int(
        overview.get("stale_pending_conflict_groups") or 0
    )
    # When a group began needing attention: a member's confirmation (or detection, for a PROMOTED
    # pair or a pre-stamp graph), or a pending member going stale. A new conflict needing
    # attention moves this past an acknowledgement.
    unresolved_at = _iso_or_none(overview.pop("latest_unresolved_at", None))
    stale_since = _iso_or_none(overview.pop("latest_stale_pending_since", None))
    stale_attention = _shift_instant(stale_since, timedelta(seconds=STALE_PENDING_CONFLICT_SECONDS))
    overview["latest_conflict_attention_at"] = _latest_instant([unresolved_at, stale_attention])
    overview["turn_evidence_count"] = turn_evidence_count
    overview["admission_edge_count"] = admission_edge_count
    overview["admission_provenance"] = admission_provenance_state(
        turn_evidence_count=turn_evidence_count,
        admission_edge_count=admission_edge_count,
    )
    return overview
