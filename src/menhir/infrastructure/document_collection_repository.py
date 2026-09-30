"""Named document collection persistence over Neo4j.

Persists validated :class:`~menhir.domain.document_collection.DocumentCollection`
values as one collection state node plus immutable revision snapshots, using the
existing ``execute_write`` transaction adapter. Every identity includes the
explicit namespace; the deterministic ``collection_id`` makes a different name
under the same identity invalid.

This is collection membership storage only: no second lifecycle engine, no
source mutation, no bytes, no acquisition receipts, and no automatic activation.
Constraints are additive and created only by
:meth:`DocumentCollectionRepository.activate`. Failed writes abort inside the
transaction, leaving the coordination epoch, head revision and snapshots
unchanged.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import asdict, replace
from typing import Any

from menhir.domain.document_collection import DocumentCollection, collection_identity
from menhir.domain.namespace import namespace_group_id_error
from menhir.infrastructure.neo4j import Neo4jTransaction

__all__ = [
    "DEFAULT_MAX_MEMBERS",
    "DEFAULT_MAX_SNAPSHOT_BYTES",
    "DOCUMENT_COLLECTION_SCHEMA_QUERIES",
    "DocumentCollectionConflictError",
    "DocumentCollectionCorruptionError",
    "DocumentCollectionRepository",
]


DEFAULT_MAX_MEMBERS = 10000
DEFAULT_MAX_SNAPSHOT_BYTES = 1024 * 1024

_SCHEMA_VERSION = 1

DOCUMENT_COLLECTION_SCHEMA_QUERIES: tuple[str, ...] = (
    "CREATE CONSTRAINT document_collection_state_collection_id_unique IF NOT EXISTS "
    "FOR (s:DocumentCollectionState) REQUIRE s.collection_id IS UNIQUE",
    "CREATE CONSTRAINT document_collection_revision_key_unique IF NOT EXISTS "
    "FOR (r:DocumentCollectionRevision) REQUIRE r.collection_revision_id IS UNIQUE",
)

_STATE_LOCK_QUERY = """
MATCH (s:DocumentCollectionState {collection_id:$collection_id, namespace:$namespace})
SET s.coordination_epoch = coalesce(s.coordination_epoch, 0) + 1
RETURN s.namespace AS namespace,
       s.name AS name,
       s.created_at AS created_at,
       s.schema_version AS schema_version,
       s.head_revision AS head_revision
"""

_SCOPED_SNAPSHOT_QUERY = """
MATCH (s:DocumentCollectionState {collection_id:$collection_id, namespace:$namespace})
OPTIONAL MATCH (r:DocumentCollectionRevision)
WHERE r.collection_id = s.collection_id
  AND r.revision = coalesce($revision, s.head_revision)
RETURN s.namespace AS state_namespace,
       s.name AS state_name,
       s.created_at AS state_created_at,
       s.schema_version AS state_schema_version,
       s.head_revision AS state_head_revision,
       r.collection_revision_id AS collection_revision_id,
       r.collection_id AS revision_collection_id,
       r.namespace AS revision_namespace,
       r.revision AS revision_number,
       r.schema_version AS revision_schema_version,
       r.record_json AS record_json
"""

_SNAPSHOT_QUERY = """
MATCH (r:DocumentCollectionRevision)
WHERE r.collection_id = $collection_id AND r.namespace = $namespace AND r.revision = $revision
RETURN r.collection_revision_id AS collection_revision_id,
       r.collection_id AS collection_id,
       r.namespace AS namespace,
       r.revision AS revision,
       r.schema_version AS schema_version,
       r.record_json AS record_json
