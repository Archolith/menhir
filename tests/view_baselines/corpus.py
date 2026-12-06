"""Fixed inputs for the frozen View baselines (#727 A0, #576 M0).

Everything here is deterministic: fixed namespaces, subject uuids (uuid5, or the namespace's canonical self for "me"), fixed episode ids, fixed
UTC datetimes. Every assertion of one subject has a DISTINCT `valid_at`, so no fold tie is ever
broken by an `assertion_id` (random in live runs). `Spec` is the single source for both the offline
fold rows (`offline_rows`) and the live planted `TypedAssertion`s (`typed_assertions`).

Namespaces:
  a0-base-a       base corpus, rebuilt with counting ON (match off)
  a0-base-b       the same corpus under different subject uuids, rebuilt with counting OFF
  a0-count-match  counted-only corpus, rebuilt with counting ON and count_match=True
The modes are the stored tests'; the recall harness rebuilds a0-base-a keyed as recall reads it.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from menhir.domain.fold_algebra import Event

NS_A = "a0-base-a"
NS_B = "a0-base-b"
NS_MATCH = "a0-count-match"
NAMESPACES = (NS_A, NS_B, NS_MATCH)

_BASE = uuid.UUID("a0a0a0a0-0000-4000-8000-000000000727")

AS_OF = datetime(2026, 6, 1, tzinfo=timezone.utc)
LEARNED_AT = "2026-06-01T00:00:00+00:00"
SOURCE = "a0-baseline"


def subject_uuid(namespace: str, name: str) -> str:
    # "me" is the namespace's canonical self, the subject a first-person question resolves to (#1185).
    if name == "me":
        from menhir.domain.self_identity import self_uuid_for_namespace

        return self_uuid_for_namespace(namespace)
    return str(uuid.uuid5(_BASE, f"{namespace}/{name}"))


def episode_id(namespace: str, label: str) -> str:
    return f"{namespace}-ep-{label}"


def _d(day: str) -> str:
    return f"{day}T00:00:00+00:00"


@dataclass(frozen=True)
class Spec:
    label: str
    subject: str            # "me" or "cat"
    attribute: str
    value_kind: str
    operation: str
    value: Any
    valid_at: str
    scope: str = ""
    unit: str = ""
    importance: str = ""
    count_object: str = ""
    count_item: str = ""
    count_action: str = ""
    perceiver_version: str = "v1"
    claim_ordinal: int = 0
    episode_label: str = ""  # shares one episode (turn) between specs when set


_BASE_SPECS: tuple[Spec, ...] = (
    # owned count: supersession, a back-dated absolute, then a delta after the anchor
    Spec("own20", "me", "owned", "count", "absolute", 20, _d("2026-01-01")),
    Spec("own37", "me", "owned", "count", "absolute", 37, _d("2026-02-01")),
    Spec("own25-backdated", "me", "owned", "count", "absolute", 25, _d("2026-01-15")),
    Spec("own-delta", "me", "owned", "count", "delta", 3, _d("2026-03-01")),
    # retraction: an absolute then an expire on a distinct slot -> Expiry, no View
    Spec("wake-set", "me", "wake", "clock_time", "absolute", "07:30", _d("2026-01-10")),
    Spec("wake-expire", "me", "wake", "clock_time", "expire", "07:30", _d("2026-02-10")),
    # a live slot that stays: bedtime
    Spec("bed", "me", "bedtime", "clock_time", "absolute", "23:00", _d("2026-01-12")),
    # one attribute, two units (distinct slots) and two scopes (distinct slots)
    Spec("weight-kg", "me", "weight", "measurement", "absolute", 80, _d("2026-01-05"), unit="kg"),
    Spec("weight-lb", "me", "weight", "measurement", "absolute", 176, _d("2026-01-06"), unit="lb"),
    Spec("goal-gym", "me", "goal", "count", "absolute", 4, _d("2026-01-07"), scope="gym"),
    Spec("goal-run", "me", "goal", "count", "absolute", 2, _d("2026-01-08"), scope="run"),
    # money slot with a delta; and a delta-only slot that abstains (no anchor)
    Spec("budget", "me", "budget", "money", "absolute", Decimal("500.00"), _d("2026-01-09"), unit="usd"),
    Spec("budget-delta", "me", "budget", "money", "delta", Decimal("-45.50"), _d("2026-02-09"), unit="usd"),
    Spec("lonely-delta", "me", "savings", "count", "delta", 5, _d("2026-01-20")),
    # a second subject
    Spec("cat-age", "cat", "age", "count", "absolute", 3, _d("2026-01-03")),
    Spec("cat-weight", "cat", "weight", "measurement", "absolute", 4, _d("2026-01-04"), unit="kg"),
    # counted occurrences: tracked, routine; a slot with an absolute reset; money occurrences
    Spec("museum1", "me", "museum_visits", "count", "occurrence", 1, _d("2026-01-21"),
         importance="tracked", count_object="museum", count_item="Louvre", count_action="visited"),
    Spec("museum2", "me", "museum_visits", "count", "occurrence", 1, _d("2026-01-22"),
         importance="tracked", count_object="museum", count_item="Orsay", count_action="visited"),
    Spec("museum3", "me", "museum_visits", "count", "occurrence", 2, _d("2026-01-23"),
         importance="routine", count_object="museum", count_item="Prado", count_action="visited"),
    # two occurrences in ONE turn (same episode): per-turn dedup keeps the larger
    Spec("museum4a", "me", "museum_visits", "count", "occurrence", 1, _d("2026-01-24"),
         importance="tracked", count_object="museum", count_item="Tate", count_action="visited",
         episode_label="museum-turn", claim_ordinal=0),
    Spec("museum4b", "me", "museum_visits", "count", "occurrence", 2, "2026-01-24T01:00:00+00:00",
         importance="tracked", count_object="museum", count_item="Tate Modern", count_action="visited",
         episode_label="museum-turn", claim_ordinal=1),
    Spec("gym1", "me", "gym_sessions", "count", "occurrence", 1, _d("2026-01-25"),
         importance="notable", count_object="gym session", count_action="did"),
    Spec("gym-reset", "me", "gym_sessions", "count", "absolute", 10, _d("2026-01-26")),
    Spec("gym2", "me", "gym_sessions", "count", "occurrence", 1, _d("2026-01-27"),
         importance="notable", count_object="gym session", count_action="did"),
    Spec("concert1", "me", "concert_spend", "money", "occurrence", Decimal("60.00"), _d("2026-01-28"),
         unit="usd", importance="tracked", count_object="concert ticket", count_action="bought"),
    Spec("concert2", "me", "concert_spend", "money", "occurrence", Decimal("75.50"), _d("2026-01-29"),
         unit="usd", importance="tracked", count_object="concert ticket", count_action="bought"),
    # routine-only occurrences never materialize a counted View
    Spec("walk1", "me", "dog_walks", "count", "occurrence", 1, _d("2026-01-30"),
         importance="routine", count_object="dog walk", count_action="did"),
)

# counted-only corpus for match mode: same object family reached through two attributes/actions
_MATCH_SPECS: tuple[Spec, ...] = (
    Spec("kit-bought1", "me", "bought_kits", "count", "occurrence", 1, _d("2026-02-01"),
         importance="tracked", count_object="model kit", count_item="Spitfire", count_action="bought"),
    Spec("kit-finished1", "me", "finished_kits", "count", "occurrence", 1, _d("2026-02-02"),
         importance="tracked", count_object="model kits", count_item="Spitfire", count_action="finished"),
    Spec("kit-bought2", "me", "bought_kits", "count", "occurrence", 1, _d("2026-02-03"),
         importance="notable", count_object="model kit", count_item="Zero", count_action="bought"),
    Spec("museum-m1", "me", "museum_visits", "count", "occurrence", 1, _d("2026-02-04"),
         importance="tracked", count_object="museum", count_item="Louvre", count_action="visited"),
    Spec("museum-m2", "me", "museum_visits", "count", "occurrence", 1, _d("2026-02-05"),
         importance="tracked", count_object="museum", count_item="Orsay", count_action="visited"),
    Spec("spend-m1", "me", "concert_spend", "money", "occurrence", Decimal("20.00"), _d("2026-02-06"),
         unit="usd", importance="tracked", count_object="concert ticket", count_action="bought"),
)

SPECS: dict[str, tuple[Spec, ...]] = {
    NS_A: _BASE_SPECS,
    NS_B: _BASE_SPECS,
    NS_MATCH: _MATCH_SPECS,
}

SUBJECT_DISPLAY = {"me": "me", "cat": "cat"}


def subjects(namespace: str) -> list[str]:
    """Subject names present in a namespace, in first-appearance order."""
    seen: list[str] = []
    for s in SPECS[namespace]:
        if s.subject not in seen:
            seen.append(s.subject)
    return seen


def _episode_of(namespace: str, spec: Spec) -> str:
    return episode_id(namespace, spec.episode_label or spec.label)


def episodes(namespace: str) -> list[str]:
    out: list[str] = []
    for s in SPECS[namespace]:
        ep = _episode_of(namespace, s)
        if ep not in out:
            out.append(ep)
    return out


def _stated_span(spec: Spec) -> str:
    return f"{spec.subject} {spec.attribute} {spec.operation} {spec.value}"


def offline_rows(namespace: str, subject: str) -> list[dict[str, Any]]:
    """Rows shaped like `TypedAssertionRepository.assertions_for_entity` for one subject."""
    rows: list[dict[str, Any]] = []
    for s in SPECS[namespace]:
        if s.subject != subject:
            continue
        ep = _episode_of(namespace, s)
        rows.append({
            "assertion_id": f"{namespace}:{s.label}",
            "claim_key": f"{namespace}:{s.label}:claim",
            "subject_uuid": subject_uuid(namespace, s.subject),
            "subject_display": SUBJECT_DISPLAY[s.subject],
            "namespace": namespace,
            "attribute": s.attribute, "scope": s.scope, "value_kind": s.value_kind, "unit": s.unit,
            "operation": s.operation, "value": s.value, "value_json": None,
            "stated_span": _stated_span(s),
            "episode_uuid": ep, "source_episode_uuid": ep, "turn_id": "", "grounding_id": ep,
            "valid_at": s.valid_at, "learned_at": LEARNED_AT, "time_basis": "explicit",
            "evidence_tier": "agent", "perceiver_version": s.perceiver_version,
            "absolute_semantics": "ordinary", "importance": s.importance,
            "count_object": s.count_object, "count_item": s.count_item, "count_action": s.count_action,
            "count_status": "", "count_target_id": "", "count_family": "",
            "superseded": False, "binding_pending": False,
        })
    return rows


def typed_assertions(namespace: str) -> list[Any]:
    """Live `TypedAssertion` objects for a namespace (imported lazily: pulls the domain model)."""
    from menhir.domain.typed_assertion import TypedAssertion

    out = []
    for s in SPECS[namespace]:
        out.append(TypedAssertion(
            subject_uuid=subject_uuid(namespace, s.subject),
            subject_display=SUBJECT_DISPLAY[s.subject],
            attribute=s.attribute, scope=s.scope, value_kind=s.value_kind, unit=s.unit,
            operation=s.operation, value=s.value, stated_span=_stated_span(s),
            episode_uuid=_episode_of(namespace, s), valid_at=s.valid_at, learned_at=LEARNED_AT,
            claim_ordinal=s.claim_ordinal, perceiver_version=s.perceiver_version,
            namespace=namespace, importance=s.importance, count_object=s.count_object,
            count_item=s.count_item, count_action=s.count_action,
        ))
    return out


# ---------------------------------------------------------------------------- timeline / counter

TIMELINE_SUBJECT = "me"
TIMELINE_EVENTS: tuple[Event, ...] = (
    Event(when="2026-03-10", kind="acquired", value=1.0, identity="helmet", what="bought a helmet",
          episode_uuid="a0-tl-ep-1"),
    Event(when="2026-01-05", kind="acquired", value=1.0, identity="lights", what="bought lights",
          episode_uuid="a0-tl-ep-2"),
    # equal timestamps, distinct identities
    Event(when="2026-02-14", kind="acquired", value=1.0, identity="chain", what="bought a chain",
          episode_uuid="a0-tl-ep-3"),
    Event(when="2026-02-14", kind="acquired", value=1.0, identity="bell", what="bought a bell",
          episode_uuid="a0-tl-ep-4"),
    # duplicate (when, identity): deduped
    Event(when="2026-03-10", kind="acquired", value=1.0, identity="helmet", what="helmet again",
          episode_uuid="a0-tl-ep-5"),
    Event(when="2026-04-01T09:30:00", kind="acquired", value=1.0, identity="pump", what="bought a pump",
          episode_uuid="a0-tl-ep-6"),
)

def timeline_events(namespace: str) -> list[Event]:
    """The timeline corpus with namespace-scoped episode ids (episodes are never shared across tenants)."""
    return [Event(when=e.when, kind=e.kind, value=e.value, identity=e.identity, what=e.what,
                  episode_uuid=f"{namespace}-{e.episode_uuid}", category=e.category)
            for e in TIMELINE_EVENTS]


COUNTER_SUBJECT = "me"
COUNTER_NAME = "rare coins"
COUNTER_VALUE = 20
COUNTER_VALID_AT = "2026-01-02T00:00:00+00:00"
