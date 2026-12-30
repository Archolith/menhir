"""The detector settings are set up once and reused, with the same findings as a fresh setup per string."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest
from detect_secrets.core.scan import scan_line
from detect_secrets.settings import default_settings, transient_settings

from menhir.domain import secret_scrub
from menhir.domain.payload_scrub import scrub_payload
from menhir.domain.secret_scrub import detect_secrets

_AWS = "AKIA" + "Z7QXM2LK" + "4NPWRT5B"
_LINES = (
    f"aws key {_AWS} here",
    'password = "hunter2hunter2"',
    "postgres://admin:s3cr3tpw@db.internal:5432/app",
    "xoxb-" + "123456789012-123456789012-" + "abcdefghijklmnopqrstuvwx",
    "src/menhir/core/runtime.py",
    "The release needs Neo4j 2026.11 or later.",
    "3f2b8c1e-7a44-4d0e-9b55-0c1d2e3f4a5b",
    "",
)


def _found(line: str) -> set[tuple[str, str]]:
    return {(hit.kind, hit.value) for hit in detect_secrets(line)}


def _found_with_fresh_settings(line: str) -> set[tuple[str, str]]:
    with transient_settings(secret_scrub._CONFIG):
        return {(hit.type, hit.secret_value) for hit in scan_line(line) if hit.secret_value}


def test_reused_settings_find_the_same_as_fresh_settings() -> None:
    fresh = [_found_with_fresh_settings(line) for line in _LINES]

    assert any(fresh)
    assert [_found(line) for line in _LINES] == fresh
    assert [_found(line) for line in reversed(_LINES)] == fresh[::-1]


def test_a_reply_sets_the_detectors_up_once(monkeypatch: pytest.MonkeyPatch) -> None:
    setups: list[object] = []
    real = secret_scrub.configure_settings_from_baseline

    def counted(config: dict[str, object]) -> object:
        setups.append(config)
        return real(config)

    monkeypatch.setattr(secret_scrub, "configure_settings_from_baseline", counted)
    monkeypatch.setattr(secret_scrub, "_settings", None)

    cleaned = scrub_payload([{"name": f"file {i}", "note": f"key {_AWS}"} for i in range(50)])

    assert len(setups) == 1
    assert not any(_AWS in row["note"] for row in cleaned)


def test_other_settings_left_in_place_do_not_weaken_the_scan() -> None:
    assert _found(_LINES[0])
    with transient_settings({"plugins_used": [], "filters_used": []}):
        assert _found(_LINES[0])
    assert _found(_LINES[0])
    with default_settings():
        assert _found("password = 'aaaaaaaa1'") == _found_with_fresh_settings("password = 'aaaaaaaa1'")
    assert _found(_LINES[0])


def test_a_failed_setup_is_repeated_on_the_next_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    real = secret_scrub.configure_settings_from_baseline

    def broken(_config: dict[str, object]) -> object:
        raise RuntimeError("setup failed")

    monkeypatch.setattr(secret_scrub, "_settings", None)
    monkeypatch.setattr(secret_scrub, "configure_settings_from_baseline", broken)
    with pytest.raises(RuntimeError, match="setup failed"):
        detect_secrets(_LINES[0])
    monkeypatch.setattr(secret_scrub, "configure_settings_from_baseline", real)

    assert _found(_LINES[0])


def test_threads_scanning_together_find_every_secret() -> None:
    expected = [_found(line) for line in _LINES]
    with ThreadPoolExecutor(8) as pool:
        rounds = list(pool.map(lambda _: [_found(line) for line in _LINES], range(40)))

    assert all(found == expected for found in rounds)
