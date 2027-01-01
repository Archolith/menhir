"""Coverage reports and cross-commit impact for section audits (P2).

Reports are generated on demand from the registry and evidence records at
one inventory snapshot. They carry no timestamp and no host paths, so
repeated generation is byte-identical. Issue state in a report is always
*last observed* in a record; this offline tooling never writes memory,
files issues, or certifies a review.
"""

from __future__ import annotations

from pathlib import Path

from .evidence import compute_coverage, load_records, registry_string_list, validate_records
from .inventory import GitEvidenceError, Inventory, _git_bytes, build_inventory
from .registry import Diagnostic, RegistryData, load_registry, static_importers, validate_registry


def _sort_diags(diags: list[Diagnostic]) -> list[Diagnostic]:
    unique = sorted({(d.file, d.id, d.value, d.action) for d in diags})
    return [Diagnostic(file=f, id=i, value=v, action=a) for f, i, v, a in unique]


def build_report(
    inventory: Inventory, unit_ids: frozenset[str] | None = None
) -> tuple[dict[str, object] | None, list[Diagnostic]]:
    registry = load_registry(inventory)
    registry_diags = validate_registry(inventory)
    loaded = load_records(inventory)
    record_diags = validate_records(inventory, registry, loaded)
    if record_diags:
        # Malformed records block the report; registry drift does not (see below).
        return None, _sort_diags([*registry_diags, *record_diags])
    coverage = compute_coverage(inventory, registry, loaded, unit_ids)
    owned: set[str] = set()
    for unit in registry.units_by_id.values():
        owned.update(registry_string_list(unit.get("owns")))
    baseline_paths: set[str] = set()
    if isinstance(registry.baseline, dict):
        for item in registry.baseline.get("entries") or []:
            if isinstance(item, dict) and isinstance(item.get("path"), str):
                baseline_paths.add(item["path"])
    payload: dict[str, object] = {
        "schema": 1,
        "ref": inventory.ref,
        "counts": inventory.category_counts(),
        "owned_paths": len(owned),
        "unassigned_paths": len(set(inventory.source_python()) - owned),
        "baseline_paths": len(baseline_paths),
        "coverage": coverage,
        "registry_diagnostics": [d.payload() for d in registry_diags],
        "note": "Offline report: issue and coverage state is last observed in evidence records, not live state.",
    }
    if unit_ids is not None:
        payload["scope"] = sorted(unit_ids)
    # Registry-only drift still renders (exit 1 at the CLI) so coverage stays
    # visible on a drifted main; record-validation diagnostics block above.
    return payload, registry_diags


def _cell_line(cell: dict[str, object]) -> str:
    reasons = "; ".join(str(r).replace("|", "\\|") for r in cell.get("reasons") or [])
    return (
        f"| {cell.get('audit')} | {cell.get('state')} | {cell.get('review_uuid') or '-'} "
        f"| {cell.get('reviewed_commit') or '-'} | {reasons or '-'} |"
    )


def _table_cell(value: object) -> str:
    text = "" if value is None else str(value)
    return text.replace("\r\n", " ").replace("\n", " ").replace("|", "\\|")


