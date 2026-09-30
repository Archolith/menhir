"""Pure signed documentary query cursor codec.

:class:`QueryCursor` is a frozen value naming one position inside one frozen
query result: the namespace, the canonical query digest, the snapshot
revision the pagination is frozen against, and the integer offset. This
module does not execute queries, freeze snapshots, retain payloads or grant
access; it only validates shapes and produces or verifies an authenticated,
unencrypted token. Authorization and snapshot retention are the future core
query execution's job, checked on every page.

Token format: unpadded canonical base64url of the payload, a literal ``.``,
then unpadded canonical base64url of the HMAC-SHA256 signature over
``b"menhir-document-query-cursor-v1\\x00" + payload``. The payload is compact
sorted UTF-8 JSON with exactly ``version``, ``namespace``, ``query_digest``,
``snapshot_revision`` and ``offset``. Every invalid token or
binding mismatch refuses uniformly as ``ValueError("invalid query cursor")``;
invalid constructor arguments raise descriptive ``ValueError`` messages that
never include the secret. Invalid host secrets raise configuration ValueError.
"""

from __future__ import annotations

import base64
import binascii
import hmac
import json
import re
from dataclasses import dataclass

from menhir.domain.namespace import namespace_group_id_error

__all__ = [
    "QueryCursor",
    "decode_query_cursor",
    "encode_query_cursor",
]

_CURSOR_HMAC_DOMAIN = b"menhir-document-query-cursor-v1\x00"

_MIN_SECRET_BYTES = 32
_MAX_SECRET_BYTES = 4096
_MAX_TOKEN_CHARS = 4096
_MAX_PAYLOAD_BYTES = 2048

_MIN_SNAPSHOT_REVISION = 1
_MAX_SNAPSHOT_REVISION = 2**63 - 1

_DIGEST_PATTERN = re.compile(r"[0-9a-f]{64}")

_CURSOR_FIELDS = frozenset(
    {"version", "namespace", "query_digest", "snapshot_revision", "offset"}
)

_INVALID = "invalid query cursor"


def _require_namespace(name: str, value: object) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    if not value or value != value.strip():
        raise ValueError(f"{name} must be an explicit non-blank already-stripped token")
    error = namespace_group_id_error(value)
    if error is not None:
        raise ValueError(f"{name} invalid: {error}")
    return value


def _require_digest(name: str, value: object) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    if _DIGEST_PATTERN.fullmatch(value) is None:
        raise ValueError(f"{name} must be exactly 64 lowercase hex characters")
    return value


def _require_cursor_int(name: str, value: object, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an int, not a bool")
    if not minimum <= value <= _MAX_SNAPSHOT_REVISION:
        raise ValueError(f"{name} must be between {minimum} and {_MAX_SNAPSHOT_REVISION}")
    return value


def _require_secret(secret: object) -> bytes:
    if not isinstance(secret, bytes):
        raise ValueError("secret must be bytes")
    if not _MIN_SECRET_BYTES <= len(secret) <= _MAX_SECRET_BYTES:
        raise ValueError(
            "secret must be between "
            f"{_MIN_SECRET_BYTES} and {_MAX_SECRET_BYTES} bytes"
        )
    return secret


def _canonical_bytes(payload: object) -> bytes:
    return json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8")


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    # Canonical unpadded base64url only: re-encoding must reproduce the text.
    if not text or "=" in text or "+" in text or "/" in text:
        raise ValueError(_INVALID)
    try:
        raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError) as error:
        raise ValueError(_INVALID) from error
    if _b64url_encode(raw) != text:
        raise ValueError(_INVALID)
    return raw


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(_INVALID)
        result[key] = value
    return result


def _reject_constant(name: str) -> None:
    raise ValueError(_INVALID)


