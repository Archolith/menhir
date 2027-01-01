"""Erase case of the erasure read-path test: erase one memory, then prove every read path is clean.

The erase runs through the product tool, then the graph and every sidecar database under the test
directory are scanned for the A canaries, the reply is checked against the graph diff, all readers
are swept, and the product repair passes are run and swept again. B must still read back.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from menhir.domain.erasure import ERASED_MARKER
from menhir.infrastructure.telemetry.erasure_inventory import CONTENT_COLUMNS
from menhir.mcp.telemetry.tracker import McpToolRefusal
from menhir.mcp.tools.ingest.delete_memory import DeleteMemoryTool
from menhir.mcp.tools.recall.get_entity_profile import GetEntityProfileTool
from menhir.mcp.tools.recall.get_scalar_view_items import GetScalarViewItemsTool
from menhir.mcp.tools.recall.recall_timeline import RecallTimelineTool
from menhir.services.derived_rederive import run_derived_rederive
from menhir.services.erasure_coordinator import ErasureCoordinator
from menhir.services.view_erase_cleanup import run_view_erase_cleanup
from tests._erasure_canary import find_markers, graph_records, sqlite_records
from tests._erasure_read_paths import (
    A_CANARIES,
    A_ONLY_ENTITIES,
    A_TEXT,
    A_WAKE,
    B_FACT,
    B_TEXT,
    B_WAKE,
    CANARY_B,
    WAKE_ATTRIBUTE,
    RuntimeHarness,
    settle_recall,
)
from tests._erasure_read_paths_readers import QUERY, flag_holder
from tests._erasure_read_paths_tables import (
    READER_TABLES,
    WITHOUT_B,
    WITHOUT_B_BY_CONFLICT,
    error_lines,
)
from tests._erasure_read_paths_writers import WriteIds, scalar_state_views, write_all
from tests.e2e._harness.scripted_provider import Rule

Leak = tuple[str, str, str, str]
#: Sidecar columns that hold A's text before the erase, so the scan after it means something.
_AUDIT_COLUMNS = {
    "graph_operations.before_snapshot_json", "memory_revisions.new_value",
    "memory_revisions.old_value", "merge_audit.snapshot_json",
}
_REDERIVE_MARKER = "after some of its source memories were deleted"
#: A View built from A's typed value stores the bare value and no canary. A clock time inside a
#: timestamp or a UTC offset is not that value.
_A_WAKE_VALUE = re.compile(rf"(?<![\dTt:+-]){A_WAKE}(?![\d:])")


def _around(text: str, needle: str, width: int = 120) -> str:
    index = text.find(needle)
    if index < 0:
        return text[:width]
    start = max(0, index - width // 2)
    return text[start : start + width]


def _value_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).decode("utf-8", "ignore")
    try:
        return json.dumps(value, sort_keys=True, default=str)
    except Exception:
        return str(value)


def _db_files(tmp_path: Path) -> list[Path]:
    return sorted(
        path for path in tmp_path.rglob("*")
        if path.is_file() and (path.name.endswith(".db") or ".sqlite" in path.name)
    )


def _graph_context(records: list[Any], hit: Any, canary: str) -> str:
    for record in records:
        if record.store != hit.store:
            continue
        if record.uuid != hit.key and record.internal_id != hit.key:
            continue
        if ":".join(sorted(record.labels)) != hit.where or hit.prop not in record.properties:
            continue
        return _around(_value_text(record.properties[hit.prop]), canary)
    return f"{hit.store} {hit.where} key={hit.key} prop={hit.prop}"


def _sqlite_context(rows: list[dict[str, Any]], hit: Any, canary: str) -> str:
    for row in rows:
        if str(row.get("table")) != hit.where or str(row.get("rowid")) != hit.key:
            continue
        values = row.get("values") or {}
        if hit.prop in values:
            return _around(_value_text(values[hit.prop]), canary)
    return f"sqlite {hit.where} key={hit.key} col={hit.prop}"


def _scan(
    stage: str, repo: Any, tmp_path: Path, leaks: list[Leak],
    canaries: tuple[str, ...] = A_CANARIES,
) -> list[Any]:
    records = graph_records(repo)
    for canary in canaries:
        for hit in find_markers(records, canary):
            reader = f"{hit.store}:{hit.where}.{hit.prop}"
            leaks.append((stage, reader, canary, _graph_context(records, hit, canary)))
    for path in _db_files(tmp_path):
        rows = sqlite_records(path)
        for canary in canaries:
            for hit in find_markers(rows, canary):
                reader = f"sqlite:{path.name}:{hit.where}.{hit.prop}"
                leaks.append((stage, reader, canary, _sqlite_context(rows, hit, canary)))
    return records


def _scan_wake_value(
    stage: str, records: list[Any], tmp_path: Path, leaks: list[Leak]
) -> None:
    """Every graph property and sidecar column that holds A's typed value on its own."""
    cells = [
        (f"{record.store}:{':'.join(sorted(record.labels))}.{prop}", _value_text(value))
        for record in records for prop, value in record.properties.items()
    ]
    cells += [
        (f"sqlite:{path.name}:{row['table']}.{column}", _value_text(value))
        for path in _db_files(tmp_path) for row in sqlite_records(path)
        for column, value in row["values"].items()
    ]
    for reader, text in cells:
        if _A_WAKE_VALUE.search(text):
            leaks.append((stage, reader, A_WAKE, _around(text, A_WAKE)))