def render_markdown(payload: dict[str, object]) -> str:
    coverage = payload.get("coverage") if isinstance(payload.get("coverage"), dict) else {}
    counts = coverage.get("counts") if isinstance(coverage.get("counts"), dict) else {}
    lines: list[str] = [
        "# Section audit coverage report",
        "",
        f"Ref: `{payload.get('ref') if payload.get('ref') is not None else '(working tree)'}`",
        "",
        (
            f"Source Python: {payload.get('counts', {}).get('source_python') if isinstance(payload.get('counts'), dict) else '?'}"
            f" | owned: {payload.get('owned_paths')} | unassigned: {payload.get('unassigned_paths')}"
            f" | baseline: {payload.get('baseline_paths')} | records: {counts.get('records', 0)}"
        ),
        "",
        (
            f"Cells — current: {counts.get('current', 0)} | stale: {counts.get('stale', 0)}"
            f" | unknown: {counts.get('unknown', 0)} | never reviewed: {counts.get('never_reviewed', 0)}"
            f" | justified N/A: {counts.get('justified_na', 0)}"
            f" | open findings: {counts.get('open_findings', 0)} | resolved findings: {counts.get('resolved_findings', 0)}"
        ),
        "",
    ]
    scope = payload.get("scope")
    if isinstance(scope, list):
        lines[2:2] = [
            (
                f"Targeted report covering {', '.join(str(item) for item in scope)} only;"
                " it does not replace the full report."
            ),
            "",
        ]
    registry_diags = payload.get("registry_diagnostics") or []
    if registry_diags:
        lines.append("## Registry diagnostics")
        lines.append("")
        for diag in registry_diags:
            if isinstance(diag, dict):
                lines.append(
                    f"- `{diag.get('file')}` [{diag.get('id')}]"
                    f" {str(diag.get('value') or '').replace('|', chr(92) + '|')}"
                    f" -> {str(diag.get('action') or '').replace('|', chr(92) + '|')}"
                )
        lines.append("")
    for unit in coverage.get("units") or []:
        if not isinstance(unit, dict):
            continue
        lines.append(f"## {unit.get('id')} — {unit.get('title')}")
        lines.append("")
        lines.append(
            f"Status: `{unit.get('status')}` | risk: `{unit.get('risk')}`"
            f" | last verified commit: `{unit.get('last_verified_commit') or '-'}`"
        )
        lines.append("")
        lines.append("| Audit | State | Governing record | Reviewed commit | Reasons |")
        lines.append("|---|---|---|---|---|")
        for cell in unit.get("cells") or []:
            if isinstance(cell, dict):
                lines.append(_cell_line(cell))
        lines.append("")
    lines.append("## End-to-end paths")
    lines.append("")
    e_paths = coverage.get("end_to_end_paths") or []
    if not e_paths and isinstance(scope, list):
        lines.append("Not included in a targeted report.")
        lines.append("")
    elif not e_paths:
        lines.append("None mapped.")
        lines.append("")
    for item in e_paths:
        if not isinstance(item, dict):
            continue
        compact = ", ".join(f"{c.get('audit')}:{c.get('state')}" for c in (item.get("cells") or []) if isinstance(c, dict))
        lines.append(f"- `{item.get('id')}` ({item.get('trace')}): {compact}")
    if e_paths:
        lines.append("")
    lines.append("## Findings (last observed)")
    lines.append("")
    findings = coverage.get("findings") or []
    if not findings:
        lines.append("None recorded.")
        lines.append("")
    grouped: dict[tuple[str, str], list[dict[str, object]]] = {}
    for finding in findings:
        if not isinstance(finding, dict):
            continue
        owner = str(finding.get("unit") or finding.get("end_to_end_path") or "-")
        grouped.setdefault((owner, str(finding.get("audit") or "-")), []).append(finding)
    for (owner, audit), group in sorted(grouped.items()):
        lines.append(f"### {owner} / {audit}")
        lines.append("")
        for finding in sorted(group, key=lambda f: str(f.get("finding_id") or "")):
            lines.append(
                f"- `{finding.get('finding_id')}` ({finding.get('status')},"
                f" origin {finding.get('origin_state')}): {str(finding.get('summary') or '').replace('|', ' ').strip()}"
            )
        lines.append("")
    lines.append("## Unwired code")
    lines.append("")
    unwired = coverage.get("unwired_code")
    unwired = unwired if isinstance(unwired, dict) else {}
    raw_entries = unwired.get("entries")
    rows = [entry for entry in (raw_entries if isinstance(raw_entries, list) else []) if isinstance(entry, dict)]
    lines.append(f"Recorded for {unwired.get('units_recorded', 0)} of {unwired.get('units_total', 0)} units.")
    lines.append("")
    if rows:
        lines.append("| Unit | Symbol | Reachability | Disposition | Reason | A01 state |")
        lines.append("|---|---|---|---|---|---|")
        for entry in rows:
            cells = [
                _table_cell(entry.get(field_name))
                for field_name in ("unit", "symbol", "reachability", "disposition", "reason", "state")
            ]
            lines.append("| " + " | ".join(cells) + " |")
        lines.append("")
    lines.append("## Records")
    lines.append("")
    records = coverage.get("records") or []
    if not records:
        lines.append("No evidence records filed yet; every unit cell is never reviewed or justified N/A.")
        lines.append("")
    for record in records:
        if isinstance(record, dict):
            owner = record.get("unit") or record.get("end_to_end_path")
            lines.append(
                f"- `{record.get('review_uuid')}` ({owner}) at `{record.get('reviewed_commit')}`"
                f" on {record.get('reviewed_at')} — {record.get('path')}"
            )
    if records:
        lines.append("")
    lines.append(str(payload.get("note") or ""))
    return "\n".join(lines) + "\n"


