"""Advisory document claim persistence over Neo4j.

Persists verified advisory :class:`~menhir.domain.document_claim.SourceClaim`
candidates as one immutable :class:`DocumentClaimRecord` per namespace/claim ID
plus one :class:`DocumentClaimNamespace` watermark/coordination node, using the
existing ``execute_write`` transaction adapter. Every identity includes the
explicit namespace; the internal ``claim_key`` is the SHA-256 of the canonical
JSON array ``["document-claim-v1", namespace, claim_id]``.

Only initial revision-1, unreviewed, advisory/no-grant, unsuperseded
candidates with no entity links are accepted. In the same core transaction the
repository loads original/native/converted evidence through the
transaction-scoped :class:`DocumentSourceRepository` adapter, pins the exact
source revision and loads already-stored same-namespace source-statement
premises. Exact retries reverify stored evidence and return the original
immutable record without advancing the watermark; changed content conflicts.
This is advisory persistence only: no review transitions, extraction,
projections, authority elevation, public facade or lifecycle engine.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Mapping

from menhir.domain.document_claim import SourceClaim, VerifiedSourceClaim
from menhir.domain.document_claim_codec import (
    MAX_CLAIM_SERIALIZED_BYTES,
    source_claim_bytes,
    source_claim_from_bytes,
)
from menhir.domain.document_payload import PayloadSchemaRegistry
from menhir.domain.namespace import namespace_group_id_error
from menhir.infrastructure.document_source_repository import (
    DocumentSourceCorruptionError,
    DocumentSourceRepository,
)
from menhir.infrastructure.neo4j import Neo4jTransaction

__all__ = [
    "DEFAULT_MAX_DEPENDENCIES",
    "DOCUMENT_CLAIM_SCHEMA_QUERIES",
    "DocumentClaimConflictError",
    "DocumentClaimCorruptionError",
    "DocumentClaimRepository",
    "StoredSourceClaim",
    "ClaimInventory",
    "DocumentClaimCapacityError",
]


DEFAULT_MAX_DEPENDENCIES = 64

_NAMESPACE_SCHEMA_VERSION = 1
_RECORD_SCHEMA_VERSION = 1

DOCUMENT_CLAIM_SCHEMA_QUERIES: tuple[str, ...] = (
    "CREATE CONSTRAINT document_claim_namespace_namespace_unique IF NOT EXISTS "
    "FOR (n:DocumentClaimNamespace) REQUIRE n.namespace IS UNIQUE",
    "CREATE CONSTRAINT document_claim_record_claim_key_unique IF NOT EXISTS "
    "FOR (r:DocumentClaimRecord) REQUIRE r.claim_key IS UNIQUE",
)

_NAMESPACE_LOCK_QUERY = """
MERGE (n:DocumentClaimNamespace {namespace:$namespace})
ON CREATE SET n.schema_version=$schema_version,
              n.watermark=0
SET n.coordination_epoch = coalesce(n.coordination_epoch, 0) + 1
RETURN n.namespace AS namespace,
       n.schema_version AS schema_version,
       n.watermark AS watermark
"""

_NAMESPACE_READ_QUERY = """
MATCH (n:DocumentClaimNamespace {namespace:$namespace})
RETURN n.namespace AS namespace,
       n.schema_version AS schema_version,
       n.watermark AS watermark
"""

_RECORD_READ_QUERY = """
MATCH (r:DocumentClaimRecord {claim_key:$claim_key})
RETURN r.claim_key AS claim_key,
       r.namespace AS namespace,
       r.claim_id AS claim_id,
       r.schema_version AS schema_version,
       r.extension_id AS extension_id,
       r.namespace_revision AS namespace_revision,
       r.source_revision AS source_revision,
       r.claim_json AS claim_json,
       r.record_digest AS record_digest
"""

_RECORD_CREATE_QUERY = """
MERGE (r:DocumentClaimRecord {claim_key:$claim_key})
ON CREATE SET r.namespace=$namespace,
              r.claim_id=$claim_id,
              r.schema_version=$schema_version,
              r.extension_id=$extension_id,
              r.namespace_revision=$namespace_revision,
              r.source_revision=$source_revision,
              r.claim_json=$claim_json,
              r.record_digest=$record_digest,
              r.create_nonce=$create_nonce
