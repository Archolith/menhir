"""Online tests for the erasure-blank-views cleanup on both engines (#901).

Seeds Views through the repository and then sets the retire stamps directly to imitate what an
erase did before #901 (an erase today blanks the View already). Reuses the fixtures and helpers
of ``tests.test_erase_blanks_view_text_online``.
"""

# ruff: noqa: F811

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from menhir.core.bootstrap import _clear_old_repair_receipts
from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.view_erase_blank import (
    SCALAR_VIEW_KINDS,
    blank_view_text,
    blanked_property_names,
)
from menhir.services.view_erase_cleanup import run_view_erase_cleanup
from tests.test_erase_blanks_view_text_online import (  # noqa: F401 - fixtures
    _VALID_1,
    _VALID_2,
    ALL_KINDS,
    _all_props,
    _assert_no_sentinel,
    _epoch,
    _node_props,
    _seed_version,
    case,
    engine,
    store,
    views,
)

pytestmark = pytest.mark.online

_VALID_3 = "2020-01-03T00:00:00+00:00"
_ERASED_REASON = "contributing_evidence_erased"


def _retire_erased(
    case: SimpleNamespace, view_uuid: str, reason: str = _ERASED_REASON
) -> None:
    case.store.execute(
        "MATCH (v:Entity {uuid: $u}) "
        "SET v.retired = true, v.retired_reason = $r, "
        "v.view_current = false, v.qs_current = false",
        params={"u": view_uuid, "r": reason},
    )


def _retire_other(case: SimpleNamespace, view_uuid: str, reason: str | None) -> None:
    case.store.execute(
        "MATCH (v:Entity {uuid: $u}) "
        "SET v.retired = true, v.view_current = false, v.qs_current = false",
        params={"u": view_uuid},
    )
    if reason is None:
        case.store.execute(
            "MATCH (v:Entity {uuid: $u}) REMOVE v.retired_reason",
            params={"u": view_uuid},
        )
    else:
        case.store.execute(
            "MATCH (v:Entity {uuid: $u}) SET v.retired_reason = $r",
            params={"u": view_uuid, "r": reason},
        )


def _snapshot(case: SimpleNamespace) -> list[str]:
    return sorted(
        repr(sorted(dict(props).items())) for props in _all_props(case)
    )


def _record_counter(
    case: SimpleNamespace, sentinel: str, valid_at: str, value: float, name: str = ""
) -> dict[str, Any]:
    suffix = f" {name}" if name else ""
    return case.views.record_counter(
        subject=f"{sentinel} subject{suffix}",
        counter=f"{sentinel} counter{suffix}",
        value=value,
        valid_at=valid_at,
        namespace=case.view_ns,
        read_epoch=_epoch(case, case.view_ns),
    )


def _assert_blank(case: SimpleNamespace, view_uuid: str, kind_name: str, key: str) -> None:
    props = _node_props(case, view_uuid) or {}
    assert props.get("is_view") is True
    assert props.get("view_kind") == kind_name
    assert props.get("view_current") is False
    assert props.get("qs_current") is False
    for field in ("name", "summary", "content"):
        assert props.get(field) == "", (field, props.get(field))
    assert set(props) <= set(blanked_property_names()), set(props) - set(blanked_property_names())
    if kind_name in SCALAR_VIEW_KINDS:
        assert props.get("view_key") == key
    else:
        assert props.get("view_key") is None


def _create_non_view(case: SimpleNamespace, node_uuid: str, sentinel: str) -> None:
    case.store.execute(
        "CREATE (:Entity {uuid: $u, name: $n, content: $c, is_view: false, "
        "group_id: $ns, namespace: $ns})",
        params={"u": node_uuid, "n": sentinel, "c": sentinel, "ns": case.view_ns},
    )


def _link_supersedes(case: SimpleNamespace, newer_uuid: str, older_uuid: str) -> None:
    case.store.execute(
        "MATCH (a:Entity {uuid: $a}), (b:Entity {uuid: $b}) "
        "MERGE (a)-[:SUPERSEDES]->(b)",
        params={"a": newer_uuid, "b": older_uuid},
    )


