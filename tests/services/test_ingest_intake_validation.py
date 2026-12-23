"""Intake validation: idempotency normalization, digest normalization, user-statement bounds, READY counts."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from menhir.domain import IngestResult, IngestStatus, MemorySession
from menhir.domain.erased_write import erased_write_refusal
from menhir.domain.ingest import (
    IDEMPOTENCY_KEY_MAX_CHARS,
    episode_ingest_key,
    episode_request_digest,
    normalize_idempotency_key,
)
from menhir.domain.models import ProcessingState
from menhir.domain.namespace import normalize_namespace
from menhir.mcp.telemetry.tracker import McpToolRefusal
from menhir.mcp.tools.ingest.add_memory import normalize_idempotency_key as mcp_normalize_idempotency_key
from menhir.services.ingest_intake import IngestIntakeMixin
from menhir.services.ingest_limits import (
    MAX_EPISODE_CHARS,
    validate_memory_payload,
    validate_redacted_memory_payload,
)

pytestmark = pytest.mark.unit

CONTENT = "body"


def _session() -> MemorySession:
    return MemorySession(
        session_id="session-1", user_id="user-1",
        started_at=datetime.now(timezone.utc), client_name="opencode",
    )


class _Intake(IngestIntakeMixin):
    def __init__(self, adapter: MagicMock) -> None:
        self.graph_adapter = adapter
        self._enrichment_enabled = False
        self._ensure_enrichment_worker = AsyncMock()
        self._enqueue_pending_episode = AsyncMock()


def _digest(**overrides) -> str:
    base = dict(
        content=CONTENT, diff=None, source="claude-code", flagged=False,
        bootstrap_scope=None, occurred_at=None, role=None,
        turn_evidence_uuid=None, user_statement=None,
    )
    return episode_request_digest(**{**base, **overrides})


def _adapter(find_return=None) -> MagicMock:
    adapter = MagicMock()
    adapter.find_episode_by_ingest_key.return_value = find_return
    adapter.record_turn_evidence.return_value = {"turn_id": "t1"}
    adapter.link_episode_admission.return_value = False
    adapter.create_pending_episode.return_value = "ep-new"
    return adapter


# ---- normalize_idempotency_key (shared domain helper) -----------------------


def test_normalize_idempotency_key_strips_blanks_and_rejects_over_limit() -> None:
    assert normalize_idempotency_key(None) is None
    assert normalize_idempotency_key("") is None
    assert normalize_idempotency_key("   ") is None
    assert normalize_idempotency_key("  k  ") == "k"
    assert normalize_idempotency_key("k" * IDEMPOTENCY_KEY_MAX_CHARS) == "k" * IDEMPOTENCY_KEY_MAX_CHARS
    with pytest.raises(ValueError, match=f"at most {IDEMPOTENCY_KEY_MAX_CHARS} characters"):
        normalize_idempotency_key("k" * (IDEMPOTENCY_KEY_MAX_CHARS + 1))


def test_mcp_normalize_delegates_to_domain_and_refuses_over_limit() -> None:
    assert mcp_normalize_idempotency_key("  k  ") == "k"
    assert mcp_normalize_idempotency_key("   ") is None
    with pytest.raises(
        McpToolRefusal,
        match=f"idempotency_key must be at most {IDEMPOTENCY_KEY_MAX_CHARS} characters",
    ):
        mcp_normalize_idempotency_key("k" * (IDEMPOTENCY_KEY_MAX_CHARS + 1))


# ---- user_statement bound ----------------------------------------------------


def test_user_statement_shares_the_episode_character_bound() -> None:
    validate_memory_payload("x", user_statement="y" * MAX_EPISODE_CHARS)
    with pytest.raises(ValueError, match="user_statement exceeds"):
        validate_memory_payload("x", user_statement="y" * (MAX_EPISODE_CHARS + 1))
    with pytest.raises(ValueError, match="Memory text exceeds"):
        validate_memory_payload("x" * (MAX_EPISODE_CHARS + 1), None)


def test_validate_redacted_memory_payload_still_rejects_oversized_text() -> None:
    with pytest.raises(ValueError, match="Memory text exceeds"):
        validate_redacted_memory_payload("x" * (MAX_EPISODE_CHARS + 1))


# ---- intake idempotency ------------------------------------------------------


@pytest.mark.asyncio
async def test_blank_idempotency_key_is_no_anchor() -> None:
    adapter = _adapter()
    result = await _Intake(adapter).queue_episode_for_enrichment(
        episode=CONTENT, session=_session(), source="claude-code",
        idempotency_key="   ",
    )
    assert result.status == IngestStatus.QUEUED
    assert result.idempotent_replay is False
    adapter.find_episode_by_ingest_key.assert_not_called()
    kwargs = adapter.create_pending_episode.call_args.kwargs
    assert "ingest_key" not in kwargs
    assert "ingest_request_sha256" not in kwargs


@pytest.mark.asyncio
async def test_whitespace_key_and_clean_key_share_ingest_key_and_replay() -> None:
    key = "k"
    digest = _digest()
    adapter = _adapter()
    stored = {"uuid": "ep-old", "processing_state": "READY", "ingest_request_sha256": digest}
    # The second submit's hit is read again under the write admission before it is replayed.
    adapter.find_episode_by_ingest_key.side_effect = [None, stored, stored]
    intake = _Intake(adapter)
    first = await intake.queue_episode_for_enrichment(
        episode=CONTENT, session=_session(), source="claude-code",
        idempotency_key="  k  ",
    )
    second = await intake.queue_episode_for_enrichment(
        episode=CONTENT, session=_session(), source="claude-code",
        idempotency_key="k",
    )
    assert adapter.find_episode_by_ingest_key.call_count == 3
    assert adapter.create_pending_episode.call_count == 1
    create_kwargs = adapter.create_pending_episode.call_args.kwargs
    assert create_kwargs["ingest_key"] == episode_ingest_key(key, normalize_namespace(None))
    assert create_kwargs["ingest_request_sha256"] == digest
    assert first.idempotent_replay is False
    assert second.idempotent_replay is True
    assert second.episode_id == "ep-old"
    assert second.processing_state == "READY"


@pytest.mark.asyncio
async def test_over_limit_idempotency_key_is_rejected_before_any_write() -> None:
    adapter = _adapter()
    with pytest.raises(ValueError, match=f"at most {IDEMPOTENCY_KEY_MAX_CHARS} characters"):
        await _Intake(adapter).queue_episode_for_enrichment(
            episode=CONTENT, session=_session(), source="claude-code",
            idempotency_key="k" * (IDEMPOTENCY_KEY_MAX_CHARS + 1),
        )
    adapter.find_episode_by_ingest_key.assert_not_called()
    adapter.create_pending_episode.assert_not_called()


@pytest.mark.asyncio
async def test_digest_uses_normalized_bootstrap_scope_and_user_statement() -> None:
    adapter = _adapter()
    digest = _digest(flagged=True, bootstrap_scope="general", user_statement="I said A")
    await _Intake(adapter).queue_episode_for_enrichment(
        episode=CONTENT, session=_session(), source="claude-code",
        flagged=True, bootstrap_scope=" GENERAL ", idempotency_key="k",
        user_statement=" I said A ",
    )
    kwargs = adapter.create_pending_episode.call_args.kwargs
    assert kwargs["bootstrap_scope"] == "general"
    assert kwargs["ingest_request_sha256"] == digest

    adapter.find_episode_by_ingest_key.return_value = {
        "uuid": "ep-old", "processing_state": "READY", "ingest_request_sha256": digest,
    }
    result = await _Intake(adapter).queue_episode_for_enrichment(
        episode=CONTENT, session=_session(), source="claude-code",
        flagged=True, bootstrap_scope="general", idempotency_key="k",
        user_statement="I said A",
    )
    assert result.idempotent_replay is True
    assert result.episode_id == "ep-old"


@pytest.mark.asyncio
async def test_oversized_user_statement_is_refused_before_persistence() -> None:
    adapter = _adapter()
    with pytest.raises(ValueError, match="user_statement exceeds"):
        await _Intake(adapter).queue_episode_for_enrichment(
            episode=CONTENT, session=_session(), source="claude-code",
            user_statement="x" * (MAX_EPISODE_CHARS + 1),
        )
    adapter.create_pending_episode.assert_not_called()
    adapter.find_episode_by_ingest_key.assert_not_called()


@pytest.mark.asyncio
async def test_user_statement_at_limit_is_accepted() -> None:
    adapter = _adapter()
    result = await _Intake(adapter).queue_episode_for_enrichment(
        episode=CONTENT, session=_session(), source="claude-code",
        user_statement="x" * MAX_EPISODE_CHARS,
    )
    assert result.status == IngestStatus.QUEUED
    adapter.create_pending_episode.assert_called_once()


@pytest.mark.asyncio
async def test_refused_agent_quoted_evidence_warns_without_text_and_memory_proceeds(caplog) -> None:
    """Catches a refusal failing the memory, being dropped silently, or logging text or a traceback."""
    import logging

    adapter = _adapter()
    adapter.record_turn_evidence.side_effect = erased_write_refusal("erasing_ops")
    secret = "my private statement"
    with caplog.at_level(logging.WARNING, logger="menhir.services.ingest_intake"):
        result = await _Intake(adapter).queue_episode_for_enrichment(
            episode=CONTENT, session=_session(), source="claude-code", user_statement=secret,
        )
    assert result.status == IngestStatus.QUEUED
    adapter.create_pending_episode.assert_called_once()
    [warning] = [r for r in caplog.records if "agent_quoted" in r.getMessage()]
    assert "reason=erasing_ops" in warning.getMessage()
    assert warning.levelno == logging.WARNING and warning.exc_info is None
    assert secret not in caplog.text


# ---- W49: READY counts must tolerate None ------------------------------------


class _IngestForWait(IngestIntakeMixin):
    def __init__(self) -> None:
        self.graph_adapter = None
        self._enrichment_enabled = True

    async def queue_episode_for_enrichment(self, *args, **kwargs) -> IngestResult:
        return IngestResult(
            episode_id="ep-1", status=IngestStatus.QUEUED, nodes_touched=1, edges_touched=0,
        )

    async def wait_for_episode_processing(
        self, episode_uuid: str, *, timeout_s: float, poll_interval_s: float = 0.1
    ) -> dict[str, object]:
        return {
            "processing_state": ProcessingState.READY,
            "enriched_nodes_touched": None,
            "enriched_edges_touched": None,
        }


@pytest.mark.asyncio
async def test_ingest_episode_ready_with_none_counts_returns_zero_counts() -> None:
    result = await _IngestForWait().ingest_episode("episode", _session(), "claude-code")
    assert result.status is IngestStatus.INGESTED
    assert result.nodes_touched == 0
    assert result.edges_touched == 0
