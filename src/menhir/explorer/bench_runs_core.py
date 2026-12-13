"""Shared constants for the bench-runs modules.

Part of menhir.explorer.bench_runs; re-exported by that facade.
"""

from __future__ import annotations

import logging
import re

logger = logging.getLogger("menhir.explorer.bench_runs")


CONTRACT_VERSION = "bench-inspection/v1"


_SAFE_COMPONENT = re.compile(r"^[A-Za-z0-9._-]+$")


_IDENTITY_FIELDS = frozenset({
    "variant", "arm", "extract_model", "menhir_commit", "bench_commit",
    "started_at", "LONGMEMEVAL_VARIANT", "dataset", "namespace_prefix",
    "segmentation", "fixture_sha256", "fixture_count", "container", "volume",
})


_TEXT_KEYS = frozenset({
    "question", "answer",
    "response_text", "recalled", "gold",
    "text", "stated_span", "source_quote",
    "subject", "attribute", "value", "display", "summary", "content",
    "name", "fact", "object", "object_display", "quote", "what", "relation",
    "reason", "value_json",
})


VALID_OUTCOMES = frozenset({"all", "failed", "passed", "unscored"})


_OUTCOME_PARAM_MAP: dict[str, str] = {
    "PASSED": "passed",
    "FAILED": "failed",
    "NOT SCORED": "unscored",
}
