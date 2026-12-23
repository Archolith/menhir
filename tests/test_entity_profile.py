"""Offline tests for the computed entity profile (E2c part 2).

The fake adapter exposes ONLY the read methods the profile may use; any other
attribute access raises, so a write or an access touch would fail the test.
Every test names the rule it guards and fails if that rule is removed.
"""

from __future__ import annotations

import dataclasses
import json
import typing
from datetime import datetime, timezone

import pytest

from menhir.domain import entity_profile as ep
from menhir.domain.scalar_changes import EntityValues, ValueChange, slot_changes
from menhir.domain.scalar_state_fold import fold_assertions
from menhir.domain.self_identity import inferred_self_uuid_for_namespace, self_uuid_for_namespace
from menhir.services import entity_profile_service as svc
from menhir.services.entity_profile_service import run_entity_profile

NS = "ns"
NOW = datetime(2026, 6, 1, tzinfo=timezone.utc)
D1 = "2026-01-01T00:00:00+00:00"
D2 = "2026-01-02T00:00:00+00:00"
D2_Z = "2026-01-02T00:00:00Z"
D3 = "2026-01-03T00:00:00+00:00"
D4 = "2026-01-04T00:00:00+00:00"
FUTURE = "2027-01-01T00:00:00+00:00"
SECRET = "AKIA" + "IOSFODNN7EXAMPLE"
SELF_A = self_uuid_for_namespace(NS)
SELF_I = inferred_self_uuid_for_namespace(NS)

READ_METHODS = {
    "resolve_timeline_subject", "fetch_profile_entity", "fetch_profile_facts",
    "fetch_profile_facts_by_uuid", "fetch_fact_conflicts", "fetch_profile_mentions",
    "fetch_mention_bands", "count_current_assertions", "scalar_state_service",
    "fetch_entity_kinds",
}


def entity(uuid="ent-1", name="Rachel", **over):
    row = {
        "uuid": uuid, "name": name, "entity_kind": "person", "is_self": False,
        "entity_role": None, "self_tier": None, "merged_from": [],
    }
    row.update(over)
    return row


def fact(uuid, text, *, src="ent-1", tgt="ent-2", valid_at=D1, invalid_at=None, expired_at=None,
         created_at=D1, reference_time=None, reason=None, by_edge=None, relation="KNOWS",
         src_name="Rachel", tgt_name="Bob", episodes=()):
    return {
        "uuid": uuid, "fact": text, "name": relation, "source_uuid": src, "source_name": src_name,
        "target_uuid": tgt, "target_name": tgt_name, "valid_at": valid_at, "invalid_at": invalid_at,
        "created_at": created_at, "expired_at": expired_at, "reference_time": reference_time,
        "ended_by_reason": reason, "ended_by_episode": None, "ended_by_edge": by_edge,
        "episodes": list(episodes),
    }


def replaced(uuid, text, by_edge, *, invalid_at=D2, reason="newer_candidate", created_at=D1, **kw):
    return fact(uuid, text, invalid_at=invalid_at, expired_at=D3, reason=reason, by_edge=by_edge,
                created_at=created_at, **kw)


def surface(name, episodes, kind="person", **over):
    """One per-(episode, surface) mention row, repeated ``episodes`` times with distinct ids."""
    return [
        {
            "surface": json.dumps({"k": kind, "s": name}, sort_keys=True, separators=(",", ":")),
            "episode_uuid": f"ep-{name}-{i}",
            "first_seen": D1,
            "last_seen": D2,
            **over,
        }
        for i in range(episodes)
    ]


def surface_rows(name, episodes, kind="person"):
    """Alias for ``surface`` that reads as the list of rows it returns."""
    return surface(name, episodes, kind=kind)


def surface_row(name, episodes=1, kind="person"):
    """Legacy single-row builder (count is one observation, not an episode weight)."""
    return {
        "surface": json.dumps({"k": kind, "s": name}, sort_keys=True, separators=(",", ":")),
        "episode_uuid": f"ep-{name}",
        "first_seen": D1,
        "last_seen": D2,
    }


def arow(assertion_id, value, subject="ent-1", *, operation="absolute", valid_at=D1,
         learned_at=None, attribute="mood", value_kind="status", time_basis="explicit",
         absolute_semantics="ordinary"):
    return {
        "assertion_id": assertion_id, "subject_uuid": subject, "subject_display": "x",
        "attribute": attribute, "scope": "", "value_kind": value_kind, "unit": "",
        "operation": operation, "value": value, "valid_at": valid_at,
        "learned_at": learned_at or valid_at, "evidence_tier": "user", "episode_uuid": "ep-1",
        "time_basis": time_basis, "absolute_semantics": absolute_semantics,
    }


class _ValueService:
    def __init__(self, rows_by_uuid):
        self._rows = rows_by_uuid

    def entity_values(self, subject_uuid, *, namespace=None, as_of=None):
        rows = list(self._rows.get(subject_uuid, []))
        return EntityValues(
            result=fold_assertions(rows, as_of=as_of, include_occurrences=False),
            changes=slot_changes(rows, as_of=as_of), rows=rows)


class FakeAdapter:
    """Only the profile's read methods exist; everything else raises."""

    def __init__(self, entities=None, facts=(), by_uuid=(), conflicts=(), mentions=None,
                 assertions=None, pending=0, resolve=None, entity_hook=None, bands=None,
                 entity_kinds=None, kinds_error=None):
        self.entities = dict(entities if entities is not None else {"ent-1": entity()})
        self.facts = list(facts)
        self.by_uuid = {row["uuid"]: row for row in by_uuid}
        self.conflicts = list(conflicts)
        self.mentions = mentions or {"mention_count": 0, "first_seen": None, "last_seen": None,
                                     "surfaces": [], "sampled": False}
        self.assertions = assertions or {}
        self.pending = pending
        self.resolve = resolve
        self.entity_hook = entity_hook
        self.bands = bands or {"mentions": [], "existing_uuids": [], "sampled": False}
        self.entity_kinds = dict(entity_kinds or {})
        self.kinds_error = kinds_error
        self.calls: list[tuple[str, dict]] = []

    def __getattr__(self, name):
        raise AssertionError(f"profile read touched {name}")

    def _log(self, name, **kw):
        self.calls.append((name, kw))

    def count(self, name):
        return sum(1 for call, _ in self.calls if call == name)

    def resolve_timeline_subject(self, *, subject, namespace):
        self._log("resolve_timeline_subject", subject=subject)
        if self.resolve is not None:
            return self.resolve
        return [{"uuid": subject, "name": "x"}] if subject in self.entities else []

    def fetch_profile_entity(self, *, node_uuid, namespace):
        self._log("fetch_profile_entity", node_uuid=node_uuid)
        if self.entity_hook is not None:
            self.entity_hook(self, self.count("fetch_profile_entity"))
        row = self.entities.get(node_uuid)
        return None if row is None else json.loads(json.dumps(row))

    def fetch_profile_facts(self, *, node_uuids, namespace, limit):
        self._log("fetch_profile_facts", node_uuids=list(node_uuids), limit=limit)
        return self.facts[:limit]

    def fetch_profile_facts_by_uuid(self, *, edge_uuids, namespace):
        self._log("fetch_profile_facts_by_uuid", edge_uuids=list(edge_uuids))
        return [self.by_uuid[u] for u in edge_uuids if u in self.by_uuid]

    def fetch_fact_conflicts(self, *, edge_uuids, namespace):
        self._log("fetch_fact_conflicts", edge_uuids=list(edge_uuids))
        return [c for c in self.conflicts
                if c["kept_edge_uuid"] in edge_uuids or c["cause_edge_uuid"] in edge_uuids]

    def fetch_profile_mentions(self, *, node_uuids, namespace, surface_limit):
        self._log("fetch_profile_mentions", node_uuids=list(node_uuids), surface_limit=surface_limit)
        return self.mentions

    def fetch_mention_bands(self, *, node_uuid, namespace, edge_limit=500):
        self._log("fetch_mention_bands", node_uuid=node_uuid, edge_limit=edge_limit)
        return self.bands

    def fetch_entity_kinds(self, uuids, namespace):
        self._log("fetch_entity_kinds", uuids=list(uuids))
        if self.kinds_error is not None:
            raise self.kinds_error
        return {u: self.entity_kinds[u] for u in uuids if u in self.entity_kinds}

    def count_current_assertions(self, subject_uuids, *, namespace=None):
        self._log("count_current_assertions", subject_uuids=list(subject_uuids))
        return self.pending

    def scalar_state_service(self):
        self._log("scalar_state_service")
        return _ValueService(self.assertions)


async def profile(adapter, subject="ent-1", **kw):
    kw.setdefault("now", NOW)
    return await run_entity_profile(adapter, subject=subject, namespace=NS, **kw)


