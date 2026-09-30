"""Core documentary source persistence over Neo4j.

Persists validated :class:`~menhir.domain.document_source.SourceRecord` values as
one byte-array source payload plus immutable revision snapshots, using the
existing ``execute_write`` transaction adapter. Every identity includes the
explicit namespace; source bytes are verified against their declared hash and
size on every read that returns them.

This is source revision storage only: no second lifecycle engine, no claims,
no projections, no recall stamps, and no automatic activation. Constraints are
additive and created only by :meth:`DocumentSourceRepository.activate`.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from typing import Any

from menhir.domain.document_converted_source import (
    ConvertedRepresentation,
    VerifiedConvertedRepresentation,
)
from menhir.domain.document_conversion import (
    ConversionRendition,
    VerifiedConversionRendition,
    conversion_rendition_bytes,
    conversion_rendition_from_bytes,
)
from menhir.domain.document_native_source import VerifiedNativeRepresentation
from menhir.domain.document_representation import (
    NativeRepresentation,
    RepresentationPayload,
    native_representation_identity,
    representation_payload_bytes,
    representation_payload_from_bytes,
    representation_payload_digest,
)
from menhir.domain.document_source import (
    AcquisitionReceipt,
    PageCoverage,
    PageStatus,
    Representation,
    SourceRecord,
    VerifiedRepresentation,
    representation_bytes,
    representation_digest,
    representation_identity,
    source_identity,
)
from menhir.domain.namespace import namespace_group_id_error
from menhir.infrastructure.neo4j import Neo4jTransaction

__all__ = [
    "DOCUMENT_SOURCE_SCHEMA_QUERIES",
    "DEFAULT_MAX_SOURCE_BYTES",
    "DocumentSourceConflictError",
    "DocumentSourceCorruptionError",
    "DocumentSourceRepository",
]


DEFAULT_MAX_SOURCE_BYTES = 16 * 1024 * 1024

_SCHEMA_VERSION = 1
_RECORD_SCHEMA_V2 = 2
_RECORD_SCHEMA_V3 = 3
_KNOWN_RECORD_SCHEMAS = frozenset({_SCHEMA_VERSION, _RECORD_SCHEMA_V2, _RECORD_SCHEMA_V3})
CONVERSION_NODE_SCHEMA_VERSION = 1

DOCUMENT_SOURCE_SCHEMA_QUERIES: tuple[str, ...] = (
    "CREATE CONSTRAINT document_source_state_source_id_unique IF NOT EXISTS "
    "FOR (s:DocumentSourceState) REQUIRE s.source_id IS UNIQUE",
    "CREATE CONSTRAINT document_source_revision_key_unique IF NOT EXISTS "
    "FOR (r:DocumentSourceRevision) REQUIRE r.revision_key IS UNIQUE",
    "CREATE CONSTRAINT document_source_receipt_key_unique IF NOT EXISTS "
    "FOR (i:DocumentSourceReceiptIdentity) REQUIRE i.receipt_key IS UNIQUE",
    "CREATE CONSTRAINT document_representation_payload_id_unique IF NOT EXISTS "
    "FOR (p:DocumentRepresentationPayload) REQUIRE p.representation_id IS UNIQUE",
    "CREATE CONSTRAINT document_conversion_rendition_id_unique IF NOT EXISTS "
    "FOR (n:DocumentConversionRendition) REQUIRE n.rendition_id IS UNIQUE",
)

_STATE_LOCK_QUERY = """
MATCH (s:DocumentSourceState {source_id:$source_id, namespace:$namespace})
SET s.coordination_epoch = coalesce(s.coordination_epoch, 0) + 1
RETURN s.namespace AS namespace,
       s.content_hash AS content_hash,
       s.byte_size AS byte_size,
       s.media_type AS media_type,
       s.created_at AS created_at,
       s.schema_version AS schema_version,
       s.head_revision AS head_revision
"""

_STATE_LOCK_WITH_BYTES_QUERY = """
MATCH (s:DocumentSourceState {source_id:$source_id, namespace:$namespace})
SET s.coordination_epoch = coalesce(s.coordination_epoch, 0) + 1
RETURN s.namespace AS namespace,
       s.content_hash AS content_hash,
       s.byte_size AS byte_size,
       s.media_type AS media_type,
       s.created_at AS created_at,
       s.schema_version AS schema_version,
       s.head_revision AS head_revision,
       s.content_bytes AS content_bytes
"""

_SNAPSHOT_QUERY = """
MATCH (r:DocumentSourceRevision)
WHERE r.source_id = $source_id AND r.namespace = $namespace AND r.revision = $revision
RETURN r.revision_key AS revision_key,
       r.source_id AS source_id,
       r.namespace AS namespace,
       r.revision AS revision,
       r.schema_version AS schema_version,
       r.record_json AS record_json
"""

_SCOPED_SNAPSHOT_QUERY = """
MATCH (s:DocumentSourceState {source_id:$source_id, namespace:$namespace})
OPTIONAL MATCH (r:DocumentSourceRevision)
WHERE r.source_id = s.source_id
  AND r.revision = coalesce($revision, s.head_revision)
RETURN s.namespace AS state_namespace,
       s.content_hash AS state_content_hash,
       s.byte_size AS state_byte_size,
       s.media_type AS state_media_type,
       s.created_at AS state_created_at,
       s.schema_version AS state_schema_version,
       s.head_revision AS state_head_revision,
       r.revision_key AS revision_key,
       r.source_id AS revision_source_id,
       r.namespace AS revision_namespace,
       r.revision AS revision_number,
       r.schema_version AS revision_schema_version,
       r.record_json AS record_json