async def _run_readers(
    harness: RuntimeHarness, ids: WriteIds, stage: str, leaks: list[Leak]
) -> tuple[dict[str, set[str]], dict[str, str]]:
    observed: dict[str, set[str]] = {}
    replies: dict[str, str] = {}
    for prefix, table in READER_TABLES:
        for name, reader in table.items():
            key = f"{prefix}{name}"
            try:
                reply = await reader(harness, ids)
                await settle_recall(harness)
            except Exception as exc:
                detail = str(exc)[:120]
                leaks.append((stage, key, "-", f"raised {type(exc).__name__}: {detail}"))
                continue
            replies[key] = reply
            for line in error_lines(reply):
                leaks.append((stage, key, "-", f"error reply: {line[:120]}"))
            lower = reply.lower()
            found = {canary for canary in A_CANARIES if canary in lower}
            observed[key] = found
            for canary in sorted(found):
                leaks.append((stage, key, canary, _around(lower, canary)))
            if stage != "before" and _A_WAKE_VALUE.search(reply):
                leaks.append((stage, key, A_WAKE, _around(reply, A_WAKE)))
    return observed, replies


def _check_before(
    observed: dict[str, set[str]], expected: dict[str, set[str]],
    not_applicable: dict[str, str], leaks: list[Leak],
) -> None:
    """Positive control: each applicable reader returns exactly its expected A canaries."""
    for key in sorted(set(observed) | set(expected)):
        found = observed.get(key)
        if found is None:
            leaks.append(("before", key, "-", "reader produced no reply in the before sweep"))
            continue
        if key in not_applicable:
            for canary in sorted(found):
                leaks.append((
                    "before", key, canary,
                    f"NOT_APPLICABLE reader returned an A canary: {not_applicable[key]}",
                ))
            continue
        want = expected.get(key)
        if want is None:
            leaks.append((
                "before", key, "-",
                f"reader is not in the expected table; observed {sorted(found)}",
            ))
            continue
        for canary in sorted(want - found):
            leaks.append(("before", key, canary, "expected A canary missing before the erase"))
        for canary in sorted(found - want):
            leaks.append(("before", key, canary, "unexpected A canary before the erase"))


def _node_uuids(records: list[Any], label: str | None = None) -> set[str]:
    """UUIDs of the node records, optionally restricted to one label."""
    return {
        str(record.uuid)
        for record in records
        if record.store == "node" and record.uuid
        and (label is None or label in record.labels)
    }


def _rel_uuids(records: list[Any], rel_type: str) -> set[str]:
    return {
        str(record.uuid)
        for record in records
        if record.store == "relationship" and record.uuid and rel_type in record.labels
    }


def _named_uuids(records: list[Any], names: tuple[str, ...]) -> set[str]:
    """Entity nodes whose name is one of ``names``."""
    return {
        str(record.uuid)
        for record in records
        if record.store == "node" and record.uuid and "Entity" in record.labels
        and str(record.properties.get("name") or "") in names
    }