def conflict(kept, cause, kept_by="authority"):
    # The read returns coalesce(kept_by, 'authority'), so the column is always present.
    return {"kept_edge_uuid": kept, "cause_edge_uuid": cause, "kept_by": kept_by, "created_at": D2}


# ---------------------------------------------------------------- classification

async def test_current_facts_are_those_not_expired_and_not_ended_by_now():
    adapter = FakeAdapter(facts=[
        fact("f1", "likes tea"), fact("f2", "will move", invalid_at=FUTURE)])
    result = await profile(adapter)
    assert [f.uuid for f in result.facts] == ["f1", "f2"]
    assert result.past_facts == ()


async def test_ended_when_invalid_at_has_passed_and_not_expired():
    adapter = FakeAdapter(facts=[fact("f1", "likes tea", invalid_at=D2)])
    result = await profile(adapter)
    assert result.facts == ()
    (past,) = result.past_facts
    assert (past.kind, past.changed_at, past.by_uuid, past.by_text) == ("ended", D2, None, None)


@pytest.mark.parametrize("reason", ["newer_candidate", "contradiction"])
async def test_replaced_with_trusted_link_uses_parsed_dates(reason):
    old = replaced("f1", "lives in Paris", "f2", invalid_at=D2, reason=reason)
    new = fact("f2", "lives in Rome", valid_at=D2_Z)  # differently formatted, same instant
    result = await profile(FakeAdapter(facts=[old, new]))
    assert result.past_facts == ()  # shown under the fact that replaced it
    (current,) = result.facts
    (past,) = current.replaces
    assert (past.uuid, past.kind, past.by_uuid, past.by_text) == ("f1", "replaced", "f2",
                                                                 "lives in Rome")
    assert (past.changed_at, past.said_at, past.learned_at) == (D2, None, D3)


async def test_link_cause_date_differs_is_not_current_without_by():
    old = replaced("f1", "lives in Paris", "f2", invalid_at=D2)
    new = fact("f2", "lives in Rome", valid_at=D4)
    result = await profile(FakeAdapter(facts=[old, new]))
    (past,) = result.past_facts
    assert (past.kind, past.by_uuid, past.by_text) == ("not_current", None, None)
    assert result.facts[0].replaces == ()


async def test_link_edge_missing_is_not_current_and_text_nowhere():
    old = replaced("f1", "lives in Paris", "gone")
    adapter = FakeAdapter(facts=[old])  # by-uuid read returns nothing: not visible
    result = await profile(adapter)
    (past,) = result.past_facts
    assert (past.kind, past.by_uuid, past.by_text) == ("not_current", None, None)
    assert ("fetch_profile_facts_by_uuid", {"edge_uuids": ["gone"]}) in adapter.calls


async def test_hidden_replacer_text_never_appears():
    hidden = fact("f2", "SECRET-REPLACER-TEXT", valid_at=D2, src="ent-9")
    old = replaced("f1", "lives in Paris", "f2", invalid_at=D2)
    adapter = FakeAdapter(facts=[old])  # f2 exists in the store but is not returned by any read
    adapter.by_uuid = {}
    result = await profile(adapter)
    assert hidden["fact"] not in repr(result)
    assert result.past_facts[0].kind == "not_current"


async def test_replacer_fetched_by_uuid_when_not_among_rows_read():
    old = replaced("f1", "lives in Paris", "f2", invalid_at=D2)
    far = fact("f2", "lives in Rome", valid_at=D2, src="ent-9", tgt="ent-8")
    adapter = FakeAdapter(facts=[old], by_uuid=[far])
    result = await profile(adapter)
    (past,) = result.past_facts
    assert (past.kind, past.by_uuid, past.by_text) == ("replaced", "f2", "lives in Rome")
    assert [f.uuid for f in result.facts] == []  # the fetched edge is not added to facts


async def test_own_end_is_ended_other_reasons_are_not_current():
    rows = [
        replaced("f1", "a", None, reason="own_end", invalid_at=D2),
        replaced("f2", "b", None, reason="surprise", invalid_at=D2),
        replaced("f3", "c", None, reason=None, invalid_at=D2),
        replaced("f4", "d", "f4", reason="newer_candidate", invalid_at=D2),  # points at itself
    ]
    result = await profile(FakeAdapter(facts=rows))
    kinds = {p.uuid: p.kind for p in result.past_facts}
    assert kinds == {"f1": "ended", "f2": "not_current", "f3": "not_current", "f4": "not_current"}


async def test_not_current_without_invalid_at_has_no_changed_at():
    row = fact("f1", "a", expired_at=D3, reason="surprise")
    (past,) = (await profile(FakeAdapter(facts=[row]))).past_facts
    assert (past.kind, past.changed_at, past.learned_at) == ("not_current", None, D3)


async def test_said_date_only_when_replacer_valid_at_equals_its_own_reference_time():
    old = replaced("f1", "a", "f2", invalid_at=D2)
    said = fact("f2", "b", valid_at=D2, reference_time=D2_Z)
    (past,) = (await profile(FakeAdapter(facts=[old, said]))).facts[0].replaces
    assert (past.changed_at, past.said_at) == (None, D2)


async def test_past_facts_reference_time_does_not_make_a_said_date():
    old = replaced("f1", "a", "f2", invalid_at=D2, reference_time=D2)
    new = fact("f2", "b", valid_at=D2, reference_time=D4)
    (past,) = (await profile(FakeAdapter(facts=[old, new]))).facts[0].replaces
    assert (past.changed_at, past.said_at) == (D2, None)


@pytest.mark.parametrize("mode", ["latest", "all"])
async def test_chain_a_b_c_shows_only_the_direct_replacement(mode):
    a = replaced("fa", "a", "fb", invalid_at=D1)
    b = replaced("fb", "b", "fc", invalid_at=D2, created_at=D2, valid_at=D1)
    c = fact("fc", "c", valid_at=D2, created_at=D3)
    result = await profile(FakeAdapter(facts=[c, b, a]), changes=mode)
    (current,) = result.facts
    assert [p.uuid for p in current.replaces] == ["fb"]
    assert current.replaces[0].by_uuid == "fc"
    assert [p.uuid for p in result.past_facts] == ["fa"]  # A was replaced by B, itself past
    assert result.past_facts[0].by_uuid == "fb"


# ---------------------------------------------------------------- disputes

async def test_dispute_shown_when_both_edges_live_and_both_stay_current():
    rows = [fact("f1", "lives in Paris"), fact("f2", "lives in Rome")]
    adapter = FakeAdapter(facts=rows, conflicts=[conflict("f1", "f2")])
    result = await profile(adapter)
    (dispute,) = result.disputed_facts
    assert (dispute.kept_uuid, dispute.kept_text, dispute.cause_uuid, dispute.cause_text,
            dispute.kept_by) == ("f1", "lives in Paris", "f2", "lives in Rome", "authority")
    assert all(f.disputed for f in result.facts) and len(result.facts) == 2


async def test_dispute_with_expired_side_is_not_shown():
    rows = [fact("f1", "a"), fact("f2", "b", invalid_at=D2)]
    result = await profile(FakeAdapter(facts=rows, conflicts=[conflict("f1", "f2")]))
    assert result.disputed_facts == ()
    assert not result.facts[0].disputed


async def test_dispute_with_hidden_side_is_not_shown():
    adapter = FakeAdapter(facts=[fact("f1", "a")], conflicts=[conflict("f1", "hidden")])
    result = await profile(adapter)
    assert result.disputed_facts == ()
    assert "hidden" not in repr(result)


async def test_dispute_edge_outside_facts_read_is_fetched_if_live_but_never_a_fact():
    far = fact("f9", "far away", src="ent-9", tgt="ent-8")
    adapter = FakeAdapter(facts=[fact("f1", "a")], by_uuid=[far], conflicts=[conflict("f1", "f9")])
    result = await profile(adapter)
    assert [d.cause_text for d in result.disputed_facts] == ["far away"]
    assert [f.uuid for f in result.facts] == ["f1"]


async def test_dispute_edge_outside_facts_read_is_dropped_if_expired():
    far = fact("f9", "far away", src="ent-9", tgt="ent-8", invalid_at=D2)
    adapter = FakeAdapter(facts=[fact("f1", "a")], by_uuid=[far], conflicts=[conflict("f1", "f9")])
    assert (await profile(adapter)).disputed_facts == ()


# ---------------------------------------------------------------- names and mentions

