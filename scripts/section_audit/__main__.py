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

from .inventory import GitEvidenceError, build_inventory
from .registry import (
    Diagnostic,
    baseline_proposal,
    build_scope,
    load_registry,
    validate_registry,
)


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

    proposal = sub.add_parser("baseline-proposal", help="Emit proposed baseline changes to stdout; never writes a file")
    proposal.add_argument("--format", choices=("text", "json"), default="text")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        inventory = build_inventory(Path(args.root), ref=args.ref)
    except GitEvidenceError as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2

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
