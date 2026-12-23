"""Identity of an erased retry key (ADR 0028 decision 2)."""

from __future__ import annotations

import hashlib

TURN_KEY = "turn"
INGEST_KEY = "ingest"


def erased_record_key(key_type: str, stored_key: str) -> str:
    """``record_key`` of the erased-key record for a turn or episode retry key.

    ``stored_key`` is the value on the node. The namespace is not hashed again: both stored keys
    already contain it (turn keys the raw spelling, ingest keys the normalized one). Hashing also
    keeps a raw key stored by an old release out of the record.
    """
    if key_type not in (TURN_KEY, INGEST_KEY):
        raise ValueError("unknown erased key type")
    if not stored_key:
        raise ValueError("an erased key record needs a non-empty key")
    material = key_type.encode("ascii") + b"\x00" + stored_key.encode("utf-8", "surrogatepass")
    return hashlib.sha256(material).hexdigest()