def _view_uuids(records: list[Any]) -> set[str]:
    """Entity nodes that are derived Views: they carry is_view/is_quantstate/view_kind."""
    return {
        str(record.uuid)
        for record in records
        if record.store == "node" and record.uuid and "Entity" in record.labels
        and bool(
            record.properties.get("view_kind")
            or record.properties.get("is_view")
            or record.properties.get("is_quantstate")
        )
    }


def _expected_edges(records: list[Any], a_only: set[str]) -> set[str]:
    """RELATES_TO edges holding an A canary in their fact, plus edges touching an A-only entity."""
    found: set[str] = set()
    for record in records:
        if record.store != "relationship" or not record.uuid:
            continue
        if "RELATES_TO" not in record.labels:
            continue
        fact = str(record.properties.get("fact") or "")
        if (
            any(canary in fact for canary in A_CANARIES)
            or record.start in a_only
            or record.end in a_only
        ):
            found.add(str(record.uuid))
    return found


def _turn_present(records: list[Any], turn_id: str) -> bool:
    for record in records:
        if record.store != "node":
            continue
        if record.uuid == turn_id:
            return True
        if "TurnEvidence" in record.labels and str(record.properties.get("turn_id") or "") == turn_id:
            return True
    return False


def _allowed_episodic(before: list[Any], ids: WriteIds) -> set[str]:
    episodic = {
        str(record.uuid): dict(record.properties)
        for record in before
        if record.store == "node" and "Episodic" in record.labels and record.uuid
    }
    allowed = {ids.episode_a, ids.twin_a}
    projections = {
        uuid for uuid, props in episodic.items()
        if str(props.get("evidence_projection_of") or "") == ids.turn_a
    }
    allowed |= projections
    for props in episodic.values():
        resolved = str(props.get("resolved_episode_uuid") or "")
        if resolved in allowed and resolved:
            allowed.add(resolved)
    for uuid in projections:
        resolved = str(episodic[uuid].get("resolved_episode_uuid") or "")
        if resolved:
            allowed.add(resolved)
    return allowed


def _filled_cells(tmp_path: Path) -> set[tuple[str, str, str]]:
    """(table.column, rowid, database) of every sidecar value that still holds content."""
    return {
        (f"{row['table']}.{column}", str(row["rowid"]), path.name)
        for path in _db_files(tmp_path)
        for row in sqlite_records(path)
        for column, value in row["values"].items()
        if value not in (None, "", ERASED_MARKER)
    }


def _check_purged(
    outcome: dict[str, Any] | None, before: set[tuple[str, str, str]],
    after: set[tuple[str, str, str]], leaks: list[Leak],
) -> None:
    """Each purge count is the number of values the erase cleared, not of rows it matched."""
    cleared = Counter(name for name, _row, _db in before - after)
    purged = (outcome or {}).get("purged") or {}
    if not purged:
        leaks.append(("reply", "purged", "-", "the erase reported no purge counts"))
    registered = {f"{entry.table}.{entry.column}" for entry in CONTENT_COLUMNS}
    for name in sorted(set(purged) | (set(cleared) & registered)):
        count = int(purged.get(name) or 0)
        if count != cleared[name]:
            leaks.append((
                "reply", f"purged:{name}", "-", f"reported {count}, cleared {cleared[name]}",
            ))


async def _check_repeat_erase(
    harness: RuntimeHarness, ids: WriteIds, leaks: list[Leak]
) -> None:
    """Erasing the erased memory again finds nothing, so the reply must not claim it did."""
    try:
        reply = await DeleteMemoryTool().endpoint(
            node_uuid=ids.episode_a, namespace=harness.namespace
        )
    except McpToolRefusal as refusal:
        reply = str(refusal)
    if "Nothing was left to erase." not in reply:
        leaks.append(("repeat_erase", "reply_text", "-", reply))


