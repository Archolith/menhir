"""Repeated identical `user_statement` evidence must stay distinct observations (#1110).

`queue_episode_for_enrichment` keys the agent-quoted `:TurnEvidence` on a per-request `prompt_id`
(the ingest key when the caller supplies one, else the fresh episode uuid), so a repeated identical
statement records a NEW evidence node instead of merging onto the first. Two racing first submits
of ONE request (same idempotency key) still merge onto one node.
"""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

from menhir.domain import MemorySession
from menhir.domain.ingest import episode_ingest_key
from menhir.domain.namespace import normalize_namespace
from menhir.infrastructure.turn_evidence_repository import derive_turn_key
from menhir.services.ingest_intake import IngestIntakeMixin


# ---- queue_episode_for_enrichment -------------------------------------------------------------


class _Intake(IngestIntakeMixin):
    def __init__(self, adapter):
        self.graph_adapter = adapter
        self._enrichment_enabled = False


def _session():
    return MemorySession(
        session_id="session-1",
        user_id="user-1",
        started_at=datetime.now(timezone.utc),
        client_name="opencode",
    )


def _intake_adapter():
    adapter = MagicMock()
    adapter.record_turn_evidence.return_value = {"turn_id": "agent-quoted-turn-1", "created": True}
    return adapter


@pytest.mark.unit
@pytest.mark.asyncio
async def test_repeated_identical_statement_gets_a_distinct_prompt_id_per_call():
    """Catches a regression to text-keyed evidence: a repeated identical user_statement would merge
    onto the first turn's node instead of staying a separate observation."""
    adapter = _intake_adapter()
    intake = _Intake(adapter)
    first = await intake.queue_episode_for_enrichment(
        episode="The deploy failed again",
        session=_session(),
        source="claude-code",
        user_statement="The deploy failed again.",
    )
    second = await intake.queue_episode_for_enrichment(
        episode="The deploy failed again",
        session=_session(),
        source="claude-code",
        user_statement="The deploy failed again.",
    )
    assert adapter.record_turn_evidence.call_count == 2
    first_prompt = adapter.record_turn_evidence.call_args_list[0].kwargs["prompt_id"]
    second_prompt = adapter.record_turn_evidence.call_args_list[1].kwargs["prompt_id"]
    assert first_prompt and second_prompt
    assert first_prompt != second_prompt
    assert first_prompt == first.episode_id
    assert second_prompt == second.episode_id


@pytest.mark.unit
@pytest.mark.asyncio
async def test_same_idempotency_key_reuses_one_prompt_id_even_when_racing():
    """Catches a regression to per-call uuid keying under an idempotency key: two racing first
    submits of one request would write two evidence nodes instead of merging onto one."""
    adapter = _intake_adapter()
    adapter.find_episode_by_ingest_key.return_value = None
    intake = _Intake(adapter)
    kwargs = {
        "episode": "The deploy failed again",
        "session": _session(),
        "source": "claude-code",
        "user_statement": "The deploy failed again.",
        "idempotency_key": "req-1",
    }
    await intake.queue_episode_for_enrichment(**kwargs)
    await intake.queue_episode_for_enrichment(**kwargs)
    assert adapter.record_turn_evidence.call_count == 2
    first_prompt = adapter.record_turn_evidence.call_args_list[0].kwargs["prompt_id"]
    second_prompt = adapter.record_turn_evidence.call_args_list[1].kwargs["prompt_id"]
    assert first_prompt == second_prompt
    assert first_prompt == episode_ingest_key("req-1", normalize_namespace(None))


@pytest.mark.unit
@pytest.mark.asyncio
async def test_failed_episode_write_records_no_evidence():
    """Catches evidence written before the episode: a request that fails would leave a counted
    statement behind, and the client's retry (no idempotency key) would add a second one."""
    adapter = _intake_adapter()
    adapter.create_pending_episode.side_effect = RuntimeError("neo4j down")
    intake = _Intake(adapter)
    result = await intake.queue_episode_for_enrichment(
        episode="The deploy failed again",
        session=_session(),
        source="claude-code",
        user_statement="The deploy failed again.",
    )
    assert result.status.value == "failed" or str(result.status).lower().endswith("failed")
    adapter.record_turn_evidence.assert_not_called()


# ---- derive_turn_key --------------------------------------------------------------------------


class TestDeriveTurnKey:
    def test_turn_key_separates_repeats_by_prompt_id(self):
        """Catches a regression to text-only keying: two genuine repetitions of the same text with
        different prompt ids would collapse onto one evidence node, and the prompt_id=None fallback
        (same text, no id) must still collapse as before."""
        base = {
            "source_kind": "agent_quoted",
            "session_id": "session-1",
            "text": "I have 20 coins",
            "namespace": None,
        }
        assert derive_turn_key(**base, prompt_id="a") != derive_turn_key(**base, prompt_id="b")
        assert derive_turn_key(**base, prompt_id="a") == derive_turn_key(**base, prompt_id="a")
        assert derive_turn_key(**base, prompt_id=None) == derive_turn_key(**base, prompt_id=None)
