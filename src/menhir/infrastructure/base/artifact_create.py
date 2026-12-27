"""Shared create preparation and result handling for institutional artifacts."""

from __future__ import annotations

import math
from typing import Any, SupportsFloat
from uuid import uuid4

from menhir.domain.artifacts import (
    STRUCTURAL_EVIDENCE,
    ArtifactSource,
    ArtifactStatus,
    decide_status,
    has_promotable_evidence,
    scope_for_status,
)
from menhir.domain.secret_scrub import ensure_scrubbed


def _clamp_unit(value: str | SupportsFloat | None, *, default: float) -> float:
    if value is None:
        return default
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(num):
        return default
    return max(0.0, min(1.0, num))


def artifact_evidence_rows(evidence: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Normalize evidence keyed by its kind and reference."""
    rows = []
    for item in evidence or []:
        kind = str(item.get("kind", "")).strip()
        ref = str(item.get("ref", "")).strip()
        if not kind or not ref:
            continue
        scrubbed_kind = str(ensure_scrubbed(kind))
        rows.append({
            "uuid": str(uuid4()),
            "kind": scrubbed_kind,
            "ref": str(ensure_scrubbed(ref)),
            "directness": _clamp_unit(item["directness"], default=0.0) if "directness" in item else 1.0,
            "note": ensure_scrubbed(item.get("note")),
            "is_structural": scrubbed_kind.strip().lower() in STRUCTURAL_EVIDENCE,
        })
    return rows


def artifact_create_params(
    *,
    artifact_id: str,
    artifact_type: str,
    summary: str,
    source: str,
    status: str,
    body: str,
    evidence: list[dict[str, Any]] | None,
    anchors: list[str] | None,
    source_confidence: float,
    now: str,
) -> dict[str, Any]:
    summary = ensure_scrubbed(summary)
    artifact_id = str(ensure_scrubbed(artifact_id))
    scrubbed_type = str(ensure_scrubbed(artifact_type))
    scrubbed_source = str(ensure_scrubbed(source))
    evidence_rows = artifact_evidence_rows(evidence)
    try:
        resolved_status = ArtifactStatus(str(status).strip().lower())
    except ValueError:
        resolved_status = ArtifactStatus.CANDIDATE
    if resolved_status is ArtifactStatus.TRUSTED:
        try:
            resolved_status = decide_status(
                source=ArtifactSource(scrubbed_source.strip().lower()),
                has_promotable_evidence=has_promotable_evidence(row["kind"] for row in evidence_rows),
            )
        except ValueError:
            resolved_status = ArtifactStatus.CANDIDATE

    return {
        "artifact_id": artifact_id,
        "uuid": str(uuid4()),
        "name": (summary or artifact_id)[:120],
        "summary": (summary or "")[:280],
        "body": ensure_scrubbed(body or ""),
        "scope": scope_for_status(resolved_status),
        "artifact_type": scrubbed_type,
        "status": resolved_status.value,
        "source": scrubbed_source,
        "anchors": [str(ensure_scrubbed(a)) for a in anchors or []],
        "source_confidence": _clamp_unit(source_confidence, default=0.5),
        "evidence": evidence_rows,
        "now": now,
    }


def artifact_create_result(rows: list[dict[str, Any]], params: dict[str, Any]) -> dict[str, Any]:
    row = dict(rows[0]) if rows else {key: params[key] for key in ("uuid", "scope", "status")}
    row["created"] = row.get("uuid") == params["uuid"]
    return row