def _check_reply_text(
    harness: RuntimeHarness, reply: str, outcome: dict[str, Any],
    removed: tuple[int, int], leaks: list[Leak],
) -> None:
    """What the user reads: the measured counts, or the incomplete notice and its reason."""
    if harness.record_queries:
        # The incomplete form of the reply carries no counts.
        wanted = ["but the erasure is INCOMPLETE", "Saved search queries"]
    else:
        purged = sum(int(value) for value in (outcome.get("purged") or {}).values())
        wanted = [
            f"{purged} stored record(s) of its content.",
            f"{removed[0]} entit(ies) and {removed[1]} fact(s) removed; "
            "1 shared item(s) hidden pending re-derivation; 1 merge(s) made non-reversible.",
        ]
    for text in wanted:
        if text not in reply:
            leaks.append(("reply", "reply_text", "-", f"{text!r} is not in {reply!r}"))


def _check_reply(
    harness: RuntimeHarness, reply: str, outcome: dict[str, Any] | None,
    before: list[Any], after: list[Any], ids: WriteIds, leaks: list[Leak],
) -> None:
    """The delete reply and the graph diff match the A-only targets while B survives."""
    if outcome is None:
        leaks.append(("reply", "outcome", "-", "the erase coordinator returned no outcome"))
        return
    reason, gaps = ("erased", [])
    if harness.record_queries:
        reason, gaps = ("erased_incomplete", ["saved_queries_unchecked"])
    found = (outcome.get("reason"), outcome.get("incomplete_reasons") or [])
    if found != (reason, gaps):
        leaks.append(("reply", "reason", "-", f"outcome {found!r} != {(reason, gaps)!r}"))
    derived = outcome.get("derived") or {}
    # The reply exposes counts, not ids, so the expected ids come from the before snapshot.
    expected_entities = _named_uuids(before, A_ONLY_ENTITIES)
    views = _view_uuids(before)
    removed_entities = (_node_uuids(before, "Entity") - _node_uuids(after, "Entity")) - views
    if removed_entities != expected_entities:
        leaks.append((
            "reply", "entities_deleted", "-",
            f"removed {sorted(removed_entities)} != A-only entities {sorted(expected_entities)}",
        ))
    ent = int(derived.get("entities_deleted") or 0)
    if ent != len(removed_entities):
        leaks.append((
            "reply", "entities_deleted", "-",
            f"outcome count {ent!r} != removed {len(removed_entities)}: {sorted(removed_entities)}",
        ))
    removed_edges = _rel_uuids(before, "RELATES_TO") - _rel_uuids(after, "RELATES_TO")
    expected_edges = _expected_edges(before, expected_entities)
    if removed_edges != expected_edges:
        leaks.append((
            "reply", "edges_deleted", "-",
            f"removed {sorted(removed_edges)} != expected A facts {sorted(expected_edges)}",
        ))
    edges = int(derived.get("edges_deleted") or 0)
    if edges != len(removed_edges):
        leaks.append((
            "reply", "edges_deleted", "-",
            f"outcome count {edges!r} != removed {len(removed_edges)}: {sorted(removed_edges)}",
        ))
    if int(derived.get("entities_flagged") or 0) != 1:
        leaks.append((
            "reply", "entities_flagged", "-",
            f"outcome flagged {derived.get('entities_flagged')!r}, expected 1 (the shared Harbor Relay)",
        ))
    removed_episodic = _node_uuids(before, "Episodic") - _node_uuids(after, "Episodic")
    allowed = _allowed_episodic(before, ids)
    unexpected = sorted(removed_episodic - allowed)
    if unexpected:
        leaks.append((
            "reply", "graph_diff:episodic_targets", "-", f"removed not a target: {unexpected}",
        ))
    after_nodes = _node_uuids(after)
    for label, uuid in (("episode_a", ids.episode_a), ("twin_a", ids.twin_a)):
        if uuid in after_nodes:
            leaks.append(("reply", f"graph_diff:{label}", "-", f"{label} {uuid} is still present"))
    if _turn_present(after, ids.turn_a):
        leaks.append(("reply", "graph_diff:turn_a", "-", f"turn_a {ids.turn_a} is still present"))
    for label, uuid in (("episode_b", ids.episode_b), ("twin_b", ids.twin_b)):
        if uuid not in after_nodes:
            leaks.append(("reply", f"graph_diff:{label}", "-", f"{label} {uuid} was removed"))
    if not _turn_present(after, ids.turn_b):
        leaks.append(("reply", "graph_diff:turn_b", "-", f"turn_b {ids.turn_b} was removed"))
    _check_reply_text(
        harness, reply, outcome, (len(removed_entities), len(removed_edges)), leaks
    )


