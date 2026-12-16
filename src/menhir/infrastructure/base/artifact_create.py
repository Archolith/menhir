"""Shared create preparation and result handling for institutional artifacts."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from menhir.domain.artifacts import (
    STRUCTURAL_EVIDENCE,
    ArtifactSource,
    ArtifactStatus,
    decide_status,
    has_promotable_evidence,
)
from menhir.domain.secret_scrub import ensure_scrubbed


def artifact_evidence_rows(evidence: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Normalize evidence keyed by its kind and reference."""
    rows = []
    for item in evidence or []:
        kind = str(item.get("kind", "")).strip()
        ref = str(item.get("ref", "")).strip()
        if not kind or not ref:
            continue
        rows.append({
            "uuid": str(uuid4()),
            "kind": str(ensure_scrubbed(kind)),
            "ref": str(ensure_scrubbed(ref)),
            "directness": float(item.get("directness", 1.0)),
            "note": ensure_scrubbed(item.get("note")),
            "is_structural": kind in STRUCTURAL_EVIDENCE,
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
    evidence_rows = artifact_evidence_rows(evidence)
    if status == ArtifactStatus.TRUSTED.value:
        try:
            status = decide_status(
                source=ArtifactSource(source),
                has_promotable_evidence=has_promotable_evidence(row["kind"] for row in evidence_rows),
            ).value
        except ValueError:
            status = ArtifactStatus.CANDIDATE.value

    return {
        "artifact_id": artifact_id,
        "uuid": str(uuid4()),
        "name": (summary or artifact_id)[:120],
        "summary": (summary or "")[:280],
        "body": ensure_scrubbed(body or ""),
        "scope": "CANDIDATE" if status == ArtifactStatus.CANDIDATE.value else "PERSISTENT",
        "artifact_type": artifact_type,
        "status": status,
        "source": source,
        "anchors": [str(ensure_scrubbed(a)) for a in anchors or []],
        "source_confidence": float(source_confidence),
        "evidence": evidence_rows,
        "now": now,
    }


def artifact_create_result(rows: list[dict[str, Any]], params: dict[str, Any]) -> dict[str, Any]:
    row = dict(rows[0]) if rows else {key: params[key] for key in ("uuid", "scope", "status")}
    row["created"] = row.get("uuid") == params["uuid"]
    return row
