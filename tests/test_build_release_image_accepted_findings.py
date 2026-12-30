"""The release image gate accepts only exact, unexpired critical findings (#1586)."""

from __future__ import annotations

from datetime import date
import json
from typing import Any

import pytest

from tests.test_build_release_image import IMAGE_ID, MODULE, _grype_report, _json_bytes

PERL_CVES = ("CVE-2026-151128", "CVE-2026-151129")
EXPIRES = date(2027, 1, 20)


def _match(cve: str = PERL_CVES[0], **artifact: Any) -> dict[str, Any]:
    package = {"type": "deb", "name": "perl-base", "version": "5.40.1-6+deb13u1", **artifact}
    return {"vulnerability": {"id": cve, "severity": "Critical"}, "artifact": package}


def _validate(*matches: dict[str, Any], field: str = "matches") -> dict[str, Any]:
    report = json.loads(_grype_report())
    report[field] = list(matches)
    return MODULE.validate_vulnerability_scan(_json_bytes(report), IMAGE_ID)


@pytest.fixture(autouse=True)
def _last_valid_day(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(MODULE, "_utc_today", lambda: EXPIRES)


@pytest.mark.parametrize("field", ["matches", "ignoredMatches"])
def test_accepts_the_two_perl_findings_and_records_them(field: str) -> None:
    summary = _validate(*(_match(cve) for cve in reversed(PERL_CVES)), field=field)
    assert summary["severity_counts"]["Critical"] == 2
    accepted = summary["accepted_critical_findings"]
    assert [entry["id"] for entry in accepted] == list(PERL_CVES)
    for entry in accepted:
        assert (entry["package_type"], entry["package"], entry["version"], entry["expires"]) == (
            "deb", "perl-base", "5.40.1-6+deb13u1", "2027-01-20",
        )
        assert "Module::Load" in entry["reason"]


def test_a_clean_scan_records_no_accepted_findings() -> None:
    assert _validate()["accepted_critical_findings"] == []


@pytest.mark.parametrize("match", [
    _match("CVE-2026-151130"),
    _match(name="perl"),
    _match(version="5.40.1-6+deb13u2"),
    _match(type="rpm"),
    {"vulnerability": {"id": PERL_CVES[0], "severity": "Critical"}},
    {"vulnerability": {"id": PERL_CVES[0], "severity": "Critical"}, "artifact": None},
])
def test_rejects_anything_but_the_exact_finding(match: dict[str, Any]) -> None:
    with pytest.raises(MODULE.BuildImageError, match="rejected 1 critical"):
        _validate(match)


def test_an_accepted_finding_does_not_hide_another_critical() -> None:
    with pytest.raises(MODULE.BuildImageError) as refused:
        _validate(_match(), _match("CVE-2026-1", name="openssl", version="3.5"))
    assert str(refused.value) == (
        "vulnerability policy rejected 1 critical finding(s): CVE-2026-1 in openssl 3.5"
    )


def test_the_exception_expires(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(MODULE, "_utc_today", lambda: date(2027, 1, 21))
    with pytest.raises(MODULE.BuildImageError, match="exception expired 2027-01-20"):
        _validate(_match())


def test_a_long_rejection_names_the_first_ten() -> None:
    with pytest.raises(MODULE.BuildImageError) as refused:
        _validate(*(_match(f"CVE-{number}") for number in range(12)))
    message = str(refused.value)
    assert "rejected 12 critical" in message
    assert "CVE-9 " in message and "CVE-10 " not in message
    assert message.endswith("; and 2 more")
