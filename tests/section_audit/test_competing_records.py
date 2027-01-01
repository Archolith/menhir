"""Blocks a merge that leaves two filed audit records competing for one unit and audit.

Two pull requests can each recheck a unit from the same older record. Each is fine alone; merged
together, the report cannot tell which one counts. The merge queue runs this on the combined tree,
so the second pull request fails before it reaches main.
"""

from __future__ import annotations

import json
from pathlib import Path

from scripts.section_audit.evidence import competing_records

RECORDS = Path(__file__).resolve().parents[2] / ".agent" / "audit" / "records"


def _record(uid: str, supersedes: str | None, audits: list[str], unit: str = "S1.1.1") -> dict[str, object]:
    return {"review_uuid": uid, "supersedes_review_uuid": supersedes, "audits": audits, "unit": unit}


def test_filed_records_do_not_compete() -> None:
    records = [json.loads(path.read_text(encoding="utf-8")) for path in sorted(RECORDS.glob("*.json"))]
    assert records, f"no audit records found in {RECORDS}"
    competing = competing_records(records)
    assert not competing, (
        "Two records were filed from the same older one. In the pull request that is not merged yet: merge main, "
        "delete your unmerged record, and recheck the unit on top of the record already on main "
        "(.agent/audit/README.md, 'Pull requests during an active audit').\n" + "\n".join(competing)
    )


def test_two_records_replacing_the_same_one_compete() -> None:
    old, first, second = _record("old", None, ["A01"]), _record("first", "old", ["A01"]), _record("second", "old", ["A01"])
    assert competing_records([old, first]) == []
    found = competing_records([old, first, second])
    assert len(found) == 1
    assert found[0].startswith("S1.1.1 A01: ") and found[0].endswith("first,second")


def test_a_chain_other_audits_and_other_units_do_not_compete() -> None:
    records = [
        _record("old", None, ["A01"]),
        _record("first", "old", ["A01"]),
        _record("second", "first", ["A01"]),
        _record("other-audit", None, ["A02"]),
        _record("other-unit", None, ["A01"], unit="S1.1.2"),
    ]
    assert competing_records(records) == []