"""


_VERIFIED_PAYLOAD_QUERY = """
            MATCH (s:DocumentSourceState {source_id:$source_id, namespace:$namespace})
            OPTIONAL MATCH (r:DocumentSourceRevision)
            WHERE r.source_id = s.source_id
              AND r.revision = coalesce($source_revision, s.head_revision)
            OPTIONAL MATCH (p:DocumentRepresentationPayload {representation_id:$representation_id})
            WHERE p.source_id = s.source_id
              AND p.namespace = s.namespace
            RETURN s.namespace AS state_namespace,
                   s.content_hash AS state_content_hash,
                   s.byte_size AS state_byte_size,
                   s.media_type AS state_media_type,
                   s.created_at AS state_created_at,
                   s.schema_version AS state_schema_version,
                   s.head_revision AS state_head_revision,
                   s.content_bytes AS state_content_bytes,
                   r.revision_key AS revision_key,
                   r.source_id AS revision_source_id,
                   r.namespace AS revision_namespace,
                   r.revision AS revision_number,
                   r.schema_version AS revision_schema_version,
                   r.record_json AS record_json,
                   p.representation_id AS payload_representation_id,
                   p.source_id AS payload_source_id,
                   p.namespace AS payload_namespace,
                   p.schema_version AS payload_schema_version,
                   p.source_revision AS payload_source_revision,
                    p.representation_json AS payload_representation_json,
                    p.payload_bytes AS payload_bytes
            """


_VERIFIED_CONVERSION_QUERY = """
            MATCH (s:DocumentSourceState {source_id:$source_id, namespace:$namespace})
            OPTIONAL MATCH (r:DocumentSourceRevision)
            WHERE r.source_id = s.source_id
              AND r.revision = coalesce($source_revision, s.head_revision)
            OPTIONAL MATCH (n:DocumentConversionRendition {rendition_id:$rendition_id})
            WHERE n.source_id = s.source_id
              AND n.namespace = s.namespace
            RETURN s.namespace AS state_namespace,
                   s.content_hash AS state_content_hash,
                   s.byte_size AS state_byte_size,
                   s.media_type AS state_media_type,
                   s.created_at AS state_created_at,
                   s.schema_version AS state_schema_version,
                   s.head_revision AS state_head_revision,
                   s.content_bytes AS state_content_bytes,
                   r.revision_key AS revision_key,
                   r.source_id AS revision_source_id,
                   r.namespace AS revision_namespace,
                   r.revision AS revision_number,
                   r.schema_version AS revision_schema_version,
                   r.record_json AS record_json,
                   n.namespace AS rendition_namespace,
                   n.source_id AS rendition_source_id,
                   n.schema_version AS rendition_schema_version,
                   n.source_revision AS rendition_source_revision,
                   n.rendition_json AS rendition_json,
                   n.derived_bytes AS rendition_derived_bytes
            """


class DocumentSourceConflictError(ValueError):
    """A stale or conflicting request against current stored source state."""


class DocumentSourceCorruptionError(RuntimeError):
    """Stored source data does not match its declared identity or schema."""


def _canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _record_schema_version(record: SourceRecord) -> int:
    """Schema-1 snapshots stay exactly the legacy shape; conversion records need schema 3."""
    if record.conversion_renditions or record.converted_representations:
        return _RECORD_SCHEMA_V3
    if record.native_representations:
        return _RECORD_SCHEMA_V2
    return _SCHEMA_VERSION


def _record_json(record: SourceRecord) -> str:
    data = asdict(record)
    if record.conversion_renditions or record.converted_representations:
        return _canonical_json(data)
    if not record.native_representations:
        del data["native_representations"]
    del data["conversion_renditions"]
    del data["converted_representations"]
    return _canonical_json(data)


def _revision_key(source_id: str, revision: int) -> str:
    payload = _canonical_json(["document-source-revision-v1", source_id, revision])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _receipt_key(namespace: str, receipt_id: str) -> str:
    payload = _canonical_json(["receipt-v1", namespace, receipt_id])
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
        raise DocumentSourceCorruptionError(f"stored {name} is not an integer")
    return value


def _stored_bytes(name: str, value: object) -> bytes:
    if not isinstance(value, (bytes, bytearray)):
        raise DocumentSourceCorruptionError(f"stored {name} is not a byte array")
    return bytes(value)


def _stored_str(name: str, value: object) -> str:
    if not isinstance(value, str):
        raise DocumentSourceCorruptionError(f"stored {name} is not a string")
    return value


def _require_exact_keys(payload: object, fields: tuple[str, ...], what: str) -> dict[str, Any]:
    if not isinstance(payload, dict) or set(payload.keys()) != set(fields):
        raise DocumentSourceCorruptionError(f"stored {what} does not have the exact expected fields")
    return payload


def _strict_json(name: str, raw: object) -> Any:
    """Decode stored JSON strictly, rejecting duplicate object keys."""
    if not isinstance(raw, str):
        raise DocumentSourceCorruptionError(f"stored {name} is not a JSON string")

    def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise DocumentSourceCorruptionError(
                    f"stored {name} contains duplicate object keys"
                )
            result[key] = value
        return result

    try:
        return json.loads(raw, object_pairs_hook=_reject_duplicates)
    except ValueError as exc:
        raise DocumentSourceCorruptionError(f"stored {name} is not valid JSON") from exc


def _receipt_from_payload(payload: object) -> AcquisitionReceipt:
    fields = (
        "receipt_id",
        "source_id",
        "origin_url",
        "retrieved_at",
        "retrieved_at_basis",
    )
    data = _require_exact_keys(payload, fields, "acquisition receipt")
    try:
        return AcquisitionReceipt(
            receipt_id=data["receipt_id"],
            source_id=data["source_id"],
            origin_url=data["origin_url"],
            retrieved_at=data["retrieved_at"],
            retrieved_at_basis=data["retrieved_at_basis"],
        )
    except (TypeError, ValueError) as exc:
        raise DocumentSourceCorruptionError(
            "stored acquisition receipt does not satisfy AcquisitionReceipt"
        ) from exc


def _page_status_from_payload(payload: object) -> PageStatus:
    fields = ("page", "printed_label", "mode", "error")
    data = _require_exact_keys(payload, fields, "page status")
    try:
        return PageStatus(
            page=data["page"],
            printed_label=data["printed_label"],
            mode=data["mode"],
            error=data["error"],
        )
    except (TypeError, ValueError) as exc:
        raise DocumentSourceCorruptionError(
            "stored page status does not satisfy PageStatus"
        ) from exc


def _page_coverage_from_payload(payload: object) -> PageCoverage:
    fields = ("total_pages", "pages")
    data = _require_exact_keys(payload, fields, "page coverage")
    if not isinstance(data["pages"], list):
        raise DocumentSourceCorruptionError("stored page coverage pages must be a list")
    try:
        return PageCoverage(
            total_pages=data["total_pages"],
            pages=tuple(_page_status_from_payload(item) for item in data["pages"]),
        )
    except (TypeError, ValueError) as exc:
        raise DocumentSourceCorruptionError(
            "stored page coverage does not satisfy PageCoverage"
        ) from exc


def _representation_from_payload(payload: object) -> Representation:
    fields = (
        "representation_id",
        "source_id",
        "parser_id",
        "parser_version",
        "parser_settings_digest",
        "normalizer_version",
        "hash_algorithm",
        "byte_digest",
        "page_coverage",
        "created_at",
        "revision",
    )
    data = _require_exact_keys(payload, fields, "representation")
    try:
        return Representation(
            representation_id=data["representation_id"],
            source_id=data["source_id"],
            parser_id=data["parser_id"],
            parser_version=data["parser_version"],
            parser_settings_digest=data["parser_settings_digest"],
            normalizer_version=data["normalizer_version"],
            hash_algorithm=data["hash_algorithm"],
            byte_digest=data["byte_digest"],
            page_coverage=_page_coverage_from_payload(data["page_coverage"]),
            created_at=data["created_at"],
            revision=data["revision"],
        )
    except (TypeError, ValueError) as exc:
        raise DocumentSourceCorruptionError(
            "stored representation does not satisfy Representation"
        ) from exc


def _native_representation_from_payload(payload: object) -> NativeRepresentation:
    fields = (
        "namespace",
        "source_id",
        "source_digest",
        "parsed_digest",
        "parser_id",
        "parser_version",
        "parser_settings_digest",
        "normalizer_version",
        "payload_digest",
        "representation_id",
    )
    data = _require_exact_keys(payload, fields, "native representation")
    try:
        return NativeRepresentation(
            namespace=data["namespace"],
            source_id=data["source_id"],
            source_digest=data["source_digest"],
            parsed_digest=data["parsed_digest"],
            parser_id=data["parser_id"],
            parser_version=data["parser_version"],
            parser_settings_digest=data["parser_settings_digest"],
            normalizer_version=data["normalizer_version"],
            payload_digest=data["payload_digest"],
            representation_id=data["representation_id"],
        )
    except (TypeError, ValueError) as exc:
        raise DocumentSourceCorruptionError(
            "stored native representation does not satisfy NativeRepresentation"
        ) from exc


_RENDITION_AS_FIELDS = (
    "namespace",
    "source_id",
    "source_digest",
    "derived_digest",
    "converter_id",
    "converter_version",
    "converter_settings_digest",
    "converted_at",
    "output_media_type",
    "fidelity",
    "omissions",
    "warnings",
    "rendition_id",
)


def _conversion_rendition_from_payload(payload: object) -> ConversionRendition:
    """Decode a stored rendition snapshot member; asdict has no envelope version."""
    data = _require_exact_keys(payload, _RENDITION_AS_FIELDS, "conversion rendition")
    for key in ("omissions", "warnings"):
        if not isinstance(data[key], list):
            raise DocumentSourceCorruptionError(f"stored conversion rendition {key} must be a list")
    try:
        return ConversionRendition(
            namespace=data["namespace"],
            source_id=data["source_id"],
            source_digest=data["source_digest"],
            derived_digest=data["derived_digest"],
            converter_id=data["converter_id"],
            converter_version=data["converter_version"],
            converter_settings_digest=data["converter_settings_digest"],
            converted_at=data["converted_at"],
            output_media_type=data["output_media_type"],
            fidelity=data["fidelity"],
            omissions=tuple(data["omissions"]),
            warnings=tuple(data["warnings"]),
            rendition_id=data["rendition_id"],
        )
    except (TypeError, ValueError) as exc:
        raise DocumentSourceCorruptionError(
            "stored conversion rendition does not satisfy ConversionRendition"
        ) from exc


def _converted_representation_from_payload(payload: object) -> ConvertedRepresentation:
    data = _require_exact_keys(
        payload, ("representation", "rendition_id"), "converted representation"
    )
    inner = _native_representation_from_payload(data["representation"])
    try:
        return ConvertedRepresentation(
            representation=inner,
            rendition_id=data["rendition_id"],
        )
    except (TypeError, ValueError) as exc:
        raise DocumentSourceCorruptionError(
            "stored converted representation does not satisfy ConvertedRepresentation"
        ) from exc


def _record_from_json(raw: object, *, schema_version: int) -> SourceRecord:
    base_fields = (
        "source_id",
        "namespace",
        "content_hash",
        "media_type",
        "byte_size",
        "acquisition_receipts",
        "representations",
        "created_at",
        "revision",
    )
    fields = base_fields + (
        ("native_representations",) if schema_version == _RECORD_SCHEMA_V2 else ()
    )
    if schema_version == _RECORD_SCHEMA_V3:
        fields = base_fields + (
            "native_representations",
            "conversion_renditions",
            "converted_representations",
        )
    data = _require_exact_keys(_strict_json("source record", raw), fields, "source record")
    if not isinstance(data["acquisition_receipts"], list):
        raise DocumentSourceCorruptionError("stored acquisition_receipts must be a list")
    if not isinstance(data["representations"], list):
        raise DocumentSourceCorruptionError("stored representations must be a list")
    native_members: tuple[NativeRepresentation, ...] = ()
    if schema_version in (_RECORD_SCHEMA_V2, _RECORD_SCHEMA_V3):
        if not isinstance(data["native_representations"], list):
            raise DocumentSourceCorruptionError("stored native_representations must be a list")
        native_members = tuple(
            _native_representation_from_payload(item)
            for item in data["native_representations"]
        )
    renditions: tuple[ConversionRendition, ...] = ()
    converted: tuple[ConvertedRepresentation, ...] = ()
    if schema_version == _RECORD_SCHEMA_V3:
        if not isinstance(data["conversion_renditions"], list):
            raise DocumentSourceCorruptionError("stored conversion_renditions must be a list")
        renditions = tuple(
            _conversion_rendition_from_payload(item)
            for item in data["conversion_renditions"]
        )
        if not isinstance(data["converted_representations"], list):
            raise DocumentSourceCorruptionError(
                "stored converted_representations must be a list"
            )
        converted = tuple(
            _converted_representation_from_payload(item)
            for item in data["converted_representations"]
        )
    try:
        return SourceRecord(
            source_id=data["source_id"],
            namespace=data["namespace"],
            content_hash=data["content_hash"],
            media_type=data["media_type"],
            byte_size=data["byte_size"],
            acquisition_receipts=tuple(
                _receipt_from_payload(item) for item in data["acquisition_receipts"]
            ),
            representations=tuple(
                _representation_from_payload(item) for item in data["representations"]
            ),
            created_at=data["created_at"],
            revision=data["revision"],
            native_representations=native_members,
            conversion_renditions=renditions,
            converted_representations=converted,
        )
    except (TypeError, ValueError) as exc:
        raise DocumentSourceCorruptionError(
            "stored source record does not satisfy SourceRecord"
        ) from exc


def _page_texts_from_bytes(raw: object) -> tuple[str, ...]:
    payload = _stored_bytes("representation payload", raw)
    try:
        decoded_text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise DocumentSourceCorruptionError(
            "stored representation payload is not valid UTF-8 JSON"
        ) from exc
    decoded = _strict_json("representation payload", decoded_text)
    if not isinstance(decoded, list) or any(not isinstance(text, str) for text in decoded):
        raise DocumentSourceCorruptionError(
            "stored representation payload is not a JSON array of page strings"
        )
    return tuple(decoded)


def _check_source_bytes(content_hash: str, byte_size: int, source_bytes: bytes) -> None:
    if len(source_bytes) != byte_size:
        raise DocumentSourceCorruptionError("stored source bytes size does not match byte_size")
    if hashlib.sha256(source_bytes).hexdigest() != content_hash:
        raise DocumentSourceCorruptionError("stored source bytes do not match content_hash")


def _check_state_row(row: dict[str, Any], *, source_id: str) -> tuple[int, str]:
    if _stored_int("state schema_version", row.get("schema_version")) != _SCHEMA_VERSION:
        raise DocumentSourceCorruptionError("stored source state has unfamiliar schema version")
    head = _stored_int("state head_revision", row.get("head_revision"))
    size = _stored_int("state byte_size", row.get("byte_size"))
    digest = _stored_str("state content_hash", row.get("content_hash"))
    namespace = _stored_str("state namespace", row.get("namespace"))
    if head < 1 or size < 0:
        raise DocumentSourceCorruptionError("stored state has invalid head or size")
    try:
        expected = source_identity(namespace, digest)
        _require_nonblank("media_type", row.get("media_type"))
        stamp = datetime.fromisoformat(_stored_str("state created_at", row.get("created_at")))
        if stamp.tzinfo is None or stamp.utcoffset() != timedelta(0):
            raise ValueError("created_at must be UTC")
    except ValueError as exc:
        raise DocumentSourceCorruptionError("stored state metadata is invalid") from exc
    if source_id != expected:
        raise DocumentSourceCorruptionError("stored source identity does not match namespace/hash")
    return head, digest


def _check_snapshot_binding(record: SourceRecord, state: dict[str, Any], *,
                            source_id: str, namespace: str, revision: int) -> None:
    _check_state_row(state, source_id=source_id)
    if (record.source_id != source_id or record.namespace != namespace
            or state.get("namespace") != namespace or record.revision != revision
            or any(getattr(record, key) != state.get(key)
                   for key in ("content_hash", "byte_size", "media_type", "created_at"))):
        raise DocumentSourceCorruptionError("source snapshot does not match state identity and metadata")
    for representation in record.representations:
        expected = representation_identity(namespace, record.content_hash,
            parser_id=representation.parser_id, parser_version=representation.parser_version,
            parser_settings_digest=representation.parser_settings_digest,
            normalizer_version=representation.normalizer_version)
        if representation.representation_id != expected:
            raise DocumentSourceCorruptionError("snapshot representation identity disagrees with parser inputs")
    for native in record.native_representations:
        if native.source_digest != record.content_hash:
            raise DocumentSourceCorruptionError(
                "snapshot native representation source_digest disagrees with the source"
            )
        expected_native = native_representation_identity(
            namespace,
            record.content_hash,
            native.parsed_digest,
            parser_id=native.parser_id,
            parser_version=native.parser_version,
            parser_settings_digest=native.parser_settings_digest,
            normalizer_version=native.normalizer_version,
        )
        if native.representation_id != expected_native:
            raise DocumentSourceCorruptionError(
                "snapshot native representation identity disagrees with parser inputs"
            )
    for rendition in record.conversion_renditions:
        if (
            rendition.namespace != record.namespace
            or rendition.source_id != record.source_id
            or rendition.source_digest != record.content_hash
        ):
            raise DocumentSourceCorruptionError(
                "snapshot conversion rendition lineage disagrees with the source"
            )
    for converted in record.converted_representations:
        if (
            converted.namespace != record.namespace
            or converted.source_id != record.source_id
            or converted.representation.source_digest != record.content_hash
        ):
            raise DocumentSourceCorruptionError(
                "snapshot converted representation lineage disagrees with the source"
            )



def _lock_state_tx(
    tx: Neo4jTransaction,
    *,
    source_id: str,
    namespace: str,
    with_bytes: bool,
) -> tuple[dict[str, Any], bytes | None]:
    rows = tx.execute(
        _STATE_LOCK_WITH_BYTES_QUERY if with_bytes else _STATE_LOCK_QUERY,
        {"source_id": source_id, "namespace": namespace},
    )
    if not rows:
        raise KeyError(f"source {source_id!r} does not exist in namespace {namespace!r}")
    if len(rows) != 1:
        raise DocumentSourceCorruptionError("source state identity is not unique")
    row = dict(rows[0])
    source_bytes = None
    if with_bytes:
        source_bytes = _stored_bytes("state content_bytes", row.get("content_bytes"))
    return row, source_bytes


def _read_snapshot_tx(tx: Neo4jTransaction, *, source_id: str, namespace: str,
                      revision: int, state: dict[str, Any]) -> SourceRecord:
    rows = tx.execute(
        _SNAPSHOT_QUERY,
        {"source_id": source_id, "namespace": namespace, "revision": revision},
    )
    if len(rows) != 1:
        raise DocumentSourceCorruptionError(
            f"revision snapshot {revision} for source {source_id!r} is missing or duplicated"
        )
    row = rows[0]
    if row.get("revision_key") != _revision_key(source_id, revision):
        raise DocumentSourceCorruptionError("stored revision_key does not match the revision identity")
    if row.get("source_id") != source_id:
        raise DocumentSourceCorruptionError("stored revision source_id does not match the source")
    if _stored_int("revision number", row.get("revision")) != revision:
        raise DocumentSourceCorruptionError("stored revision number does not match the snapshot key")
    schema_version = _stored_int("revision schema_version", row.get("schema_version"))
    if schema_version not in _KNOWN_RECORD_SCHEMAS:
        raise DocumentSourceCorruptionError(
            f"stored revision snapshot has unfamiliar schema version {schema_version}"
        )
    record = _record_from_json(row.get("record_json"), schema_version=schema_version)
    _check_snapshot_binding(record, state, source_id=source_id, namespace=namespace, revision=revision)
    if row.get("namespace") != namespace:
        raise DocumentSourceCorruptionError("snapshot row namespace disagrees")
    return record


def _reserve_receipt_tx(
    tx: Neo4jTransaction,
    receipt: AcquisitionReceipt,
    *,
    namespace: str,
    created_at: str,
) -> None:
    rows = tx.execute(
        """
        MERGE (i:DocumentSourceReceiptIdentity {receipt_key:$receipt_key})
        ON CREATE SET i.receipt_id=$receipt_id,
                      i.source_id=$source_id,
                      i.namespace=$namespace,
                      i.created_at=$created_at
        RETURN i.receipt_id AS receipt_id,
               i.source_id AS source_id,
               i.namespace AS namespace
        """,
        {
            "receipt_key": _receipt_key(namespace, receipt.receipt_id),
            "receipt_id": receipt.receipt_id,
            "source_id": receipt.source_id,
            "namespace": namespace,
            "created_at": created_at,
        },
    )
    if len(rows) != 1:
        raise DocumentSourceCorruptionError("receipt identity merge did not resolve exactly one row")
    row = rows[0]
    if (
        row.get("source_id") != receipt.source_id
        or row.get("namespace") != namespace
        or row.get("receipt_id") != receipt.receipt_id
    ):
        raise DocumentSourceConflictError(
            "receipt identity is already reserved for a different source"
        )


def _merge_revision_snapshot_tx(
    tx: Neo4jTransaction,
    record: SourceRecord,
    record_json: str,
) -> SourceRecord:
    rows = tx.execute(
        """
        MERGE (r:DocumentSourceRevision {revision_key:$revision_key})
        ON CREATE SET r.source_id=$source_id,
                      r.namespace=$namespace,
                      r.revision=$revision,
                      r.schema_version=$schema_version,
                      r.record_json=$record_json,
                      r.created_at=$created_at
        RETURN r.source_id AS source_id,
               r.namespace AS namespace,
               r.revision AS revision,
               r.schema_version AS schema_version,
               r.record_json AS record_json
        """,
        {
            "revision_key": _revision_key(record.source_id, record.revision),
            "source_id": record.source_id,
            "namespace": record.namespace,
            "revision": record.revision,
            "schema_version": _record_schema_version(record),
            "record_json": record_json,
            "created_at": record.created_at,
        },
    )
    if len(rows) != 1:
        raise DocumentSourceCorruptionError("revision snapshot merge did not resolve exactly one row")
    row = rows[0]
    if row.get("source_id") != record.source_id or row.get("namespace") != record.namespace:
        raise DocumentSourceCorruptionError("stored revision snapshot identity does not match")
    if (
        _stored_int("revision number", row.get("revision")) != record.revision
        or _stored_int("revision schema_version", row.get("schema_version"))
        != _record_schema_version(record)
    ):
        raise DocumentSourceCorruptionError("stored revision snapshot version does not match")
    stored_json = _stored_str("revision record_json", row.get("record_json"))
    if stored_json != record_json:
        raise DocumentSourceConflictError(
            "revision snapshot already exists with different content"
        )
    return _record_from_json(stored_json, schema_version=_record_schema_version(record))


def _advance_head_tx(tx: Neo4jTransaction, *, source_id: str, current: int, new: int) -> None:
    rows = tx.execute(
        """
        MATCH (s:DocumentSourceState {source_id:$source_id})
        WHERE s.head_revision = $current
        SET s.head_revision = $new
        RETURN s.head_revision AS head_revision
        """,
        {"source_id": source_id, "current": current, "new": new},
    )
    if len(rows) != 1 or _stored_int("head_revision", rows[0].get("head_revision")) != new:
        raise DocumentSourceConflictError("source head moved during the mutation")


def _merge_payload_tx(
    tx: Neo4jTransaction,
    representation: Representation | NativeRepresentation,
    *,
    namespace: str,
    source_revision: int,
    payload_bytes: bytes,
    representation_json: str,
    schema_version: int = _SCHEMA_VERSION,
) -> None:
    rows = tx.execute(
        """
        MERGE (p:DocumentRepresentationPayload {representation_id:$representation_id})
        ON CREATE SET p.source_id=$source_id,
                      p.namespace=$namespace,
                      p.schema_version=$schema_version,
                      p.source_revision=$source_revision,
                      p.representation_json=$representation_json,
                      p.payload_bytes=$payload_bytes,
                      p.created_at=$created_at
        RETURN p.source_id AS source_id,
               p.namespace AS namespace,
               p.schema_version AS schema_version,
               p.source_revision AS source_revision,
               p.representation_json AS representation_json,
               p.payload_bytes AS payload_bytes
        """,
        {
            "representation_id": representation.representation_id,
            "source_id": representation.source_id,
            "namespace": namespace,
            "schema_version": schema_version,
            "source_revision": source_revision,
            "representation_json": representation_json,
            "payload_bytes": payload_bytes,
            "created_at": representation.created_at if isinstance(representation, Representation) else None,
        },
    )
    if len(rows) != 1:
        raise DocumentSourceCorruptionError("representation payload merge did not resolve exactly one row")
    row = rows[0]
    if row.get("source_id") != representation.source_id or row.get("namespace") != namespace:
        raise DocumentSourceConflictError(
            "representation payload identity is already stored for a different source"
        )
    if (
        _stored_int("payload schema_version", row.get("schema_version")) != schema_version
        or _stored_int("payload source_revision", row.get("source_revision")) != source_revision
        or _stored_str("payload representation_json", row.get("representation_json")) != representation_json
        or _stored_bytes("payload payload_bytes", row.get("payload_bytes")) != payload_bytes
    ):
        raise DocumentSourceConflictError(
            "representation payload is already stored with different content"
        )


def _read_validated_payload_row_tx(
    tx: Neo4jTransaction,
    *,
    representation_id: str,
    source_id: str,
    namespace: str,
    chosen_revision: int,
    representation_json: str,
    payload_bytes: bytes,
    schema_version: int = _SCHEMA_VERSION,
) -> dict[str, Any]:
    """Fetch and fully validate the stored payload row for one representation."""
    rows = tx.execute(
        """
        MATCH (p:DocumentRepresentationPayload {representation_id:$representation_id})
        RETURN p.source_id AS source_id,
               p.namespace AS namespace,
               p.schema_version AS schema_version,
               p.source_revision AS source_revision,
               p.representation_json AS representation_json,
               p.payload_bytes AS payload_bytes
        """,
        {"representation_id": representation_id},
    )
    if len(rows) > 1:
        raise DocumentSourceCorruptionError("representation payload identity is not unique")
    if not rows:
        raise DocumentSourceCorruptionError("stored representation payload is missing")
    row = dict(rows[0])
    schema_version_stored = _stored_int("payload schema_version", row.get("schema_version"))
    if schema_version_stored != schema_version:
        raise DocumentSourceCorruptionError(
            f"stored representation payload has unfamiliar schema version {schema_version_stored}"
        )
    if row.get("source_id") != source_id or row.get("namespace") != namespace:
        raise DocumentSourceCorruptionError(
            "stored representation payload identity does not match the source"
        )
    source_revision = _stored_int("payload source_revision", row.get("source_revision"))
    if source_revision < 1 or source_revision > chosen_revision:
        raise DocumentSourceCorruptionError(
            "stored representation payload source_revision is outside the chosen revision"
        )
    if _stored_str("payload representation_json", row.get("representation_json")) != representation_json:
        raise DocumentSourceCorruptionError(
            "stored representation payload metadata does not match the request"
        )
    if _stored_bytes("payload payload_bytes", row.get("payload_bytes")) != payload_bytes:
        raise DocumentSourceCorruptionError(
            "stored representation payload bytes are not the canonical bytes"
        )
    return row


def _checked_scoped_snapshot(
    row: dict[str, Any],
    *,
    namespace: str,
    source_id: str,
    requested_revision: int | None,
) -> SourceRecord | None:
    if row.get("state_namespace") is None:
        return None
    if row.get("state_namespace") != namespace:
        return None
    state_schema = _stored_int("state schema_version", row.get("state_schema_version"))
    if state_schema != _SCHEMA_VERSION:
        raise DocumentSourceCorruptionError(
            f"stored source state has unfamiliar schema version {state_schema}"
        )
    head = _stored_int("state head_revision", row.get("state_head_revision"))
    if head < 1:
        raise DocumentSourceCorruptionError("stored source head_revision is below 1")
    if row.get("revision_key") is None:
        if requested_revision is not None and requested_revision != head:
            return None
        raise DocumentSourceCorruptionError("stored head revision snapshot is missing")
    chosen = (
        _stored_int("revision number", row.get("revision_number"))
        if requested_revision is not None
        else head
    )
    if chosen < 1:
        raise DocumentSourceCorruptionError("chosen revision number is below 1")
    if row.get("revision_key") != _revision_key(source_id, chosen):
        raise DocumentSourceCorruptionError("stored revision_key does not match the revision identity")
    if row.get("revision_source_id") != source_id or row.get("revision_namespace") != namespace:
        raise DocumentSourceCorruptionError("stored revision snapshot identity does not match the source")
    revision_schema = _stored_int("revision schema_version", row.get("revision_schema_version"))
    if revision_schema not in _KNOWN_RECORD_SCHEMAS:
        raise DocumentSourceCorruptionError(
            f"stored revision snapshot has unfamiliar schema version {revision_schema}"
        )
    state = {key: row.get("state_" + key) for key in (
        "namespace", "content_hash", "byte_size", "media_type", "created_at", "schema_version", "head_revision")}
    record = _record_from_json(row.get("record_json"), schema_version=revision_schema)
    _check_snapshot_binding(record, state, source_id=source_id, namespace=namespace, revision=chosen)
    if requested_revision is not None and chosen != requested_revision:
        raise DocumentSourceCorruptionError("snapshot revision disagrees with request")
    if chosen > head:
        raise DocumentSourceCorruptionError("snapshot is ahead of source head")
    if (
        record.source_id != source_id
        or record.namespace != namespace
        or record.content_hash != _stored_str("state content_hash", row.get("state_content_hash"))
        or record.byte_size != _stored_int("state byte_size", row.get("state_byte_size"))
        or record.revision != chosen
    ):
        raise DocumentSourceCorruptionError(
            "stored source record does not match its persisted source metadata"
        )
    return record


def _check_inventory_introduction(
    reader: Any,
    *,
    record: SourceRecord,
    item: Any,
    inventory_name: str,
    id_attr: str,
    introduction_revision: int,
    what: str,
) -> None:
    """Bind the stored introduction marker to immutable inventory history.

    Both current reads and transaction-locked replays cross this same check.
    Original-only revision 1 can never introduce an inventory member.
    """
    if introduction_revision < 2 or introduction_revision > record.revision:
        raise DocumentSourceCorruptionError(f"{what} introduction revision is invalid")
    state = {key: getattr(record, key) for key in (
        "namespace", "content_hash", "byte_size", "media_type", "created_at")}
    state.update(schema_version=_SCHEMA_VERSION, head_revision=record.revision)
    introduced = _read_snapshot_tx(reader, source_id=record.source_id, namespace=record.namespace,
        revision=introduction_revision, state=state)
    preceding = _read_snapshot_tx(reader, source_id=record.source_id, namespace=record.namespace,
        revision=introduction_revision - 1, state=state)
    inventory = getattr(introduced, inventory_name)
    if item not in inventory or any(
        getattr(existing, id_attr) == getattr(item, id_attr)
        for existing in getattr(preceding, inventory_name)
    ):
        raise DocumentSourceCorruptionError(f"{what} does not match its actual introduction revision")


def _merge_conversion_rendition_tx(
    tx: Neo4jTransaction,
    rendition: ConversionRendition,
    *,
    namespace: str,
    source_revision: int,
    derived_bytes: bytes,
) -> None:
    rendition_json = conversion_rendition_bytes(rendition).decode("utf-8")
    rows = tx.execute(
        """
        MERGE (n:DocumentConversionRendition {rendition_id:$rendition_id})
        ON CREATE SET n.source_id=$source_id,
                      n.namespace=$namespace,
                      n.schema_version=$schema_version,
                      n.source_revision=$source_revision,
                      n.rendition_json=$rendition_json,
                      n.derived_bytes=$derived_bytes
        RETURN n.source_id AS source_id,
               n.namespace AS namespace,
               n.schema_version AS schema_version,
               n.source_revision AS source_revision,
               n.rendition_json AS rendition_json,
               n.derived_bytes AS derived_bytes
        """,
        {
            "rendition_id": rendition.rendition_id,
            "source_id": rendition.source_id,
            "namespace": namespace,
            "schema_version": CONVERSION_NODE_SCHEMA_VERSION,
            "source_revision": source_revision,
            "rendition_json": rendition_json,
            "derived_bytes": derived_bytes,
        },
    )
    if len(rows) != 1:
        raise DocumentSourceCorruptionError("conversion rendition merge did not resolve exactly one row")
    row = rows[0]
    if (
        row.get("source_id") != rendition.source_id
        or row.get("namespace") != namespace
    ):
        raise DocumentSourceConflictError(
            "conversion rendition identity is already stored for a different source"
        )
    if (
        _stored_int("rendition schema_version", row.get("schema_version"))
        != CONVERSION_NODE_SCHEMA_VERSION
        or _stored_int("rendition source_revision", row.get("source_revision")) != source_revision
        or _stored_str("rendition rendition_json", row.get("rendition_json")) != rendition_json
        or _stored_bytes("rendition derived_bytes", row.get("derived_bytes")) != derived_bytes
    ):
        raise DocumentSourceConflictError(
            "conversion rendition is already stored with different content"
        )


def _load_conversion_rendition_row(
    reader: Any,
    *,
    rendition: ConversionRendition,
    namespace: str,
    chosen_revision: int,
) -> tuple[int, bytes]:
    """Fetch and fully validate the stored rendition node; return (introduction, derived)."""
    rows = reader.execute(
        """
        MATCH (n:DocumentConversionRendition {rendition_id:$rendition_id})
        RETURN n.source_id AS source_id,
               n.namespace AS namespace,
               n.schema_version AS schema_version,
               n.source_revision AS source_revision,
               n.rendition_json AS rendition_json,
               n.derived_bytes AS derived_bytes
        """,
        {"rendition_id": rendition.rendition_id},
    )
    if len(rows) > 1:
        raise DocumentSourceCorruptionError("conversion rendition identity is not unique")
    if not rows:
        raise DocumentSourceCorruptionError("stored conversion rendition node is missing")
    row = dict(rows[0])
    if row.get("source_id") != rendition.source_id or row.get("namespace") != namespace:
        raise DocumentSourceCorruptionError(
            "stored conversion rendition identity does not match the source"
        )
    if (
        _stored_int("rendition schema_version", row.get("schema_version"))
        != CONVERSION_NODE_SCHEMA_VERSION
    ):
        raise DocumentSourceCorruptionError(
            "stored conversion rendition has an unfamiliar schema version"
        )
    source_revision = _stored_int("rendition source_revision", row.get("source_revision"))
    if source_revision < 2 or source_revision > chosen_revision:
        raise DocumentSourceCorruptionError(
            "stored conversion rendition source_revision is outside the chosen revision"
        )
    try:
        stored = conversion_rendition_from_bytes(
            _stored_str("rendition rendition_json", row.get("rendition_json")).encode("utf-8")
        )
    except ValueError as exc:
        raise DocumentSourceCorruptionError(
            f"stored conversion rendition metadata is not canonical: {exc}"
        ) from exc
    if stored != rendition:
        raise DocumentSourceCorruptionError(
            "stored conversion rendition metadata does not match the source snapshot"
        )
    derived_bytes = _stored_bytes("rendition derived_bytes", row.get("derived_bytes"))
    return source_revision, derived_bytes


def _check_native_introduction(
    reader: Any, *, record: SourceRecord, representation: NativeRepresentation,
    introduction_revision: int,
) -> None:
    _check_inventory_introduction(
        reader,
        record=record,
        item=representation,
        inventory_name="native_representations",
        id_attr="representation_id",
        introduction_revision=introduction_revision,
        what="native payload",
    )


class DocumentSourceRepository:
    """Neo4j-backed storage for documentary sources and their immutable revisions."""

    def __init__(self, neo4j: Any, *, max_source_bytes: int = DEFAULT_MAX_SOURCE_BYTES) -> None:
        if isinstance(max_source_bytes, bool) or not isinstance(max_source_bytes, int):
            raise ValueError("max_source_bytes must be a positive integer")
        if max_source_bytes < 1:
            raise ValueError("max_source_bytes must be a positive integer")
        self._neo4j = neo4j
        self._max_source_bytes = max_source_bytes

    def activate(self) -> None:
        """Create only the additive DocumentSource uniqueness constraints."""
        for query in DOCUMENT_SOURCE_SCHEMA_QUERIES:
            self._neo4j.execute(query)

    def create(self, source: SourceRecord, source_bytes: bytes) -> SourceRecord:
        """Persist a revision-1 source with exactly one receipt and its raw bytes."""
        if not isinstance(source, SourceRecord):
            raise ValueError("source must be a SourceRecord")
        if not isinstance(source_bytes, (bytes, bytearray)):
            raise ValueError("source_bytes must be bytes")
        payload = bytes(source_bytes)
        if source.revision != 1:
            raise ValueError("a new source must be created at revision 1")
        if source.representations:
            raise ValueError("a new source must have no representations")
        if source.native_representations:
            raise ValueError("a new source must have no native representations")
        if source.conversion_renditions:
            raise ValueError("a new source must have no conversion renditions")
        if source.converted_representations:
            raise ValueError("a new source must have no converted representations")
        if len(source.acquisition_receipts) != 1:
            raise ValueError("a new source must have exactly one acquisition receipt")
        if len(payload) > self._max_source_bytes:
            raise ValueError(
                f"source_bytes exceed the configured limit of {self._max_source_bytes} bytes"
            )
        content_hash = hashlib.sha256(payload).hexdigest()
        if source.content_hash != content_hash:
            raise ValueError("source content_hash does not match the source bytes")
        if source.byte_size != len(payload):
            raise ValueError("source byte_size does not match the source bytes")
        if source.source_id != source_identity(source.namespace, content_hash):
            raise ValueError("source_id is not the deterministic identity of the source bytes")
        record_json = _record_json(source)

        def work(tx: Neo4jTransaction) -> SourceRecord:
            create_nonce = uuid.uuid4().hex
            rows = tx.execute(
                """
                MERGE (s:DocumentSourceState {source_id:$source_id})
                ON CREATE SET s.namespace=$namespace,
                              s.content_hash=$content_hash,
                              s.byte_size=$byte_size,
                              s.media_type=$media_type,
                              s.content_bytes=$content_bytes,
                              s.created_at=$created_at,
                              s.schema_version=$schema_version,
                              s.head_revision=1,
                              s.create_nonce=$create_nonce
                SET s.coordination_epoch = coalesce(s.coordination_epoch, 0) + 1
                RETURN s.namespace AS namespace,
                       s.content_hash AS content_hash,
                       s.byte_size AS byte_size,
                       s.media_type AS media_type,
                       s.created_at AS created_at,
                       s.schema_version AS schema_version,
                       s.head_revision AS head_revision,
                       s.create_nonce AS create_nonce,
                       s.content_bytes AS content_bytes
                """,
                {
                    "source_id": source.source_id,
                    "namespace": source.namespace,
                    "content_hash": source.content_hash,
                    "byte_size": source.byte_size,
                    "media_type": source.media_type,
                    "content_bytes": payload,
                    "created_at": source.created_at,
                    "schema_version": _SCHEMA_VERSION,
                    "create_nonce": create_nonce,
                },
            )
            if len(rows) != 1:
                raise DocumentSourceCorruptionError("source state merge did not resolve exactly one row")
            state = dict(rows[0])
            if (
                state.get("namespace") != source.namespace
                or state.get("content_hash") != source.content_hash
                or state.get("media_type") != source.media_type
                or _stored_int("state byte_size", state.get("byte_size")) != source.byte_size
                or state.get("created_at") != source.created_at
            ):
                raise DocumentSourceConflictError(
                    "a source with this identity already exists with different content"
                )
            if _stored_int("state schema_version", state.get("schema_version")) != _SCHEMA_VERSION:
                raise DocumentSourceCorruptionError(
                    "stored source state has an unfamiliar schema version"
                )
            _reserve_receipt_tx(
                tx,
                source.acquisition_receipts[0],
                namespace=source.namespace,
                created_at=source.created_at,
            )
            if state.get("create_nonce") == create_nonce:
                tx.execute("MATCH (s:DocumentSourceState {source_id:$source_id, namespace:$namespace}) REMOVE s.create_nonce",
                           {"source_id": source.source_id, "namespace": source.namespace})
                return _merge_revision_snapshot_tx(tx, source, record_json)
            stored_bytes = _stored_bytes("state content_bytes", state.get("content_bytes"))
            if stored_bytes != payload:
                raise DocumentSourceCorruptionError(
                    "stored source bytes do not match the replayed source bytes"
                )
            head_revision = _stored_int("state head_revision", state.get("head_revision"))
            if head_revision < 1:
                raise DocumentSourceCorruptionError("stored source head_revision is below 1")
            first = _read_snapshot_tx(tx, source_id=source.source_id, namespace=source.namespace, revision=1, state=state)
            if first != source:
                raise DocumentSourceConflictError(
                    "the stored first revision differs from the replayed source record"
                )
            if head_revision == 1:
                return first
            current = _read_snapshot_tx(tx, source_id=source.source_id, namespace=source.namespace, revision=head_revision, state=state)
            _check_source_bytes(current.content_hash, current.byte_size, stored_bytes)
            return current

        return self._neo4j.execute_write(work)

    def get(
        self,
        *,
        namespace: str,
        source_id: str,
        revision: int | None = None,
    ) -> SourceRecord | None:
        """Return the chosen immutable revision, or the head when none is named."""
        namespace = _require_namespace("namespace", namespace)
        _require_nonblank("source_id", source_id)
        if revision is not None:
            _require_revision("revision", revision)
        rows = self._neo4j.execute(
            _SCOPED_SNAPSHOT_QUERY,
            {"source_id": source_id, "namespace": namespace, "revision": revision},
        )
        if not rows:
            return None
        if len(rows) != 1:
            raise DocumentSourceCorruptionError("source state identity is not unique")
        return _checked_scoped_snapshot(
            dict(rows[0]),
            namespace=namespace,
            source_id=source_id,
            requested_revision=revision,
        )

    def get_bytes(self, *, namespace: str, source_id: str) -> bytes | None:
        """Return the verified source bytes, or None when absent in this namespace."""
        namespace = _require_namespace("namespace", namespace)
        _require_nonblank("source_id", source_id)
        rows = self._neo4j.execute(
            """
            MATCH (s:DocumentSourceState {source_id:$source_id, namespace:$namespace})
            RETURN s.namespace AS namespace,
                   s.head_revision AS head_revision,
                   s.content_hash AS content_hash,
                   s.byte_size AS byte_size,
                   s.media_type AS media_type,
                   s.created_at AS created_at,
                   s.schema_version AS schema_version,
                   s.content_bytes AS content_bytes
            """,
            {"source_id": source_id, "namespace": namespace},
        )
        if not rows:
            return None
        if len(rows) != 1:
            raise DocumentSourceCorruptionError("source state identity is not unique")
        row = dict(rows[0])
        _, content_hash = _check_state_row(row, source_id=source_id)
        byte_size = _stored_int("state byte_size", row.get("byte_size"))
        source_bytes = _stored_bytes("state content_bytes", row.get("content_bytes"))
        _check_source_bytes(content_hash, byte_size, source_bytes)
        if source_id != source_identity(namespace, content_hash):
            raise DocumentSourceCorruptionError(
                "stored source_id is not the deterministic identity of (namespace, content_hash)"
            )
        return source_bytes

    def append_receipt(
        self,
        *,
        namespace: str,
        source_id: str,
        expected_revision: int,
        receipt: AcquisitionReceipt,
    ) -> SourceRecord:
        """Append one acquisition receipt, producing the next immutable revision."""
        namespace = _require_namespace("namespace", namespace)
        _require_nonblank("source_id", source_id)
        _require_revision("expected_revision", expected_revision)
        if not isinstance(receipt, AcquisitionReceipt):
            raise ValueError("receipt must be an AcquisitionReceipt")
        if receipt.source_id != source_id:
            raise ValueError("receipt source_id must match the source")

        def work(tx: Neo4jTransaction) -> SourceRecord:
            state, source_bytes = _lock_state_tx(
                tx, source_id=source_id, namespace=namespace, with_bytes=True
            )
            head, content_hash = _check_state_row(state, source_id=source_id)
            current = _read_snapshot_tx(tx, source_id=source_id, namespace=namespace, revision=head, state=state)
            _check_source_bytes(content_hash, current.byte_size, source_bytes)
            for existing in current.acquisition_receipts:
                if existing.receipt_id == receipt.receipt_id:
                    if existing == receipt:
                        return current
                    raise DocumentSourceConflictError(
                        "receipt id is already recorded with different fields"
                    )
            if expected_revision != current.revision:
                raise DocumentSourceConflictError(
                    f"expected revision {expected_revision} but the source head is {current.revision}"
                )
            _reserve_receipt_tx(
                tx,
                receipt,
                namespace=namespace,
                created_at=current.created_at,
            )
            new_record = replace(
                current,
                revision=current.revision + 1,
                acquisition_receipts=current.acquisition_receipts + (receipt,),
            )
            stored = _merge_revision_snapshot_tx(tx, new_record, _record_json(new_record))
            _advance_head_tx(tx, source_id=source_id, current=current.revision, new=new_record.revision)
            return stored

        return self._neo4j.execute_write(work)

    def add_representation(
        self,
        *,
        namespace: str,
        source_id: str,
        expected_revision: int,
        representation: Representation,
        page_texts: tuple[str, ...],
    ) -> SourceRecord:
        """Append one verified representation, producing the next immutable revision."""
        namespace = _require_namespace("namespace", namespace)
        _require_nonblank("source_id", source_id)
        _require_revision("expected_revision", expected_revision)
        if not isinstance(representation, Representation):
            raise ValueError("representation must be a Representation")
        if representation.source_id != source_id:
            raise ValueError("representation source_id must match the source")
        payload_bytes = representation_bytes(page_texts)
        if len(payload_bytes) > self._max_source_bytes:
            raise ValueError(
                f"representation payload exceeds the configured limit of {self._max_source_bytes} bytes"
            )
        representation_json = _canonical_json(asdict(representation))

        def work(tx: Neo4jTransaction) -> SourceRecord:
            state, source_bytes = _lock_state_tx(
                tx, source_id=source_id, namespace=namespace, with_bytes=True
            )
            head, content_hash = _check_state_row(state, source_id=source_id)
            current = _read_snapshot_tx(tx, source_id=source_id, namespace=namespace, revision=head, state=state)
            _check_source_bytes(content_hash, current.byte_size, source_bytes)
            existing_matches = [
                item
                for item in current.representations
                if item.representation_id == representation.representation_id
            ]
            if existing_matches:
                if (
                    existing_matches[0] != representation
                    or representation_digest(page_texts) != representation.byte_digest
                ):
                    raise DocumentSourceConflictError(
                        "representation id is already recorded with different content"
                    )
                _read_validated_payload_row_tx(
                    tx,
                    representation_id=representation.representation_id,
                    source_id=source_id,
                    namespace=namespace,
                    chosen_revision=current.revision,
                    representation_json=representation_json,
                    payload_bytes=payload_bytes,
                )
                return current
            if expected_revision != current.revision:
                raise DocumentSourceConflictError(
                    f"expected revision {expected_revision} but the source head is {current.revision}"
                )
            expected_id = representation_identity(
                namespace,
                content_hash,
                parser_id=representation.parser_id,
                parser_version=representation.parser_version,
                parser_settings_digest=representation.parser_settings_digest,
                normalizer_version=representation.normalizer_version,
            )
            if representation.representation_id != expected_id:
                raise DocumentSourceConflictError(
                    "representation_id is not the deterministic identity of the parser inputs"
                )
            candidate = replace(
                current,
                revision=current.revision + 1,
                representations=current.representations + (representation,),
            )
            try:
                VerifiedRepresentation(
                    source=candidate,
                    representation=representation,
                    source_bytes=source_bytes if source_bytes is not None else b"",
                    page_texts=page_texts,
                )
            except ValueError as exc:
                raise DocumentSourceConflictError(
                    f"candidate representation does not verify against the stored source: {exc}"
                ) from exc
            _merge_payload_tx(
                tx,
                representation,
                namespace=namespace,
                source_revision=candidate.revision,
                payload_bytes=payload_bytes,
                representation_json=representation_json,
            )
            stored = _merge_revision_snapshot_tx(tx, candidate, _record_json(candidate))
            _advance_head_tx(tx, source_id=source_id, current=current.revision, new=candidate.revision)
            return stored

        return self._neo4j.execute_write(work)

    def get_verified(
        self,
        *,
        namespace: str,
        source_id: str,
        representation_id: str,
        source_revision: int | None = None,
    ) -> VerifiedRepresentation | None:
        """Return a fully verified representation bound to the stored source bytes."""
        namespace = _require_namespace("namespace", namespace)
        _require_nonblank("source_id", source_id)
        _require_nonblank("representation_id", representation_id)
        if source_revision is not None:
            _require_revision("source_revision", source_revision)
        rows = self._neo4j.execute(
            _VERIFIED_PAYLOAD_QUERY,
            {
                "source_id": source_id,
                "namespace": namespace,
                "source_revision": source_revision,
                "representation_id": representation_id,
            },
        )
        if not rows:
            return None
        if len(rows) != 1:
            raise DocumentSourceCorruptionError("source state identity is not unique")
        row = dict(rows[0])
        record = _checked_scoped_snapshot(
            row,
            namespace=namespace,
            source_id=source_id,
            requested_revision=source_revision,
        )
        if record is None:
            return None
        matching = [
            item
            for item in record.representations
            if item.representation_id == representation_id
        ]
        if not matching:
            return None
        if len(matching) != 1:
            raise DocumentSourceCorruptionError(
                "stored source record has duplicate representation ids"
            )
        representation = matching[0]
        if row.get("payload_representation_id") is None:
            raise DocumentSourceCorruptionError(
                "stored representation payload is missing for a recorded representation"
            )
        if (
            row.get("payload_representation_id") != representation_id
            or row.get("payload_source_id") != source_id
            or row.get("payload_namespace") != namespace
        ):
            raise DocumentSourceCorruptionError(
                "stored representation payload identity does not match the request"
            )
        payload_schema = _stored_int("payload schema_version", row.get("payload_schema_version"))
        if payload_schema != _SCHEMA_VERSION:
            raise DocumentSourceCorruptionError(
                f"stored representation payload has unfamiliar schema version {payload_schema}"
            )
        payload_source_revision = _stored_int(
            "payload source_revision", row.get("payload_source_revision")
        )
        if payload_source_revision < 1 or payload_source_revision > record.revision:
            raise DocumentSourceCorruptionError(
                "stored representation payload source_revision is outside the chosen revision"
            )
        stored_payload = _representation_from_payload(
            _strict_json("representation payload metadata", row.get("payload_representation_json"))
        )
        if stored_payload != representation:
            raise DocumentSourceCorruptionError(
                "stored representation payload metadata does not match the source snapshot"
            )
        payload_bytes = _stored_bytes("payload payload_bytes", row.get("payload_bytes"))
        page_texts = _page_texts_from_bytes(payload_bytes)
        if payload_bytes != representation_bytes(page_texts):
            raise DocumentSourceCorruptionError(
                "stored representation payload bytes are not canonical"
            )
        if representation_digest(page_texts) != representation.byte_digest:
            raise DocumentSourceCorruptionError(
                "stored representation page texts do not match the representation digest"
            )
        source_bytes = _stored_bytes("state content_bytes", row.get("state_content_bytes"))
        try:
            return VerifiedRepresentation(
                source=record,
                representation=representation,
                source_bytes=source_bytes,
                page_texts=page_texts,
            )
        except ValueError as exc:
            raise DocumentSourceCorruptionError(
                f"stored source does not verify against its persisted bytes: {exc}"
            ) from exc

    def add_native_representation(
        self,
        *,
        namespace: str,
        source_id: str,
        expected_revision: int,
        representation: NativeRepresentation,
        payload: RepresentationPayload,
    ) -> SourceRecord:
        """Append one verified native representation as the next immutable revision."""
        namespace = _require_namespace("namespace", namespace)
        _require_nonblank("source_id", source_id)
        _require_revision("expected_revision", expected_revision)
        if not isinstance(representation, NativeRepresentation):
            raise ValueError("representation must be a NativeRepresentation")
        if representation.source_id != source_id:
            raise ValueError("representation source_id must match the source")
        if not isinstance(payload, RepresentationPayload):
            raise ValueError("payload must be a RepresentationPayload")
        if representation.parsed_digest != representation.source_digest:
            raise ValueError(
                "converted parsed_digest is refused at the persistence boundary; "
                "only native inputs are verifiable in this slice"
            )
        if representation_payload_digest(payload) != representation.payload_digest:
            raise ValueError("payload digest does not match the representation payload_digest")
        payload_bytes = representation_payload_bytes(payload)
        if len(payload_bytes) > self._max_source_bytes:
            raise ValueError(
                f"representation payload exceeds the configured limit of {self._max_source_bytes} bytes"
            )
        if representation_payload_from_bytes(payload_bytes) != payload:
            raise ValueError("payload bytes are not the canonical serialization of the payload")
        representation_json = _canonical_json(asdict(representation))

        def work(tx: Neo4jTransaction) -> SourceRecord:
            state, source_bytes = _lock_state_tx(
                tx, source_id=source_id, namespace=namespace, with_bytes=True
            )
            head, content_hash = _check_state_row(state, source_id=source_id)
            current = _read_snapshot_tx(tx, source_id=source_id, namespace=namespace, revision=head, state=state)
            _check_source_bytes(content_hash, current.byte_size, source_bytes)
            existing_matches = [
                item
                for item in current.native_representations
                if item.representation_id == representation.representation_id
            ]
            if existing_matches:
                if existing_matches[0] != representation:
                    raise DocumentSourceConflictError(
                        "native representation id is already recorded with different content"
                    )
                stored_payload = _read_validated_payload_row_tx(
                    tx,
                    representation_id=representation.representation_id,
                    source_id=source_id,
                    namespace=namespace,
                    chosen_revision=current.revision,
                    representation_json=representation_json,
                    payload_bytes=payload_bytes,
                    schema_version=_RECORD_SCHEMA_V2,
                )
                _check_native_introduction(tx, record=current, representation=representation,
                    introduction_revision=_stored_int("payload source_revision", stored_payload.get("source_revision")))
                VerifiedNativeRepresentation(current, representation, source_bytes, payload)
                return current
            if expected_revision != current.revision:
                raise DocumentSourceConflictError(
                    f"expected revision {expected_revision} but the source head is {current.revision}"
                )
            candidate = replace(
                current,
                revision=current.revision + 1,
                native_representations=current.native_representations + (representation,),
            )
            try:
                VerifiedNativeRepresentation(
                    source=candidate,
                    representation=representation,
                    source_bytes=source_bytes if source_bytes is not None else b"",
                    payload=payload,
                )
            except ValueError as exc:
                raise DocumentSourceConflictError(
                    f"candidate native representation does not verify against the stored source: {exc}"
                ) from exc
            _merge_payload_tx(
                tx,
                representation,
                namespace=namespace,
                schema_version=_RECORD_SCHEMA_V2,
                source_revision=candidate.revision,
                payload_bytes=payload_bytes,
                representation_json=representation_json,
            )
            stored = _merge_revision_snapshot_tx(tx, candidate, _record_json(candidate))
            _advance_head_tx(tx, source_id=source_id, current=current.revision, new=candidate.revision)
            return stored

        return self._neo4j.execute_write(work)

    def get_verified_native(
        self,
        *,
        namespace: str,
        source_id: str,
        representation_id: str,
        source_revision: int | None = None,
    ) -> VerifiedNativeRepresentation | None:
        """Return a fully verified native representation bound to the stored source bytes."""
        namespace = _require_namespace("namespace", namespace)
        _require_nonblank("source_id", source_id)
        _require_nonblank("representation_id", representation_id)
        if source_revision is not None:
            _require_revision("source_revision", source_revision)
        rows = self._neo4j.execute(
            _VERIFIED_PAYLOAD_QUERY,
            {
                "source_id": source_id,
                "namespace": namespace,
                "source_revision": source_revision,
                "representation_id": representation_id,
            },
        )
        if not rows:
            return None
        if len(rows) != 1:
            raise DocumentSourceCorruptionError("source state identity is not unique")
        row = dict(rows[0])
        record = _checked_scoped_snapshot(
            row,
            namespace=namespace,
            source_id=source_id,
            requested_revision=source_revision,
        )
        if record is None:
            return None
        matching = [
            item
            for item in record.native_representations
            if item.representation_id == representation_id
        ]
        if not matching:
            return None
        if len(matching) != 1:
            raise DocumentSourceCorruptionError(
                "stored source record has duplicate native representation ids"
            )
        representation = matching[0]
        if row.get("payload_representation_id") is None:
            raise DocumentSourceCorruptionError(
                "stored native representation payload is missing for a recorded representation"
            )
        if (
            row.get("payload_representation_id") != representation_id
            or row.get("payload_source_id") != source_id
            or row.get("payload_namespace") != namespace
        ):
            raise DocumentSourceCorruptionError(
                "stored native representation payload identity does not match the request"
            )
        payload_schema = _stored_int("payload schema_version", row.get("payload_schema_version"))
        if payload_schema != _RECORD_SCHEMA_V2:
            raise DocumentSourceCorruptionError(
                f"stored native representation payload has unfamiliar schema version {payload_schema}"
            )
        payload_source_revision = _stored_int(
            "payload source_revision", row.get("payload_source_revision")
        )
        if payload_source_revision < 1 or payload_source_revision > record.revision:
            raise DocumentSourceCorruptionError(
                "stored native representation payload source_revision is outside the chosen revision"
            )
        stored_metadata = _native_representation_from_payload(
            _strict_json("native representation payload metadata", row.get("payload_representation_json"))
        )
        if stored_metadata != representation:
            raise DocumentSourceCorruptionError(
                "stored native representation payload metadata does not match the source snapshot"
            )
        payload_bytes = _stored_bytes("payload payload_bytes", row.get("payload_bytes"))
        try:
            payload = representation_payload_from_bytes(payload_bytes)
        except ValueError as exc:
            raise DocumentSourceCorruptionError(
                f"stored native representation payload bytes are not canonical: {exc}"
            ) from exc
        if representation_payload_bytes(payload) != payload_bytes:
            raise DocumentSourceCorruptionError(
                "stored native representation payload bytes are not canonical"
            )
        if representation_payload_digest(payload) != representation.payload_digest:
            raise DocumentSourceCorruptionError(
                "stored native representation payload bytes do not match the payload digest"
            )
        _check_native_introduction(self._neo4j, record=record, representation=representation,
            introduction_revision=payload_source_revision)
        source_bytes = _stored_bytes("state content_bytes", row.get("state_content_bytes"))
        try:
            return VerifiedNativeRepresentation(
                source=record,
                representation=representation,
                source_bytes=source_bytes,
                payload=payload,
            )
        except ValueError as exc:
            raise DocumentSourceCorruptionError(
                f"stored native representation does not verify against its persisted bytes: {exc}"
            ) from exc

    def add_conversion_rendition(
        self,
        *,
        namespace: str,
        source_id: str,
        expected_revision: int,
        rendition: ConversionRendition,
        derived_bytes: bytes,
    ) -> SourceRecord:
        """Append one verified conversion rendition and its derived bytes."""
        namespace = _require_namespace("namespace", namespace)
        _require_nonblank("source_id", source_id)
        _require_revision("expected_revision", expected_revision)
        if not isinstance(rendition, ConversionRendition):
            raise ValueError("rendition must be a ConversionRendition")
        if rendition.namespace != namespace:
            raise ValueError("rendition namespace must match the requested namespace")
        if rendition.source_id != source_id:
            raise ValueError("rendition source_id must match the source")
        if not isinstance(derived_bytes, (bytes, bytearray)):
            raise ValueError("derived_bytes must be bytes")
        derived = bytes(derived_bytes)
        if len(derived) > self._max_source_bytes:
            raise ValueError(
                f"derived_bytes exceed the configured limit of {self._max_source_bytes} bytes"
            )

        def work(tx: Neo4jTransaction) -> SourceRecord:
            state, source_bytes = _lock_state_tx(
                tx, source_id=source_id, namespace=namespace, with_bytes=True
            )
            head, content_hash = _check_state_row(state, source_id=source_id)
            current = _read_snapshot_tx(tx, source_id=source_id, namespace=namespace, revision=head, state=state)
            _check_source_bytes(content_hash, current.byte_size, source_bytes)
            existing_matches = [
                item
                for item in current.conversion_renditions
                if item.rendition_id == rendition.rendition_id
            ]
            if existing_matches:
                if existing_matches[0] != rendition:
                    raise DocumentSourceConflictError(
                        "rendition id is already recorded with different fields"
                    )
                assert source_bytes is not None
                introduction, stored_derived = _load_conversion_rendition_row(
                    tx, rendition=rendition, namespace=namespace, chosen_revision=current.revision
                )
                _check_inventory_introduction(
                    tx,
                    record=current,
                    item=rendition,
                    inventory_name="conversion_renditions",
                    id_attr="rendition_id",
                    introduction_revision=introduction,
                    what="conversion rendition",
                )
                try:
                    VerifiedConversionRendition(rendition, source_bytes, stored_derived)
                except ValueError as exc:
                    raise DocumentSourceCorruptionError(
                        f"stored conversion rendition bytes do not verify: {exc}"
                    ) from exc
                if derived != stored_derived:
                    raise DocumentSourceConflictError(
                        "replayed conversion rendition has different derived bytes"
                    )
                return current
            if expected_revision != current.revision:
                raise DocumentSourceConflictError(
                    f"expected revision {expected_revision} but the source head is {current.revision}"
                )
            try:
                VerifiedConversionRendition(
                    rendition,
                    source_bytes if source_bytes is not None else b"",
                    derived,
                )
            except ValueError as exc:
                raise DocumentSourceConflictError(
                    f"candidate conversion rendition does not verify: {exc}"
                ) from exc
            candidate = replace(
                current,
                revision=current.revision + 1,
                conversion_renditions=current.conversion_renditions + (rendition,),
            )
            _merge_conversion_rendition_tx(
                tx,
                rendition,
                namespace=namespace,
                source_revision=candidate.revision,
                derived_bytes=derived,
            )
            stored = _merge_revision_snapshot_tx(tx, candidate, _record_json(candidate))
            _advance_head_tx(tx, source_id=source_id, current=current.revision, new=candidate.revision)
            return stored

        return self._neo4j.execute_write(work)

    def get_verified_conversion(
        self,
        *,
        namespace: str,
        source_id: str,
        rendition_id: str,
        source_revision: int | None = None,
    ) -> VerifiedConversionRendition | None:
        """Return a fully verified conversion rendition bound to the stored source bytes."""
        namespace = _require_namespace("namespace", namespace)
        _require_nonblank("source_id", source_id)
        _require_nonblank("rendition_id", rendition_id)
        if source_revision is not None:
            _require_revision("source_revision", source_revision)
        rows = self._neo4j.execute(
            _VERIFIED_CONVERSION_QUERY,
            {
                "source_id": source_id,
                "namespace": namespace,
                "source_revision": source_revision,
                "rendition_id": rendition_id,
            },
        )
        if not rows:
            return None
        if len(rows) != 1:
            raise DocumentSourceCorruptionError("source state identity is not unique")
        row = dict(rows[0])
        record = _checked_scoped_snapshot(
            row,
            namespace=namespace,
            source_id=source_id,
            requested_revision=source_revision,
        )
        if record is None:
            return None
        matching = [
            item
            for item in record.conversion_renditions
            if item.rendition_id == rendition_id
        ]
        if not matching:
            return None
        if len(matching) != 1:
            raise DocumentSourceCorruptionError(
                "stored source record has duplicate rendition ids"
            )
        rendition = matching[0]
        if row.get("rendition_namespace") is None:
            raise DocumentSourceCorruptionError(
                "stored conversion rendition node is missing for a recorded rendition"
            )
        if (
            row.get("rendition_source_id") != source_id
            or row.get("rendition_namespace") != namespace
        ):
            raise DocumentSourceCorruptionError(
                "stored conversion rendition identity does not match the request"
            )
        if (
            _stored_int("rendition schema_version", row.get("rendition_schema_version"))
            != CONVERSION_NODE_SCHEMA_VERSION
        ):
            raise DocumentSourceCorruptionError(
                "stored conversion rendition has an unfamiliar schema version"
            )
        introduction = _stored_int("rendition source_revision", row.get("rendition_source_revision"))
        if introduction < 2 or introduction > record.revision:
            raise DocumentSourceCorruptionError(
                "stored conversion rendition source_revision is outside the chosen revision"
            )
        try:
            stored = conversion_rendition_from_bytes(
                _stored_str("rendition rendition_json", row.get("rendition_json")).encode("utf-8")
            )
        except ValueError as exc:
            raise DocumentSourceCorruptionError(
                f"stored conversion rendition metadata is not canonical: {exc}"
            ) from exc
        if stored != rendition:
            raise DocumentSourceCorruptionError(
                "stored conversion rendition metadata does not match the source snapshot"
            )
        derived_bytes = _stored_bytes("rendition derived_bytes", row.get("rendition_derived_bytes"))
        _check_inventory_introduction(
            self._neo4j,
            record=record,
            item=rendition,
            inventory_name="conversion_renditions",
            id_attr="rendition_id",
            introduction_revision=introduction,
            what="conversion rendition",
        )
        source_bytes = _stored_bytes("state content_bytes", row.get("state_content_bytes"))
        try:
            return VerifiedConversionRendition(rendition, source_bytes, derived_bytes)
        except ValueError as exc:
            raise DocumentSourceCorruptionError(
                f"stored conversion rendition does not verify against its persisted bytes: {exc}"
            ) from exc

    def add_converted_representation(
        self,
        *,
        namespace: str,
        source_id: str,
        expected_revision: int,
        representation: ConvertedRepresentation,
        payload: RepresentationPayload,
    ) -> SourceRecord:
        """Append one verified converted representation as the next immutable revision."""
        namespace = _require_namespace("namespace", namespace)
        _require_nonblank("source_id", source_id)
        _require_revision("expected_revision", expected_revision)
        if not isinstance(representation, ConvertedRepresentation):
            raise ValueError("representation must be a ConvertedRepresentation")
        if representation.source_id != source_id:
            raise ValueError("representation source_id must match the source")
        if not isinstance(payload, RepresentationPayload):
            raise ValueError("payload must be a RepresentationPayload")
        if representation_payload_digest(payload) != representation.representation.payload_digest:
            raise ValueError("payload digest does not match the representation payload_digest")
        payload_bytes = representation_payload_bytes(payload)
        if len(payload_bytes) > self._max_source_bytes:
            raise ValueError(
                f"representation payload exceeds the configured limit of {self._max_source_bytes} bytes"
            )
        if representation_payload_from_bytes(payload_bytes) != payload:
            raise ValueError("payload bytes are not the canonical serialization of the payload")
        representation_json = _canonical_json(asdict(representation))

        def work(tx: Neo4jTransaction) -> SourceRecord:
            state, source_bytes = _lock_state_tx(
                tx, source_id=source_id, namespace=namespace, with_bytes=True
            )
            head, content_hash = _check_state_row(state, source_id=source_id)
            current = _read_snapshot_tx(tx, source_id=source_id, namespace=namespace, revision=head, state=state)
            _check_source_bytes(content_hash, current.byte_size, source_bytes)
            renditions = {
                item.rendition_id: item for item in current.conversion_renditions
            }
            rendition = renditions.get(representation.rendition_id)
            existing_matches = [
                item
                for item in current.converted_representations
                if item.representation_id == representation.representation_id
            ]
            if existing_matches:
                if existing_matches[0] != representation:
                    raise DocumentSourceConflictError(
                        "converted representation id is already recorded with different content"
                    )
                stored_payload = _read_validated_payload_row_tx(
                    tx,
                    representation_id=representation.representation_id,
                    source_id=source_id,
                    namespace=namespace,
                    chosen_revision=current.revision,
                    representation_json=representation_json,
                    payload_bytes=payload_bytes,
                    schema_version=_RECORD_SCHEMA_V3,
                )
                _check_inventory_introduction(
                    tx,
                    record=current,
                    item=representation,
                    inventory_name="converted_representations",
                    id_attr="representation_id",
                    introduction_revision=_stored_int(
                        "payload source_revision", stored_payload.get("source_revision")
                    ),
                    what="converted payload",
                )
                if rendition is None:
                    raise DocumentSourceCorruptionError(
                        "stored converted representation references an unknown conversion rendition"
                    )
                verified = self._verified_stored_rendition(
                    tx,
                    rendition=rendition,
                    source_bytes=source_bytes,
                    record=current,
                )
                self._checked_converted(current, representation, verified, payload)
                return current
            if expected_revision != current.revision:
                raise DocumentSourceConflictError(
                    f"expected revision {expected_revision} but the source head is {current.revision}"
                )
            if rendition is None:
                raise DocumentSourceConflictError(
                    "converted representation references an unknown conversion rendition"
                )
            verified = self._verified_stored_rendition(
                tx,
                rendition=rendition,
                source_bytes=source_bytes,
                record=current,
            )
            candidate = replace(
                current,
                revision=current.revision + 1,
                converted_representations=current.converted_representations + (representation,),
            )
            try:
                VerifiedConvertedRepresentation(
                    source=candidate,
                    representation=representation,
                    conversion=verified,
                    payload=payload,
                )
            except ValueError as exc:
                raise DocumentSourceConflictError(
                    f"candidate converted representation does not verify: {exc}"
                ) from exc
            _merge_payload_tx(
                tx,
                representation,
                namespace=namespace,
                schema_version=_RECORD_SCHEMA_V3,
                source_revision=candidate.revision,
                payload_bytes=payload_bytes,
                representation_json=representation_json,
            )
            stored = _merge_revision_snapshot_tx(tx, candidate, _record_json(candidate))
            _advance_head_tx(tx, source_id=source_id, current=current.revision, new=candidate.revision)
            return stored

        return self._neo4j.execute_write(work)

    def _verified_stored_rendition(
        self,
        reader: Any,
        *,
        rendition: ConversionRendition,
        source_bytes: bytes | None,
        record: SourceRecord,
    ) -> VerifiedConversionRendition:
        """Load the previously stored same-source rendition and verify its bytes."""
        introduction, derived = _load_conversion_rendition_row(
            reader,
            rendition=rendition,
            namespace=record.namespace,
            chosen_revision=record.revision,
        )
        _check_inventory_introduction(
            reader, record=record, item=rendition,
            inventory_name="conversion_renditions", id_attr="rendition_id",
            introduction_revision=introduction, what="conversion rendition",
        )
        try:
            return VerifiedConversionRendition(
                rendition,
                source_bytes if source_bytes is not None else b"",
                derived,
            )
        except ValueError as exc:
            raise DocumentSourceCorruptionError(
                f"stored conversion rendition bytes do not verify: {exc}"
            ) from exc

    def _checked_converted(
        self,
        source: SourceRecord,
        representation: ConvertedRepresentation,
        conversion: VerifiedConversionRendition,
        payload: RepresentationPayload,
    ) -> VerifiedConvertedRepresentation:
        try:
            return VerifiedConvertedRepresentation(
                source=source,
                representation=representation,
                conversion=conversion,
                payload=payload,
            )
        except ValueError as exc:
            raise DocumentSourceCorruptionError(
                f"stored converted representation does not verify: {exc}"
            ) from exc

    def get_verified_converted(
        self,
        *,
        namespace: str,
        source_id: str,
        representation_id: str,
        source_revision: int | None = None,
    ) -> VerifiedConvertedRepresentation | None:
        """Return a fully verified converted representation bound to its stored lineage."""
        namespace = _require_namespace("namespace", namespace)
        _require_nonblank("source_id", source_id)
        _require_nonblank("representation_id", representation_id)
        if source_revision is not None:
            _require_revision("source_revision", source_revision)
        rows = self._neo4j.execute(
            _VERIFIED_PAYLOAD_QUERY,
            {
                "source_id": source_id,
                "namespace": namespace,
                "source_revision": source_revision,
                "representation_id": representation_id,
            },
        )
        if not rows:
            return None
        if len(rows) != 1:
            raise DocumentSourceCorruptionError("source state identity is not unique")
        row = dict(rows[0])
        record = _checked_scoped_snapshot(
            row,
            namespace=namespace,
            source_id=source_id,
            requested_revision=source_revision,
        )
        if record is None:
            return None
        matching = [
            item
            for item in record.converted_representations
            if item.representation_id == representation_id
        ]
        if not matching:
            return None
        if len(matching) != 1:
            raise DocumentSourceCorruptionError(
                "stored source record has duplicate converted representation ids"
            )
        representation = matching[0]
        if row.get("payload_representation_id") is None:
            raise DocumentSourceCorruptionError(
                "stored converted representation payload is missing for a recorded representation"
            )
        if (
            row.get("payload_representation_id") != representation_id
            or row.get("payload_source_id") != source_id
            or row.get("payload_namespace") != namespace
        ):
            raise DocumentSourceCorruptionError(
                "stored converted representation payload identity does not match the request"
            )
        payload_schema = _stored_int("payload schema_version", row.get("payload_schema_version"))
        if payload_schema != _RECORD_SCHEMA_V3:
            raise DocumentSourceCorruptionError(
                f"stored converted representation payload has unfamiliar schema version {payload_schema}"
            )
        payload_source_revision = _stored_int(
            "payload source_revision", row.get("payload_source_revision")
        )
        if payload_source_revision < 1 or payload_source_revision > record.revision:
            raise DocumentSourceCorruptionError(
                "stored converted representation payload source_revision is outside the chosen revision"
            )
        stored_metadata = _converted_representation_from_payload(
            _strict_json("converted representation payload metadata", row.get("payload_representation_json"))
        )
        if stored_metadata != representation:
            raise DocumentSourceCorruptionError(
                "stored converted representation payload metadata does not match the source snapshot"
            )
        payload_bytes = _stored_bytes("payload payload_bytes", row.get("payload_bytes"))
        try:
            payload = representation_payload_from_bytes(payload_bytes)
        except ValueError as exc:
            raise DocumentSourceCorruptionError(
                f"stored converted representation payload bytes are not canonical: {exc}"
            ) from exc
        if representation_payload_bytes(payload) != payload_bytes:
            raise DocumentSourceCorruptionError(
                "stored converted representation payload bytes are not canonical"
            )
        if representation_payload_digest(payload) != representation.representation.payload_digest:
            raise DocumentSourceCorruptionError(
                "stored converted representation payload bytes do not match the payload digest"
            )
        _check_inventory_introduction(
            self._neo4j,
            record=record,
            item=representation,
            inventory_name="converted_representations",
            id_attr="representation_id",
            introduction_revision=payload_source_revision,
            what="converted payload",
        )
        renditions = {item.rendition_id: item for item in record.conversion_renditions}
        rendition = renditions.get(representation.rendition_id)
        if rendition is None:
            raise DocumentSourceCorruptionError(
                "stored converted representation references an unknown conversion rendition"
            )
        source_bytes = _stored_bytes("state content_bytes", row.get("state_content_bytes"))
        verified = self._verified_stored_rendition(
            self._neo4j, rendition=rendition, source_bytes=source_bytes, record=record,
        )
        try:
            return VerifiedConvertedRepresentation(
                source=record,
                representation=representation,
                conversion=verified,
                payload=payload,
            )
        except ValueError as exc:
            raise DocumentSourceCorruptionError(
                f"stored converted representation does not verify against its persisted bytes: {exc}"
            ) from exc
