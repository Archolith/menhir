"""Turn-evidence recording and loading cypher builders.

Part of menhir.infrastructure.falkor_backend._turn_evidence_cypher; re-exported by that facade.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4
from menhir.domain.namespace import DEFAULT_NAMESPACE, TURN_EVIDENCE_NULL_NAMESPACE_KEY
from menhir.infrastructure.base.graph_writes import write_turn_evidence
from menhir.infrastructure.claim_reread_block import claim_reread_allowed_cypher
from menhir.infrastructure.erasure_fence import (
    fence_idle_cypher, fence_idle_match_cypher, marker_native_match_cypher,
)
from menhir.infrastructure.falkor_backend.clock import falkor_now
from menhir.infrastructure.falkor_backend._turn_evidence_cypher_core import _norm_instant

def evaluation_receipt_cypher_falkor(te_in_keys: str) -> str:
    """FalkorDBLite equivalent of ``turn_evidence_repository.evaluation_receipt_cypher``."""
    return f"""
    WITH count(*) AS _advanced
    CALL {{
        WITH _advanced
        UNWIND $evaluated AS e
        MATCH (t:TurnEvidence {{turn_id: e.turn_id}})
        WHERE {te_in_keys} AND t.recorded_at = e.recorded_at
        SET t.scalar_evaluated_perceiver_version = $pv,
            t.scalar_evaluated_inputs_sha256 = e.inputs_sha256,
            t.scalar_evaluated_receipt_version = $evaluation_receipt_version,
            t.scalar_evaluated_at = $at
        RETURN count(t) AS _stamped
    }}
"""


def record_turn_evidence_falkor(repo: Any, params: dict[str, Any]) -> list[dict[str, Any]]:
    occ = _norm_instant(params.get("occurred_at"))
    out_params = {
        **params,
        "turn_id": uuid4().hex,
        "occurred_at": occ,
    }
    return write_turn_evidence(
        repo,
        now_expression="$now",
        turn_id_expression="$turn_id",
        occurred_at_expression="$occurred_at",
        params=out_params,
        stamp=lambda: {"now": falkor_now()},
    )


#: What FalkorDB's C parameter parser sees in place of a NUL byte. It must contain a character a legal
#: namespace cannot (`_GROUP_ID_SAFE_PATTERN` is ``[a-zA-Z0-9_-]+``), or the null-namespace cursor key
#: ``"\x00null"`` would collapse onto a real namespace's key (it used to become ``__nul__null``).
#: Watermark nodes already written under the old key on an existing FalkorDB are orphaned once, so
#: the null-namespace rows are replayed a single time.
FALKOR_NUL_REPLACEMENT = "::nul::"

#: The counting cursor of turns stored with an empty namespace. They share the no-namespace key,
#: because FalkorDB cannot store an empty one; one advance moves both (#1787).
COUNTING_BLANK_CURSOR_KEY = TURN_EVIDENCE_NULL_NAMESPACE_KEY.replace("\x00", FALKOR_NUL_REPLACEMENT)
_KEY_SPACES = " \t\n\r\v\f"
_KEY_SPACES_CYPHER = "[' ', '\\t', '\\n', '\\r', '\\v', '\\f']"


def counting_namespace_key(namespace: str) -> str:
    """The key of *namespace*'s counting claim and flag: an empty name is the default one (#1787)."""
    return namespace or DEFAULT_NAMESPACE


def counting_key_storable(key: str) -> bool:
    """False for a key that begins or ends with a space. FalkorDB's server stops when one is stored
    in a UNIQUE property, so counting leaves such a namespace alone (#1787)."""
    return key == key.strip(_KEY_SPACES)


def counting_key_storable_cypher(expr: str) -> str:
    """``counting_key_storable`` for a non-empty *expr*, as a Cypher predicate."""
    return (
        f"NOT (left({expr}, 1) IN {_KEY_SPACES_CYPHER} OR right({expr}, 1) IN {_KEY_SPACES_CYPHER})"
    )


def counting_cursor_keys_falkor(keys: list[str]) -> list[str]:
    """*keys* with the empty one replaced by ``COUNTING_BLANK_CURSOR_KEY``, without repeats."""
    return list(dict.fromkeys(k or COUNTING_BLANK_CURSOR_KEY for k in keys))


def sanitize_silo_params_falkor(params: dict[str, Any]) -> dict[str, Any]:
    """Replace NUL-containing sentinel keys that FalkorDB's C parameter parser rejects."""
    out: dict[str, Any] = {}
    for k, v in params.items():
        if isinstance(v, str) and "\x00" in v:
            out[k] = v.replace("\x00", FALKOR_NUL_REPLACEMENT)
        elif isinstance(v, list):
            out[k] = [
                item.replace("\x00", FALKOR_NUL_REPLACEMENT)
                if isinstance(item, str) and "\x00" in item else item
                for item in v
            ]
        else:
            out[k] = v
    return out


def load_user_evidence_falkor(
    repo: Any, *, te_in_keys: str, params: dict[str, Any]
) -> list[dict[str, Any]]:
    clean = sanitize_silo_params_falkor(params)
    clean.pop("null_key", None)
    clean.pop("keys", None)
    rows = repo.execute(
        f"""
        MATCH (t:TurnEvidence)
        WHERE {te_in_keys}
              AND t.role = 'user' AND t.declarant = 'user' AND t.text IS NOT NULL AND t.text <> ''
              AND coalesce(t.origin, '') <> 'candidate_approval'
              AND {claim_reread_allowed_cypher('t')}
        {marker_native_match_cypher("t", "_em", id_prop="turn_id")}
        {fence_idle_match_cypher("t")}
        WITH t, _em, _ef
        WHERE _em IS NULL AND {fence_idle_cypher()}
        WITH collect(t) AS ts, max(t.recorded_at) AS newest
        UNWIND ts AS t
        RETURN t.turn_id AS uuid,
               toString(coalesce(t.occurred_at, t.recorded_at, $now)) AS valid_at,
               t.text AS content,
               toString(newest) AS newest_recorded_at
        ORDER BY coalesce(t.occurred_at, t.recorded_at), t.recorded_at, t.turn_id
        LIMIT $limit
        """,
        params={**clean, "now": falkor_now()},
    )
    return [dict(r) for r in rows]