async def test_names_group_sort_and_keep_own_name_even_unrecorded():
    mentions = {"mention_count": 3, "first_seen": D1, "last_seen": D3, "sampled": False, "surfaces": [
        *surface("Rach", 2, "person"), surface_row("Rach", 1, "pet"), *surface("Ray", 2),
        {"surface": "not json", "episode_uuid": "ep-x"},
        {"surface": json.dumps({"k": "x"}), "episode_uuid": "ep-y"},
        {"surface": json.dumps({"k": "x", "s": "  "}), "episode_uuid": "ep-z"},
    ]}
    result = await profile(FakeAdapter(mentions=mentions))
    assert [(n.name, n.count) for n in result.names] == [("Rach", 3), ("Ray", 2), ("Rachel", 0)]
    assert (result.mention_count, result.first_seen, result.last_seen) == (3, D1, D3)


async def test_names_over_twenty_are_reported():
    many = [row for i in range(30) for row in surface(f"n{i:02d}", 1)]
    result = await profile(FakeAdapter(mentions={"mention_count": 1, "first_seen": None,
                                                  "last_seen": None, "sampled": False,
                                                  "surfaces": many}))
    assert len(result.names) == 20 and "names" in result.truncated


async def test_more_than_the_row_cap_is_sampled():
    """More than MENTION_SURFACE_ROWS rows -> ``names_sampled`` set and the exact total kept."""
    rows = [row for i in range(501) for row in surface(f"n{i:03d}", 1)]
    adapter = FakeAdapter(mentions={"mention_count": 10000, "first_seen": D1, "last_seen": D2,
                                    "sampled": True, "surfaces": rows})
    result = await profile(adapter)
    assert result.names_sampled is True
    assert result.mention_count == 10000  # exact total, not the sampled count
    assert "surfaces" in result.truncated
    assert [c for c in adapter.calls if c[0] == "fetch_profile_mentions"][0][1]["surface_limit"] == 500


async def test_one_name_across_many_episodes_groups_to_one_row():
    """A name whose surfaces differ per episode (c/p) is one name, not one row per episode."""
    name_rows = [
        {"surface": json.dumps({"k": "person", "s": "Hank", "b": "high", "c": ["name_exact"],
                                "p": "other-1"}, sort_keys=True),
         "episode_uuid": f"ep-hank-{i}"}
        for i in range(12)
    ]
    second_rows = [
        {"surface": json.dumps({"k": "person", "s": "Hank P.", "b": "medium",
                                "c": ["name_alias"]}, sort_keys=True),
         "episode_uuid": f"ep-hankp-{i}"}
        for i in range(3)
    ]
    mentions = {"mention_count": 15, "first_seen": D1, "last_seen": D4,
                "surfaces": second_rows + name_rows, "sampled": False}
    result = await profile(FakeAdapter(mentions=mentions))
    assert [(n.name, n.count) for n in result.names] == [("Hank", 12), ("Hank P.", 3),
                                                         ("Rachel", 0)]
    assert (result.mention_count, result.first_seen, result.last_seen) == (15, D1, D4)


# ---------------------------------------------------------------- identity + attribution

def band_surface(name, band, reasons=(), proposed=None, kind="person"):
    payload = {"k": kind, "s": name, "b": band}
    if reasons:
        payload["c"] = list(reasons)
    if proposed is not None:
        payload["p"] = proposed
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def band_surface_row(name, band, *, episode, reasons=(), proposed=None, kind="person"):
    return {"surface": band_surface(name, band, reasons, proposed, kind),
            "episode_uuid": episode}


async def test_identity_rollup_counts_flagged_names_and_proposals():
    bands = {
        "mentions": [
            band_surface_row("Hank", "high", episode="ep1", reasons=("name_exact",)),
            band_surface_row("Hank P.", "medium", episode="ep2", reasons=("name_alias",),
                             proposed="other-1"),
            band_surface_row("Hank", "low", episode="ep3", reasons=("name_near",),
                             proposed="other-gone"),
        ],
        "existing_uuids": ["other-1"],
        "sampled": False,
    }
    result = await profile(FakeAdapter(bands=bands))
    identity = result.identity
    assert identity is not None
    assert (identity.high, identity.medium, identity.low) == (1, 1, 1)
    # Latest band per name: Hank's newest row is high (ep1), Hank P. is medium.
    assert identity.flagged_names == ("Hank P.",)
    # The dangling proposal is dropped; the surviving one is kept.
    assert identity.proposed_merges == ("other-1",)


async def test_identity_rollup_reads_the_real_backend_band_shape():
    """The backend returns one row per episode with a ``surfaces`` list; the roll-up flattens it."""
    bands = {
        "mentions": [
            {"episode_uuid": "ep1",
             "surfaces": [band_surface("Hank", "high"), band_surface("Hank P.", "medium")]},
        ],
        "existing_uuids": [],
        "sampled": False,
    }
    result = await profile(FakeAdapter(bands=bands))
    identity = result.identity
    assert identity is not None
    assert (identity.high, identity.medium) == (1, 1)
    assert identity.flagged_names == ("Hank P.",)


async def test_unscored_fact_keeps_a_null_attribution_only_when_something_is_scored():
    """Scored bands present -> an unscored fact's ``attribution`` is null, not absent; no bands
    anywhere -> the key is absent from the payload entirely."""
    facts = [fact("f1", "Hank works at Acme", valid_at=D2, episodes=["ep-unscored"])]
    bands = {
        "mentions": [band_surface_row("Hank", "high", episode="ep1")],
        "existing_uuids": [],
        "sampled": False,
    }
    scored = await profile(FakeAdapter(facts=facts, bands=bands))
    assert scored.facts[0].attribution is None
    assert svc.profile_payload(scored)["facts"][0]["attribution"] is None
    unscored = await profile(FakeAdapter(facts=facts))
    assert "attribution" not in svc.profile_payload(unscored)["facts"][0]


async def test_no_scored_surface_means_no_identity_key():
    """No band anywhere -> ``identity`` is None and the payload has no ``identity`` key."""
    adapter = FakeAdapter(mentions={"mention_count": 1, "first_seen": D1, "last_seen": D2,
                                    "sampled": False,
                                    "surfaces": [{"surface": json.dumps({"k": "person",
                                                                        "s": "Hank"}),
                                                  "episode_uuid": "ep1"}]})
    result = await profile(adapter)
    assert result.identity is None
    payload = svc.profile_payload(result)
    assert "identity" not in payload
    assert "names_sampled" not in payload
    assert list(payload["facts"]) == [] and "attribution" not in json.dumps(payload)


async def test_self_proposal_is_dropped():
    """A proposal naming the entity itself is never surfaced (e.g. after a self-merge)."""
    bands = {
        "mentions": [band_surface_row("Hank", "low", episode="ep1", proposed="ent-1")],
        "existing_uuids": ["ent-1"],
        "sampled": False,
    }
    result = await profile(FakeAdapter(bands=bands))
    assert result.identity is not None
    assert result.identity.proposed_merges == ()


async def test_fact_attribution_is_the_best_band_on_its_episodes():
    """A fact backed by a medium and a high episode takes high; an unscored fact takes None."""
    facts = [
        fact("f1", "Hank lives in Rome", valid_at=D2, episodes=["ep-medium", "ep-high"]),
        fact("f2", "Hank works at Acme", valid_at=D3, episodes=["ep-unscored"]),
    ]
    bands = {
        "mentions": [
            band_surface_row("Hank", "medium", episode="ep-medium"),
            band_surface_row("Hank", "high", episode="ep-high"),
            band_surface_row("Hank", "medium", episode="ep-other"),
        ],
        "existing_uuids": [],
        "sampled": False,
    }
    result = await profile(FakeAdapter(facts=facts, bands=bands))
    by_uuid = {f.uuid: f for f in result.facts}
    assert by_uuid["f1"].attribution == "high"
    assert by_uuid["f2"].attribution is None
    # Unscored attribution is dropped from the payload; the scored one is kept.
    payload = svc.profile_payload(result)
    payload_facts = {f["uuid"]: f for f in payload["facts"]}
    assert payload_facts["f1"]["attribution"] == "high"
    assert payload_facts["f2"]["attribution"] is None


async def test_past_fact_carries_attribution_too():
    old = replaced("fold", "Hank lived in Paris", "fnew", invalid_at=D2, episodes=["ep1"])
    new = fact("fnew", "Hank lives in Rome", valid_at=D2, episodes=["ep1"])
    bands = {
        "mentions": [band_surface_row("Hank", "low", episode="ep1")],
        "existing_uuids": [],
        "sampled": False,
    }
    result = await profile(FakeAdapter(facts=[old, new], bands=bands))
    (current,) = result.facts
    (past,) = current.replaces
    assert past.attribution == "low"


# ---------------------------------------------------------------- self tiers

