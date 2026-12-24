"""Read-only, count-only credential scan of one namespace (#577).

Reports how many stored nodes hold a recognised credential, by memory type and kind. It
never returns, logs or prints a secret value, and it writes nothing. A clean result means
"nothing recognised", not "nothing sensitive".
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from menhir.domain.namespace import normalize_namespace
from menhir.domain.secret_scrub import detect_secrets
from menhir.infrastructure.graph_backend import GraphBackend

BATCH = 500
_TEXT_FIELDS = (
    "content", "summary", "name", "text", "diff", "body", "kind", "type",
    "stated_span", "subject_display", "value", "value_json", "metadata", "note", "ref", "fact",
)
_TYPE_PATTERN = re.compile(r"[A-Za-z][A-Za-z0-9_ -]{0,63}")

@dataclass
class ScanReport:
    namespace: str
    nodes_scanned: int = 0
    nodes_with_hits: int = 0
    by_type_and_kind: Counter = field(default_factory=Counter)

    def to_dict(self) -> dict[str, Any]:
        return {
            "namespace": self.namespace,
            "nodes_scanned": self.nodes_scanned,
            "nodes_with_hits": self.nodes_with_hits,
            "matches": [
                {"memory_type": mtype, "kind": kind, "nodes": count}
                for (mtype, kind), count in sorted(self.by_type_and_kind.items())
            ],
        }


def _memory_type(row: dict[str, Any]) -> str:
    stored = row.get("type")
    # A stored type is echoed only when it is a plain label with no recognised credential;
    # anything else (a credential, odd text, a non-str) falls back to the label.
    if (
        isinstance(stored, str)
        and _TYPE_PATTERN.fullmatch(stored)
        and not detect_secrets(stored)
    ):
        return stored
    labels = [label for label in (row.get("labels") or []) if label != "Entity"]
    return str(labels[0]) if labels else "Entity"


def scan_namespace(graph: GraphBackend, namespace: str | None) -> ScanReport:
    ns = normalize_namespace(namespace)
    report = ScanReport(namespace=ns)
    after = ""
    while True:
        rows = graph.secret_scan_page(ns, after=after, limit=BATCH)
        if not rows:
            return report
        for row in rows:
            report.nodes_scanned += 1
            kinds: set[str] = set()
            for name in _TEXT_FIELDS:
                value = row.get(name)
                if isinstance(value, str) and value:
                    kinds.update(hit.kind for hit in detect_secrets(value))
            if kinds:
                report.nodes_with_hits += 1
                mtype = _memory_type(row)
                for kind in kinds:
                    report.by_type_and_kind[(mtype, kind)] += 1
        after = str(rows[-1].get("cursor") or rows[-1]["uuid"])
        if len(rows) < BATCH:
            return report
