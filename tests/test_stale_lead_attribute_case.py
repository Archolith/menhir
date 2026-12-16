"""related_attributes must not treat a case/whitespace variant of the lead's own slot as a rival."""

from __future__ import annotations

import pytest

from menhir.domain.stale_lead import related_attributes


@pytest.mark.parametrize("other", ["Owned_Bike_Count", " owned_bike_count ", "OWNED_BIKE_COUNT"])
def test_own_slot_variants_do_not_self_demote(other: str) -> None:
    assert related_attributes("owned_bike_count", other) is False


def test_genuine_rival_slot_still_related() -> None:
    assert related_attributes("owned_bike_count", "Bike_Purchase_Count") is True