"""

_SOURCE_EXISTENCE_QUERY = """
MATCH (src:DocumentSourceState {source_id:$source_id, namespace:$namespace})
RETURN count(src) AS member_count
"""

_SNAPSHOT_FIELDS = (
    "collection_id",
    "namespace",
    "name",
    "created_at",
    "source_ids",
    "revision",
)


class DocumentCollectionConflictError(ValueError):
    """A stale or conflicting request against current stored collection state."""


class DocumentCollectionCorruptionError(RuntimeError):
    """Stored collection data does not match its declared identity or schema."""


def _canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _revision_key(namespace: str, collection_id: str, revision: int) -> str:
    payload = _canonical_json([
        "document-collection-revision-v1",
        namespace,
        collection_id,
        revision,
    ])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _require_namespace(name: str, value: object) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    if not value or value != value.strip():
        raise ValueError(f"{name} must be an explicit non-blank already-stripped token")
    error = namespace_group_id_error(value)
    if error is not None:
        raise ValueError(f"{name} invalid: {error}")
    return value


def _require_nonblank(name: str, value: object) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    if not value.strip():
        raise ValueError(f"{name} must be non-blank")
    return value


def _require_revision(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an int")
    if value < 1:
        raise ValueError(f"{name} must be >= 1")
    return value


def _stored_int(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise DocumentCollectionCorruptionError(f"stored {name} is not an integer")
    return value


def _stored_str(name: str, value: object) -> str:
    if not isinstance(value, str):
        raise DocumentCollectionCorruptionError(f"stored {name} is not a string")
    return value


def _require_exact_keys(payload: object, fields: tuple[str, ...], what: str) -> dict[str, Any]:
    if not isinstance(payload, dict) or set(payload.keys()) != set(fields):
        raise DocumentCollectionCorruptionError(f"stored {what} does not have the exact expected fields")
    return payload


def _strict_json(name: str, raw: object) -> Any:
    """Decode stored JSON strictly, rejecting duplicate object keys."""
    if not isinstance(raw, str):
        raise DocumentCollectionCorruptionError(f"stored {name} is not a JSON string")

    def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise DocumentCollectionCorruptionError(
                    f"stored {name} contains duplicate object keys"
                )
            result[key] = value
        return result

    try:
        def reject_constant(value: str) -> None:
            raise ValueError("non-finite JSON is forbidden")
        return json.loads(raw, object_pairs_hook=_reject_duplicates, parse_constant=reject_constant)
    except (ValueError, RecursionError) as exc:
        raise DocumentCollectionCorruptionError(f"stored {name} is not valid JSON") from exc


def _snapshot_json(collection: DocumentCollection) -> str:
    """Strict canonical JSON snapshot of one immutable collection revision."""
    data = asdict(collection)
    data["source_ids"] = list(data["source_ids"])
    return _canonical_json(data)


def _collection_from_json(raw: object, *, schema_version: int) -> DocumentCollection:
    if schema_version != _SCHEMA_VERSION:
        raise DocumentCollectionCorruptionError(
            f"stored collection snapshot has unfamiliar schema version {schema_version}"
        )
    data = _require_exact_keys(_strict_json("collection snapshot", raw), _SNAPSHOT_FIELDS, "collection snapshot")
    if not isinstance(data["source_ids"], list):
        raise DocumentCollectionCorruptionError("stored collection source_ids must be a list")
    try:
        return DocumentCollection(
            collection_id=data["collection_id"],
            namespace=data["namespace"],
            name=data["name"],
            created_at=data["created_at"],
            source_ids=tuple(data["source_ids"]),
            revision=data["revision"],
        )
    except (TypeError, ValueError) as exc:
        raise DocumentCollectionCorruptionError(
            "stored collection snapshot does not satisfy DocumentCollection"
        ) from exc


def _check_state_row(row: dict[str, Any], *, collection_id: str) -> int:
    """Validate one locked/read state row; return its head revision."""
    if _stored_int("state schema_version", row.get("schema_version")) != _SCHEMA_VERSION:
        raise DocumentCollectionCorruptionError("stored collection state has unfamiliar schema version")
    head = _stored_int("state head_revision", row.get("head_revision"))
    namespace = _stored_str("state namespace", row.get("namespace"))
    if head < 1:
        raise DocumentCollectionCorruptionError("stored collection head_revision is below 1")
    try:
        expected = collection_identity(namespace, _stored_str("state name", row.get("name")))
    except ValueError as exc:
        raise DocumentCollectionCorruptionError("stored collection state metadata is invalid") from exc
    if collection_id != expected:
        raise DocumentCollectionCorruptionError(
            "stored collection identity does not match namespace/name"
        )
    return head


def _check_snapshot_binding(
    collection: DocumentCollection,
    state: dict[str, Any],
    *,
    collection_id: str,
    namespace: str,
    revision: int,
) -> None:
    _check_state_row(state, collection_id=collection_id)
    if (
        collection.collection_id != collection_id
        or collection.namespace != namespace
        or collection.revision != revision
        or state.get("namespace") != namespace
        or collection.name != state.get("name")
        or collection.created_at != state.get("created_at")
    ):
        raise DocumentCollectionCorruptionError(
            "collection snapshot does not match state identity and metadata"
        )


def _check_raw_snapshot_limit(record_json: str, max_snapshot_bytes: int) -> None:
    try:
        size = len(record_json.encode("utf-8"))
    except UnicodeError as exc:
        raise DocumentCollectionCorruptionError("stored snapshot is not valid UTF-8") from exc
    if size > max_snapshot_bytes:
        raise DocumentCollectionCorruptionError("stored collection snapshot exceeds the byte limit")


def _check_stored_snapshot_limits(
    collection: DocumentCollection,
    record_json: str,
    *,
    max_members: int,
    max_snapshot_bytes: int,
) -> None:
    if len(record_json.encode("utf-8")) > max_snapshot_bytes:
        raise DocumentCollectionCorruptionError("stored collection snapshot exceeds the byte limit")
    if len(collection.source_ids) > max_members:
        raise DocumentCollectionCorruptionError("stored collection snapshot exceeds the member limit")


def _lock_state_tx(
    tx: Neo4jTransaction,
    *,
    collection_id: str,
    namespace: str,
) -> dict[str, Any]:
    rows = tx.execute(
        _STATE_LOCK_QUERY,
        {"collection_id": collection_id, "namespace": namespace},
    )
    if not rows:
        raise DocumentCollectionConflictError(
            "collection is unavailable in the requested namespace"
        )
    if len(rows) != 1:
        raise DocumentCollectionCorruptionError("collection state identity is not unique")
    return dict(rows[0])


def _read_snapshot_tx(
    tx: Neo4jTransaction,
    *,
    collection_id: str,
    namespace: str,
    revision: int,
    state: dict[str, Any],
    max_members: int,
    max_snapshot_bytes: int,
) -> DocumentCollection:
    rows = tx.execute(
        _SNAPSHOT_QUERY,
        {"collection_id": collection_id, "namespace": namespace, "revision": revision},
    )
    if len(rows) != 1:
        raise DocumentCollectionCorruptionError(
            f"revision snapshot {revision} for collection {collection_id!r} is missing or duplicated"
        )
    row = rows[0]
    if row.get("collection_revision_id") != _revision_key(namespace, collection_id, revision):
        raise DocumentCollectionCorruptionError("stored revision key does not match the revision identity")
    if row.get("collection_id") != collection_id:
        raise DocumentCollectionCorruptionError("stored revision collection_id does not match the collection")
    if row.get("namespace") != namespace:
        raise DocumentCollectionCorruptionError("snapshot row namespace disagrees")
    if _stored_int("revision number", row.get("revision")) != revision:
        raise DocumentCollectionCorruptionError("stored revision number does not match the snapshot key")
    schema_version = _stored_int("revision schema_version", row.get("schema_version"))
    record_json = _stored_str("revision record_json", row.get("record_json"))
    _check_raw_snapshot_limit(record_json, max_snapshot_bytes)
    collection = _collection_from_json(record_json, schema_version=schema_version)
    _check_stored_snapshot_limits(
        collection, record_json, max_members=max_members, max_snapshot_bytes=max_snapshot_bytes
    )
    _check_snapshot_binding(collection, state, collection_id=collection_id, namespace=namespace, revision=revision)
    return collection


def _merge_revision_snapshot_tx(
    tx: Neo4jTransaction,
    collection: DocumentCollection,
    record_json: str,
    *,
    namespace: str,
) -> DocumentCollection:
    rows = tx.execute(
        """
        MERGE (r:DocumentCollectionRevision {collection_revision_id:$collection_revision_id})
        ON CREATE SET r.collection_id=$collection_id,
                      r.namespace=$namespace,
                      r.revision=$revision,
                      r.schema_version=$schema_version,
                      r.record_json=$record_json,
                      r.created_at=$created_at
        RETURN r.collection_id AS collection_id,
               r.namespace AS namespace,
               r.revision AS revision,
               r.schema_version AS schema_version,
               r.record_json AS record_json
        """,
        {
            "collection_revision_id": _revision_key(namespace, collection.collection_id, collection.revision),
            "collection_id": collection.collection_id,
            "namespace": namespace,
            "revision": collection.revision,
            "schema_version": _SCHEMA_VERSION,
            "record_json": record_json,
            "created_at": collection.created_at,
        },
    )
    if len(rows) != 1:
        raise DocumentCollectionCorruptionError("collection snapshot merge did not resolve exactly one row")
    row = rows[0]
    if row.get("collection_id") != collection.collection_id or row.get("namespace") != namespace:
        raise DocumentCollectionCorruptionError("stored collection snapshot identity does not match")
    if (
        _stored_int("revision number", row.get("revision")) != collection.revision
        or _stored_int("revision schema_version", row.get("schema_version")) != _SCHEMA_VERSION
    ):
        raise DocumentCollectionCorruptionError("stored collection snapshot version does not match")
    stored_json = _stored_str("revision record_json", row.get("record_json"))
    if stored_json != record_json:
        raise DocumentCollectionConflictError(
            "collection snapshot already exists with different content"
        )
    return _collection_from_json(stored_json, schema_version=_SCHEMA_VERSION)


def _advance_head_tx(tx: Neo4jTransaction, *, collection_id: str, current: int, new: int) -> None:
    rows = tx.execute(
        """
        MATCH (s:DocumentCollectionState {collection_id:$collection_id})
        WHERE s.head_revision = $current
        SET s.head_revision = $new
        RETURN s.head_revision AS head_revision
        """,
        {"collection_id": collection_id, "current": current, "new": new},
    )
    if len(rows) != 1 or _stored_int("head_revision", rows[0].get("head_revision")) != new:
        raise DocumentCollectionConflictError("collection head moved during the mutation")


def _require_source_exists_tx(
    tx: Neo4jTransaction,
    *,
    source_id: str,
    namespace: str,
) -> None:
    rows = tx.execute(
        _SOURCE_EXISTENCE_QUERY,
        {"source_id": source_id, "namespace": namespace},
    )
    if len(rows) != 1:
        raise DocumentCollectionCorruptionError("source existence count did not resolve exactly one row")
    member_count = _stored_int("source member_count", rows[0].get("member_count"))
    if member_count == 0:
        raise DocumentCollectionConflictError(
            "source is unavailable in the requested namespace"
        )
    if member_count > 1:
        raise DocumentCollectionCorruptionError("source state identity is not unique")


def _checked_scoped_snapshot(
    row: dict[str, Any],
    *,
    namespace: str,
    collection_id: str,
    requested_revision: int | None,
    max_members: int,
    max_snapshot_bytes: int,
) -> DocumentCollection | None:
    if row.get("state_namespace") is None:
        return None
    if row.get("state_namespace") != namespace:
        return None
    state = {key: row.get("state_" + key) for key in (
        "namespace", "name", "created_at", "schema_version", "head_revision")}
    head = _check_state_row(state, collection_id=collection_id)
    if row.get("collection_revision_id") is None:
        if requested_revision is not None and requested_revision > head:
            return None
        raise DocumentCollectionCorruptionError("stored collection revision snapshot is missing")
    chosen = (
        _stored_int("revision number", row.get("revision_number"))
        if requested_revision is not None
        else head
    )
    if _stored_int("revision number", row.get("revision_number")) != chosen:
        raise DocumentCollectionCorruptionError("snapshot revision disagrees with selected head")
    if chosen < 1:
        raise DocumentCollectionCorruptionError("chosen revision number is below 1")
    if chosen > head:
        return None
    if row.get("collection_revision_id") != _revision_key(namespace, collection_id, chosen):
        raise DocumentCollectionCorruptionError("stored revision key does not match the revision identity")
    if row.get("revision_collection_id") != collection_id or row.get("revision_namespace") != namespace:
        raise DocumentCollectionCorruptionError("stored revision snapshot identity does not match the collection")
    schema_version = _stored_int("revision schema_version", row.get("revision_schema_version"))
    record_json = _stored_str("revision record_json", row.get("record_json"))
    _check_raw_snapshot_limit(record_json, max_snapshot_bytes)
    collection = _collection_from_json(record_json, schema_version=schema_version)
    _check_stored_snapshot_limits(
        collection, record_json, max_members=max_members, max_snapshot_bytes=max_snapshot_bytes
    )
    _check_snapshot_binding(collection, state, collection_id=collection_id, namespace=namespace, revision=chosen)
    if requested_revision is not None and chosen != requested_revision:
        raise DocumentCollectionCorruptionError("snapshot revision disagrees with request")
    return collection


class DocumentCollectionRepository:
    """Neo4j-backed storage for named collections and their immutable revisions."""

    def __init__(
        self,
        neo4j: Any,
        *,
        max_members: int = DEFAULT_MAX_MEMBERS,
        max_snapshot_bytes: int = DEFAULT_MAX_SNAPSHOT_BYTES,
    ) -> None:
        for name, value in (("max_members", max_members), ("max_snapshot_bytes", max_snapshot_bytes)):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        self._neo4j = neo4j
        self._max_members = max_members
        self._max_snapshot_bytes = max_snapshot_bytes

    def activate(self) -> None:
        """Create only the additive DocumentCollection uniqueness constraints."""
        for query in DOCUMENT_COLLECTION_SCHEMA_QUERIES:
            self._neo4j.execute(query)

    def create(self, collection: DocumentCollection) -> DocumentCollection:
        """Persist a revision-1 collection with no members; exact replay returns the current head."""
        if not isinstance(collection, DocumentCollection):
            raise ValueError("collection must be a DocumentCollection")
        if collection.revision != 1:
            raise ValueError("a new collection must be created at revision 1")
        if collection.source_ids:
            raise ValueError("a new collection must have no members")
        record_json = _snapshot_json(collection)
        if len(record_json.encode("utf-8")) > self._max_snapshot_bytes:
            raise ValueError(
                f"collection snapshot exceeds the configured limit of {self._max_snapshot_bytes} bytes"
            )

        def work(tx: Neo4jTransaction) -> DocumentCollection:
            create_nonce = uuid.uuid4().hex
            rows = tx.execute(
                """
                MERGE (s:DocumentCollectionState {collection_id:$collection_id})
                ON CREATE SET s.namespace=$namespace,
                              s.name=$name,
                              s.created_at=$created_at,
                              s.schema_version=$schema_version,
                              s.head_revision=1,
                              s.create_nonce=$create_nonce
                SET s.coordination_epoch = coalesce(s.coordination_epoch, 0) + 1
                RETURN s.namespace AS namespace,
                       s.name AS name,
                       s.created_at AS created_at,
                       s.schema_version AS schema_version,
                       s.head_revision AS head_revision,
                       s.create_nonce AS create_nonce
                """,
                {
                    "collection_id": collection.collection_id,
                    "namespace": collection.namespace,
                    "name": collection.name,
                    "created_at": collection.created_at,
                    "schema_version": _SCHEMA_VERSION,
                    "create_nonce": create_nonce,
                },
            )
            if len(rows) != 1:
                raise DocumentCollectionCorruptionError(
                    "collection state merge did not resolve exactly one row"
                )
            state = dict(rows[0])
            if (
                state.get("namespace") != collection.namespace
                or state.get("name") != collection.name
                or state.get("created_at") != collection.created_at
            ):
                raise DocumentCollectionConflictError(
                    "a collection with this identity already exists with different metadata"
                )
            if _stored_int("state schema_version", state.get("schema_version")) != _SCHEMA_VERSION:
                raise DocumentCollectionCorruptionError(
                    "stored collection state has an unfamiliar schema version"
                )
            if state.get("create_nonce") == create_nonce:
                tx.execute(
                    "MATCH (s:DocumentCollectionState {collection_id:$collection_id}) "
                    "REMOVE s.create_nonce",
                    {"collection_id": collection.collection_id},
                )
                return _merge_revision_snapshot_tx(
                    tx, collection, record_json, namespace=collection.namespace
                )
            head_revision = _stored_int("state head_revision", state.get("head_revision"))
            if head_revision < 1:
                raise DocumentCollectionCorruptionError("stored collection head_revision is below 1")
            first = _read_snapshot_tx(
                tx,
                collection_id=collection.collection_id,
                namespace=collection.namespace,
                revision=1,
                state=state,
                max_members=self._max_members,
                max_snapshot_bytes=self._max_snapshot_bytes,
            )
            if first != collection:
                raise DocumentCollectionConflictError(
                    "the stored first revision differs from the replayed collection"
                )
            if head_revision == 1:
                return first
            return _read_snapshot_tx(
                tx,
                collection_id=collection.collection_id,
                namespace=collection.namespace,
                revision=head_revision,
                state=state,
                max_members=self._max_members,
                max_snapshot_bytes=self._max_snapshot_bytes,
            )

        return self._neo4j.execute_write(work)

    def get(
        self,
        *,
        namespace: str,
        collection_id: str,
        revision: int | None = None,
    ) -> DocumentCollection | None:
        """Return the chosen immutable revision, or the head when none is named."""
        namespace = _require_namespace("namespace", namespace)
        _require_nonblank("collection_id", collection_id)
        if revision is not None:
            _require_revision("revision", revision)
        rows = self._neo4j.execute(
            _SCOPED_SNAPSHOT_QUERY,
            {"collection_id": collection_id, "namespace": namespace, "revision": revision},
        )
        if not rows:
            return None
        if len(rows) != 1:
            raise DocumentCollectionCorruptionError("collection state identity is not unique")
        return _checked_scoped_snapshot(
            dict(rows[0]),
            namespace=namespace,
            collection_id=collection_id,
            requested_revision=revision,
            max_members=self._max_members,
            max_snapshot_bytes=self._max_snapshot_bytes,
        )

    def set_membership(
        self,
        *,
        namespace: str,
        collection_id: str,
        source_id: str,
        present: bool,
        expected_revision: int,
    ) -> DocumentCollection:
        """Add or remove one source member, producing the next immutable revision."""
        namespace = _require_namespace("namespace", namespace)
        _require_nonblank("collection_id", collection_id)
        _require_nonblank("source_id", source_id)
        if not isinstance(present, bool):
            raise ValueError("present must be a bool")
        _require_revision("expected_revision", expected_revision)

        def work(tx: Neo4jTransaction) -> DocumentCollection:
            state = _lock_state_tx(tx, collection_id=collection_id, namespace=namespace)
            head = _check_state_row(state, collection_id=collection_id)
            current = _read_snapshot_tx(
                tx,
                collection_id=collection_id,
                namespace=namespace,
                revision=head,
                state=state,
                max_members=self._max_members,
                max_snapshot_bytes=self._max_snapshot_bytes,
            )
            if present:
                _require_source_exists_tx(tx, source_id=source_id, namespace=namespace)
            already_present = source_id in current.source_ids
            if already_present == present:
                return current
            if expected_revision != current.revision:
                raise DocumentCollectionConflictError(
                    f"expected revision {expected_revision} but the collection head is {current.revision}"
                )
            if present:
                new_members = tuple(sorted(current.source_ids + (source_id,)))
            else:
                new_members = tuple(item for item in current.source_ids if item != source_id)
            candidate = replace(
                current,
                source_ids=new_members,
                revision=current.revision + 1,
            )
            record_json = _snapshot_json(candidate)
            if len(new_members) > self._max_members:
                raise ValueError(
                    f"collection membership exceeds the configured limit of {self._max_members} members"
                )
            if len(record_json.encode("utf-8")) > self._max_snapshot_bytes:
                raise ValueError(
                    f"collection snapshot exceeds the configured limit of {self._max_snapshot_bytes} bytes"
                )
            stored = _merge_revision_snapshot_tx(tx, candidate, record_json, namespace=namespace)
            _advance_head_tx(tx, collection_id=collection_id, current=current.revision, new=candidate.revision)
            return stored

        return self._neo4j.execute_write(work)
