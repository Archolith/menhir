"""Todo closing, deletion, listing, and fetch.

Part of TodoRepository; composed by menhir.infrastructure.todo_repository.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from menhir.domain.namespace import DEFAULT_NAMESPACE, normalize_namespace
from menhir.domain.todo_location import DEFAULT_TODO_NAMESPACE
from menhir.infrastructure.todo_repository_core import (
    _VALID_STATUSES, TODO_AGE_DAYS_CYPHER, TODO_STALE_AFTER_DAYS, TODO_WITHHELD_KEEP,
    _TODO_SUPERSESSION_EDGE,
)
from menhir.infrastructure.departed_subjects import (
    KIND_NODE,
    departures_for_todo_rows,
    record_departures,
)
from menhir.infrastructure.erasure_fence_cypher import (
    WITHHELD_REASON,
    episode_erasure_lookup_cypher,
    fence_key_cypher,
    row_erasure_gate_cypher,
)
from menhir.infrastructure.withheld_memory import withhold_row

class TodoReadMixin:
    """Todo closing, deletion, listing, and fetch."""

    def close_todo(self, uuid: str) -> bool:
        """Mark a todo as closed. Returns True if it was open and got closed.

        Also completes any linked TEMPORAL reminder node via [:HAS_REMINDER].
        """
        now = datetime.now(timezone.utc).isoformat()
        rows = self.neo4j.execute(
            """
            MATCH (n:Todo {uuid: $uuid})
            WHERE n.status = 'open'
            SET n.status = 'closed', n.closed_at = $now
            WITH n
            OPTIONAL MATCH (n)-[:HAS_REMINDER]->(r:Entity {type: 'TEMPORAL'})
            WHERE r.status = 'open'
            SET r.status = 'completed', r.last_accessed = datetime($now)
            RETURN count(n) AS updated
            """,
            {"uuid": uuid, "now": now},
        )
        return bool(rows and int(rows[0].get("updated", 0)) > 0)

    def delete_todo(self, uuid: str) -> bool:
        """Hard-delete a todo node regardless of status.

        Also detach-deletes any linked TEMPORAL reminder node via [:HAS_REMINDER]
        and every owned :TodoLocation. Locations are value objects owned by the
        todo, so they must not outlive it.

        The Todo and each reminder are recorded with their own fence key BEFORE the
        delete (#895). A missing Todo deletes nothing; a recording failure propagates and
        the delete never runs.
        """
        read_rows = self.neo4j.execute(
            f"""
            MATCH (n:Todo {{uuid: $uuid}})
            OPTIONAL MATCH (n)-[:HAS_REMINDER]->(r:Entity {{type: 'TEMPORAL'}})
            RETURN n.uuid AS todo_uuid, {fence_key_cypher("n")} AS todo_namespace,
                   r.uuid AS reminder_uuid, {fence_key_cypher("r")} AS reminder_namespace
            """,
            {"uuid": uuid},
        )
        departures = departures_for_todo_rows(read_rows or [])
        if not any(d.kind == KIND_NODE for d in departures):
            return False
        record_departures(departures)
        rows = self.neo4j.execute(
            """
            MATCH (n:Todo {uuid: $uuid})
            OPTIONAL MATCH (n)-[:HAS_REMINDER]->(r:Entity {type: 'TEMPORAL'})
            OPTIONAL MATCH (n)-[:HAS_LOCATION]->(l:TodoLocation)
            WITH n, r, l, count(n) AS found
            DETACH DELETE n, r, l
            RETURN found
            """,
            {"uuid": uuid},
        )
        return bool(rows and int(rows[0].get("found", 0)) > 0)

    def list_todos(
        self,
        *,
        status: str = "open",
        limit: int = 50,
        namespace: str | None = None,
    ) -> list[dict[str, Any]]:
        """List todos filtered by status, sorted by priority then created_at.

        Each row includes an ``age_days`` field, a ``stale`` flag (True if the todo has
        been open for more than 30 days), and ``supersedes_count``.

        ``supersedes_count`` is the discovery half of supersession. `get_todo` renders
        the full lineage, but nothing reaches `get_todo` unless something first says
        there is a lineage to look up -- and this listing (plus the session-start hook
        and the bootstrap recall, which both call it) is where an agent actually meets a
        todo. A todo that is a refile carries prior context under a uuid the agent would
        otherwise never ask for. A count rather than the uuids: listings are token-
        sensitive, and the marker only needs to be enough to prompt the drill-down.

        ``namespace`` is opt-in: omitting it lists every silo (the historical
        behavior). Supplying one narrows to that silo plus ``DEFAULT_NAMESPACE``,
        so the shared bucket stays visible rather than a pinned client seeing
        nothing.
        """
        safe_status = status if status in _VALID_STATUSES else "open"
        safe_limit = max(1, min(limit, 200))
        namespaces = (
            [normalize_namespace(namespace), DEFAULT_NAMESPACE] if namespace else None
        )
        rows = self.neo4j.execute(
            f"""
            MATCH (n:Todo)
            WHERE n.status = $status
              AND ($namespaces IS NULL OR n.namespace IN $namespaces)
            {row_erasure_gate_cypher("n", "n")}
            WITH n, {TODO_AGE_DAYS_CYPHER} AS age_days
            OPTIONAL MATCH (pred:Todo)-[:{_TODO_SUPERSESSION_EDGE}]->(n)
            WITH n, age_days, collect(pred.namespace) AS pred_namespaces
            RETURN
                pred_namespaces AS pred_namespaces,
                n.uuid       AS uuid,
                n.content    AS content,
                n.code_ref   AS code_ref,
                n.priority   AS priority,
                n.status     AS status,
                n.source     AS source,
                n.created_at AS created_at,
                n.closed_at  AS closed_at,
                n.due_date   AS due_date,
                n.namespace  AS namespace,
                age_days     AS age_days,
                CASE WHEN age_days > $stale_after THEN true ELSE false END AS stale
            ORDER BY
                CASE n.priority
                    WHEN 'high'   THEN 0
                    WHEN 'normal' THEN 1
                    ELSE               2
                END,
                n.created_at ASC
            LIMIT $limit
            """,
            {
                "status": safe_status,
                "limit": safe_limit,
                "namespaces": namespaces,
                "stale_after": TODO_STALE_AFTER_DAYS,
            },
        )
        # Collapse the predecessor namespaces into a count the renderers can show.
        # Counted in Python, and scoped, for the reason `todo_supersession` gives: the
        # todo visibility rule is "own silo OR default bucket", which is not the rule
        # `tenant_scope_cypher` implements, and hand-writing a fourth tenancy predicate
        # in this file is what CF-127's ratchet exists to stop.
        out = []
        for row in rows:
            record = dict(row)
            pred_namespaces = record.pop("pred_namespaces", None) or []
            record["supersedes_count"] = sum(
                1
                for ns in pred_namespaces
                if namespaces is None or (ns or DEFAULT_TODO_NAMESPACE) in namespaces
            )
            out.append(record)
        return out

    def get_todo(self, uuid: str, *, namespace: str | None = None) -> dict[str, Any] | None:
        """Fetch one todo by uuid with its full, untruncated content and edges.

        ``list_todos`` truncates content to a snippet, so long multi-part todos
        are unreadable through it. This is the read that returns the whole
        record, plus the graph context written at create time: the linked files
        (REFERENCES_FILE), the originating episode (CREATED_FROM), and the
        entities that reference it.

        Returns None when no :Todo has that uuid.

        This is a direct uuid lookup, so ``namespace`` is enforced only when
        supplied -- passing one refuses a todo outside that silo and the shared
        ``DEFAULT_NAMESPACE`` bucket. The namespace is always reported.
        """
        namespaces = (
            [normalize_namespace(namespace), DEFAULT_NAMESPACE] if namespace else None
        )
        rows = self.neo4j.execute(
            """
            MATCH (n:Todo {uuid: $uuid})
            WHERE $namespaces IS NULL OR n.namespace IN $namespaces
            """ + episode_erasure_lookup_cypher("n") + """
            WITH n, """ + WITHHELD_REASON + """ AS withheld
            OPTIONAL MATCH (n)-[:REFERENCES_FILE]->(f:Entity)
            WITH n, withheld, collect(DISTINCT f {.uuid, .structure_path, .structure_project}) AS linked_files
            OPTIONAL MATCH (n)-[:CREATED_FROM]->(ep:Episodic)
            WITH n, withheld, linked_files, head(collect(DISTINCT ep.uuid)) AS episode_uuid,
                 """ + TODO_AGE_DAYS_CYPHER + """ AS age_days
            OPTIONAL MATCH (n)-[:HAS_LOCATION]->(loc:TodoLocation)
            WITH n, withheld, linked_files, episode_uuid, age_days, loc ORDER BY loc.ordinal ASC
            WITH n, withheld, linked_files, episode_uuid, age_days,
                 collect(loc {.project, .path, .kind, .line_start, .line_end,
                              .symbol, .ordinal, .resolution_status,
                              .unresolved_reason}) AS locations
            RETURN
                withheld     AS withheld,
                n.uuid       AS uuid,
                n.content    AS content,
                n.code_ref   AS code_ref,
                n.priority   AS priority,
                n.status     AS status,
                n.source     AS source,
                n.created_at AS created_at,
                n.closed_at  AS closed_at,
                n.due_date   AS due_date,
                n.namespace  AS namespace,
                age_days     AS age_days,
                CASE WHEN age_days > $stale_after THEN true ELSE false END AS stale,
                CASE WHEN size(linked_files) > 0 THEN head(linked_files).structure_path END
                    AS linked_file_path,
                CASE WHEN size(linked_files) > 0 THEN head(linked_files).structure_project END
                    AS linked_file_project,
                linked_files        AS linked_files,
                episode_uuid        AS episode_uuid,
                locations           AS locations
            LIMIT 1
            """,
            {
                "uuid": uuid,
                "namespaces": namespaces,
                "stale_after": TODO_STALE_AFTER_DAYS,
            },
        )
        if not rows:
            return None

        # Inbound links are fetched separately rather than folded into the query
        # above: that chain already collects locations and concerns, and a third
        # collect over an independent relationship multiplies the intermediate
        # rows before aggregation.
        todo = withhold_row(rows[0], TODO_WITHHELD_KEEP)
        linked_files = sorted(
            todo.get("linked_files") or [],
            key=lambda item: (
                str(item.get("structure_project") or ""),
                str(item.get("structure_path") or ""),
                str(item.get("uuid") or ""),
            ),
        )
        todo["linked_files"] = linked_files
        if linked_files:
            todo["linked_file_path"] = linked_files[0].get("structure_path")
            todo["linked_file_project"] = linked_files[0].get("structure_project")
        todo["inbound_links"] = self.todo_inbound_links(uuid, namespaces=namespaces)
        # Fetched separately for the same reason inbound links are: a third and fourth
        # collect over independent relationships would multiply intermediate rows.
        # Same silo filter the todo itself was matched under: a lineage uuid is still
        # an identifier from another namespace, and the shared default bucket is
        # readable from every silo.
        todo["supersession"] = self.todo_supersession(uuid, namespaces)
        return todo
