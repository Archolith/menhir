"""CLI entry point: ``python -m scripts.section_audit`` (P1 commands only).

Exit codes: 0 valid/success, 1 registry contract violations, 2 invalid
command or unavailable Git evidence. ``--ref`` and ``--root`` are global
options and come before the subcommand, for example::

    python -m scripts.section_audit --ref <commit> validate
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .ci_report import build_ci_report
from .evidence import build_snapshot
from .inventory import GitEvidenceError, build_inventory
from .registry import (
    Diagnostic,
    baseline_proposal,
    build_scope,
    load_registry,
    validate_registry,
)
from .report import build_impact, build_report, render_impact_text, render_markdown
from .unwired import build_unwired
from .unwired import render_text as render_unwired_text
from .verification import attach_result, dependencies


def _write(text: str) -> None:
    # Write bytes so LF stays LF on Windows instead of being translated to
    # CRLF by text-mode stdout; JSON output is byte-deterministic cross-platform.
    buffer = getattr(sys.stdout, "buffer", None)
    if buffer is not None:
        buffer.write(text.encode("utf-8"))
    else:
        print(text, end="")


def _dump_json(payload: dict[str, Any]) -> None:
    _write(json.dumps(payload, indent=2, sort_keys=True) + "\n")


def _print_diags(diags: list[Diagnostic], fmt: str, payload_extra: dict[str, Any]) -> None:
    if fmt == "json":
        payload = {
            "diagnostics": [diag.payload() for diag in diags],
            "valid": not diags,
            **payload_extra,
        }
        _dump_json(payload)
        return
    for diag in diags:
        _write(diag.line() + "\n")


def _inventory_text(payload: dict[str, Any]) -> None:
    counts = payload["counts"]
    for key in sorted(counts):
        _write(f"{key}: {counts[key]}\n")
    _write(f"ref: {payload['ref'] if payload['ref'] is not None else '-'}\n")
    untracked = payload["untracked_source_candidates"]
    _write(f"untracked_source_candidates: {len(untracked)}\n")
    for path in untracked:
        _write(f"  untracked: {path}\n")


def _scope_text(scope: dict[str, Any]) -> None:
    lines = [
        f"unit: {scope['id']}",
        f"title: {scope['title']}",
        f"parent: {scope['parent']}",
        f"risk: {scope['risk']}",
        f"responsibility: {scope['responsibility']}",
        "owns:",
        *[f"  {path}" for path in scope["owns"]],
        "watches:",
        *[f"  {path}" for path in scope["watches"]],
        "entry_points:",
        *[f"  {path}" for path in scope["entry_points"]],
        "tests:",
        *[f"  {path}" for path in scope["tests"]],
        "invariants:",
        *[
            f"  {item.get('id')}: {item.get('text')}"
            for item in scope["invariants"]
            if isinstance(item, dict)
        ],
        f"audits: {', '.join(scope['audits'])}",
        "callers_to_inspect (static importers; inspect, not a reachability proof):",
        *[f"  {path}" for path in scope["callers_to_inspect"]],
    ]
    if scope["unassessed_audits"]:
        lines.append(f"unassessed_audits: {', '.join(scope['unassessed_audits'])}")
    _write("\n".join(lines) + "\n")


def _proposal_text(payload: dict[str, Any]) -> None:
    lines = [f"base_ref: {payload['base_ref']}", f"ref: {payload['ref'] if payload['ref'] is not None else '-'}"]
    for heading, key in (("add", "add"), ("remove_now_owned", "remove_now_owned"), ("remove_stale", "remove_stale")):
        lines.append(f"{heading}: {len(payload[key])}")
        lines.extend(f"  {path}" for path in payload[key])
    lines.append("Note: proposal only; no file was written. Review and apply it explicitly to .agent/audit/baseline.json.")
    _write("\n".join(lines) + "\n")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.section_audit",
        description="Permanent section audit registry and inventory (P0/P1).",
    )
    parser.add_argument("--ref", default=None, help="Pinned commit to read via Git tree/blobs instead of the working tree")
    parser.add_argument("--root", default=".", help="Repository root or a directory inside it (default: current directory)")
    sub = parser.add_subparsers(dest="command", required=True)

    inv = sub.add_parser("inventory", help="Print the tracked source inventory and category counts")
    inv.add_argument("--format", choices=("text", "json"), default="text")

    val = sub.add_parser("validate", help="Validate the audit registry against the inventory")
    val.add_argument("--format", choices=("text", "json"), default="text")

    scope = sub.add_parser("scope", help="Show one review unit with tests, invariants and callers to inspect")
    scope.add_argument("unit_id")
    scope.add_argument("--format", choices=("text", "json"), default="text")

    unwired = sub.add_parser("unwired", help="List candidate unused symbols owned by units (leads, not findings)")
    unwired.add_argument("units", nargs="*", metavar="Sx.y.z", help="Unit IDs to inspect (default: all units)")
    unwired.add_argument("--format", choices=("text", "json"), default="text")

    proposal = sub.add_parser("baseline-proposal", help="Emit proposed baseline changes to stdout; never writes a file")
    proposal.add_argument("--format", choices=("text", "json"), default="text")

    snapshot = sub.add_parser("snapshot", help="Print a record template for one unit at this snapshot (never certifies a review)")
    snapshot.add_argument("unit_id")
    snapshot.add_argument("--audit", action="append", default=[], help="Audit code(s) to cover; repeat or comma-separate (required)")
    snapshot.add_argument("--evidence", action="append", default=[], help="Extra tracked evidence path to fingerprint; repeatable")
    snapshot.add_argument("--evidence-for", action="append", default=[], metavar="CODES=PATH",
                          help="Pin an extra file only for the listed audit codes, e.g. A03,A08=tests/test_retry.py")
    snapshot.add_argument("--test", help="Exact pytest node ID for a local attempt at --ref")
    snapshot.add_argument("--local-result", choices=("pass", "fail", "blocked"),
                          help="Observed result. Only an environment block triggers GitHub lookup")
    snapshot.add_argument("--ci-job", default="", help="Required job name prefix for a blocked test")
    snapshot.add_argument("--format", choices=("text", "json"), default="json")

    report = sub.add_parser("report", help="Print coverage, staleness and findings from filed evidence records")
    report.add_argument("--format", choices=("markdown", "json"), default="markdown")
    report.add_argument("--section", action="append", default=[], metavar="Sx",
                        help="Limit to the units of one section (S1 matches S1.x.y, not S10); repeatable")
    report.add_argument("--unit", action="append", default=[], metavar="Sx.y.z",
                        help="Limit to one unit; repeatable, combined with --section as a union")

    export = sub.add_parser("export-impact", help="Export declared file links as JSON at --ref")
    export.add_argument("--test-history", action="store_true", help="Include commit positions for test suggestions")
    radius = sub.add_parser("blast-radius", help="Show declared audit links for one tracked path at --ref")
    radius.add_argument("path", help="Exact repository-relative file path")

    impact = sub.add_parser("impact", help="Compare two pinned trees: changed paths, affected units, new callers")
    impact.add_argument("--base", required=True, help="Base commit/ref to compare from")
    impact.add_argument("--head", required=True, help="Head commit/ref to compare to")
    impact.add_argument("--format", choices=("text", "json"), default="text")

    ci = sub.add_parser("ci-report", help="Report-only CI summary from an event payload; always exits 0")
    ci.add_argument("--event-name", required=True, help="CI event name (pull_request, merge_group, push, ...)")
    ci.add_argument("--event-path", default=None, help="Path to the event JSON payload")
    ci.add_argument("--summary", default=None, help="Append the markdown to this file (also printed to stdout)")
    return parser


def _parse_audit_args(values: list[str]) -> list[str]:
    seen: list[str] = []
    for value in values:
        for code in value.split(","):
            code = code.strip()
            if code and code not in seen:
                seen.append(code)
    return seen


def _snapshot_text(record: dict[str, Any]) -> None:
    evidence = record.get("evidence") if isinstance(record.get("evidence"), dict) else {}
    lines = [
        f"snapshot: {record.get('unit')} audits {', '.join(record.get('audits') or [])}",
        f"reviewed_commit: {record.get('reviewed_commit')}",
        f"evidence files: {len(evidence.get('files') or [])}",
        f"observed callers: {len(evidence.get('observed_callers') or [])}",
        f"file the completed record as .agent/audit/records/{record.get('review_uuid')}.json",
        "complete reviewer, verdicts, findings and unknowns first; a snapshot never certifies a review",
    ]
    for item in evidence.get("test_results", []):
        lines.append(f"{item.get('verification', item['result'])} {item['command']}")
    lines.extend(record.get("unknowns", []))
    _write("\n".join(lines) + "\n")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "ci-report":
        text = build_ci_report(Path(args.root), args.event_name, args.event_path)
        _write(text)
        if args.summary:
            try:
                with open(args.summary, "a", encoding="utf-8", newline="\n") as handle:
                    handle.write(text)
            except OSError as exc:
                sys.stderr.write(f"notice: could not append to summary file: {exc}\n")
        return 0  # report only: never gates
    if args.command == "impact":
        try:
            impact_payload = build_impact(Path(args.root), args.base, args.head)
        except GitEvidenceError as exc:
            sys.stderr.write(f"error: {exc}\n")
            return 2
        if args.format == "json":
            _dump_json(impact_payload)
        else:
            _write(render_impact_text(impact_payload))
        return 0
    try:
        inventory = build_inventory(Path(args.root), ref=args.ref)
    except GitEvidenceError as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2

    if args.command in {"blast-radius", "export-impact"}:
        from .blast_radius import audit_impact, export_impact

        try:
            if args.command == "export-impact" and args.test_history:
                snapshot = export_impact(inventory, test_history=True)
                _write(json.dumps(snapshot, sort_keys=True, separators=(",", ":")) + "\n")
                return 0
            result = export_impact(inventory) if args.command == "export-impact" else audit_impact(inventory, args.path)
        except (GitEvidenceError, KeyError, TypeError, ValueError) as exc:
            sys.stderr.write(f"Cannot read audit links: {exc}\n")
            return 2
        _dump_json(result)
        return 0 if result.get("status") != "unavailable" else 2

    if args.command == "inventory":
        payload = inventory.payload()
        if args.format == "json":
            _dump_json(payload)
        else:
            _inventory_text(payload)
        return 0

    if args.command == "baseline-proposal":
        try:
            data = load_registry(inventory)
        except GitEvidenceError as exc:
            sys.stderr.write(f"error: {exc}\n")
            return 2
        if data.load_diags:
            _print_diags(list(data.load_diags), args.format, {"ref": inventory.ref})
            return 1
        payload = baseline_proposal(inventory, data)
        if args.format == "json":
            _dump_json(payload)
        else:
            _proposal_text(payload)
        return 0

    if args.command == "scope":
        try:
            data = load_registry(inventory)
        except GitEvidenceError as exc:
            sys.stderr.write(f"error: {exc}\n")
            return 2
        if args.unit_id not in data.units_by_id:
            sys.stderr.write(f"error: unknown unit {args.unit_id!r}; known units: {', '.join(sorted(data.units_by_id)) or '(none)'}\n")
            return 2
        diags = validate_registry(inventory)
        if diags:
            _print_diags(diags, args.format, {"ref": inventory.ref})
            return 1
        scope_payload = build_scope(inventory, args.unit_id, data)
        if args.format == "json":
            _dump_json(scope_payload)
        else:
            _scope_text(scope_payload)
        return 0

    if args.command == "unwired":
        try:
            data = load_registry(inventory)
        except GitEvidenceError as exc:
            sys.stderr.write(f"error: {exc}\n")
            return 2
        known = ", ".join(sorted(data.units_by_id)) or "(none)"
        for unit_id in args.units:
            if unit_id not in data.units_by_id:
                sys.stderr.write(f"error: unknown unit {unit_id!r}; known units: {known}\n")
                return 2
        unit_ids = list(args.units) if args.units else sorted(data.units_by_id)
        payload = build_unwired(inventory, data, unit_ids)
        if args.format == "json":
            _dump_json(payload)
        else:
            _write(render_unwired_text(payload))
        return 0

    if args.command == "snapshot":
        try:
            data = load_registry(inventory)
        except GitEvidenceError as exc:
            sys.stderr.write(f"error: {exc}\n")
            return 2
        if args.unit_id not in data.units_by_id:
            sys.stderr.write(f"error: unknown unit {args.unit_id!r}; known units: {', '.join(sorted(data.units_by_id)) or '(none)'}\n")
            return 2
        audits = _parse_audit_args(args.audit)
        if not audits:
            sys.stderr.write("error: snapshot requires at least one --audit code\n")
            return 2
        codes: set[str] = set()
        if isinstance(data.taxonomy, dict):
            for item in data.taxonomy.get("audits") or []:
                if isinstance(item, dict) and isinstance(item.get("code"), str):
                    codes.add(item["code"])
        unknown_audits = [code for code in audits if codes and code not in codes]
        if unknown_audits:
            sys.stderr.write(f"error: unknown audit code(s): {', '.join(unknown_audits)}\n")
            return 2
        try:
            if bool(args.test) != bool(args.local_result) or (args.ci_job and args.local_result != "blocked"):
                raise GitEvidenceError("pair --test and --local-result. Use --ci-job only with blocked")
            extra = list(args.evidence)
            if args.test:
                extra.extend(dependencies(inventory, args.test))
            scoped: dict[str, list[str]] = {}
            for value in args.evidence_for:
                codes_arg, sep, path = value.partition("=")
                if not sep or not path or path in scoped:
                    raise GitEvidenceError("use --evidence-for A01,A02=PATH once per extra file")
                scoped[path] = [code.strip() for code in codes_arg.split(",")]
            record = build_snapshot(inventory, data, args.unit_id, audits, extra, scoped_evidence=scoped)
            if args.test:
                attach_result(record, args.test, args.local_result, args.ci_job)
        except GitEvidenceError as exc:
            sys.stderr.write(f"error: {exc}\n")
            return 2
        if args.format == "json":
            _dump_json(record)
        else:
            _snapshot_text(record)
        return 0

    if args.command == "report":
        targeted: frozenset[str] | None = None
        try:
            if args.section or args.unit:
                known_units = set(load_registry(inventory).units_by_id)
                chosen = set(args.unit)
                for section in args.section:
                    matched = {u for u in known_units if u.split(".", 1)[0] == section}
                    if not matched:
                        sys.stderr.write(f"error: unknown section {section!r}; no registered unit belongs to it\n")
                        return 2
                    chosen |= matched
                unknown_units = sorted(chosen - known_units)
                if unknown_units:
                    sys.stderr.write(f"error: unknown unit {unknown_units[0]!r}; known units: {', '.join(sorted(known_units)) or '(none)'}\n")
                    return 2
                targeted = frozenset(chosen)
            report_payload, report_diags = build_report(inventory, targeted)
        except GitEvidenceError as exc:
            sys.stderr.write(f"error: {exc}\n")
            return 2
        if report_payload is None:
            _print_diags(report_diags, "json" if args.format == "json" else "text", {"ref": inventory.ref})
            return 1
        if args.format == "json":
            _dump_json(report_payload)
        else:
            _write(render_markdown(report_payload))
        return 1 if report_diags else 0

    # validate
    try:
        diags = validate_registry(inventory)
    except GitEvidenceError as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2
    extra: dict[str, Any] = {
        "counts": inventory.category_counts(),
        "ref": inventory.ref,
        "untracked_source_candidates": list(inventory.untracked_source_candidates),
    }
    if args.format == "json":
        _print_diags(diags, args.format, extra)
    else:
        _print_diags(diags, args.format, extra)
        if not diags:
            counts = inventory.category_counts()
            _write(
                "valid: source_python={source} untracked_source_candidates={untracked}\n".format(
                    source=counts["source_python"],
                    untracked=len(inventory.untracked_source_candidates),
                )
            )
        if inventory.untracked_source_candidates:
            _write("note: untracked source candidates are not in the tracked denominator:\n")
            for path in inventory.untracked_source_candidates:
                _write(f"  untracked: {path}\n")
    return 1 if diags else 0


if __name__ == "__main__":
    sys.exit(main())