def _try_load_registry(inventory: Inventory) -> RegistryData | None:
    try:
        return load_registry(inventory)
    except GitEvidenceError:
        return None


def _unit_paths(registry: RegistryData | None, unit_id: str, field: str) -> set[str]:
    if registry is None:
        return set()
    unit = registry.units_by_id.get(unit_id)
    if unit is None:
        return set()
    return set(registry_string_list(unit.get(field)))


def _parse_name_status(data: bytes) -> tuple[list[dict[str, object]], dict[str, str]]:
    tokens = data.decode("utf-8", errors="surrogateescape").split("\0")
    renames: list[dict[str, object]] = []
    rename_map: dict[str, str] = {}
    index = 0
    while index < len(tokens):
        status = tokens[index]
        if not status:
            index += 1
            continue
        if status[0] in ("R", "C"):
            if index + 2 >= len(tokens):
                break
            old, new = tokens[index + 1], tokens[index + 2]
            renames.append({"kind": "rename" if status[0] == "R" else "copy", "score": status[1:], "from": old, "to": new})
            if status[0] == "R":
                rename_map[old] = new
            index += 3
        else:
            index += 2
    return renames, rename_map


def build_impact(root: Path, base_ref: str, head_ref: str) -> dict[str, object]:
    """Compare two pinned trees: changed paths, affected units, new callers.

    Static import scanning only ever produces callers *to inspect*; dynamic
    dispatch and string-based registration are flagged for human inspection
    and never claimed complete.
    """
    base = build_inventory(root, ref=base_ref)
    head = build_inventory(root, ref=head_ref)
    assert base.ref is not None and head.ref is not None
    added = sorted(set(head.tracked) - set(base.tracked))
    deleted = sorted(set(base.tracked) - set(head.tracked))
    modified = sorted(
        path for path in set(base.tracked) & set(head.tracked) if base.blobs.get(path) != head.blobs.get(path)
    )
    diff_data = _git_bytes(root, ["diff", "--name-status", "-M", "-C", "-z", base.ref, head.ref])
    renames, rename_map = _parse_name_status(diff_data)
    changed = set(added) | set(deleted) | set(modified)
    for entry in renames:
        changed.add(str(entry["from"]))
        changed.add(str(entry["to"]))

    base_registry = _try_load_registry(base)
    head_registry = _try_load_registry(head)
    unit_ids = sorted(
        set(base_registry.units_by_id if base_registry else {})
        | set(head_registry.units_by_id if head_registry else {})
    )
    base_owns_all = sorted({p for uid in unit_ids for p in _unit_paths(base_registry, uid, "owns")})
    head_owns_all = sorted({p for uid in unit_ids for p in _unit_paths(head_registry, uid, "owns")})
    base_importers = static_importers(base, base_owns_all, include_owned=True) if base_owns_all else {}
    head_importers = static_importers(head, head_owns_all, include_owned=True) if head_owns_all else {}

    affected: list[dict[str, object]] = []
    ownership_changes: list[dict[str, object]] = []
    new_callers: list[dict[str, object]] = []
    entry_bases: set[str] = set()
    for reg in (base_registry, head_registry):
        if reg is not None:
            for unit in reg.units_by_id.values():
                for entry in registry_string_list(unit.get("entry_points")):
                    entry_bases.add(entry.split("#", 1)[0])
    for unit_id in unit_ids:
        old_owns, new_owns = _unit_paths(base_registry, unit_id, "owns"), _unit_paths(head_registry, unit_id, "owns")
        old_watches = _unit_paths(base_registry, unit_id, "watches")
        new_watches = _unit_paths(head_registry, unit_id, "watches")
        old_tests = _unit_paths(base_registry, unit_id, "tests")
        new_tests = _unit_paths(head_registry, unit_id, "tests")
        change = {
            "id": unit_id,
            "owns_added": sorted(new_owns - old_owns),
            "owns_removed": sorted(old_owns - new_owns),
            "watches_added": sorted(new_watches - old_watches),
            "watches_removed": sorted(old_watches - new_watches),
            "tests_added": sorted(new_tests - old_tests),
            "tests_removed": sorted(old_tests - new_tests),
        }
        if any(change[k] for k in ("owns_added", "owns_removed", "watches_added", "watches_removed", "tests_added", "tests_removed")):
            ownership_changes.append(change)
        relevant = sorted((old_owns | old_watches | old_tests | new_owns | new_watches | new_tests) & changed)
        if relevant or change in ownership_changes:
            affected.append(
                {
                    "id": unit_id,
                    "changed_paths": relevant,
                    "present_at_base": base_registry is not None and unit_id in base_registry.units_by_id,
                    "present_at_head": head_registry is not None and unit_id in head_registry.units_by_id,
                }
            )
        for owned_path in sorted(new_owns):
            mapped_base = {rename_map.get(p, p) for p in base_importers.get(owned_path, []) if p not in old_owns}
            for caller in sorted(set(head_importers.get(owned_path, [])) - new_owns - mapped_base):
                new_callers.append({"unit": unit_id, "owned_path": owned_path, "caller": caller})

    return {
        "schema": 1,
        "base": base.ref,
        "head": head.ref,
        "registry_at_base": base_registry is not None,
        "registry_at_head": head_registry is not None,
        "added": added,
        "deleted": deleted,
        "modified": modified,
        "renames": renames,
        "affected_units": affected,
        "ownership_changes": ownership_changes,
        "new_callers": new_callers,
        "registration_points_changed": sorted(changed & entry_bases),
        "counts": {
            "added": len(added),
            "deleted": len(deleted),
            "modified": len(modified),
            "renames": len(renames),
            "affected_units": len(affected),
            "new_callers": len(new_callers),
        },
        "dynamic_caller_note": (
            "Static import scan only: dynamic dispatch, decorators and string-based "
            "registration callers are not proven complete and require inspection."
        ),
    }


