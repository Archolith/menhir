"""The stress harness's ledger extension: fold semantics the verifier relies on (#725)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from menhir.extensions import RuntimeExtensions
from scripts.projection_stress import ledger, roles

ENTRIES = [
    ledger.Entry("a", 1, "credit", 100),
    ledger.Entry("b", 2, "debit", 30),
    ledger.Entry("c", 3, "fee", 5),
    ledger.Entry("d", 4, "credit", 10),
]


def test_each_version_changes_the_result() -> None:
    v1, v2, v3 = (ledger.fold_entries(ENTRIES, v) for v in (1, 2, 3))
    assert (v1["balance"], v2["balance"], v3["balance"]) == (80, 75, 75)
    assert "high_water" not in v2 and v3["high_water"] == 100
    assert v1["checksum"] == v2["checksum"] and v1["entries"] == 4


def test_the_fold_is_order_independent_and_sensitive_to_every_entry() -> None:
    assert ledger.fold_entries(list(reversed(ENTRIES)), 2) == ledger.fold_entries(ENTRIES, 2)
    assert ledger.fold_entries(ENTRIES[:-1], 2)["checksum"] != ledger.fold_entries(ENTRIES, 2)["checksum"]


def test_a_poison_entry_always_fails_the_fold() -> None:
    with pytest.raises(ledger.PoisonEntry):
        ledger.fold_entries([*ENTRIES, ledger.Entry("p", 5, "poison", 0)], 1)


def test_every_version_registers_as_an_extension() -> None:
    for version in (1, 2, 3):
        (registration,) = RuntimeExtensions((ledger.extension(version),)).projection_workers()
        assert registration.definition.version == version
        assert registration.semantic_hash == f"stress-ledger-v{version}"


@pytest.mark.parametrize(
    ("namespace", "account", "answer"),
    [("ns-1", "acct-017", None), ("ns-0", "acct-013", "retire"), ("ns-1", "acct-013", "migrate"),
     ("ns-1", "acct-019", ["migrate"]), ("ns-2", "acct-001", "migrate")],
)
def test_the_upgrade_policy(namespace, account, answer) -> None:
    token = SimpleNamespace(target=SimpleNamespace(namespace=namespace, subject_id=account))
    assert roles._policy("ledger")(token) == answer
