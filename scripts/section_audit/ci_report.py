"""Report-only CI summary (P4 step 1). Never gates: callers always exit 0.

Resolves the comparison pair from a GitHub/Forgejo event payload, then renders
one markdown section with ``validate`` at the head ref, the coverage count
lines, and ``impact`` base..head when the base commit exists locally. Every
failure (bad payload, missing history, Git or tool errors) becomes a notice.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from .inventory import GitEvidenceError, build_inventory
from .registry import validate_registry
from .report import build_impact, build_report, render_impact_text, render_markdown

TITLE = "## Section audit (report only)"
MAX_DIAGNOSTICS = 50
_SHA = re.compile(r"^[0-9a-fA-F]{7,64}$")
_ZEROS = re.compile(r"^0+$")


def _sha(value: object) -> str | None:
    if isinstance(value, str) and _SHA.match(value) and not _ZEROS.match(value):
        return value
    return None


def _nested(payload: dict[str, object], *keys: str) -> object:
    node: object = payload
    for key in keys:
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node


def resolve_pair(event_name: str, event_path: str | None) -> tuple[str | None, str | None, list[str]]:
    """Return ``(base, head, notices)``; base is None when there is no comparison."""
    notices: list[str] = []
    if event_name not in ("pull_request", "pull_request_target", "merge_group", "push"):
        notices.append(f"No comparison: event `{event_name}` has no base/head pair; validating head only.")
        return None, None, notices
    if not event_path:
        notices.append("No comparison: no event payload path was given; validating the working tree only.")
        return None, None, notices
    try:
        payload = json.loads(Path(event_path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        notices.append(f"No comparison: event payload `{event_path}` is missing or unreadable ({type(exc).__name__}).")
        return None, None, notices
    if not isinstance(payload, dict):
        notices.append("No comparison: event payload is not a JSON object.")
        return None, None, notices

    if event_name in ("pull_request", "pull_request_target"):
        # Never the synthetic merge commit (GITHUB_SHA / merge_commit_sha).
        base, head = _sha(_nested(payload, "pull_request", "base", "sha")), _sha(_nested(payload, "pull_request", "head", "sha"))
    elif event_name == "merge_group":
        base, head = _sha(_nested(payload, "merge_group", "base_sha")), _sha(_nested(payload, "merge_group", "head_sha"))
    else:
        base, head = _sha(payload.get("before")), _sha(payload.get("after"))
        if base is None:
            notices.append("No comparison: push has no usable `before` (initial commit or new branch).")
    if head is None:
        notices.append("No comparison: the event payload has no usable head SHA; validating the working tree only.")
        return None, None, notices
    if base is None:
        if not notices:
            notices.append("No comparison: the event payload has no usable base SHA; validating head only.")
        return None, head, notices
    return base, head, notices


def _commit_exists(root: Path, sha: str) -> bool:
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "cat-file", "-e", f"{sha}^{{commit}}"],
            capture_output=True,
            check=False,
        )
    except OSError:
        return False
    return result.returncode == 0


def _validate_section(root: Path, head: str | None) -> list[str]:
    where = f"`{head}`" if head else "the working tree"
    lines = [f"### validate at {where}", ""]
    try:
        inventory = build_inventory(root, ref=head)
        diags = validate_registry(inventory)
    except GitEvidenceError as exc:
        return [*lines, f"Notice: validate could not run (exit 2 equivalent): {exc}", ""]
    lines.append(f"Result: {'valid' if not diags else 'registry contract violations'}")
    lines.append(f"Diagnostics: {len(diags)}")
    if diags:
        lines.extend(["", "```text"])
        lines.extend(diag.line() for diag in diags[:MAX_DIAGNOSTICS])
        if len(diags) > MAX_DIAGNOSTICS:
            lines.append(f"... {len(diags) - MAX_DIAGNOSTICS} more")
        lines.append("```")
    lines.append("")
    try:
        payload, _report_diags = build_report(inventory)
    except GitEvidenceError as exc:
        return [*lines, f"Notice: coverage report could not be built: {exc}", ""]
    if payload is None:
        lines.extend(["Notice: coverage report could not be built (record validation diagnostics).", ""])
        return lines
    count_lines = [
        line
        for line in render_markdown(payload).splitlines()
        if line.startswith(("Source Python:", "Cells "))
    ]
    lines.extend(["Coverage:", "", *count_lines, ""])
    return lines


def _impact_section(root: Path, base: str, head: str) -> list[str]:
    lines = [f"### impact `{base}`..`{head}`", ""]
    if not _commit_exists(root, base):
        lines.append(
            f"Notice: base commit `{base}` is not present locally (shallow clone or missing history); "
            "the job needs `fetch-depth: 0`. Impact was not run."
        )
        return [*lines, ""]
    if not _commit_exists(root, head):
        lines.append(f"Notice: head commit `{head}` is not present locally; impact was not run.")
        return [*lines, ""]
    try:
        text = render_impact_text(build_impact(root, base, head))
    except GitEvidenceError as exc:
        return [*lines, f"Notice: impact could not run (exit 2 equivalent): {exc}", ""]
    return [*lines, "```text", text.rstrip("\n"), "```", ""]


def build_ci_report(root: Path, event_name: str, event_path: str | None) -> str:
    base, head, notices = resolve_pair(event_name, event_path)
    lines = [TITLE, "", f"Event: `{event_name}`", ""]
    lines.extend(f"Notice: {notice}" for notice in notices)
    if notices:
        lines.append("")
    try:
        lines.extend(_validate_section(root, head))
        if base is not None and head is not None:
            lines.extend(_impact_section(root, base, head))
    except Exception as exc:  # report-only: a tool bug must never fail the build
        lines.extend([f"Notice: section audit tooling failed ({type(exc).__name__}: {exc}).", ""])
    lines.append(
        "Stale reviews are advisory and this check does not gate: it always exits 0. "
        "Gating is a separate maintainer decision (P4 step 2)."
    )
    return "\n".join(lines) + "\n"
