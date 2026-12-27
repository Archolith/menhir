"""#1110: the counting prompts cover events nobody is named in, and a prompt change re-reads history.

Offline tests cannot show what a model does with a prompt; these pin the instructions the live
check depended on, and that prompt text never changes without a version bump.
"""

from __future__ import annotations

import hashlib

import pytest

from menhir.domain.count_decide import DECIDE_SYSTEM_PROMPT
from menhir.services.counting_consolidation_core import (
    EXTRACT_VERSION_SUFFIX,
    counting_system_prompt,
)

#: When this fails, raise EXTRACT_VERSION_SUFFIX and record the new pair. Stored turns are only read
#: again when the version changes, so an unbumped prompt fix never reaches existing memories.
_REVISION = ("+x3", "951bae79de76dd95")


def _digest() -> str:
    text = counting_system_prompt(True, True) + "\n" + DECIDE_SYSTEM_PROMPT
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


@pytest.mark.unit
def test_prompt_text_change_needs_a_version_bump():
    assert (EXTRACT_VERSION_SUFFIX, _digest()) == _REVISION


@pytest.mark.unit
def test_extraction_prompt_covers_happenings_that_name_nobody():
    prompt = counting_system_prompt(True, True)
    assert "A happening needs no named person" in prompt
    assert "('the boiler broke down' -> 'user', never 'the boiler')" in prompt
    # The decide step can only see "again" if the quote keeps it.
    assert "keep in it any word saying it happened again" in prompt
    # The wider rule must not take in habits or outside news.
    assert "Do NOT emit what usually or always happens" in prompt
    assert "news about people, places and companies the user only heard of" in prompt


@pytest.mark.unit
def test_decide_prompt_counts_a_quote_that_says_again():
    assert "A quote that itself says it happened again" in DECIDE_SYSTEM_PROMPT
    assert "unless the quote also refers back to an earlier telling" in DECIDE_SYSTEM_PROMPT