def _self_adapter(facts, assertions=None, **kw):
    entities = {
        SELF_A: entity(SELF_A, "Me", is_self=True, self_tier="anchored"),
        SELF_I: entity(SELF_I, "me", is_self=True, self_tier="inferred"),
    }
    return FakeAdapter(entities=entities, facts=facts, assertions=assertions, **kw)


async def test_self_tiers_are_tagged_and_values_never_merged():
    facts = [
        fact("fa", "anchored fact", src=SELF_A),
        fact("fi", "inferred fact", src=SELF_I),
        fact("fb", "both tiers", src=SELF_A, tgt=SELF_I),
    ]
    assertions = {SELF_A: [arow("a1", "calm", SELF_A)], SELF_I: [arow("i1", "tense", SELF_I)]}
    adapter = _self_adapter(facts, assertions)
    result = await profile(adapter, subject=SELF_A)
    assert {f.uuid: f.tier for f in result.facts} == {"fa": "anchored", "fi": "inferred",
                                                      "fb": "anchored"}
    assert [(v.tier, v.value) for v in result.values] == [("anchored", "calm"), ("inferred", "tense")]
    mention_calls = [c[1] for c in adapter.calls if c[0] == "fetch_profile_mentions"]
    assert mention_calls == [{"node_uuids": [SELF_A], "surface_limit": 500}]  # subject tier only
    assert adapter.count("fetch_profile_facts") == 1


async def test_replacement_across_tiers_still_lands_in_replaces():
    old = replaced("f1", "old", "f2", src=SELF_I)
    new = fact("f2", "new", valid_at=D2, src=SELF_A)
    result = await profile(_self_adapter([old, new]), subject=SELF_A)
    (current,) = result.facts
    assert current.tier == "anchored"
    assert [(p.uuid, p.tier) for p in current.replaces] == [("f1", "inferred")]


async def test_self_dispute_takes_the_kept_facts_tier():
    rows = [fact("f1", "a", src=SELF_I), fact("f2", "b", src=SELF_A)]
    result = await profile(_self_adapter(rows, conflicts=[conflict("f1", "f2")]), subject=SELF_A)
    assert [d.tier for d in result.disputed_facts] == ["inferred"]


async def test_non_self_subject_has_no_tier_and_one_entity_read_group():
    adapter = FakeAdapter(facts=[fact("f1", "a")])
    result = await profile(adapter)
    assert result.facts[0].tier is None
    assert {c[1]["node_uuid"] for c in adapter.calls if c[0] == "fetch_profile_entity"} == {"ent-1"}


# ---------------------------------------------------------------- consistency

def _hook_rename_during_first_pass(times):
    def hook(adapter, call_no):
        # Reads 1-2 are the first pass (before, after); change the entity between them.
        if call_no == 2 and times >= 1:
            adapter.entities["ent-1"] = entity(name="Renamed1")
        if call_no == 4 and times >= 2:
            adapter.entities["ent-1"] = entity(name="Renamed2")
    return hook


async def test_entity_change_during_read_causes_exactly_one_reread_then_complete():
    adapter = FakeAdapter(facts=[fact("f1", "a")], entity_hook=_hook_rename_during_first_pass(1))
    result = await profile(adapter)
    assert adapter.count("fetch_profile_facts") == 2
    assert result.state_incomplete is False and result.name == "Renamed1"


async def test_entity_changing_again_returns_state_incomplete_without_third_pass():
    adapter = FakeAdapter(facts=[fact("f1", "a")], entity_hook=_hook_rename_during_first_pass(2))
    result = await profile(adapter)
    assert adapter.count("fetch_profile_facts") == 2
    assert result.state_incomplete is True


async def test_entity_gone_on_reread_is_unknown_subject():
    def hook(adapter, call_no):
        if call_no == 2:
            adapter.entities["ent-1"] = entity(name="Renamed1")
        if call_no == 3:
            adapter.entities.pop("ent-1")
    with pytest.raises(ValueError, match="unknown subject"):
        await profile(FakeAdapter(facts=[], entity_hook=hook))


async def test_pending_rebind_after_merge_is_state_incomplete():
    entities = {"ent-1": entity(merged_from=["old-1"])}
    adapter = FakeAdapter(entities=entities, facts=[fact("f1", "a", src="old-1")], pending=2)
    result = await profile(adapter)
    assert result.state_incomplete is True
    assert [c[1] for c in adapter.calls if c[0] == "count_current_assertions"] == [
        {"subject_uuids": ["old-1"]}]
    assert [c[1]["node_uuids"] for c in adapter.calls if c[0] == "fetch_profile_facts"] == [
        ["ent-1", "old-1"]]
    adapter.pending = 0
    assert (await profile(adapter)).state_incomplete is False


async def test_no_merge_means_no_pending_count_read():
    adapter = FakeAdapter(facts=[])
    assert (await profile(adapter)).state_incomplete is False
    assert adapter.count("count_current_assertions") == 0


# ---------------------------------------------------------------- caps and modes

def _many_replaced():
    rows = [fact("fc", "current", valid_at=D2, created_at=D4)]
    rows += [replaced(f"fo{i}", f"old{i}", "fc", invalid_at=D2, created_at=f"2026-01-0{i + 1}T00:00:00+00:00")
             for i in range(2)]
    return rows


async def test_latest_caps_replaces_first_then_cut_fact_still_shows_in_past_facts():
    result = await profile(FakeAdapter(facts=_many_replaced()), changes="latest")
    (current,) = result.facts
    assert [p.uuid for p in current.replaces] == ["fo0"]  # equal dates: uuid order
    assert [p.uuid for p in result.past_facts] == ["fo1"]
    assert result.truncated == ("replaces",)


async def test_all_mode_shows_every_replaced_fact_once_and_reports_nothing():
    result = await profile(FakeAdapter(facts=_many_replaced()), changes="all")
    (current,) = result.facts
    assert [p.uuid for p in current.replaces] == ["fo0", "fo1"]
    assert result.past_facts == () and result.truncated == ()


async def test_latest_past_facts_cap_is_ten_and_all_shows_every_one():
    rows = [fact(f"p{i:02d}", f"t{i}", invalid_at=D2, created_at=f"2026-01-{i + 1:02d}T00:00:00+00:00")
            for i in range(11)]
    latest = await profile(FakeAdapter(facts=rows), changes="latest")
    assert len(latest.past_facts) == 10 and latest.truncated == ("past_facts",)
    allm = await profile(FakeAdapter(facts=rows), changes="all")
    assert len(allm.past_facts) == 11 and allm.truncated == ()


async def test_facts_cap_drops_the_extra_row_before_classifying():
    rows = [fact(f"f{i:03d}", f"t{i}") for i in range(200)]
    rows.append(fact("extra", "EXTRA-ROW-TEXT", expired_at=D3))
    adapter = FakeAdapter(facts=rows)
    result = await profile(adapter)
    # 200 current facts to one endpoint also truncate the relation list (cap 50), so the
    # additive "relations" flag joins "facts" here.
    assert len(result.facts) == 200 and result.truncated == ("facts", "relations")
    assert "EXTRA-ROW-TEXT" not in repr(result) and result.past_facts == ()
    assert [c[1]["limit"] for c in adapter.calls if c[0] == "fetch_profile_facts"] == [201]


# ---------------------------------------------------------------- values

def _value_history():
    return [arow("a1", "calm", valid_at=D1), arow("a2", "tense", valid_at=D2),
            arow("a3", "happy", valid_at=D3)]


async def test_values_carry_since_and_latest_vs_all_changes():
    adapter = FakeAdapter(assertions={"ent-1": _value_history()})
    latest = await profile(adapter, changes="latest")
    (value,) = latest.values
    assert (value.value, value.since, value.tier, value.evidence_tier, value.basis) == (
        "happy", D3, None, "user", "stated")
    assert [c.previous_value for c in value.changes] == ["tense"]
    assert latest.truncated == ("changes",)
    allm = await profile(adapter, changes="all")
    assert [c.previous_value for c in allm.values[0].changes] == ["tense", "calm"]
    assert allm.truncated == ()


async def test_all_mode_reports_a_value_history_longer_than_the_change_cap():
    rows = [arow(f"a{i:02d}", f"mood-{i}", valid_at=f"2026-01-{i + 1:02d}T00:00:00+00:00")
            for i in range(22)]
    result = await profile(FakeAdapter(assertions={"ent-1": rows}), changes="all")
    (value,) = result.values
    assert value.value == "mood-21" and len(value.changes) == 20
    assert result.truncated == ("changes",)