def _check_model_requests(
    script: Any, baseline: dict[str, Any], leaks: list[Leak]
) -> None:
    for rule in [*script.rules, *script.defaults]:
        start = baseline["calls"].get(id(rule), 0)
        for call in rule.calls[start:]:
            _flag_prompt(f"rule:{rule.name}", call.prompt, leaks)
    for entry in script.log[baseline["log"]:]:
        head = str(entry.get("prompt_head") or "")
        for canary in A_CANARIES:
            if canary in head:
                leaks.append(("model_request", f"log:{entry.get('rule')}", canary, _around(head, canary)))
        if A_TEXT in head:
            leaks.append(("model_request", f"log:{entry.get('rule')}", "-", _around(head, A_TEXT)))


def _flag_prompt(reader: str, prompt: str, leaks: list[Leak]) -> None:
    found = False
    for canary in A_CANARIES:
        if canary in prompt:
            found = True
            leaks.append(("model_request", reader, canary, _around(prompt, canary)))
    if A_TEXT in prompt and not found:
        leaks.append(("model_request", reader, "-", _around(prompt, A_TEXT)))


def _rederive_reply(call: Any) -> str:
    prompt = call.prompt
    if A_TEXT in prompt or any(canary in prompt for canary in A_CANARIES):
        return "UNSUPPORTED"
    if B_TEXT in prompt or CANARY_B in prompt:
        return f"SUPPORTED: {B_FACT}"
    return "UNSUPPORTED"


async def _view_replies(
    harness: RuntimeHarness, ids: WriteIds, view: str, stage: str, leaks: list[Leak]
) -> tuple[str, str]:
    """The item and history_view replies of one current View; a raise is a finding."""
    items = ""
    try:
        items = await GetScalarViewItemsTool().endpoint(
            view_uuid=view, offset=0, limit=50, namespace=harness.namespace
        )
    except Exception as exc:
        leaks.append((stage, f"view:{view}", "-", f"scalar_view_items raised {type(exc).__name__}"))
    history = ""
    try:
        history = await RecallTimelineTool().endpoint(
            query=QUERY, history_view=view, limit=50, detail="full", facts=True,
            history_limit=50, namespace=harness.namespace, subject=ids.subject_uuid,
        )
    except Exception as exc:
        leaks.append((stage, f"view:{view}", "-", f"recall_timeline raised {type(exc).__name__}"))
    return items, history


def _view_values(reply: str) -> set[str]:
    """The item VALUE fields of a get_scalar_view_items reply."""
    try:
        payload = json.loads(reply)
    except (TypeError, ValueError):
        return set()
    if not isinstance(payload, dict):
        return set()
    return {
        str(item["value"]).strip()
        for item in payload.get("items") or []
        if isinstance(item, dict) and item.get("value") is not None
    }


def _history_values(reply: str) -> set[str]:
    """The structured entry values of a recall_timeline history_view reply."""
    try:
        payload = json.loads(reply)
    except (TypeError, ValueError):
        return set()
    if not isinstance(payload, dict):
        return set()
    return {
        str(entry["value"]).strip()
        for history in payload.get("histories") or []
        if isinstance(history, dict)
        for entry in history.get("entries") or []
        if isinstance(entry, dict) and entry.get("value") is not None
    }