@dataclass(frozen=True)
class QueryCursor:
    """A frozen position inside one frozen query result; execution happens elsewhere.

    ``namespace`` must be an explicit already-stripped valid namespace token,
    ``query_digest`` exactly 64 lowercase hex characters (the
    ``records_query_digest`` shape), ``snapshot_revision`` a positive int in
    ``1..2**63-1`` identifying the complete frozen snapshot (including the
    collection revision) and ``offset`` a non-negative int in
    ``0..2**63-1``. No snapshot freezing, retention or authorization
    happens here.
    """

    namespace: str
    query_digest: str
    snapshot_revision: int
    offset: int

    def __post_init__(self) -> None:
        _require_namespace("namespace", self.namespace)
        _require_digest("query_digest", self.query_digest)
        _require_cursor_int(
            "snapshot_revision", self.snapshot_revision, _MIN_SNAPSHOT_REVISION
        )
        _require_cursor_int("offset", self.offset, 0)


def encode_query_cursor(cursor: QueryCursor, *, secret: bytes) -> str:
    """Return the signed token for *cursor*; authenticated, NOT encrypted."""
    if not isinstance(cursor, QueryCursor):
        raise ValueError("cursor must be a QueryCursor")
    _require_secret(secret)
    payload = _canonical_bytes(
        {
            "version": 1,
            "namespace": cursor.namespace,
            "query_digest": cursor.query_digest,
            "snapshot_revision": cursor.snapshot_revision,
            "offset": cursor.offset,
        }
    )
    if len(payload) > _MAX_PAYLOAD_BYTES:
        raise ValueError(f"canonical payload exceeds {_MAX_PAYLOAD_BYTES} bytes")
    signature = hmac.new(secret, _CURSOR_HMAC_DOMAIN + payload, "sha256").digest()
    return _b64url_encode(payload) + "." + _b64url_encode(signature)


def decode_query_cursor(
    token: str,
    *,
    secret: bytes,
    namespace: str,
    query_digest: str,
    snapshot_revision: int,
) -> QueryCursor:
    """Verify and decode *token*, bound to the expected query identity.

    The expected namespace, digest and snapshot revision are validated by the
    same constructor rules (with offset ``0``) and compared against the
    authenticated payload; any mismatch refuses uniformly. The HMAC is
    verified with ``compare_digest`` before any JSON parsing. The token is
    authenticated, not encrypted, and carries no expiry claim; offset bounds
    against snapshot retention are the caller's job.
    """
    _require_secret(secret)
    # Shared-constructor validation of the expected binding (offset 0 only
    # because the cursor's own offset comes from the token).
    try:
        QueryCursor(namespace, query_digest, snapshot_revision, 0)
    except ValueError:
        raise ValueError(_INVALID) from None
    if not isinstance(token, str) or len(token) > _MAX_TOKEN_CHARS or not token.isascii():
        raise ValueError(_INVALID)
    parts = token.split(".")
    if len(parts) != 2 or len(parts[0]) > 2731 or len(parts[1]) != 43:
        raise ValueError(_INVALID)
    payload = _b64url_decode(parts[0])
    signature = _b64url_decode(parts[1])
    if len(payload) > _MAX_PAYLOAD_BYTES:
        raise ValueError(_INVALID)
    expected = hmac.new(secret, _CURSOR_HMAC_DOMAIN + payload, "sha256").digest()
    if not hmac.compare_digest(signature, expected):
        raise ValueError(_INVALID)
    try:
        parsed = json.loads(
            payload.decode("utf-8"),
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_constant,
            parse_float=_reject_constant,
        )
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ValueError(_INVALID) from None
    if not isinstance(parsed, dict) or set(parsed) != _CURSOR_FIELDS:
        raise ValueError(_INVALID)
    if isinstance(parsed["version"], bool) or parsed["version"] != 1:
        raise ValueError(_INVALID)
    try:
        cursor = QueryCursor(
            namespace=parsed["namespace"],
            query_digest=parsed["query_digest"],
            snapshot_revision=parsed["snapshot_revision"],
            offset=parsed["offset"],
        )
    except ValueError as error:
        if str(error) == _INVALID:
            raise
        raise ValueError(_INVALID) from error
    if _canonical_bytes(
        {
            "version": 1,
            "namespace": cursor.namespace,
            "query_digest": cursor.query_digest,
            "snapshot_revision": cursor.snapshot_revision,
            "offset": cursor.offset,
        }
    ) != payload:
        raise ValueError(_INVALID)
    if (
        cursor.namespace != namespace
        or cursor.query_digest != query_digest
        or cursor.snapshot_revision != snapshot_revision
    ):
        raise ValueError(_INVALID)
    return cursor