async def test_ended_value_and_disputed_value():
    rows = [arow("a1", "calm"), arow("e1", "calm", operation="expire", valid_at=D2),
            arow("b1", "x", attribute="job", valid_at=D2), arow("b2", "y", attribute="job",
                                                               valid_at=D2)]
    result = await profile(FakeAdapter(assertions={"ent-1": rows}))
    (ended,) = result.ended_values
    assert (ended.attribute, ended.last_value, ended.ended_at) == ("mood", "calm", D2)
    (disputed,) = result.disputed_values
    assert (disputed.attribute, disputed.values) == ("job", ("x", "y"))
    assert result.values == ()  # a disputed slot has no current value


def test_value_without_known_start_has_no_since():
    rows = [arow("a1", "calm")]
    entity_values = EntityValues(result=fold_assertions(rows, as_of=NOW, include_occurrences=False),
                                 changes={}, rows=rows)  # e.g. a counted-only slot
    values, _, _, cut = ep.build_values(entity_values)
    assert values[0].since is None and cut is False


# ---------------------------------------------------------------- honest dates (D1)

async def test_explicit_basis_dates_since_and_ended_at():
    # A value whose causing row is explicit: `since` carries the date, no said field.
    rows = [arow("a1", "calm", valid_at=D1, time_basis="explicit")]
    values, _, _, _ = ep.build_values(EntityValues(
        result=fold_assertions(rows, as_of=NOW, include_occurrences=False),
        changes=slot_changes(rows, as_of=NOW), rows=rows))
    assert (values[0].since, values[0].since_said_at) == (D1, None)


async def test_episode_reference_basis_dates_since_said_at_only():
    # A row dated only when it was said: never shown as a change date.
    rows = [arow("a1", "calm", valid_at=D1, time_basis="episode_reference")]
    values, _, _, _ = ep.build_values(EntityValues(
        result=fold_assertions(rows, as_of=NOW, include_occurrences=False),
        changes=slot_changes(rows, as_of=NOW), rows=rows))
    assert (values[0].since, values[0].since_said_at) == (None, D1)


async def test_missing_basis_dates_since_said_at_only():
    # A missing or unknown basis counts as said, never as explicit.
    for basis in (None, "world"):
        row = arow("a1", "calm", valid_at=D1, time_basis=basis)
        row.pop("time_basis", None) if basis is None else None
        rows = [row]
        values, _, _, _ = ep.build_values(EntityValues(
            result=fold_assertions(rows, as_of=NOW, include_occurrences=False),
            changes=slot_changes(rows, as_of=NOW), rows=rows))
        assert (values[0].since, values[0].since_said_at) == (None, D1), basis


async def test_explicit_basis_dates_ended_at():
    rows = [arow("a1", "calm", valid_at=D1),
            arow("e1", "calm", operation="expire", valid_at=D2, time_basis="explicit")]
    result = await profile(FakeAdapter(assertions={"ent-1": rows}))
    (ended,) = result.ended_values
    assert (ended.ended_at, ended.ended_said_at) == (D2, None)


async def test_episode_reference_basis_dates_ended_said_at_only():
    rows = [arow("a1", "calm", valid_at=D1),
            arow("e1", "calm", operation="expire", valid_at=D2,
                 time_basis="episode_reference")]
    result = await profile(FakeAdapter(assertions={"ent-1": rows}))
    (ended,) = result.ended_values
    assert (ended.ended_at, ended.ended_said_at) == (None, D2)


async def test_missing_basis_dates_ended_said_at_only():
    for basis in (None, "world"):
        expire = arow("e1", "calm", operation="expire", valid_at=D2, time_basis=basis)
        expire.pop("time_basis", None) if basis is None else None
        rows = [arow("a1", "calm", valid_at=D1), expire]
        result = await profile(FakeAdapter(assertions={"ent-1": rows}))
        (ended,) = result.ended_values
        assert (ended.ended_at, ended.ended_said_at) == (None, D2), basis


# ---------------------------------------------------------------- scrub

async def test_secrets_scrubbed_everywhere_text_is_returned():
    s = SECRET
    old = replaced("f1", f"old {s}", "f2", invalid_at=D2, relation=f"REL{s}")
    new = fact("f2", f"new {s}", valid_at=D2, src_name=f"src{s}", tgt_name=f"tgt{s}")
    other = fact("f3", f"other {s}")
    rows = [arow("a1", f"v{s}", valid_at=D1), arow("a2", f"w{s}", valid_at=D2),
            arow("e1", f"w{s}", attribute="gone", operation="expire", valid_at=D2),
            arow("g0", f"v{s}", attribute="gone", valid_at=D1),
            arow("b1", f"x{s}", attribute="job", valid_at=D2),
            arow("b2", f"y{s}", attribute="job", valid_at=D2)]
    adapter = FakeAdapter(
        entities={"ent-1": entity(name=f"Name{s}")}, facts=[old, new, other],
        conflicts=[conflict("f2", "f3")], assertions={"ent-1": rows},
        mentions={"mention_count": 1, "first_seen": None, "last_seen": None, "sampled": False,
                  "surfaces": [*surface(f"alias{s}", 1)]})
    result = await profile(adapter, changes="all")
    text = repr(result)
    assert s not in text and "[REDACTED" in text
    assert result.facts[0].replaces[0].by_text.startswith("new [REDACTED")
    assert result.disputed_facts and "[REDACTED" in result.disputed_facts[0].kept_text
    assert any("[REDACTED" in n.name for n in result.names)
    assert result.values[0].changes[0].previous_value.startswith("v[REDACTED")


async def test_scrub_failure_raises(monkeypatch):
    def boom(_text):
        raise RuntimeError("scan failed")
    monkeypatch.setattr(svc, "redact", boom)
    with pytest.raises(RuntimeError, match="scan failed"):
        await profile(FakeAdapter(facts=[fact("f1", "a")]))


EXPECTED_UNSCRUBBED = frozenset({
    "uuid", "source_uuid", "target_uuid", "by_uuid", "kept_uuid", "cause_uuid", "assertion_id",
    "valid_at", "changed_at", "said_at", "learned_at", "ended_at", "since", "first_seen",
    "last_seen", "kind", "tier", "evidence_tier", "basis", "value_kind", "kept_by", "truncated",
    "since_said_at", "ended_said_at", "attribution", "proposed_merges",
    "role", "source", "holder_is_self_entity", "to_self", "current", "fact_uuid",
    "other_uuid", "episodes", "until",
})


def _build(tp):
    origin = typing.get_origin(tp)
    if tp is str or tp is typing.Any or (origin is typing.Union and str in typing.get_args(tp)) \
            or str(tp) in ("str | None",):
        return "x " + SECRET
    if origin is tuple:
        return (_build(typing.get_args(tp)[0]),)
    if dataclasses.is_dataclass(tp):
        return _build_dc(tp)
    if tp is bool:
        return False
    if tp is int:
        return 1
    return None


def _build_dc(cls):
    hints = typing.get_type_hints(cls)
    return cls(**{f.name: _build(hints[f.name]) for f in dataclasses.fields(cls)})


def _walk(node, seen):
    if dataclasses.is_dataclass(node):
        for f in dataclasses.fields(node):
            _walk_field(node, f.name, getattr(node, f.name), seen)
    elif isinstance(node, tuple):
        for item in node:
            _walk(item, seen)


def _walk_field(owner, name, value, seen):
    if isinstance(value, str):
        seen.add((type(owner).__name__, name))
        if name in EXPECTED_UNSCRUBBED:
            assert value == "x " + SECRET
        else:
            assert SECRET not in value, f"{type(owner).__name__}.{name} left unscrubbed"
    elif isinstance(value, tuple) and any(isinstance(item, str) for item in value):
        for item in value:  # e.g. DisputedValue.values
            _walk_field(owner, name, item, seen)
    else:
        _walk(value, seen)


def test_every_text_field_of_the_profile_tree_is_scrubbed_unless_listed():
    assert svc.UNSCRUBBED_FIELDS == EXPECTED_UNSCRUBBED
    sample = _build_dc(ep.EntityProfile)
    scrubbed = svc._scrub(sample)
    seen: set = set()
    _walk(scrubbed, seen)
    names = {name for _, name in seen}
    assert {"text", "name", "by_text", "kept_text", "cause_text", "value", "last_value",
            "previous_value", "attribute"} <= names
    # every str-typed field of every profile dataclass is reached by the walk
    for cls in (ep.PastFact, ep.Fact, ep.Dispute, ep.NameCount, ep.ValueView, ep.EndedValue,
                ep.DisputedValue, ep.EntityProfile, ValueChange):
        for f in dataclasses.fields(cls):
            if "str" in str(typing.get_type_hints(cls)[f.name]) or "Any" in str(
                    typing.get_type_hints(cls)[f.name]):
                assert any(c == cls.__name__ and n == f.name for c, n in seen), (cls, f.name)


# ---------------------------------------------------------------- arguments and read surface