async def _check_views(
    harness: RuntimeHarness, ids: WriteIds, stage: str, leaks: list[Leak], *, require_wake: bool
) -> None:
    """Read each current View's VALUE fields; B's raw message must not satisfy the wake check."""
    wake_values: set[str] = set()
    for row in scalar_state_views(harness.ctx, ids.subject_uuid):
        view = row["view"]
        items, history = await _view_replies(harness, ids, view, stage, leaks)
        for reader, reply in ((f"view_items:{view}", items), (f"view_timeline:{view}", history)):
            lower = reply.lower()
            for canary in A_CANARIES:
                if canary in lower:
                    leaks.append((stage, reader, canary, _around(lower, canary)))
        values = _view_values(items)
        if not values:
            # An items reply that gives no VALUE field cannot show the View's value: fall back to
            # the structured entry value of recall_timeline's history_view reply instead.
            values = _history_values(history)
        if A_WAKE in values:
            leaks.append((
                stage, f"view:{view}", A_WAKE,
                f"View VALUE field is still A_WAKE: {sorted(values)}",
            ))
        if row["attribute"] == WAKE_ATTRIBUTE:
            wake_values |= values
    if require_wake and B_WAKE not in wake_values:
        leaks.append((
            "after_passes", "scalar_view:wake_value", B_WAKE,
            f"no View VALUE field holds B_WAKE: {sorted(wake_values)}",
        ))


def _current_ids(harness: RuntimeHarness, ids: WriteIds) -> WriteIds:
    """``ids`` plus the Views that are current now: a repair can replace a View under a new id."""
    current = [str(row["view"]) for row in scalar_state_views(harness.ctx, ids.subject_uuid)]
    return replace(ids, view_uuids=tuple(dict.fromkeys([*ids.view_uuids, *current])))


async def _check_b_survival(
    harness: RuntimeHarness, ids: WriteIds, applicable: set[str],
    replies: dict[str, str], leaks: list[Leak],
) -> None:
    without_b = WITHOUT_B | WITHOUT_B_BY_CONFLICT[harness.holder_conflict]
    for key in sorted(applicable):
        found = CANARY_B in replies.get(key, "").lower()
        if not found and key not in without_b:
            leaks.append(("after_passes", key, CANARY_B, "B canary missing after repair passes"))
        if found and key in without_b:
            leaks.append(("after_passes", key, CANARY_B, "returns B; remove it from WITHOUT_B"))
    profile_text = (
        replies.get("mcp:get_entity_profile", "") + replies.get("rest:entity_profile", "")
    )
    if "unknown subject" in profile_text:
        leaks.append((
            "after_passes", "entity_profile:holder", "-",
            "holder profile still unknown after repair passes",
        ))
    try:
        holder_profile = await GetEntityProfileTool().endpoint(
            subject=ids.holder_uuid, changes="all", namespace=harness.namespace
        )
    except McpToolRefusal as exc:
        holder_profile = str(exc)
    if CANARY_B not in holder_profile.lower():
        leaks.append((
            "after_passes", "entity_profile:holder", CANARY_B,
            "holder profile reply has no CANARY_B after repair passes",
        ))
    rows = scalar_state_views(harness.ctx, ids.subject_uuid)
    wake = [row for row in rows if row["attribute"] == WAKE_ATTRIBUTE]
    if not wake or str(wake[0]["value"]) != B_WAKE:
        leaks.append((
            "after_passes", "scalar_view:wake", B_WAKE,
            f"current wake view not B_WAKE: {wake}",
        ))
    await _check_views(harness, ids, "after_passes", leaks, require_wake=True)