def _create_receipt(
    case: SimpleNamespace,
    *,
    repair_key: str,
    view_kind: str | None,
    status: str,
    view_key: str = "",
    predicate: str = "",
    domain: str = "",
    last_error: str = "",
    claimed: tuple[str, str, str] | None = None,
) -> None:
    fields = (
        "repair_key: $k, status: $s, view_key: $key, predicate: $p, "
        "domain: $d, last_error: $e, attempt_count: 3"
    )
    params: dict[str, Any] = {
        "k": repair_key,
        "s": status,
        "key": view_key,
        "p": predicate,
        "d": domain,
        "e": last_error,
    }
    if view_kind is not None:
        fields += ", view_kind: $vk"
        params["vk"] = view_kind
    if claimed is not None:
        fields += ", claimed_view_key: $ck, claimed_predicate: $cp, claimed_domain: $cd"
        params["ck"], params["cp"], params["cd"] = claimed
    case.store.execute(
        f"CREATE (r:ViewProjectionRepair {{{fields}}})",
        params=params,
    )


def _receipt_props(case: SimpleNamespace, repair_key: str) -> dict[str, Any] | None:
    rows = case.store.execute(
        "MATCH (r:ViewProjectionRepair {repair_key: $k}) RETURN properties(r) AS p",
        params={"k": repair_key},
    )
    return dict(rows[0]["p"]) if rows else None


@pytest.mark.parametrize("kind_name", ALL_KINDS, ids=[f"kind-{name}" for name in ALL_KINDS])
def test_every_kind_is_previewed_untouched_then_blanked(
    case: SimpleNamespace, kind_name: str
) -> None:
    view = _seed_version(case, kind_name, sentinel=case.sentinel, version=1)
    _retire_erased(case, view["uuid"])

    before = _snapshot(case)
    preview = run_view_erase_cleanup(case.store, apply=False, page_size=2)
    assert preview.applied is False and preview.ok is True
    assert preview.views == 1
    assert preview.view_uuids == (view["uuid"],)
    assert preview.by_view_kind == {kind_name: 1}
    assert preview.older_versions == 0
    assert preview.receipts == 0
    assert _snapshot(case) == before

    applied = run_view_erase_cleanup(case.store, apply=True, page_size=2)
    assert applied.applied is True and applied.ok is True
    assert applied.views == 1
    assert applied.blanked == {"views": 1, "receipts": 0}
    assert applied.skipped == 0
    assert applied.remaining == {"views": 0, "receipts": 0}
    _assert_no_sentinel(case, case.sentinel)
    _assert_blank(case, view["uuid"], kind_name, view["view_key"])
    props = _node_props(case, view["uuid"]) or {}
    assert props.get("retired") is True
    assert props.get("retired_reason") == _ERASED_REASON

    again = run_view_erase_cleanup(case.store, apply=True, page_size=2)
    assert again.views == 0 and again.receipts == 0
    assert again.remaining == {"views": 0, "receipts": 0}
    assert again.ok is True


@pytest.mark.parametrize("head_blank", [False, True], ids=["head-text", "head-blank"])
def test_chain_from_erased_head_blanks_every_older_version(
    case: SimpleNamespace, head_blank: bool
) -> None:
    v1 = _record_counter(case, case.sentinel, _VALID_1, 1.0)
    v2 = _record_counter(case, case.sentinel, _VALID_2, 2.0)
    head = _record_counter(case, case.sentinel, _VALID_3, 3.0)
    _retire_erased(case, head["uuid"])
    if head_blank:
        case.store.execute(
            f"MATCH (v:Entity {{uuid: $u}}) {blank_view_text('v')}",
            params={"u": head["uuid"]},
        )

    report = run_view_erase_cleanup(case.store, apply=True, page_size=2)

    expected_views = 2 if head_blank else 3
    assert report.views == expected_views
    assert report.older_versions == 2
    assert report.blanked["views"] == expected_views
    assert report.remaining == {"views": 0, "receipts": 0}
    assert report.ok is True
    _assert_no_sentinel(case, case.sentinel)
    for view in (v1, v2, head):
        _assert_blank(case, view["uuid"], "counter", view["view_key"])
    for older in (v1, v2):
        props = _node_props(case, older["uuid"]) or {}
        assert props.get("retired_reason") is None
        assert props.get("retired") is not True
    head_props = _node_props(case, head["uuid"]) or {}
    assert head_props.get("retired") is True
    assert head_props.get("retired_reason") == _ERASED_REASON


