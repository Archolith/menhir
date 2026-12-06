"""Receipt field values for the READY transaction (#469, Phase 4a). Pure except the version reads."""

from __future__ import annotations

import hashlib
import json
import re
from functools import lru_cache
from importlib import metadata
from pathlib import Path
from typing import Any, Mapping, Sequence

from menhir import __version__ as MENHIR_VERSION
from menhir.domain.graphiti_coverage_receipt import GraphitiCoverageReceipt
from menhir.domain.graphiti_observation import OBSERVATION_SCHEMA_ID
from menhir.infrastructure.graphiti_candidate_capture import (
    CANDIDATE_COMPLETE,
    CANDIDATE_DIGEST_VERSION,
    CandidateCapture,
)
from menhir.infrastructure.graphiti_request_log import (
    GRAPHITI_REQUEST_DIGEST_VERSION,
    LOG_COMPLETE,
    GraphitiRequestLog,
)

#: Names the capture settings that shape an observation; bump when they change.
CAPTURE_PROFILE = "d0b/1"
CANDIDATE_SCOPE = "graphiti-job"
_BAD_IDENT = re.compile(r'[\s/\\="\[\]{},]')


def _sha256(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()


def _version(dist: str) -> str:
    try:
        return metadata.version(dist)
    except metadata.PackageNotFoundError:
        return "unknown"


def identifier(value: str) -> str:
    """``value`` made safe for a receipt Identifier (no whitespace, separators or JSON syntax)."""
    out = _BAD_IDENT.sub("_", str(value or "")).strip()[:128]
    return out or "unknown"


def capture_unavailable_reason(
    log: GraphitiRequestLog | None, capture: CandidateCapture | None
) -> str | None:
    """None when every chat attempt, embedding and read of the unit was recorded, else a reason."""
    if log is None:
        return "request_log_not_captured"
    summary = log.summary()
    if summary["status"] != LOG_COMPLETE:
        return f"request_log_{summary['status']}"
    if summary["embed_status"] != LOG_COMPLETE:
        return f"embed_log_{summary['embed_status']}"
    if capture is None:
        return "candidates_not_captured"
    status = capture.summary()["status"]
    if status != CANDIDATE_COMPLETE:
        return f"candidates_{status}"
    return None


def effective_inputs_sha256() -> str:
    """Digest of the inputs outside the request digests that can change a replay: the capture
    profile and the ``openai`` and ``httpx`` versions. Never the Menhir version."""
    return _sha256({
        "capture_profile": CAPTURE_PROFILE,
        "openai": _version("openai"),
        "httpx": _version("httpx"),
        "request_digest_version": GRAPHITI_REQUEST_DIGEST_VERSION,
        "candidate_digest_version": CANDIDATE_DIGEST_VERSION,
        "observation_schema": OBSERVATION_SCHEMA_ID,
    })


@lru_cache(maxsize=1)
def _prompt_bundle_sha256() -> str:
    try:
        import graphiti_core.prompts as prompts

        root = Path(prompts.__file__).parent
        files = sorted(root.glob("*.py"))
        return _sha256({p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in files})
    except Exception:  # noqa: BLE001 - an unreadable bundle just changes the digest
        return _sha256({"prompts": "unreadable"})


def source_revision_sha256(claimed: Mapping[str, Any]) -> str:
    """Digest of the episode text and times the job ran on."""
    return _sha256({
        "name": claimed.get("name"),
        "content": claimed.get("content"),
        "source": claimed.get("source"),
        "reference_time": str(claimed.get("reference_time") or claimed.get("queued_at") or ""),
    })


def output_sha256(
    node_uuids: Sequence[str], edge_uuids: Sequence[str], nodes_touched: int, edges_touched: int,
    policy_empty_reason: str | None,
) -> str:
    return _sha256({
        "nodes": sorted(str(u) for u in node_uuids),
        "edges": sorted(str(u) for u in edge_uuids),
        "nodes_touched": int(nodes_touched),
        "edges_touched": int(edges_touched),
        "policy_empty_reason": policy_empty_reason,
    })


def reusable_outcome(
    node_uuids: Sequence[str], edge_uuids: Sequence[str], nodes_touched: int, edges_touched: int
) -> str:
    """The receipt outcome of a reusable job: ``no_output`` when it wrote nothing, else ``complete``."""
    wrote = node_uuids or edge_uuids or nodes_touched or edges_touched
    return "complete" if wrote else "no_output"


def finalize_universe_sha256(capture: CandidateCapture) -> str:
    """Digest of the finalize section of a capture (shared by the receipt and verification point 2)."""
    items = capture.keyed_items("finalize")
    return _sha256({"v": CANDIDATE_DIGEST_VERSION, "section": "finalize", "items": items})


def build_receipt_fields(
    *,
    outcome: str,
    unavailable_reason: str | None,
    observation_sha256: str | None,
    claimed: Mapping[str, Any],
    log: GraphitiRequestLog | None,
    capture: CandidateCapture | None,
    output_sha: str | None,
) -> dict[str, Any]:
    """Twin receipt values (names without the ``ingest_graphiti_`` prefix), plus ``outcome`` and
    ``unavailable_reason``. A reusable receipt has no reason and an observation digest."""
    summary = log.summary() if log is not None else {"models": None}
    models = [identifier(m) for m in (summary.get("models") or [])] or ["no_model_calls"]
    finalize = finalize_universe_sha256(capture) if capture is not None else None
    if unavailable_reason is None and not observation_sha256:
        unavailable_reason = "observation_not_staged"
    return {
        "outcome": outcome,
        "unavailable_reason": unavailable_reason,
        "observation_sha256": observation_sha256,
        "observation_schema_id": OBSERVATION_SCHEMA_ID,
        "effective_inputs_sha256": effective_inputs_sha256(),
        "finalize_universe_sha256": finalize,
        "source_revision_sha256": source_revision_sha256(claimed),
        "stage_contract_version": _stage_contract_version(),
        "graphiti_build": identifier(_version("archolith-graphiti-core")),
        "model_identities": models,
        "model_contract_sha256": _sha256({
            "models": models, "request_digest_version": GRAPHITI_REQUEST_DIGEST_VERSION,
        }),
        "prompt_bundle_sha256": _prompt_bundle_sha256(),
        "menhir_build": identifier(MENHIR_VERSION),
        "candidate_scope": CANDIDATE_SCOPE,
        "output_sha256": output_sha,
    }


def chat_model_name(graphiti_client: Any) -> str | None:
    """Best-effort chat model of the Graphiti LLM client; None when it cannot be resolved."""
    llm = getattr(graphiti_client, "llm_client_ref", None)
    if llm is None:
        return None
    for attr in ("model", "model_name"):
        value = getattr(llm, attr, None)
        if isinstance(value, str) and value.strip():
            return identifier(value.strip())
    try:
        value = getattr(getattr(llm, "config", None), "model", None)
        if isinstance(value, str) and value.strip():
            return identifier(value.strip())
    except Exception:
        pass
    return None


def build_coverage_receipt(
    *,
    capture_on: bool,
    outcome: str,
    reason: str | None,
    settings_sha256: str | None,
    chat_model: str | None,
) -> GraphitiCoverageReceipt:
    """The production queue-node coverage receipt (#469, ADR 0011 section 4).

    ``capture_on`` selects the contract that ran."""
    from menhir.services.ingest_stage_contracts import (
        GRAPHITI_EXTRACTION_CONTRACT_VERSION,
        GRAPHITI_REPLAY_CAPTURE_CONTRACT_VERSION,
    )

    stage = identifier(
        GRAPHITI_REPLAY_CAPTURE_CONTRACT_VERSION if capture_on else GRAPHITI_EXTRACTION_CONTRACT_VERSION
    )
    return GraphitiCoverageReceipt(
        stage_version=stage,
        outcome=outcome,
        reason=reason,
        menhir_build=identifier(MENHIR_VERSION),
        graphiti_build=identifier(_version("archolith-graphiti-core")),
        settings_sha256=settings_sha256 or None,
        chat_model=chat_model or None,
    )


def _stage_contract_version() -> str:
    # Receipts exist only under capture, which runs the capture contract (bench-only for now).
    from menhir.services.ingest_stage_contracts import GRAPHITI_REPLAY_CAPTURE_CONTRACT_VERSION

    return identifier(GRAPHITI_REPLAY_CAPTURE_CONTRACT_VERSION)


__all__ = [
    "CAPTURE_PROFILE",
    "CANDIDATE_SCOPE",
    "build_receipt_fields",
    "capture_unavailable_reason",
    "effective_inputs_sha256",
    "identifier",
    "output_sha256",
    "reusable_outcome",
    "source_revision_sha256",
]
