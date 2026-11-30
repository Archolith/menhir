"""Offline unit tests for menhir.domain.noticing."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from menhir.domain.noticing import (
    make_notice_id,
    normalize_endpoint,
    normalize_token,
    parse_timestamp,
)


def test_normalize_token_basic_and_collapsing() -> None:
    assert normalize_token("Extract-Entities") == "extract_entities"
    assert normalize_token("  GPT 4o-mini  ") == "gpt_4o_mini"
    assert normalize_token("retry-42") == "retry_42"
    assert normalize_token("retry-12345") == "retry_#"
    assert normalize_token("123456") == "#"


def test_normalize_token_strips_uuids_and_hex() -> None:
    assert normalize_token("node-550e8400-e29b-41d4-a716-446655440000") == "node_#"
    assert normalize_token("commit_deadbeef1234") == "commit_#"


def test_normalize_token_rejects_urls_paths_and_non_identifiers() -> None:
    assert normalize_token(None) is None
    assert normalize_token("") is None
    assert normalize_token("   ") is None
    assert normalize_token("https://api.openai.com/v1/chat") is None
    assert normalize_token("C:\\Users\\thron\\secret.py") is None
    assert normalize_token("/etc/passwd") is None
    assert normalize_token("bad;value$here") is None
    assert normalize_token("line1\nline2") is None


def test_normalize_token_caps_overlong_identifiers() -> None:
    long_tok = "x" * 100
    out = normalize_token(long_tok)
    assert out is not None
    assert len(out) == 64


def test_normalize_endpoint_hides_raw_hosts() -> None:
    assert normalize_endpoint(None) == "default"
    assert normalize_endpoint("https://api.openai.com/v1") == "openai"
    assert normalize_endpoint("https://api.anthropic.com/v1/messages") == "anthropic"
    assert normalize_endpoint("http://127.0.0.1:8000/v1") == "local"

    private_host = "https://internal-secret-host.corp.example:8443/v1"
    label = normalize_endpoint(private_host)
    assert label.startswith("ep_")
    assert len(label) == 11
    assert "internal-secret-host" not in label
    assert label == normalize_endpoint(private_host)


def test_notice_id_deterministic_and_hour_bucketed() -> None:
    t1 = datetime(2026, 11, 20, 14, 5, 0, tzinfo=UTC)
    t2 = datetime(2026, 11, 20, 14, 59, 59, tzinfo=UTC)
    t3 = t1 + timedelta(hours=1)

    id1 = make_notice_id(
        namespace="_deployment",
        subject="ci/archolith_menhir/tests/offline",
        signal="duration_ms",
        detector="shift",
        alert_key="shift_up",
        onset_at=t1,
    )
    id2 = make_notice_id(
        namespace="_deployment",
        subject="ci/archolith_menhir/tests/offline",
        signal="duration_ms",
        detector="shift",
        alert_key="shift_up",
        onset_at=t2,
    )
    id3 = make_notice_id(
        namespace="_deployment",
        subject="ci/archolith_menhir/tests/offline",
        signal="duration_ms",
        detector="shift",
        alert_key="shift_up",
        onset_at=t3,
    )
    assert len(id1) == 16
    assert id1 == id2
    assert id1 != id3


def test_parse_timestamp_handles_z_and_sqlite_format() -> None:
    dt_z = parse_timestamp("2026-11-20T14:05:00Z")
    dt_sql = parse_timestamp("2026-11-20 14:05:00")
    assert dt_z == dt_sql
    assert dt_z is not None and dt_z.tzinfo == UTC
    assert parse_timestamp("not-a-timestamp") is None