RETURN r.namespace AS namespace,
       r.claim_id AS claim_id,
       r.schema_version AS schema_version,
       r.extension_id AS extension_id,
       r.namespace_revision AS namespace_revision,
       r.source_revision AS source_revision,
       r.claim_json AS claim_json,
       r.create_nonce AS create_nonce
"""

_WATERMARK_ADVANCE_QUERY = """
MATCH (n:DocumentClaimNamespace {namespace:$namespace})
WHERE n.watermark = $current
SET n.watermark = $next
RETURN n.watermark AS watermark
"""


class DocumentClaimConflictError(ValueError):
    """A stale or conflicting request against current stored claim state."""


class DocumentClaimCorruptionError(RuntimeError):
    """Stored claim data does not match its declared identity or schema."""



class DocumentClaimCapacityError(ValueError):
    """A bounded inventory cannot be returned completely under the configured limit."""


@dataclass(frozen=True)
class ClaimInventory:
    """Pinned immutable IDs only; each record still requires evidence/access verification."""

    namespace: str
    namespace_revision: int
    claim_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        _require_namespace("namespace", self.namespace)
        if type(self.namespace_revision) is not int or self.namespace_revision < 0:
            raise ValueError("namespace_revision must be a nonnegative integer")
        if not isinstance(self.claim_ids, tuple):
            raise ValueError("claim_ids must be a tuple")
        for claim_id in self.claim_ids:
            _require_nonblank("claim_id", claim_id)
        if tuple(sorted(set(self.claim_ids))) != self.claim_ids:
            raise ValueError("claim_ids must be unique and sorted")
        if len(self.claim_ids) != self.namespace_revision:
            raise ValueError("schema-1 inventory must contain every immutable watermark slot")


@dataclass(frozen=True)
class StoredSourceClaim:
    """One immutable stored claim with its extension binding and watermark slot."""

    verified: VerifiedSourceClaim
    extension_id: str
    namespace_revision: int

    def __post_init__(self) -> None:
        if not isinstance(self.verified, VerifiedSourceClaim):
            raise ValueError("verified must be a VerifiedSourceClaim")
        if not isinstance(self.extension_id, str) or not self.extension_id.strip():
            raise ValueError("extension_id must be a non-blank string")
        if (
            isinstance(self.namespace_revision, bool)
            or not isinstance(self.namespace_revision, int)
            or self.namespace_revision < 1
        ):
            raise ValueError("namespace_revision must be a positive int >= 1")


def _canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _claim_key(namespace: str, claim_id: str) -> str:
    payload = _canonical_json(["document-claim-v1", namespace, claim_id])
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


def _stored_int(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise DocumentClaimCorruptionError(f"stored {name} is not an integer")
    return value


def _stored_str(name: str, value: object) -> str:
    if not isinstance(value, str):
        raise DocumentClaimCorruptionError(f"stored {name} is not a string")
    return value


def _stored_source_revision(value: object, *, has_spans: bool) -> int | None:
    if not has_spans:
        if value is not None:
            raise DocumentClaimCorruptionError(
                "stored record source_revision must be absent without direct spans"
            )
        return None
    revision = _stored_int("record source_revision", value)
    if revision < 1:
        raise DocumentClaimCorruptionError("stored record source_revision is below 1")
    return revision


def _dependency_count(claim: SourceClaim) -> int:
    return len({span.representation_id for span in claim.spans}) + len(claim.premise_claim_ids)


def _check_namespace_row(row: dict[str, Any], *, namespace: str) -> int:
    """Validate one locked/read namespace row; return its watermark."""
    if _stored_int("namespace schema_version", row.get("schema_version")) != _NAMESPACE_SCHEMA_VERSION:
        raise DocumentClaimCorruptionError("stored claim namespace has unfamiliar schema version")
    watermark = _stored_int("namespace watermark", row.get("watermark"))
    if watermark < 0:
        raise DocumentClaimCorruptionError("stored claim namespace watermark is negative")
    if _stored_str("namespace namespace", row.get("namespace")) != namespace:
        raise DocumentClaimCorruptionError("stored claim namespace identity does not match")
    return watermark


def _require_initial_claim(claim: SourceClaim) -> None:
    if claim.revision != 1:
        raise ValueError("a new claim must be created at revision 1")
    if claim.review.status != "unreviewed" or claim.review.history:
        raise ValueError("a new claim must be unreviewed with an empty review history")
    if any(actor.entity_link is not None for actor in claim.actors):
        raise ValueError("a new claim must carry no actor entity links")
    if claim.superseded_by is not None:
        raise ValueError("a new claim must not be superseded")
    if claim.authority != "advisory" or claim.grant_id is not None:
        raise ValueError("only advisory claims with no grant can be stored")


def _record_digest(namespace: str, claim_id: str, extension_id: str,
                   namespace_revision: int, source_revision: int | None,
                   claim_json: str) -> str:
    """Bind persisted metadata to content; corruption check, not authentication."""
    raw = _canonical_json(["document-claim-record-v1", namespace, claim_id,
                           extension_id, namespace_revision, source_revision, claim_json])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _checked_record_row(
    row: dict[str, Any], *, namespace: str, claim_id: str
) -> tuple[SourceClaim, str, int, int | None]:
    """Validate one stored record row; return (claim, extension_id, revision, source_revision)."""
    if row.get("claim_key") != _claim_key(namespace, claim_id):
        raise DocumentClaimCorruptionError("stored claim key does not match the claim identity")
    if row.get("namespace") != namespace or row.get("claim_id") != claim_id:
        raise DocumentClaimCorruptionError("stored claim identity does not match the request")
    if (
        _stored_int("record schema_version", row.get("schema_version"))
        != _RECORD_SCHEMA_VERSION
    ):
        raise DocumentClaimCorruptionError("stored claim record has unfamiliar schema version")
    extension_id = _stored_str("record extension_id", row.get("extension_id"))
    record_revision = _stored_int("record namespace_revision", row.get("namespace_revision"))
    if record_revision < 1:
        raise DocumentClaimCorruptionError("stored record namespace_revision is below 1")
    raw = _stored_str("record claim_json", row.get("claim_json"))
    try:
        encoded = raw.encode("utf-8")
    except UnicodeError as exc:
        raise DocumentClaimCorruptionError("stored claim_json is not valid UTF-8") from exc
    if len(encoded) > MAX_CLAIM_SERIALIZED_BYTES:
        raise DocumentClaimCorruptionError("stored claim_json exceeds the claim byte limit")
    try:
        claim = source_claim_from_bytes(encoded)
        if source_claim_bytes(claim) != encoded:
            raise DocumentClaimCorruptionError("stored claim_json is not canonical")
    except (TypeError, ValueError) as exc:
        raise DocumentClaimCorruptionError(
            f"stored claim_json does not decode to a canonical candidate: {exc}"
        ) from exc
    if claim.claim_id != claim_id or claim.namespace != namespace:
        raise DocumentClaimCorruptionError("stored claim payload identity does not match the record")
    if claim.revision != 1:
        raise DocumentClaimCorruptionError("stored claim record is not revision 1")
    source_revision = _stored_source_revision(row.get("source_revision"), has_spans=bool(claim.spans))
    try:
        _require_initial_claim(claim)
    except ValueError as exc:
        raise DocumentClaimCorruptionError("stored claim violates initial claim restrictions") from exc
    if row.get("record_digest") != _record_digest(namespace, claim_id, extension_id,
                                                   record_revision, source_revision, raw):
        raise DocumentClaimCorruptionError("stored claim metadata/content checksum does not match")
    return claim, extension_id, record_revision, source_revision


class DocumentClaimRepository:
    """Neo4j-backed storage for advisory claims and their namespace watermark."""

    def __init__(
        self,
        neo4j: Any,
        *,
        schemas: Mapping[str, PayloadSchemaRegistry],
        max_dependencies: int = DEFAULT_MAX_DEPENDENCIES,
    ) -> None:
        if (
            isinstance(max_dependencies, bool)
            or not isinstance(max_dependencies, int)
            or max_dependencies < 1
        ):
            raise ValueError("max_dependencies must be a positive integer")
        if not isinstance(schemas, Mapping):
            raise ValueError("schemas must be a mapping of extension_id to registry")
        copied: dict[str, PayloadSchemaRegistry] = {}
        for extension_id, registry in schemas.items():
            _require_nonblank("extension_id", extension_id)
            if not isinstance(registry, PayloadSchemaRegistry):
                raise ValueError("schemas values must be PayloadSchemaRegistry values")
            copied[extension_id] = registry
        self._neo4j = neo4j
        self._schemas: Mapping[str, PayloadSchemaRegistry] = MappingProxyType(copied)
        self._max_dependencies = max_dependencies

    def activate(self) -> None:
        """Create only the additive DocumentClaim uniqueness constraints."""
        for query in DOCUMENT_CLAIM_SCHEMA_QUERIES:
            self._neo4j.execute(query)

    def namespace_revision(self, *, namespace: str) -> int:
        """Return the current namespace watermark, or 0 when no state exists."""
        namespace = _require_namespace("namespace", namespace)
        rows = self._neo4j.execute(_NAMESPACE_READ_QUERY, {"namespace": namespace})
        if not rows:
            return 0
        if len(rows) != 1:
            raise DocumentClaimCorruptionError("claim namespace state identity is not unique")
        return _check_namespace_row(dict(rows[0]), namespace=namespace)

    def snapshot_claim_ids(
        self, *, namespace: str, at_namespace_revision: int | None = None,
        max_claims: int = 10000,
    ) -> ClaimInventory:
        """Capture a complete bounded ID prefix without reading payloads or writing state.

        The schema-1 watermark counts initial immutable records. Future mutation writers
        must version this journal before introducing non-record slots.
        """
        namespace = _require_namespace("namespace", namespace)
        if type(max_claims) is not int or max_claims < 1:
            raise ValueError("max_claims must be a positive integer")
        if at_namespace_revision is not None and (
            type(at_namespace_revision) is not int or at_namespace_revision < 0
        ):
            raise ValueError("at_namespace_revision must be a nonnegative integer")

        def watermark(tx: Neo4jTransaction) -> int:
            rows = tx.execute(_NAMESPACE_READ_QUERY, {"namespace": namespace})
            if not rows:
                return 0
            if len(rows) != 1:
                raise DocumentClaimCorruptionError("claim namespace state identity is not unique")
            return _check_namespace_row(dict(rows[0]), namespace=namespace)

        def work(tx: Neo4jTransaction) -> ClaimInventory:
            first_head = watermark(tx)
            chosen = first_head if at_namespace_revision is None else at_namespace_revision
            if chosen > first_head:
                raise ValueError("at_namespace_revision is beyond the namespace head")
            if first_head > max_claims:
                raise DocumentClaimCapacityError("namespace inventory exceeds max_claims")
            rows = tx.execute(
                "MATCH (r:DocumentClaimRecord {namespace:$namespace}) "
                "RETURN r.claim_key AS claim_key, r.claim_id AS claim_id, "
                "r.namespace AS namespace, r.namespace_revision AS namespace_revision "
                "LIMIT $bound",
                {"namespace": namespace, "bound": max_claims + 1},
            )
            if len(rows) > max_claims:
                raise DocumentClaimCapacityError("namespace inventory exceeds max_claims")
            final_head = watermark(tx)
            if final_head < first_head:
                raise DocumentClaimCorruptionError("claim namespace watermark moved backwards")
            revisions: set[int] = set()
            identities: set[str] = set()
            prefix: list[str] = []
            for row in rows:
                revision = _stored_int("record namespace_revision", row.get("namespace_revision"))
                claim_id = _stored_str("record claim_id", row.get("claim_id"))
                if not claim_id.strip() or row.get("namespace") != namespace:
                    raise DocumentClaimCorruptionError("invalid inventory claim identity")
                if row.get("claim_key") != _claim_key(namespace, claim_id):
                    raise DocumentClaimCorruptionError("inventory claim key does not match identity")
                if revision < 1 or revision > final_head:
                    raise DocumentClaimCorruptionError("inventory record is outside namespace watermark")
                if revision in revisions or claim_id in identities:
                    raise DocumentClaimCorruptionError("duplicate inventory revision or identity")
                revisions.add(revision)
                identities.add(claim_id)
                if revision <= chosen:
                    prefix.append(claim_id)
            if any(revision not in revisions for revision in range(1, chosen + 1)):
                raise DocumentClaimCorruptionError("immutable claim inventory has missing revisions")
            return ClaimInventory(namespace, chosen, tuple(sorted(prefix)))

        return self._neo4j.execute_write(work)

    def create(self, claim: SourceClaim, *, extension_id: str) -> StoredSourceClaim:
        """Persist one initial advisory claim; exact replay returns the stored record."""
        if not isinstance(claim, SourceClaim):
            raise ValueError("claim must be a SourceClaim")
        _require_initial_claim(claim)
        extension_id = _require_nonblank("extension_id", extension_id)
        registry = self._schemas.get(extension_id)
        if registry is None:
            raise ValueError(f"extension_id {extension_id!r} has no registered schema registry")
        registry.validate(claim.payload_kind, claim.payload_schema_version, claim.payload)
        claim_json = source_claim_bytes(claim).decode("utf-8")
        if _dependency_count(claim) > self._max_dependencies:
            raise ValueError(
                f"claim dependency count exceeds the configured limit of "
                f"{self._max_dependencies} unique dependencies"
            )
        claim_key = _claim_key(claim.namespace, claim.claim_id)

        def work(tx: Neo4jTransaction) -> StoredSourceClaim:
            rows = tx.execute(
                _NAMESPACE_LOCK_QUERY,
                {
                    "namespace": claim.namespace,
                    "schema_version": _NAMESPACE_SCHEMA_VERSION,
                },
            )
            if len(rows) != 1:
                raise DocumentClaimCorruptionError(
                    "claim namespace merge did not resolve exactly one row"
                )
            current_watermark = _check_namespace_row(dict(rows[0]), namespace=claim.namespace)
            record_rows = tx.execute(_RECORD_READ_QUERY, {"claim_key": claim_key})
            if record_rows:
                if len(record_rows) != 1:
                    raise DocumentClaimCorruptionError("claim record identity is not unique")
                row = dict(record_rows[0])
                stored_claim, stored_extension, stored_revision, stored_source = (
                    _checked_record_row(row, namespace=claim.namespace, claim_id=claim.claim_id)
                )
                if stored_revision > current_watermark:
                    raise DocumentClaimCorruptionError("stored claim revision is ahead of namespace head")
                if stored_extension != extension_id or row.get("claim_json") != claim_json:
                    raise DocumentClaimConflictError(
                        "a claim with this ID already exists with different content or extension"
                    )
                return self._reverify_stored(
                    tx,
                    namespace=claim.namespace,
                    claim=stored_claim,
                    registry=registry,
                    record_revision=stored_revision,
                    source_revision=stored_source,
                    extension_id=stored_extension,
                )
            new_revision = current_watermark + 1
            sources = DocumentSourceRepository(tx)
            pinned_revision: int | None = None
            if claim.spans:
                try:
                    source_record = sources.get(namespace=claim.namespace, source_id=claim.source_id)
                except DocumentSourceCorruptionError as exc:
                    raise DocumentClaimConflictError("claim source evidence is unusable") from exc
                if source_record is None:
                    raise DocumentClaimConflictError(
                        "claim source is unavailable in the requested namespace"
                    )
                pinned_revision = source_record.revision
            evidence = self._load_evidence(
                sources, claim=claim, source_revision=pinned_revision
            )
            premises = tuple(
                self._verify_premise_tx(
                    tx,
                    sources,
                    namespace=claim.namespace,
                    premise_id=premise_id,
                    child_revision=new_revision,
                )
                for premise_id in claim.premise_claim_ids
            )
            try:
                verified = VerifiedSourceClaim(
                    claim=claim, evidence=evidence, premises=premises, schemas=registry
                )
            except ValueError as exc:
                raise DocumentClaimConflictError(
                    f"candidate claim does not verify against stored evidence: {exc}"
                ) from exc
            create_nonce = uuid.uuid4().hex
            created = tx.execute(
                _RECORD_CREATE_QUERY,
                {
                    "claim_key": claim_key,
                    "namespace": claim.namespace,
                    "claim_id": claim.claim_id,
                    "schema_version": _RECORD_SCHEMA_VERSION,
                    "extension_id": extension_id,
                    "namespace_revision": new_revision,
                    "source_revision": pinned_revision,
                    "claim_json": claim_json,
                    "record_digest": _record_digest(claim.namespace, claim.claim_id, extension_id,
                                                     new_revision, pinned_revision, claim_json),
                    "create_nonce": create_nonce,
                },
            )
            if len(created) != 1:
                raise DocumentClaimCorruptionError("claim record merge did not resolve exactly one row")
            row = dict(created[0])
            if row.get("create_nonce") != create_nonce:
                raise DocumentClaimCorruptionError("claim record appeared despite namespace coordination lock")
            tx.execute(
                "MATCH (r:DocumentClaimRecord {claim_key:$claim_key}) REMOVE r.create_nonce",
                {"claim_key": claim_key},
            )
            advanced = tx.execute(
                _WATERMARK_ADVANCE_QUERY,
                {
                    "namespace": claim.namespace,
                    "current": current_watermark,
                    "next": new_revision,
                },
            )
            if len(advanced) != 1 or _stored_int(
                "namespace watermark", advanced[0].get("watermark")
            ) != new_revision:
                raise DocumentClaimConflictError(
                    "claim namespace watermark moved during the mutation"
                )
            return StoredSourceClaim(verified, extension_id, new_revision)

        return self._neo4j.execute_write(work)

    def get(
        self,
        *,
        namespace: str,
        claim_id: str,
        at_namespace_revision: int | None = None,
    ) -> StoredSourceClaim | None:
        """Return the stored claim, optionally filtered by a historical watermark."""
        namespace = _require_namespace("namespace", namespace)
        _require_nonblank("claim_id", claim_id)
        if at_namespace_revision is not None:
            if (
                isinstance(at_namespace_revision, bool)
                or not isinstance(at_namespace_revision, int)
                or at_namespace_revision < 0
            ):
                raise ValueError("at_namespace_revision must be an int >= 0")
        claim_key = _claim_key(namespace, claim_id)

        def work(tx: Neo4jTransaction) -> StoredSourceClaim | None:
            record_rows = tx.execute(_RECORD_READ_QUERY, {"claim_key": claim_key})
            namespace_rows = tx.execute(_NAMESPACE_READ_QUERY, {"namespace": namespace})
            if not namespace_rows and not record_rows:
                if at_namespace_revision is not None and at_namespace_revision > 0:
                    raise ValueError("at_namespace_revision is beyond the namespace head 0")
                return None
            if not namespace_rows:
                raise DocumentClaimCorruptionError(
                    "claim record exists without its namespace state"
                )
            if len(namespace_rows) != 1:
                raise DocumentClaimCorruptionError("claim namespace state identity is not unique")
            head = _check_namespace_row(dict(namespace_rows[0]), namespace=namespace)
            if at_namespace_revision is not None and at_namespace_revision > head:
                raise ValueError(
                    f"at_namespace_revision {at_namespace_revision} is beyond the "
                    f"namespace head {head}"
                )
            if not record_rows:
                return None
            if len(record_rows) != 1:
                raise DocumentClaimCorruptionError("claim record identity is not unique")
            row = dict(record_rows[0])
            claim, extension_id, record_revision, source_revision = _checked_record_row(
                row, namespace=namespace, claim_id=claim_id
            )
            if record_revision > head:
                raise DocumentClaimCorruptionError(
                    "stored record namespace_revision is ahead of the namespace head"
                )
            if at_namespace_revision is not None and record_revision > at_namespace_revision:
                return None
            registry = self._schemas.get(extension_id)
            if registry is None:
                raise DocumentClaimCorruptionError(
                    f"stored claim names unregistered extension_id {extension_id!r}"
                )
            try:
                return self._verify_stored(
                    tx,
                    namespace=namespace,
                    claim=claim,
                    registry=registry,
                    record_revision=record_revision,
                    source_revision=source_revision,
                    extension_id=extension_id,
                )
            except DocumentClaimConflictError as exc:
                raise DocumentClaimCorruptionError(str(exc)) from exc

        return self._neo4j.execute_write(work)

    def _reverify_stored(
        self,
        tx: Neo4jTransaction,
        *,
        namespace: str,
        claim: SourceClaim,
        registry: PayloadSchemaRegistry,
        record_revision: int,
        source_revision: int | None,
        extension_id: str,
    ) -> StoredSourceClaim:
        """Reverify one already-stored record; replay failures are corruption."""
        try:
            return self._verify_stored(
                tx,
                namespace=namespace,
                claim=claim,
                registry=registry,
                record_revision=record_revision,
                source_revision=source_revision,
                extension_id=extension_id,
            )
        except DocumentClaimConflictError as exc:
            raise DocumentClaimCorruptionError(str(exc)) from exc

    def _verify_stored(
        self,
        tx: Neo4jTransaction,
        *,
        namespace: str,
        claim: SourceClaim,
        registry: PayloadSchemaRegistry,
        record_revision: int,
        source_revision: int | None,
        extension_id: str,
    ) -> StoredSourceClaim:
        sources = DocumentSourceRepository(tx)
        evidence = self._load_evidence(sources, claim=claim, source_revision=source_revision)
        premises = tuple(
            self._verify_premise_tx(
                tx,
                sources,
                namespace=namespace,
                premise_id=premise_id,
                child_revision=record_revision,
            )
            for premise_id in claim.premise_claim_ids
        )
        try:
            verified = VerifiedSourceClaim(
                claim=claim, evidence=evidence, premises=premises, schemas=registry
            )
        except ValueError as exc:
            raise DocumentClaimConflictError(
                f"stored claim does not verify against stored evidence: {exc}"
            ) from exc
        return StoredSourceClaim(verified, extension_id, record_revision)

    def _load_evidence(
        self,
        sources: DocumentSourceRepository,
        *,
        claim: SourceClaim,
        source_revision: int | None,
    ) -> tuple[Any, ...]:
        """Load stored verified evidence for one claim's spans, pinning its revision."""
        if _dependency_count(claim) > self._max_dependencies:
            raise DocumentClaimConflictError("stored claim dependency count exceeds configured limit")
        if not claim.spans:
            if source_revision is not None:
                raise DocumentClaimConflictError(
                    "a claim without spans must not pin a source revision"
                )
            return ()
        if source_revision is None:
            raise DocumentClaimConflictError("a claim with spans must pin a source revision")
        try:
            record = sources.get(namespace=claim.namespace, source_id=claim.source_id, revision=source_revision)
            if record is None:
                raise DocumentClaimConflictError(
                    "claim source is unavailable in the requested namespace"
                )
            evidence: list[Any] = []
            for representation_id in dict.fromkeys(
                span.representation_id for span in claim.spans
            ):
                inventories = [
                    name
                    for name, members in (
                        ("representation", record.representations),
                        ("native_representations", record.native_representations),
                        ("converted_representations", record.converted_representations),
                    )
                    if any(item.representation_id == representation_id for item in members)
                ]
                if len(inventories) != 1:
                    raise DocumentClaimConflictError(
                        f"span representation {representation_id!r} is not present in "
                        "exactly one evidence inventory"
                    )
                fetch = {
                    "representation": sources.get_verified,
                    "native_representations": sources.get_verified_native,
                    "converted_representations": sources.get_verified_converted,
                }[inventories[0]]
                verified = fetch(
                    namespace=claim.namespace,
                    source_id=claim.source_id,
                    representation_id=representation_id,
                    source_revision=source_revision,
                )
                if verified is None:
                    raise DocumentClaimConflictError(
                        f"span representation {representation_id!r} has missing or "
                        "foreign evidence at the pinned source revision"
                    )
                evidence.append(verified)
            return tuple(evidence)
        except DocumentSourceCorruptionError as exc:
            raise DocumentClaimConflictError(
                f"stored evidence for the claim is unusable: {exc}"
            ) from exc

    def _verify_premise_tx(
        self,
        tx: Neo4jTransaction,
        sources: DocumentSourceRepository,
        *,
        namespace: str,
        premise_id: str,
        child_revision: int,
    ) -> VerifiedSourceClaim:
        """Load and verify one stored same-namespace source-statement premise."""
        rows = tx.execute(
            _RECORD_READ_QUERY, {"claim_key": _claim_key(namespace, premise_id)}
        )
        if not rows:
            raise DocumentClaimConflictError(
                f"premise claim {premise_id!r} is unavailable in namespace {namespace!r}"
            )
        if len(rows) != 1:
            raise DocumentClaimConflictError("premise claim identity is not unique")
        row = dict(rows[0])
        try:
            claim, extension_id, record_revision, source_revision = _checked_record_row(
                row, namespace=namespace, claim_id=premise_id
            )
        except DocumentClaimCorruptionError as exc:
            raise DocumentClaimConflictError(str(exc)) from exc
        if claim.interpretation != "source_statement":
            raise DocumentClaimConflictError(
                "premise claims must be source_statement claims; recursive inference "
                "is not allowed"
            )
        if record_revision >= child_revision:
            raise DocumentClaimConflictError(
                "premise namespace_revision must be strictly below the dependent claim"
            )
        registry = self._schemas.get(extension_id)
        if registry is None:
            raise DocumentClaimConflictError(
                f"premise claim names unregistered extension_id {extension_id!r}"
            )
        evidence = self._load_evidence(sources, claim=claim, source_revision=source_revision)
        try:
            return VerifiedSourceClaim(
                claim=claim, evidence=evidence, premises=(), schemas=registry
            )
        except ValueError as exc:
            raise DocumentClaimConflictError(
                f"stored premise claim does not verify against stored evidence: {exc}"
            ) from exc
