"""Offline tests for the engine-neutral erasure canary scan helpers."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from tests._erasure_canary import (
    GraphRecord,
    find_markers,
    find_sqlite_markers,
    snapshot,
    snapshot_diff,
    sqlite_records,
    vector_matches,
)


class _FakeRepo:
    def __init__(self, rows: list[dict[str, object]]) -> None:
        self.rows = rows
        self.calls: list[str] = []

    def execute(self, query: str, params: dict[str, object] | None = None) -> list[dict[str, object]]:
        self.calls.append(query)
        assert params is None
        return [dict(row) for row in self.rows]


def _node_row(uuid: str, props: dict[str, object], internal_id: int) -> dict[str, object]:
    return {
        "store": "node",
        "labels": ["Entity"],
        "uuid": uuid,
        "internal_id": internal_id,
        "properties": props,
        "start_uuid": None,
        "start_labels": None,
        "start_properties": None,
        "end_uuid": None,
        "end_labels": None,
        "end_properties": None,
    }


def _rel_row(
    uuid: str,
    *,
    start_uuid: str,
    end_uuid: str,
    props: dict[str, object],
    internal_id: int,
) -> dict[str, object]:
    return {
        "store": "relationship",
        "labels": ["RELATES_TO"],
        "uuid": uuid,
        "internal_id": internal_id,
        "properties": props,
        "start_uuid": start_uuid,
        "start_labels": ["Entity"],
        "start_properties": {},
        "end_uuid": end_uuid,
        "end_labels": ["Entity"],
        "end_properties": {},
    }


def test_value_search_finds_strings_lists_nested_dicts_json_and_bytes() -> None:
    string_marker = "CANARY-STRING"
    list_marker = "CANARY-LIST"
    tuple_marker = "CANARY-TUPLE"
    nested_marker = "CANARY-NESTED"
    json_marker = "CANARY-JSON"
    bytes_marker = "CANARY-BYTES"
    records = [
        GraphRecord(
            "node",
            ("Entity", "Extra"),
            "node-uuid",
            "42",
            {
                "text": f"prefix-{string_marker}-suffix",
                "tags": ["a", list_marker],
                "tuple_value": ("x", (tuple_marker,)),
                "nested": {"deep": [{"inner": nested_marker}]},
                "json_text": json.dumps({"payload": json_marker}),
                "blob": f"raw-{bytes_marker}".encode(),
            },
        ),
        GraphRecord("relationship", ("RELATES_TO",), None, "7", {"facts": [list_marker]}),
    ]
    markers = [
        string_marker,
        list_marker,
        tuple_marker,
        nested_marker,
        json_marker,
        bytes_marker,
    ]

    hits = find_markers(records, markers)

    found = {(hit.store, hit.where, hit.key, hit.prop) for hit in hits}
    assert found == {
        ("node", "Entity:Extra", "node-uuid", "text"),
        ("node", "Entity:Extra", "node-uuid", "tags"),
        ("node", "Entity:Extra", "node-uuid", "tuple_value"),
        ("node", "Entity:Extra", "node-uuid", "nested"),
        ("node", "Entity:Extra", "node-uuid", "json_text"),
        ("node", "Entity:Extra", "node-uuid", "blob"),
        ("relationship", "RELATES_TO", "7", "facts"),
    }


def test_vector_match_accepts_falkor_vecf32_lists_and_float32_tolerance() -> None:
    expected = [0.25, -0.5, 1.75, 3.5]
    assert vector_matches([0.25, -0.5, 1.75, 3.5], expected)
    assert vector_matches([0.25 + 5e-6, -0.5, 1.75, 3.5], expected)
    assert not vector_matches([0.25 + 1e-3, -0.5, 1.75, 3.5], expected)
    assert not vector_matches([0.25, -0.5, 1.75], expected)
    assert not vector_matches("not-a-vector", expected)


def test_sqlite_records_and_marker_search(tmp_path: Path) -> None:
    db = tmp_path / "sidecar.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE notes (id INTEGER, payload TEXT, raw BLOB)")
    con.execute("INSERT INTO notes VALUES (1, ?, ?)", ('{"x": "CANARY-JSON"}', b"CANARY-BLOB"))
    con.execute("INSERT INTO notes VALUES (2, 'plain', NULL)")
    con.commit()
    con.close()

    records = sqlite_records(db)
    assert {(row["table"], row["rowid"]) for row in records} == {("notes", 1), ("notes", 2)}
    assert records[0]["payload"] == '{"x": "CANARY-JSON"}'
    assert records[0]["values"]["raw"] == b"CANARY-BLOB"

    hits = find_markers(records, ["CANARY-JSON", "CANARY-BLOB"])
    assert hits == [
        type(hits[0])("sqlite", "notes", "1", "payload"),
        type(hits[0])("sqlite", "notes", "1", "raw"),
    ]
    assert find_sqlite_markers(records, ["CANARY-JSON"]) == [
        type(hits[0])("sqlite", "notes", "1", "payload")
    ]


def test_snapshot_and_diff_report_lost_changed_and_ignore_fields(tmp_path: Path) -> None:
    db = tmp_path / "sidecar.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE events (id INTEGER, payload TEXT, volatile TEXT)")
    con.execute("INSERT INTO events VALUES (1, 'mentions u1', 'first')")
    con.commit()
    con.close()

    rows = [
        _node_row("u1", {"uuid": "u1", "name": "survivor", "note": "first", "volatile": "a"}, 1),
        _node_row("u2", {"uuid": "u2", "ref": "otherkey"}, 2),
        _rel_row("rel-1", start_uuid="u1", end_uuid="u2",
                 props={"uuid": "rel-1", "fact": "kept", "volatile": "a"}, internal_id=3),
        _node_row("u3", {"uuid": "u3", "name": "not selected"}, 4),
    ]
    before = snapshot(_FakeRepo(rows), db, ["u1", "otherkey"])
    assert set(before["nodes"]) == {"u1", "u2"}
    assert set(before["relationships"]) == {"rel-1"}
    assert before["relationships"]["rel-1"]["start"] == "u1"
    assert before["relationships"]["rel-1"]["end"] == "u2"
    assert set(before["sqlite"]) == {"events:1"}
    assert before["nodes"]["u1"]["properties"]["name"] == "survivor"

    # Changing internal ids alone must not change the snapshot (ends use uuid/content).
    changed_ids = [dict(row, internal_id=int(row["internal_id"]) + 100) for row in rows]
    assert snapshot(_FakeRepo(changed_ids), db, ["u1", "otherkey"]) == before

    con = sqlite3.connect(db)
    con.execute("UPDATE events SET volatile = 'second' WHERE id = 1")
    con.commit()
    con.close()
    after_rows = [
        _node_row("u1", {"uuid": "u1", "name": "survivor", "note": "second", "volatile": "b"}, 1),
        # u2 and rel-1 were lost.
        _node_row("u3", {"uuid": "u3", "name": "not selected"}, 4),
    ]
    after = snapshot(_FakeRepo(after_rows), db, ["u1", "otherkey"])

    diff = snapshot_diff(before, after, {"volatile": "changes every write"})
    assert any(line == "lost node u2" for line in diff), diff
    assert any(line == "lost relationship rel-1" for line in diff), diff
    changed = [line for line in diff if line.startswith("changed node u1:")]
    assert len(changed) == 1 and "properties.note" in changed[0], diff
    assert not any("volatile" in line for line in diff), diff
    assert not any("sqlite" in line for line in diff), diff
