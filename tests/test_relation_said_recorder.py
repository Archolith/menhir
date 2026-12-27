"""E2d part 3: ``SurfaceRecorder`` records the relation said on the surface (offline)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from menhir.infrastructure.mention_surfaces import SurfaceRecorder

pytestmark = pytest.mark.unit


class _FakeExtractedNode:
    def __init__(self, name: str, labels: list[str] | None = None, uuid: str = "extracted-1"):
        self.name = name
        self.labels = labels or []
        self.uuid = uuid
        self.attributes: dict[str, Any] = {}


def test_relation_said_gets_r_key() -> None:
    recorder = SurfaceRecorder()
    recorder.record(_FakeExtractedNode("my brother", ["Entity", "Person"]), "uuid-1")
    (surface,) = recorder.surfaces_by_uuid()["uuid-1"]
    assert json.loads(surface) == {"k": "person", "r": "brother", "s": "my brother"}
    # keys stay sorted and separators stay compact.
    assert surface == '{"k":"person","r":"brother","s":"my brother"}'


def test_plain_name_has_no_r_key() -> None:
    recorder = SurfaceRecorder()
    recorder.record(_FakeExtractedNode("Sam", ["Entity", "Person"]), "uuid-1")
    (surface,) = recorder.surfaces_by_uuid()["uuid-1"]
    assert json.loads(surface) == {"k": "person", "s": "Sam"}
    assert '"r"' not in surface


def test_self_marker_skip_unchanged() -> None:
    recorder = SurfaceRecorder()
    recorder.record(_FakeExtractedNode("MenhirCurrentSpeaker_x", ["Entity", "Person"]), "uuid-1")
    recorder.record(_FakeExtractedNode("menhirinferreduser_y", ["Entity", "Person"]), "uuid-2")
    assert recorder.surfaces_by_uuid() == {}


def test_eight_surface_cap_unchanged() -> None:
    recorder = SurfaceRecorder()
    for i in range(10):
        recorder.record(_FakeExtractedNode(f"name{i}", ["Entity", "Person"]), "uuid-1")
    assert len(recorder.surfaces_by_uuid()["uuid-1"]) == 8


def test_relation_and_plain_surfaces_coexist() -> None:
    recorder = SurfaceRecorder()
    recorder.record(_FakeExtractedNode("Sam", ["Entity", "Person"]), "uuid-1")
    recorder.record(_FakeExtractedNode("my brother", ["Entity", "Person"]), "uuid-1")
    surfaces = recorder.surfaces_by_uuid()["uuid-1"]
    assert json.loads(surfaces[1]) == {"k": "person", "r": "brother", "s": "my brother"}
    assert json.loads(surfaces[0]) == {"k": "person", "s": "Sam"}
