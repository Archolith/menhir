"""Identity of an erased retry key (ADR 0028 decision 2)."""

from __future__ import annotations

import hashlib
import json

from menhir.domain.namespace import normalize_namespace

TURN_KEY = "turn"
INGEST_KEY = "ingest"
CANDIDATE_KEY = "candidate"


def candidate_stored_key(namespace: str | None, source: str, cluster_id: str) -> str:
    """The retry key of a candidate memory node: its namespace, source and cluster id.

    A candidate is merged on those three, not on a key a caller sends, so the key is rebuilt from
    that merge identity. It is a JSON array, so a separator inside a part cannot forge another
    key, and the namespace is normalized first, so a legacy NULL or blank namespace is the
    default silo.
    """
    return json.dumps(
        [normalize_namespace(namespace), source, cluster_id],
        separators=(",", ":"),
        ensure_ascii=True,
    )


def erased_record_key(key_type: str, stored_key: str) -> str:
    """``record_key`` of the erased-key record for a turn, episode or candidate retry key.

    ``stored_key`` is the value on the node. The namespace is not hashed again: the turn key
    carries the raw spelling in it, the ingest key the normalized one and the candidate key the
    normalized one. Hashing also keeps a raw key stored by an old release out of the record.
    """
    if key_type not in (TURN_KEY, INGEST_KEY, CANDIDATE_KEY):
        raise ValueError("unknown erased key type")
    if not stored_key:
        raise ValueError("an erased key record needs a non-empty key")
    material = key_type.encode("ascii") + b"\x00" + stored_key.encode("utf-8", "surrogatepass")
    return hashlib.sha256(material).hexdigest()