@pytest.mark.parametrize(
    "markers",
    [
        {"is_view": False, "is_quantstate": True, "view_kind": None},
        {"is_view": None, "is_quantstate": None, "view_kind": "counter"},
    ],
    ids=["quantstate-only", "kind-only"],
)
def test_older_view_markers_are_found_like_the_erases_find_them(
    case: SimpleNamespace, markers: dict[str, Any]
) -> None:
    older = _record_counter(case, case.sentinel, _VALID_1, 1.0)
    head = _record_counter(case, case.sentinel, _VALID_2, 2.0)
    _retire_erased(case, head["uuid"])
    for name, value in markers.items():
        change = f"REMOVE v.{name}" if value is None else f"SET v.{name} = $value"
        case.store.execute(
            f"MATCH (v:Entity) WHERE v.uuid IN $uuids {change}",
            params={"uuids": [older["uuid"], head["uuid"]], "value": value},
        )

    report = run_view_erase_cleanup(case.store, apply=True, page_size=2)

    assert report.views == 2
    assert report.blanked["views"] == 2
    assert report.ok is True
    _assert_no_sentinel(case, case.sentinel)


def test_views_retired_for_another_reason_or_no_reason_keep_their_text(
    case: SimpleNamespace,
) -> None:
    other = _record_counter(case, case.sentinel, _VALID_1, 1.0, name="other")
    no_reason = _record_counter(case, case.sentinel, _VALID_1, 2.0, name="none")
    _retire_other(case, other["uuid"], "operator_retired")
    _retire_other(case, no_reason["uuid"], None)

    before = _snapshot(case)
    preview = run_view_erase_cleanup(case.store, apply=False, page_size=2)
    assert preview.views == 0 and preview.receipts == 0
    applied = run_view_erase_cleanup(case.store, apply=True, page_size=2)
    assert applied.views == 0 and applied.blanked == {"views": 0, "receipts": 0}
    assert applied.ok is True
    assert _snapshot(case) == before


def test_current_view_keeps_text_when_its_older_version_is_erased(
    case: SimpleNamespace,
) -> None:
    older = _seed_version(case, "counter", sentinel=case.sentinel, version=1)
    current = _seed_version(case, "counter", sentinel=case.sentinel, version=2)
    _retire_erased(case, older["uuid"])
    before_current = _node_props(case, current["uuid"]) or {}

    report = run_view_erase_cleanup(case.store, apply=True, page_size=2)

    assert report.views == 1
    assert report.view_uuids == (older["uuid"],)
    assert report.older_versions == 0
    _assert_blank(case, older["uuid"], "counter", older["view_key"])
    after_current = _node_props(case, current["uuid"]) or {}
    assert after_current.get("view_current") is True
    assert after_current == before_current
    assert case.sentinel in str(after_current.get("name"))


def test_non_view_in_the_middle_stops_the_walk(case: SimpleNamespace) -> None:
    head = _record_counter(case, case.sentinel, _VALID_1, 1.0, name="head")
    hidden = _record_counter(case, case.sentinel, _VALID_1, 2.0, name="hidden")
    middle_uuid = f"{case.base}-middle"
    _create_non_view(case, middle_uuid, case.sentinel)
    _link_supersedes(case, head["uuid"], middle_uuid)
    _link_supersedes(case, middle_uuid, hidden["uuid"])
    case.store.execute(
        "MATCH (v:Entity {uuid: $u}) SET v.view_current = false, v.qs_current = false",
        params={"u": hidden["uuid"]},
    )
    _retire_erased(case, head["uuid"])

    report = run_view_erase_cleanup(case.store, apply=True, page_size=2)

    assert report.views == 1
    assert report.view_uuids == (head["uuid"],)
    _assert_blank(case, head["uuid"], "counter", head["view_key"])
    hidden_props = _node_props(case, hidden["uuid"]) or {}
    assert hidden_props.get("view_current") is False
    assert case.sentinel in str(hidden_props.get("name"))
    middle_props = _node_props(case, middle_uuid) or {}
    assert middle_props.get("content") == case.sentinel