@pytest.mark.parametrize("kwargs", [{"changes": "some"}, {"subject": "  "}, {"subject": ""}])
async def test_bad_arguments_raise_value_error(kwargs):
    with pytest.raises(ValueError):
        await profile(FakeAdapter(), **({"subject": "ent-1"} | kwargs))


async def test_unknown_and_ambiguous_subject_messages():
    with pytest.raises(ValueError, match="^unknown subject$"):
        await profile(FakeAdapter(), subject="nobody")
    two = [{"uuid": "u1", "name": "Rachel"}, {"uuid": "u2", "name": None}]
    entities = {row["uuid"]: row for row in two}
    with pytest.raises(ValueError, match=r"^ambiguous subject; candidates: Rachel \(u1\), u2 \(u2\)$"):
        await profile(FakeAdapter(entities=entities, resolve=two), subject="Rachel")


async def test_only_servable_entities_make_a_name_ambiguous():
    """The timeline resolver also returns retired entities; a profile must neither name them in
    the error nor refuse the one entity it could serve."""
    rows = [{"uuid": "ent-1", "name": "Rachel"}, {"uuid": "gone", "name": "Rachel Erased"}]
    result = await profile(FakeAdapter(resolve=rows), subject="Rachel")
    assert result.uuid == "ent-1"
    with pytest.raises(ValueError, match="^unknown subject$"):
        await profile(FakeAdapter(entities={}, resolve=rows), subject="Rachel")


async def test_ambiguous_subject_message_is_scrubbed():
    rows = {u: {"uuid": u, "name": f"Rachel {SECRET}"} for u in ("u1", "u2")}
    with pytest.raises(ValueError, match="^ambiguous subject") as raised:
        await profile(FakeAdapter(entities=rows, resolve=list(rows.values())), subject="Rachel")
    assert SECRET not in str(raised.value)


def test_rest_models_carry_every_payload_key():
    """A key the response model lacks is silently dropped from the REST answer."""
    from menhir.api import routes_support_recall as models
    from menhir.domain import compact_profile as cp
    from menhir.domain.profile_relations import Relation

    pairs = [
        (ep.EntityProfile, models.EntityProfileResponse),
        (ep.Fact, models.EntityProfileFactResponse),
        (ep.PastFact, models.EntityProfilePastFactResponse),
        (ep.ValueView, models.EntityProfileValueResponse),
        (ep.EndedValue, models.EntityProfileEndedValueResponse),
        (ep.DisputedValue, models.EntityProfileDisputedValueResponse),
        (ep.Dispute, models.EntityProfileDisputeResponse),
        (ep.NameCount, models.EntityProfileNameCountResponse),
        (ValueChange, models.EntityProfileValueChangeResponse),
        (Relation, models.EntityProfileRelationResponse),
        (cp.CompactProfile, models.CompactProfileResponse),
        (cp.CompactRelation, models.CompactProfileRelationResponse),
        (cp.CompactState, models.CompactProfileStateResponse),
        (cp.CompactFact, models.CompactProfileFactResponse),
    ]
    for source, model in pairs:
        missing = {f.name for f in dataclasses.fields(source)} - set(model.model_fields)
        if source in (ep.Fact, ep.PastFact):
            missing.discard("episodes")  # profile_payload never serializes it
        assert not missing, (source.__name__, missing)


async def test_entity_not_visible_is_unknown_subject():
    adapter = FakeAdapter(entities={}, resolve=[{"uuid": "ent-1", "name": "Rachel"}])
    with pytest.raises(ValueError, match="^unknown subject$"):
        await profile(adapter)


async def test_only_read_methods_are_used_and_others_raise():
    adapter = FakeAdapter(
        facts=[fact("f1", "a"), replaced("f2", "b", "f3"), fact("f3", "c", valid_at=D2)],
        conflicts=[conflict("f1", "f3")], assertions={"ent-1": _value_history()})
    await profile(adapter, now=None)  # default now
    assert {name for name, _ in adapter.calls} <= READ_METHODS
    with pytest.raises(AssertionError):
        adapter.touch_last_accessed()


# ---------------------------------------------------------------- REST route (E2d part 1)

PROFILE_RESULT = {
    "uuid": "ent-1", "name": "Rachel", "kind": "person", "is_self": False,
    "names": [{"name": "Rachel", "count": 2}],
    "facts": [], "past_facts": [], "ended_values": [], "disputed_facts": [],
    "disputed_values": [], "mention_count": 1, "first_seen": D1, "last_seen": D2,
    "state_incomplete": False, "truncated": [],
    "values": [{
        "attribute": "mood", "scope": "", "value_kind": "status", "unit": "",
        "value": "calm", "since_said_at": D1, "evidence_tier": "user", "basis": "absolute",
        "changes": [],
    }],
}


class _ProfileBackend:
    def __init__(self, result=None, error=None):
        self._result = result
        self._error = error
        self.calls: list[dict] = []

    async def get_entity_profile(self, **kwargs):
        self.calls.append(kwargs)
        if self._error is not None:
            raise self._error
        return self._result