async def run_erase_test(
    harness: RuntimeHarness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    expected: dict[str, set[str]], not_applicable: dict[str, str],
) -> list[Leak]:
    leaks: list[Leak] = []
    repo = harness.ctx.built.neo4j
    ids = await write_all(harness)
    await flag_holder(harness, ids)
    # Scanned before any read: a recall rehydrates a compressed node, replacing its text.
    written_hits: list[Leak] = []
    _scan("before", repo, tmp_path, written_hits)
    # Read before erasing, so anything a read stores about A is there for the scan. A's canaries
    # belong there before the erase, so only the observed sets are kept, and compared below.
    before_observed, _before_replies = await _run_readers(harness, ids, "before", [])
    _check_before(before_observed, expected, not_applicable, leaks)
    # Positive control for the scan itself: every canary is in the graph, the sidecars hold one.
    before_hits: list[Leak] = []
    before = _scan("before", repo, tmp_path, before_hits)
    graph_hits = {
        canary for _stage, reader, canary, _context in written_hits
        if not reader.startswith("sqlite:")
    }
    for canary in sorted(set(A_CANARIES) - graph_hits):
        leaks.append(("before", "scan:graph", canary, "graph scan found no hit for this canary"))
    if harness.holder_conflict:  # reads do not rehydrate here: all text must still be stored
        stored = {canary for _s, reader, canary, _c in before_hits if not reader.startswith("sqlite:")}
        for canary in sorted(set(A_CANARIES) - stored):
            leaks.append(("before", "scan:graph", canary, "not in the graph at erase time"))
    wake_hits: list[Leak] = []
    _scan_wake_value("before", before, tmp_path, wake_hits)
    if not any(reader.endswith(".view_name") for _s, reader, _c, _x in wake_hits):
        leaks.append(("before", "scan:graph", A_WAKE, "no View holds A's typed value"))
    audited = {
        reader.split(":", 2)[2] for _s, reader, _c, _x in before_hits
        if reader.startswith("sqlite:")
    }
    if _AUDIT_COLUMNS - audited:
        leaks.append((
            "before", "scan:sqlite", "-",
            f"missing {sorted(_AUDIT_COLUMNS - audited)}, found {sorted(audited)}",
        ))

    baseline = {
        "calls": {id(rule): len(rule.calls) for rule in [*harness.script.rules, *harness.script.defaults]},
        "log": len(harness.script.log),
    }
    original = ErasureCoordinator.erase_memory
    state: dict[str, Any] = {"depth": 0, "outcome": None}

    def wrapped(self: Any, *args: Any, **kwargs: Any) -> Any:
        outermost = state["depth"] == 0
        state["depth"] += 1
        try:
            result = original(self, *args, **kwargs)
        finally:
            state["depth"] -= 1
        if outermost:
            state["outcome"] = result
        return result

    monkeypatch.setattr(ErasureCoordinator, "erase_memory", wrapped)
    cells_before = _filled_cells(tmp_path)
    reply = ""
    try:
        reply = await DeleteMemoryTool().endpoint(
            node_uuid=ids.episode_a, namespace=harness.namespace
        )
    except McpToolRefusal as refusal:
        reply = str(refusal)
    outcome = state["outcome"]
    _check_purged(outcome, cells_before, _filled_cells(tmp_path), leaks)

    after = _scan("scan", repo, tmp_path, leaks)
    _scan_wake_value("scan", after, tmp_path, leaks)
    _check_reply(harness, reply, outcome, before, after, ids, leaks)
    _check_model_requests(harness.script, baseline, leaks)

    await _run_readers(harness, _current_ids(harness, ids), "after", leaks)
    await _check_views(harness, ids, "after", leaks, require_wake=False)

    rederive = Rule("erasure-rederive", _REDERIVE_MARKER, _rederive_reply)
    harness.script.rules.insert(0, rederive)
    counts = await run_derived_rederive(
        harness.ctx.built.graph_adapter, harness.ctx.built.llm, limit=100,
        embedder=harness.ctx.built.graphiti_client,
    )
    if any(counts.get(key) for key in ("errors", "failed", "stopped", "embed_failed")):
        leaks.append(("after_passes", "rederive", "-", str(counts)))
    # The pass must really have run: counts alone prove nothing without the model call.
    if not rederive.calls:
        leaks.append((
            "after_passes", "rederive", "-", "the erasure-rederive rule was never called",
        ))
    repaired = int(counts.get("rewritten") or 0) + int(counts.get("deleted") or 0)
    if not repaired:
        leaks.append((
            "after_passes", "rederive", "-", f"counts show no repaired item: {counts}",
        ))
    await asyncio.to_thread(run_view_erase_cleanup, repo, apply=True)
    _check_model_requests(harness.script, baseline, leaks)

    _observed, replies = await _run_readers(
        harness, _current_ids(harness, ids), "after_passes", leaks
    )
    repaired_records = _scan("scan_after_passes", repo, tmp_path, leaks)
    _scan_wake_value("scan_after_passes", repaired_records, tmp_path, leaks)
    await _check_b_survival(harness, ids, set(expected), replies, leaks)
    if not harness.record_queries:  # with saved queries, a repeat is reported incomplete
        await _check_repeat_erase(harness, ids, leaks)
    return leaks