def test_view_made_current_between_listing_and_write_is_not_changed(
    case: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    view = _record_counter(case, case.sentinel, _VALID_1, 1.0)
    _retire_erased(case, view["uuid"])
    original = case.store.execute
    fired = [False]

    def wrapped(query: str, params: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        if not fired[0] and "view_erase_cleanup:blank_views" in query:
            fired[0] = True
            original(
                "MATCH (v:Entity {uuid: $u}) "
                "SET v.view_current = true, v.qs_current = true",
                params={"u": view["uuid"]},
            )
        return original(query, params, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(case.store, "execute", wrapped)
        report = run_view_erase_cleanup(case.store, apply=True, page_size=2)

    assert fired[0]
    assert report.views == 1
    assert report.blanked == {"views": 0, "receipts": 0}
    assert report.skipped == 1
    assert report.remaining == {"views": 0, "receipts": 0}
    assert report.ok is True
    props = _node_props(case, view["uuid"]) or {}
    assert props.get("view_current") is True
    assert props.get("qs_current") is True
    assert case.sentinel in str(props.get("name"))


def test_head_losing_retired_reason_leaves_older_version_unchanged(
    case: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    older = _seed_version(case, "counter", sentinel=case.sentinel, version=1)
    head = _seed_version(case, "counter", sentinel=case.sentinel, version=2)
    _retire_erased(case, head["uuid"])
    before_older = _node_props(case, older["uuid"]) or {}
    original = case.store.execute
    fired = [False]

    def wrapped(query: str, params: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        if not fired[0] and "view_erase_cleanup:blank_views" in query:
            fired[0] = True
            original(
                "MATCH (v:Entity {uuid: $u}) REMOVE v.retired_reason",
                params={"u": head["uuid"]},
            )
        return original(query, params, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(case.store, "execute", wrapped)
        report = run_view_erase_cleanup(case.store, apply=True, page_size=2)

    assert fired[0]
    assert report.views == 2
    assert report.blanked == {"views": 0, "receipts": 0}
    assert report.skipped == 2
    assert report.remaining == {"views": 0, "receipts": 0}
    assert report.ok is True
    after_older = _node_props(case, older["uuid"]) or {}
    assert after_older == before_older
    assert case.sentinel in str(after_older.get("name"))


def test_receipts_clear_name_fields_by_kind_and_keep_claimed_error(
    case: SimpleNamespace,
) -> None:
    pending_key = f"{case.base}-pending"
    scalar_key = f"{case.base}-scalar"
    claimed_key = f"{case.base}-claimed"
    scalar_claimed_key = f"{case.base}-scalar-claimed"
    last_error_key = f"{case.base}-last-error"
    clean_key = f"{case.base}-clean"
    missing_kind_key = f"{case.base}-missing-kind"
    _create_receipt(
        case,
        repair_key=pending_key,
        view_kind="counter",
        status="pending",
        view_key=f"{case.sentinel}-key",
        predicate=f"{case.sentinel}-predicate",
        domain=f"{case.sentinel}-domain",
        last_error=f"{case.sentinel}-error",
    )
    _create_receipt(
        case,
        repair_key=scalar_key,
        view_kind="scalar_state",
        status="failed",
        view_key="scalar-key-kept",
        predicate="scalar-predicate-kept",
        domain="scalar-domain-kept",
        last_error=f"{case.sentinel}-scalar-error",
    )
    _create_receipt(
        case,
        repair_key=claimed_key,
        view_kind="timeline",
        status="claimed",
        view_key=f"{case.sentinel}-claimed-key",
        predicate=f"{case.sentinel}-claimed-predicate",
        domain=f"{case.sentinel}-claimed-domain",
        last_error="claimed-error-kept",
    )
    _create_receipt(
        case,
        repair_key=scalar_claimed_key,
        view_kind="scalar_history",
        status="claimed",
        view_key="scalar-claimed-key-kept",
        predicate="",
        domain="",
        last_error="scalar-claimed-error-kept",
    )
    _create_receipt(
        case,
        repair_key=last_error_key,
        view_kind="scalar_state",
        status="pending",
        view_key="",
        predicate="",
        domain="",
        last_error=f"{case.sentinel}-only-error",
    )
    _create_receipt(
        case,
        repair_key=clean_key,
        view_kind="counter",
        status="failed",
        view_key="",
        predicate="",
        domain="",
        last_error="",
    )
    _create_receipt(
        case,
        repair_key=missing_kind_key,
        view_kind=None,
        status="pending",
        view_key=f"{case.sentinel}-missing-key",
        predicate="",
        domain="",
        last_error="",
    )

    before = _snapshot(case)
    preview = run_view_erase_cleanup(case.store, apply=False, page_size=2)
    assert preview.receipts == 5
    assert preview.views == 0
    assert _snapshot(case) == before

    applied = run_view_erase_cleanup(case.store, apply=True, page_size=2)
    assert applied.receipts == 5
    assert applied.blanked == {"views": 0, "receipts": 5}
    assert applied.skipped == 0
    assert applied.remaining == {"views": 0, "receipts": 0}
    assert applied.ok is True

    pending = _receipt_props(case, pending_key) or {}
    for field in ("view_key", "predicate", "domain", "last_error"):
        assert pending.get(field) is None
    assert pending.get("status") == "pending"
    assert pending.get("view_kind") == "counter"
    assert pending.get("attempt_count") == 3

    scalar = _receipt_props(case, scalar_key) or {}
    assert scalar.get("view_key") == "scalar-key-kept"
    assert scalar.get("predicate") == "scalar-predicate-kept"
    assert scalar.get("domain") == "scalar-domain-kept"
    assert scalar.get("last_error") is None
    assert scalar.get("status") == "failed"

    claimed = _receipt_props(case, claimed_key) or {}
    for field in ("view_key", "predicate", "domain"):
        assert claimed.get(field) is None
    assert claimed.get("last_error") == "claimed-error-kept"
    assert claimed.get("status") == "claimed"

    scalar_claimed = _receipt_props(case, scalar_claimed_key) or {}
    assert scalar_claimed.get("view_key") == "scalar-claimed-key-kept"
    assert scalar_claimed.get("predicate") == ""
    assert scalar_claimed.get("domain") == ""
    assert scalar_claimed.get("last_error") == "scalar-claimed-error-kept"
    assert scalar_claimed.get("status") == "claimed"

    last_error = _receipt_props(case, last_error_key) or {}
    assert last_error.get("view_key") == ""
    assert last_error.get("predicate") == ""
    assert last_error.get("domain") == ""
    assert last_error.get("last_error") is None
    assert last_error.get("status") == "pending"

    clean = _receipt_props(case, clean_key) or {}
    assert clean.get("status") == "failed"
    assert clean.get("last_error") == ""

    missing = _receipt_props(case, missing_kind_key) or {}
    assert missing.get("view_key") is None
    assert missing.get("status") == "pending"
    _assert_no_sentinel(case, case.sentinel)


def test_receipts_clear_the_copies_a_claim_made(case: SimpleNamespace) -> None:
    """A claim copies the name fields; the copies outlive the claim and must go too."""
    copies = (f"{case.sentinel}-ck", f"{case.sentinel}-cp", f"{case.sentinel}-cd")
    kept = ("scalar-ck-kept", "scalar-cp-kept", "scalar-cd-kept")
    names = ("claimed_view_key", "claimed_predicate", "claimed_domain")
    only_one = [f"{case.base}-only-{name}" for name in names]
    for index, repair_key in enumerate(only_one):
        _create_receipt(
            case,
            repair_key=repair_key,
            view_kind="timeline",
            status="terminal_not_rebuildable",
            claimed=tuple(c if i == index else "" for i, c in enumerate(copies)),
        )
    held_key = f"{case.base}-held"
    _create_receipt(
        case, repair_key=held_key, view_kind="counter", status="claimed", claimed=copies
    )
    scalar_key = f"{case.base}-scalar"
    _create_receipt(
        case, repair_key=scalar_key, view_kind="scalar_state", status="claimed", claimed=kept
    )

    preview = run_view_erase_cleanup(case.store, apply=False, page_size=2)
    assert preview.receipts == 4

    applied = run_view_erase_cleanup(case.store, apply=True, page_size=2)
    assert applied.blanked == {"views": 0, "receipts": 4}
    assert applied.remaining == {"views": 0, "receipts": 0}
    assert applied.ok is True

    for repair_key in (*only_one, held_key):
        props = _receipt_props(case, repair_key) or {}
        assert [props.get(name) for name in names] == [None, None, None]
    scalar = _receipt_props(case, scalar_key) or {}
    assert tuple(scalar.get(name) for name in names) == kept
    _assert_no_sentinel(case, case.sentinel)


def test_a_start_clears_old_receipts_through_the_real_backend(case: SimpleNamespace) -> None:
    names = (f"{case.sentinel}-key", f"{case.sentinel}-predicate", f"{case.sentinel}-domain")
    named, error_only = f"{case.base}-named", f"{case.base}-error-only"
    _create_receipt(
        case, repair_key=named, view_kind="timeline", status="terminal_not_rebuildable",
        view_key=names[0], predicate=names[1], domain=names[2], last_error="fixed", claimed=names,
    )
    _create_receipt(
        case, repair_key=error_only, view_kind="timeline", status="terminal_not_rebuildable",
        last_error="fixed",
    )

    _clear_old_repair_receipts(build_graph_backend(case.store))

    cleared = _receipt_props(case, named) or {}
    for field in ("view_key", "predicate", "domain", "last_error"):
        assert cleared.get(field) is None
        assert field == "last_error" or cleared.get(f"claimed_{field}") is None
    assert cleared.get("status") == "terminal_not_rebuildable"
    assert (_receipt_props(case, error_only) or {}).get("last_error") == "fixed"
    _assert_no_sentinel(case, case.sentinel)


def _pending_receipt_for_named_view(case: SimpleNamespace) -> tuple[Any, str, str]:
    """An unretired View that still holds a name, and an old receipt for it."""
    repairs = build_graph_backend(case.store).view_projection_repairs()
    view_uuid, repair_key, operation_id = (f"{case.base}-{n}" for n in ("view", "receipt", "op"))
    name = f"{case.sentinel}-name"
    case.store.execute(
        "CREATE (:Entity {uuid: $u, is_view: true, view_kind: 'timeline', namespace: $ns, "
        "group_id: $ns, view_subject_uuid: 'subject', view_predicate: $n, view_domain: $n})",
        params={"u": view_uuid, "ns": case.view_ns, "n": name},
    )
    _create_receipt(
        case, repair_key=repair_key, view_kind="timeline", status="pending",
        view_key=name, predicate=name, domain=name,
    )
    case.store.execute(
        "MATCH (r:ViewProjectionRepair {repair_key: $k}) SET r.operation_id = $op, "
        "r.view_uuid = $u, r.namespace = $ns, r.namespace_key = $ns, r.attempt_count = 0, "
        "r.reconstructible = true",
        params={"k": repair_key, "op": operation_id, "u": view_uuid, "ns": case.view_ns},
    )
    return repairs, repair_key, operation_id


def _assert_receipt_holds_no_name(case: SimpleNamespace, repair_key: str) -> None:
    props = _receipt_props(case, repair_key) or {}
    assert props and case.sentinel not in repr(props)


def test_a_claim_does_not_copy_the_views_name_back(case: SimpleNamespace) -> None:
    repairs, repair_key, operation_id = _pending_receipt_for_named_view(case)
    _clear_old_repair_receipts(build_graph_backend(case.store))

    claims = repairs.claim_pending(owner_id="w", operation_id=operation_id, limit=5)

    assert [claim.repair_key for claim in claims] == [repair_key]
    _assert_receipt_holds_no_name(case, repair_key)


@pytest.mark.parametrize("terminal", [False, True], ids=["fail", "terminal"])
def test_a_claim_cleared_midway_still_ends(case: SimpleNamespace, terminal: bool) -> None:
    repairs, repair_key, operation_id = _pending_receipt_for_named_view(case)
    (claim,) = repairs.claim_pending(owner_id="w", operation_id=operation_id, limit=5)
    _clear_old_repair_receipts(build_graph_backend(case.store))
    _assert_receipt_holds_no_name(case, repair_key)

    ended = (
        repairs.terminal_not_rebuildable(claim, "fixed")
        if terminal
        else repairs.fail(claim, "fixed")
    )

    assert ended is True
    status = (_receipt_props(case, repair_key) or {}).get("status")
    assert status == ("terminal_not_rebuildable" if terminal else "failed")
