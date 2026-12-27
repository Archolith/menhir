"""Counting-lane runner for personal-memory consolidation (scalar counting plan, unit 3).

The counting lane reads each user turn once, after the scalar lane has finished it, and stores
single happenings as `occurrence` assertions (claim ordinal 1, so a counting claim never shares a
head with a scalar claim on the same span). The scalar fold counts them into a basis="counted" View
only for slots with no stated total.

Order and authority:
- Runs after the scalar phase in the same scheduler pass and shares its call counter and budget, so
  when the budget runs out counting goes without, not scalars.
- Its own :CountingConsolidationWatermark cursor, but the loader only returns turns at or before the
  scalar cursor for the scalar perceiver_version in effect. No scalar cursor, or one from another
  version, returns nothing (pause).
- A page advances the counting cursor only after it ran, exactly like the scalar runner.
- Each namespace is claimed with a fenced lease (claim, renew per page, release); a lost fence stops
  that namespace. Prior-version occurrences stay counted until the new reading of their turn is
  stored; one the new samples proposed over but did not agree on is carried (rule B).
- sweep_counting_flag_state rebuilds Views after the counting flag flips, with no LLM calls.
"""

from __future__ import annotations

import json
import logging
import math
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Protocol
from uuid import uuid4

from menhir.domain.count_decide import (
    COSINE_MIN,
    DECIDE_K,
    DECIDE_SYSTEM_PROMPT,
    MAX_DECIDE_ATTEMPTS,
    REDECIDE_COOLDOWN_S,
    REDECIDE_LIMIT,
    apply_decide_rules,
    build_decide_prompt,
    key_text,
    parse_decide_response,
    vote,
)
from menhir.domain.count_match import (
    MATCH_VERSION_SUFFIX,
    RELATED_PER_CANDIDATE,
    RELATED_POOL_LIMIT,
    UNDECIDED_SWEEP_LIMIT,
    related_sets,
    relation_needles,
    relation_tokens,
)
from menhir.domain.typed_assertion import COUNTING_OPERATIONS
from menhir.services.scalar_consolidation import CountingLlm

# Compatibility re-exports: existing callers and tests import these names
# (including privates) from menhir.services.counting_consolidation.
from menhir.services.counting_consolidation_core import (
    logger, COUNTING_CLAIM_ORDINAL, _CONTEXT_CLAIM_LIMIT, COUNTING_SYSTEM_PROMPT, COUNTING_SYSTEM_PROMPT_V2, COUNTING_MATCH_PROMPT_ADDENDUM, effective_counting_perceiver_version, counting_system_prompt, _new_fence_nonce, CountingConsolidationGraph, CountMatchGraph, CountingConsolidationConfig,
)
from menhir.services.counting_consolidation_run import (
    build_counting_context, run_counting_consolidation,
)
from menhir.services.counting_consolidation_decide import (
    _cosine, _DecideContext, _key_vectors, _decide_and_rebuild,
)
from menhir.services.counting_consolidation_rebuild import (
    _rebuild_incomplete, _rebuild_subject, _overlaps, reversion_carried, _rebuild_subjects, _rebuild_page, _rebuild_owed_namespaces, _overlap_losers, _resolve_overlapping_versions, sweep_counting_flag_state,
)

__all__ = [
    'logger',
    'COUNTING_CLAIM_ORDINAL',
    '_CONTEXT_CLAIM_LIMIT',
    'COUNTING_SYSTEM_PROMPT',
    'COUNTING_SYSTEM_PROMPT_V2',
    'COUNTING_MATCH_PROMPT_ADDENDUM',
    'effective_counting_perceiver_version',
    'counting_system_prompt',
    '_new_fence_nonce',
    'CountingConsolidationGraph',
    'CountMatchGraph',
    'CountingConsolidationConfig',
    'build_counting_context',
    'run_counting_consolidation',
    '_cosine',
    '_DecideContext',
    '_key_vectors',
    '_decide_and_rebuild',
    '_rebuild_incomplete',
    '_rebuild_subject',
    '_overlaps',
    'reversion_carried',
    '_rebuild_subjects',
    '_rebuild_page',
    '_rebuild_owed_namespaces',
    '_overlap_losers',
    '_resolve_overlapping_versions',
    'sweep_counting_flag_state',
    'annotations',
    'json',
    'logging',
    'math',
    'secrets',
    'dataclass',
    'datetime',
    'timezone',
    'Any',
    'Callable',
    'Protocol',
    'uuid4',
    'COSINE_MIN',
    'DECIDE_K',
    'DECIDE_SYSTEM_PROMPT',
    'MAX_DECIDE_ATTEMPTS',
    'REDECIDE_COOLDOWN_S',
    'REDECIDE_LIMIT',
    'apply_decide_rules',
    'build_decide_prompt',
    'key_text',
    'parse_decide_response',
    'vote',
    'MATCH_VERSION_SUFFIX',
    'RELATED_PER_CANDIDATE',
    'RELATED_POOL_LIMIT',
    'UNDECIDED_SWEEP_LIMIT',
    'related_sets',
    'relation_needles',
    'relation_tokens',
    'COUNTING_OPERATIONS',
    'CountingLlm',
]
