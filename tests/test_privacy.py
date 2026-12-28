"""Tests for central memory-content redaction (privacy mode)."""

import pytest

from menhir.privacy import (
    MASK,
    redact_log_line,
)

pytestmark = pytest.mark.unit


def test_redact_log_line_keeps_prefix_masks_quoted_content():
    line = (
        "2026-07-12 14:36:27,333 - menhir.services.correlation_service - INFO - "
        "Merge proposal VETOED name='Jane Doe secret detail'"
    )
    out = redact_log_line(line, reveal=False)
    # structural prefix kept
    assert "2026-07-12 14:36:27,333" in out
    assert "menhir.services.correlation_service" in out
    assert "INFO" in out
    # quoted memory content masked
    assert "Jane Doe secret detail" not in out
    assert MASK in out


def test_redact_log_line_reveal_passthrough():
    line = "2026-07-12 00:00:00,000 - x - INFO - name='keep me'"
    assert redact_log_line(line, reveal=True) == line


def test_redact_log_line_handles_non_prefixed_line():
    line = 'raw traceback line with "quoted secret"'
    out = redact_log_line(line, reveal=False)
    assert "quoted secret" not in out
    assert MASK in out


def test_redact_log_line_empty():
    assert redact_log_line("", reveal=False) == ""


def test_redact_log_line_preserves_structural_noise():
    """Enum tokens, status codes, dict keys and uuids are NOT memory content.

    Masking them made the redacted log tail unreadable without hiding anything
    sensitive, so only free text (long, spaced, non-identifier) is masked.
    """
    line = (
        "2026-07-12 15:22:07,469 - neo4j.notifications - WARNING - "
        "<GqlStatusObject gql_status='01N51', raw_severity='WARNING', "
        "diagnostic_record={'_classification': 'UNRECOGNIZED'}>"
    )
    out = redact_log_line(line, reveal=False)
    assert out == line  # nothing masked -- no free text present
    assert MASK not in out


def test_redact_log_line_masks_memory_text_but_keeps_uuid():
    line = (
        "2026-07-12 15:22:03,078 - menhir.services.ingest - INFO - Ingested entity "
        "name='Alex lives at 123 Main Street' summary='he prefers morning meetings' "
        "uuid='ab87a3cd-64c2-4ce2-96e4-7f0c790f73db'"
    )
    out = redact_log_line(line, reveal=False)
    # memory free text masked
    assert "Alex lives at 123 Main Street" not in out
    assert "he prefers morning meetings" not in out
    assert out.count(MASK) == 2
    # uuid preserved so the line stays diagnosable
    assert "ab87a3cd-64c2-4ce2-96e4-7f0c790f73db" in out


def test_possessive_apostrophe_does_not_shift_quote_pairing():
    line = "user's note: password='hunter2' token='abc123'"
    out = redact_log_line(line, reveal=False)
    # the mid-word apostrophe must NOT open a span, so no 'user'[hidden]'' artifact
    assert "user'[hidden]" not in out
    # the two =-preceded values are still parsed as their own quoted spans -- which is what
    # this test is actually about. Span pairing is asserted via the surviving structure, not
    # via the secrets being readable.
    assert f"password='{MASK}' token='{MASK}'" in out


def test_cf24_reproducer_masks_both_secrets():
    """CF-24's registered reproducer: two secrets in one line, neither long enough to be
    free text. Length heuristics cannot see these -- the assignment key can."""
    line = "user's note: password='hunter2' token='abc123'"
    out = redact_log_line(line, reveal=False)
    assert "hunter2" not in out
    assert "abc123" not in out
    assert out.count(MASK) == 2


def test_secret_slot_masking_is_keyed_on_the_key_not_the_value():
    # same short identifier-like value; masked only where it is assigned to a secret key
    assert "abc123" not in redact_log_line("api_key='abc123'", reveal=False)
    assert "abc123" in redact_log_line("stage='abc123'", reveal=False)


def test_secret_slot_respects_reveal():
    line = "password='hunter2'"
    assert redact_log_line(line, reveal=True) == line


def test_long_quoted_phrase_after_space_is_still_masked():
    line = "He said 'this is a long secret sentence' loudly"
    out = redact_log_line(line, reveal=False)
    assert "this is a long secret sentence" not in out
    assert MASK in out
