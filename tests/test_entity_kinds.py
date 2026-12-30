"""E1 part A: typed entity kinds and MENHIR_ENTITY_TYPES forwarding (offline)."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from menhir.config import MemorySettings
from menhir.config.feature_flags import FEATURES
from menhir.domain.entity_kinds import (
    ENTITY_KINDS,
    KIND_LABELS,
    Device,
    Event,
    Media,
    Organization,
    Person,
    Place,
    Plan,
    Product,
    Project,
    Service,
    kind_for_labels,
)
from menhir.infrastructure.graphiti_client import GraphitiClient

pytestmark = pytest.mark.unit

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)

EXPECTED_ORDER = [
    "Person", "Organization", "Place", "Project", "Device",
    "Service", "Product", "Media", "Event", "Plan",
]

EXPECTED_DOCSTRINGS = {
    "Person": "A specific human being, named or described by their relation to someone (for example 'my brother'). Not a group or category of people, such as 'birth mothers' or 'appraisers'. Use the person's name exactly as it appears in the text, including generated identifiers; never replace it with a generic word such as 'user'.",
    "Organization": "A specific company, team, club, school or government body, named or identified by its tie to someone (for example 'my company' or 'her adoption agency'). Not a generic category of businesses or people, such as 'insurance companies' or 'antique dealers'.",
    "Place": "A physical or geographic location such as a city, address, building, room or region.",
    "Project": "A piece of ongoing work with a goal, such as a software project, home renovation or research effort.",
    "Device": "A physical piece of hardware or equipment, such as a computer, phone, GPU, router or appliance.",
    "Service": "An online service, platform, API, hosted application or subscription.",
    "Product": "A purchasable item or product line referred to as something bought, sold or owned, when it is not better described as a device.",
    "Media": "A creative work such as a game, show, film, book, song or album.",
    "Event": "Something that happens at a particular time, such as a meeting, trip, release, outage or appointment.",
    "Plan": "An intended future action or arrangement that has not happened yet.",
}

EXPECTED_CLASSES = {
    "Person": Person,
    "Organization": Organization,
    "Place": Place,
    "Project": Project,
    "Device": Device,
    "Service": Service,
    "Product": Product,
    "Media": Media,
    "Event": Event,
    "Plan": Plan,
}


def test_exactly_ten_kinds_in_order() -> None:
    assert list(ENTITY_KINDS) == EXPECTED_ORDER
    assert ENTITY_KINDS == EXPECTED_CLASSES
    assert KIND_LABELS == frozenset(EXPECTED_ORDER)
    assert len(ENTITY_KINDS) == 10


def test_every_kind_has_docstring_and_no_fields() -> None:
    for name, cls in ENTITY_KINDS.items():
        assert cls.__doc__ == EXPECTED_DOCSTRINGS[name]
        assert cls.__doc__ and cls.__doc__.strip()
        assert cls.model_fields == {}


def test_kind_for_labels() -> None:
    assert kind_for_labels(["Entity", "Person"]) == "person"
    assert kind_for_labels(["Entity"]) is None
    assert kind_for_labels(["Entity", "Device", "Person"]) == "person"
    assert kind_for_labels([]) is None
    assert kind_for_labels(["Plan", "Event"]) == "event"


def test_feature_flag_registration() -> None:
    flag = FEATURES["entity_types_mode"]
    assert flag.setting == "entity_types_mode"
    assert flag.env_var == "MENHIR_ENTITY_TYPES"
    assert flag.default == "off"
    assert flag.category == "runtime"
    assert flag.description == (
        "Typed entity extraction (off | on): pass Menhir entity kinds to Graphiti extraction."
    )
    # Typed extraction changes what is extracted, so it changes what recall returns.
    assert flag.recall_affecting is True


def test_settings_default_off_and_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MENHIR_ENTITY_TYPES", raising=False)
    assert MemorySettings.from_env().entity_types_mode == "off"
    monkeypatch.setenv("MENHIR_ENTITY_TYPES", "on")
    assert MemorySettings.from_env().entity_types_mode == "on"
    monkeypatch.setenv("MENHIR_ENTITY_TYPES", " ON ")
    assert MemorySettings.from_env().entity_types_mode == "on"
    monkeypatch.setenv("MENHIR_ENTITY_TYPES", "off")
    assert MemorySettings.from_env().entity_types_mode == "off"


def test_settings_invalid_value_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MENHIR_ENTITY_TYPES", "maybe")
    with pytest.raises(ValueError, match="MENHIR_ENTITY_TYPES"):
        MemorySettings.from_env()


_NOT_PASSED = object()


def _accepting_client(captured: dict, entity_types_mode: str = "off") -> GraphitiClient:
    native = AsyncMock()
    native.driver = SimpleNamespace()

    async def add_episode(*, name, episode_body, source_description, reference_time,
                          group_id="", entity_types=_NOT_PASSED, **kwargs):
        captured["entity_types"] = entity_types
        captured["kwargs"] = kwargs
        captured["name"] = name
        return SimpleNamespace(episode=SimpleNamespace(uuid="ep-1"), edges=[])

    native.add_episode = add_episode
    return GraphitiClient(client=native, entity_types_mode=entity_types_mode)


def _lacking_client(captured: dict, entity_types_mode: str = "off") -> GraphitiClient:
    native = AsyncMock()
    native.driver = SimpleNamespace()

    async def add_episode(*, name, episode_body, source_description, reference_time,
                          group_id=""):
        captured["called"] = True
        captured["name"] = name
        return SimpleNamespace(episode=SimpleNamespace(uuid="ep-1"), edges=[])

    native.add_episode = add_episode
    return GraphitiClient(client=native, entity_types_mode=entity_types_mode)


async def _add(client: GraphitiClient) -> object:
    return await client.add_episode(
        name="t", episode_body="x", source_description="u",
        reference_time=NOW, group_id="g",
    )


async def test_flag_on_without_parameter_passes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The once-per-process warning flag is module state; reset it so this test cannot
    # be silenced by (or silence) another test in the same process.
    monkeypatch.setattr("menhir.infrastructure.graphiti_client_add_episode._ENTITY_TYPES_UNSUPPORTED_WARNED", False)
    captured: dict = {}
    await _add(_lacking_client(captured, entity_types_mode="on"))
    assert captured["called"] is True
    from menhir.infrastructure import graphiti_client_add_episode

    assert graphiti_client_add_episode._ENTITY_TYPES_UNSUPPORTED_WARNED is True


async def test_flag_on_passes_entity_types(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("menhir.infrastructure.graphiti_client_add_episode._ENTITY_TYPES_UNSUPPORTED_WARNED", False)
    captured: dict = {}
    await _add(_accepting_client(captured, entity_types_mode="on"))
    assert captured["entity_types"] == ENTITY_KINDS
    assert "entity_types" not in captured["kwargs"]


async def test_flag_off_passes_no_entity_types(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("menhir.infrastructure.graphiti_client_add_episode._ENTITY_TYPES_UNSUPPORTED_WARNED", False)
    captured: dict = {}
    await _add(_accepting_client(captured, entity_types_mode="off"))
    assert captured["entity_types"] is _NOT_PASSED


async def test_flag_default_off_passes_no_entity_types(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("menhir.infrastructure.graphiti_client_add_episode._ENTITY_TYPES_UNSUPPORTED_WARNED", False)
    captured: dict = {}
    await _add(_accepting_client(captured))
    assert captured["entity_types"] is _NOT_PASSED


async def test_environment_is_not_read_per_episode(monkeypatch: pytest.MonkeyPatch) -> None:
    # Settings are read once and plumbed in; a mid-process env change must not flip extraction.
    monkeypatch.setattr("menhir.infrastructure.graphiti_client_add_episode._ENTITY_TYPES_UNSUPPORTED_WARNED", False)
    monkeypatch.setenv("MENHIR_ENTITY_TYPES", "on")
    captured: dict = {}
    await _add(_accepting_client(captured, entity_types_mode="off"))
    assert captured["entity_types"] is _NOT_PASSED


def test_from_settings_carries_entity_types_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    class _CapturingGraphiti:
        def __init__(self, uri=None, *, edge_expiry_hook=None, preserved_edge_attributes=None,
                     **kwargs) -> None:
            pass

    monkeypatch.setattr("menhir.infrastructure.graphiti_client_construction.Graphiti", _CapturingGraphiti)
    wrapper = GraphitiClient.from_settings_with_capabilities(
        MemorySettings(entity_types_mode="on"), graph_driver=object()
    )
    assert wrapper.entity_types_mode == "on"
    assert GraphitiClient.from_settings_with_capabilities(
        MemorySettings(), graph_driver=object()
    ).entity_types_mode == "off"