def _profile_app(backend, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from menhir.api import routes_recall
    from menhir.api.routes import router

    app = FastAPI()
    app.include_router(router)
    monkeypatch.setattr(routes_recall, "_get_backend", lambda _request: backend)
    return TestClient(app)


def test_rest_profile_happy_path_returns_profile_json(monkeypatch):
    backend = _ProfileBackend(result=PROFILE_RESULT)
    resp = _profile_app(backend, monkeypatch).post(
        "/api/entities/profile", json={"subject": "Rachel"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["uuid"] == "ent-1" and body["name"] == "Rachel"
    assert body["values"][0]["value"] == "calm"
    # exclude_none: the honesty fields are present as said-only, ended_at is omitted.
    assert body["values"][0]["since_said_at"] == D1 and "since" not in body["values"][0]
    assert backend.calls[0]["subject"] == "Rachel" and backend.calls[0]["changes"] == "latest"


def test_rest_profile_bad_changes_is_a_client_error(monkeypatch):
    backend = _ProfileBackend(result=PROFILE_RESULT)
    resp = _profile_app(backend, monkeypatch).post(
        "/api/entities/profile", json={"subject": "Rachel", "changes": "bad"})
    # Rejected by the request model before the backend is reached.
    assert resp.status_code == 422 and not backend.calls


@pytest.mark.parametrize("message", ["unknown subject", "ambiguous subject; candidates: a (u1)"])
def test_rest_profile_unknown_and_ambiguous_are_client_errors(monkeypatch, message):
    backend = _ProfileBackend(error=ValueError(message))
    resp = _profile_app(backend, monkeypatch).post(
        "/api/entities/profile", json={"subject": "Rachel"})
    assert resp.status_code == 422 and message in resp.json()["detail"]


def test_rest_profile_namespace_pin_overrides_caller_namespace(monkeypatch):
    backend = _ProfileBackend(result=PROFILE_RESULT)
    monkeypatch.setattr(
        "menhir.api.routes_support_core.get_pinned_namespace", lambda _settings=None: "pinned-ns")
    resp = _profile_app(backend, monkeypatch).post(
        "/api/entities/profile", json={"subject": "Rachel", "namespace": "caller-ns"})
    assert resp.status_code == 200
    assert backend.calls[0]["namespace"] == "pinned-ns"


def test_rest_profile_without_pin_uses_caller_namespace(monkeypatch):
    backend = _ProfileBackend(result=PROFILE_RESULT)
    monkeypatch.setattr(
        "menhir.api.routes_support_core.get_pinned_namespace", lambda _settings=None: "")
    resp = _profile_app(backend, monkeypatch).post(
        "/api/entities/profile", json={"subject": "Rachel", "namespace": "caller-ns"})
    assert resp.status_code == 200 and backend.calls[0]["namespace"] == "caller-ns"


# ---------------------------------------------------------------- MCP tool + registries

class _ToolBackend:
    def __init__(self, result=None, error=None):
        self._result = result
        self._error = error
        self.calls: list[dict] = []

    async def get_entity_profile(self, **kwargs):
        self.calls.append(kwargs)
        if self._error is not None:
            raise self._error
        return self._result


async def test_mcp_profile_payload_is_the_profile_json(monkeypatch):
    from menhir.mcp.tools.recall.get_entity_profile import GetEntityProfileTool

    backend = _ToolBackend(result=PROFILE_RESULT)
    tool = GetEntityProfileTool()
    monkeypatch.setattr(tool, "get_backend", lambda: backend)
    payload = json.loads(await tool.endpoint(subject="Rachel"))
    assert payload["uuid"] == "ent-1" and payload["values"][0]["value"] == "calm"
    assert backend.calls[0]["subject"] == "Rachel"


async def test_mcp_profile_value_error_is_a_client_error(monkeypatch):
    from menhir.mcp.tools.recall.get_entity_profile import GetEntityProfileTool
    from tests.mcp.error_contract import error_of

    backend = _ToolBackend(error=ValueError("unknown subject"))
    tool = GetEntityProfileTool()
    monkeypatch.setattr(tool, "get_backend", lambda: backend)
    error = error_of(await tool.execute(subject="nobody"),
                     code="invalid_argument", tool="get_entity_profile")
    assert "unknown subject" in error["message"]


def test_registered_in_recall_tools():
    from menhir.mcp.tools.recall import RECALL_TOOLS

    assert any(getattr(t, "name", "") == "get_entity_profile" for t in RECALL_TOOLS)


def test_tool_policy_attributes():
    from menhir.mcp.contracts import ToolScope
    from menhir.mcp.tools.recall.get_entity_profile import GetEntityProfileTool

    tool = GetEntityProfileTool()
    assert tool.scope == ToolScope.NAMESPACED
    assert tool.required_tier == "readonly"
    assert tool.oauth_scopes == ("menhir:read",)
    assert tool.read_only_hint is True
    assert tool.destructive_hint is False


def test_in_agent_allowed_tools():
    from menhir.access_contract import AGENT_ALLOWED_TOOLS

    assert "get_entity_profile" in AGENT_ALLOWED_TOOLS


def test_in_feature_taxonomy():
    from menhir.explorer.feature_taxonomy import PARENTS

    assert "get_entity_profile" in PARENTS["retrieve"]


def test_in_backend_methods():
    from menhir.api.routes_support import _BACKEND_METHODS

    assert "get_entity_profile" in _BACKEND_METHODS


def test_route_is_mapped_to_the_tool():
    from menhir.api.route_tools import REST_ROUTE_TOOLS

    assert REST_ROUTE_TOOLS[("POST", "/api/entities/profile")] == "get_entity_profile"


def test_core_at_catalog_six():
    from menhir.mcp.tool_profiles import CATALOG_VERSION, CORE, TOOL_PROFILE

    assert CATALOG_VERSION >= 6
    assert TOOL_PROFILE["get_entity_profile"] == (CORE, 6)


def test_a_policy_pinned_to_catalog_five_withholds_get_entity_profile():
    """The committed v3 fixture is pinned below the build catalog: the new tool is withheld."""
    from pathlib import Path

    from menhir.api.client_policy import load_client_policy
    from menhir.mcp.tool_profiles import CATALOG_VERSION, production_tool_tiers

    if CATALOG_VERSION <= 5:
        pytest.skip("build catalog is not newer than 5")
    v3 = Path(__file__).resolve().parent / "fixtures" / "client-policy.v3.synthetic.json"
    payload = json.loads(v3.read_text(encoding="utf-8"))
    assert payload["profile_catalog"] == 5
    authority = load_client_policy(
        str(v3), payload["canonical_digest"], tool_catalog=frozenset(production_tool_tiers()))
    # An operator client with every profile still does not get a tool newer than its pin.
    codex = "https://menhir.example.com/oauth/client-metadata/agent-smith.json?client=codex"
    policy = authority.clients[codex]
    assert "get_entity_profile" not in policy.allowed_tools
    assert "get_entity_profile" in policy.denied_tools


# ---------------------------------------------------------------- namespace resolution (E2d fix 2)

def _runtime_for_profile(adapter):
    from types import SimpleNamespace

    from menhir.core.backend_runtime import RuntimeProvider
    from menhir.domain.session import new_session

    return RuntimeProvider(SimpleNamespace(graph_adapter=adapter), new_session("u"))


async def _profile_namespace_seen(monkeypatch, namespace):
    """Call RuntimeProvider.get_entity_profile and capture the namespace run_entity_profile saw."""
    from menhir.services import entity_profile_service as svc

    class _Captured(Exception):
        def __init__(self, ns):
            self.namespace = ns

    async def fake_run(adapter, *, subject, namespace, changes="latest", **_kw):
        raise _Captured(namespace)

    monkeypatch.setattr(svc, "run_entity_profile", fake_run)
    backend = _runtime_for_profile(object())
    try:
        await backend.get_entity_profile(subject="Rachel", namespace=namespace)
    except _Captured as exc:
        return exc.namespace
    raise AssertionError("run_entity_profile was not called")


@pytest.mark.parametrize("namespace", [None, "", "default", "my-silo"])
async def test_none_namespace_reads_the_namespace_recall_timeline_would_use(monkeypatch, namespace):
    """get_entity_profile must resolve the namespace through the same function as recall_timeline
    (optional_recall_namespace), so an omitted or alias namespace means the same silo on both."""
    from menhir.domain.namespace import optional_recall_namespace

    assert await _profile_namespace_seen(monkeypatch, namespace) == optional_recall_namespace(
        namespace
    )


async def test_none_namespace_stays_global_not_default(monkeypatch):
    """Omission keeps the opt-in isolation contract: None is not silently scoped to 'default'."""
    assert await _profile_namespace_seen(monkeypatch, None) is None


async def test_default_alias_resolves_to_the_default_namespace(monkeypatch):
    """An explicit default alias ('default' or '') names the default silo, matching recall_timeline."""
    from menhir.domain.namespace import DEFAULT_NAMESPACE

    assert await _profile_namespace_seen(monkeypatch, "default") == DEFAULT_NAMESPACE
    assert await _profile_namespace_seen(monkeypatch, "") == DEFAULT_NAMESPACE


def test_mcp_profile_pin_cannot_read_another_namespace(monkeypatch):
    """A client pinned to one namespace cannot profile another namespace's entity through MCP:
    the pin is forced onto the tool call before the endpoint runs."""
    monkeypatch.setattr("menhir.mcp.contracts_tool.get_pinned_namespace", lambda: "pinned-ns")
    monkeypatch.setattr("menhir.mcp.contracts_resource.get_pinned_namespace", lambda: "pinned-ns")
    monkeypatch.setattr("menhir.mcp.contracts_scope.get_pinned_namespace", lambda: "pinned-ns")

    from menhir.mcp.tools.recall.get_entity_profile import GetEntityProfileTool

    tool = GetEntityProfileTool()
    # Omitted namespace: the pin supplies it.
    assert tool._apply_pinned_namespace({"subject": "Rachel"})["namespace"] == "pinned-ns"
    # Requested another namespace: the pin wins.
    forced = tool._apply_pinned_namespace({"subject": "Rachel", "namespace": "other-ns"})
    assert forced["namespace"] == "pinned-ns"


def test_rest_profile_pin_cannot_read_another_namespace(monkeypatch):
    """The same containment over REST: get_entity_profile's route resolves the namespace through
    _resolve_namespace, so the server-side pin overrides the request body."""
    from menhir.api import routes_support_core as routes_support

    monkeypatch.setattr(routes_support, "get_pinned_namespace", lambda: "pinned-ns")

    class _Req:
        headers: dict = {}

    assert routes_support._resolve_namespace(_Req(), "other-ns") == "pinned-ns"
    assert routes_support._resolve_namespace(_Req(), None) == "pinned-ns"


def test_get_entity_profile_tool_description_states_the_honest_dates():
    """The client-visible description must explain since/changed_at/ended_at vs *_said_at and
    state_incomplete, so callers do not read a mention time as a change time."""
    from menhir.mcp.tools.recall.get_entity_profile import GetEntityProfileTool

    desc = GetEntityProfileTool.description
    assert "since" in desc and "changed_at" in desc and "ended_at" in desc
    assert "*_said_at" in desc and "mentioned" in desc
    assert "state_incomplete" in desc and "retry later" in desc


# ---------------------------------------------------------------- relations (E4 unit 1c)

def rel_surface(name, role, kind="person"):
    """One mention surface row carrying the canonical relation role under ``r``."""
    return {
        "surface": json.dumps({"k": kind, "s": name, "r": role},
                              sort_keys=True, separators=(",", ":")),
        "episode_uuid": f"ep-{name}",
        "first_seen": D1,
        "last_seen": D2,
    }


def _relations_of(result):
    return {r.label: r for r in result.relations}


async def test_father_of_fact_yields_family_father_relation_from_source_end():
    """profiled(entity) FATHER_OF other -> payload has relations with family:father and the
    holder flag set, and the other side read once through the batch kind read."""
    row = fact("f1", "Sam is Rachel's father", src="ent-1", tgt="ent-9",
               src_name="Rachel", tgt_name="Sam", relation="FATHER_OF")
    adapter = FakeAdapter(facts=[row], entity_kinds={"ent-9": "person"})
    result = await profile(adapter)
    (relation,) = result.relations
    assert relation.label == "family:father"
    assert relation.kind == "family"
    assert relation.holder_is_self_entity is True
    assert relation.other_uuid == "ent-9"
    assert relation.other_name == "Sam"
    payload = svc.profile_payload(result)
    assert payload["relations"][0]["label"] == "family:father"
    assert payload["relations"][0]["episodes"] == []
    # Exactly one kinds read, with the other endpoint.
    assert [c[1]["uuids"] for c in adapter.calls if c[0] == "fetch_entity_kinds"] == [["ent-9"]]


async def test_father_of_fact_from_target_end_holder_flag_clear():
    """other FATHER_OF profiled(entity) -> profiled entity is the target, does not hold it."""
    row = fact("f1", "Sam is Rachel's father", src="ent-9", tgt="ent-1",
               src_name="Sam", tgt_name="Rachel", relation="FATHER_OF")
    adapter = FakeAdapter(facts=[row], entity_kinds={"ent-9": "person"})
    result = await profile(adapter)
    (relation,) = result.relations
    assert relation.label == "family:father"
    assert relation.holder_is_self_entity is False
    assert relation.other_uuid == "ent-9"


async def test_kinds_batch_read_happens_once_and_is_skipped_without_facts():
    row = fact("f1", "x", src="ent-1", tgt="ent-9", relation="FATHER_OF")
    with_facts = FakeAdapter(facts=[row], entity_kinds={"ent-9": "person"})
    await profile(with_facts)
    assert with_facts.count("fetch_entity_kinds") == 1
    empty = FakeAdapter(facts=[])
    result = await profile(empty)
    assert empty.count("fetch_entity_kinds") == 0
    assert result.relations == ()
    assert "relations" not in svc.profile_payload(result)


async def test_fetch_entity_kinds_failure_still_returns_profile_with_unknown_kinds():
    """A failure of the kinds read degrades to an empty mapping, not a failed profile."""
    row = fact("f1", "x", src="ent-1", tgt="ent-9", src_name="Rachel", tgt_name="Sam",
               relation="FATHER_OF")
    adapter = FakeAdapter(facts=[row], kinds_error=RuntimeError("graph down"))
    result = await profile(adapter)
    (relation,) = result.relations
    # Unknown kinds still classify the symmetric social family relation.
    assert relation.label == "family:father"
    assert relation.other_uuid == "ent-9"


async def test_mention_role_surface_yields_a_relation_to_self():
    """A mention surface carrying ``r`` yields a self-anchored relation (to_self=True)."""
    bands = {"mentions": [rel_surface("my brother", "brother")], "existing_uuids": [],
             "sampled": False}
    result = await profile(FakeAdapter(bands=bands))
    (relation,) = result.relations
    assert relation.label == "family:brother"
    assert relation.source == "mention"
    assert relation.to_self is True
    assert relation.holder_is_self_entity is True
    assert relation.other_uuid == SELF_A
    payload = svc.profile_payload(result)
    assert payload["relations"][0]["to_self"] is True
    assert payload["relations"][0]["source"] == "mention"


async def test_relation_raw_and_other_name_are_scrubbed():
    """``raw`` and ``other_name`` run through the same scrub as every other text field."""
    s = SECRET
    row = fact("f1", "x", src="ent-1", tgt="ent-9", src_name="Rachel",
               tgt_name=f"Sam{s}", relation=f"FATHER_OF{s}")
    result = await profile(FakeAdapter(facts=[row]))
    (relation,) = result.relations
    assert s not in relation.raw and "[REDACTED" in relation.raw
    assert s not in relation.other_name and "[REDACTED" in relation.other_name
    # The unscrubbed fixed words and ids survive verbatim.
    assert relation.source == "fact"
    assert relation.other_uuid == "ent-9"
    assert relation.since == D1


async def test_profile_without_relations_has_no_relations_key():
    result = await profile(FakeAdapter(facts=[fact("f1", "likes tea", relation="")]))
    assert result.relations == ()
    payload = svc.profile_payload(result)
    assert "relations" not in payload


async def test_fact_episodes_feed_relation_but_not_the_fact_payload():
    row = fact("f1", "x", src="ent-1", tgt="ent-9", relation="FATHER_OF",
               episodes=["ep-a", "ep-b", "ep-a"])
    result = await profile(FakeAdapter(facts=[row], entity_kinds={"ent-9": "person"}))
    (current,) = result.facts
    assert current.episodes == ("ep-a", "ep-b")  # distinct, in order
    (relation,) = result.relations
    assert relation.episodes == ("ep-a", "ep-b")
    payload = svc.profile_payload(result)
    assert payload["relations"][0]["episodes"] == ["ep-a", "ep-b"]
    assert "episodes" not in payload["facts"][0]  # fact payloads stay unchanged


async def test_fact_episodes_capped_at_ten_distinct():
    many = [f"ep-{i:02d}" for i in range(25)]
    row = fact("f1", "x", src="ent-1", tgt="ent-9", relation="FATHER_OF", episodes=many)
    result = await profile(FakeAdapter(facts=[row]))
    assert result.facts[0].episodes == tuple(many[:10])
    assert result.relations[0].episodes == tuple(many[:10])


# ---------------------------------------------------------------- recall mode (E2 compact)

async def test_recall_mode_uses_small_limits_in_the_single_read_pass():
    """run_entity_profile_recall reads at most RECALL_FACTS facts and RECALL_MENTION_ROWS rows."""
    adapter = FakeAdapter(facts=[fact("f1", "likes tea")])
    await svc.run_entity_profile_recall(adapter, subject="ent-1", namespace=NS, now=NOW)
    assert [c[1]["limit"] for c in adapter.calls if c[0] == "fetch_profile_facts"] == [
        svc.RECALL_FACTS + 1]
    assert [c[1]["surface_limit"] for c in adapter.calls
            if c[0] == "fetch_profile_mentions"] == [svc.RECALL_MENTION_ROWS]
    assert [c[1]["edge_limit"] for c in adapter.calls
            if c[0] == "fetch_mention_bands"] == [svc.RECALL_MENTION_ROWS]


async def test_recall_mode_is_exactly_one_read_pass_even_when_the_entity_changes():
    """No before/after re-read: the entity changing during the read never triggers a second pass."""
    adapter = FakeAdapter(facts=[fact("f1", "a")], entity_hook=_hook_rename_during_first_pass(1))
    await svc.run_entity_profile_recall(adapter, subject="ent-1", namespace=NS, now=NOW)
    assert adapter.count("fetch_profile_facts") == 1
    assert adapter.count("scalar_state_service") == 1


async def test_recall_mode_only_read_methods_are_used_and_others_raise():
    adapter = FakeAdapter(facts=[fact("f1", "a")])
    await svc.run_entity_profile_recall(adapter, subject="ent-1", namespace=NS, now=NOW)
    assert {name for name, _ in adapter.calls} <= READ_METHODS
    with pytest.raises(AssertionError):
        adapter.touch_last_accessed()


async def test_recall_mode_unknown_and_ambiguous_subject_raise_like_the_full_profile():
    with pytest.raises(ValueError, match="^unknown subject$"):
        await svc.run_entity_profile_recall(FakeAdapter(), subject="nobody", namespace=NS, now=NOW)
    two = [{"uuid": "u1", "name": "Rachel"}, {"uuid": "u2", "name": None}]
    entities = {row["uuid"]: row for row in two}
    with pytest.raises(ValueError, match=r"^ambiguous subject; candidates: Rachel \(u1\), u2 \(u2\)$"):
        await svc.run_entity_profile_recall(
            FakeAdapter(entities=entities, resolve=two), subject="Rachel", namespace=NS, now=NOW)


async def test_recall_mode_output_is_scrubbed_like_the_full_profile():
    s = SECRET
    adapter = FakeAdapter(facts=[fact("f1", f"likes {s}")],
                          mentions={"mention_count": 1, "first_seen": D1, "last_seen": D2,
                                    "sampled": False,
                                    "surfaces": [*surface(f"alias{s}", 1)]})
    result = await svc.run_entity_profile_recall(adapter, subject="ent-1", namespace=NS, now=NOW)
    assert s not in repr(result) and "[REDACTED" in repr(result)


async def test_recall_mode_facts_cap_drops_the_extra_row_before_classifying():
    rows = [fact(f"f{i:03d}", f"t{i}") for i in range(svc.RECALL_FACTS)]
    rows.append(fact("extra", "RECALL-EXTRA-ROW", expired_at=D3))
    adapter = FakeAdapter(facts=rows)
    result = await svc.run_entity_profile_recall(adapter, subject="ent-1", namespace=NS, now=NOW)
    assert len(result.facts) == svc.RECALL_FACTS and "facts" in result.truncated
    assert "RECALL-EXTRA-ROW" not in repr(result)