def render_impact_text(payload: dict[str, object]) -> str:
    counts = payload.get("counts") if isinstance(payload.get("counts"), dict) else {}
    lines = [
        f"base: {payload.get('base')}",
        f"head: {payload.get('head')}",
        (
            f"added: {counts.get('added', 0)} | deleted: {counts.get('deleted', 0)}"
            f" | modified: {counts.get('modified', 0)} | renames/copies: {counts.get('renames', 0)}"
            f" | affected units: {counts.get('affected_units', 0)} | new callers: {counts.get('new_callers', 0)}"
        ),
        "renames/copies:",
        *[
            f"  {entry.get('kind')} {entry.get('score')} {entry.get('from')} -> {entry.get('to')}"
            for entry in (payload.get("renames") or [])
            if isinstance(entry, dict)
        ],
        "deleted:",
        *[f"  {path}" for path in (payload.get("deleted") or [])],
        "affected units:",
        *[
            f"  {entry.get('id')}: {', '.join(entry.get('changed_paths') or [])}"
            for entry in (payload.get("affected_units") or [])
            if isinstance(entry, dict)
        ],
        "ownership changes:",
        *[
            (
                f"  {entry.get('id')}: owns +{entry.get('owns_added')} -{entry.get('owns_removed')}"
                f" watches +{entry.get('watches_added')} -{entry.get('watches_removed')}"
                f" tests +{entry.get('tests_added') or []} -{entry.get('tests_removed') or []}"
            )
            for entry in (payload.get("ownership_changes") or [])
            if isinstance(entry, dict)
        ],
        "new callers to inspect:",
        *[
            f"  {entry.get('unit')} {entry.get('owned_path')} <- {entry.get('caller')}"
            for entry in (payload.get("new_callers") or [])
            if isinstance(entry, dict)
        ],
        "registration points changed:",
        *[f"  {path}" for path in (payload.get("registration_points_changed") or [])],
        str(payload.get("dynamic_caller_note") or ""),
    ]
    return "\n".join(lines) + "\n"
