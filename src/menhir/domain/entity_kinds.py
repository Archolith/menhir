"""Typed entity kinds passed to Graphiti extraction behind MENHIR_ENTITY_TYPES."""

from __future__ import annotations

from collections.abc import Iterable

from pydantic import BaseModel


class Person(BaseModel):
    """A specific human being, named or described by their relation to someone (for example 'my brother'). Not a group or category of people, such as 'birth mothers' or 'appraisers'. Use the person's name exactly as it appears in the text, including generated identifiers; never replace it with a generic word such as 'user'."""


class Organization(BaseModel):
    """A specific company, team, club, school or government body, named or identified by its tie to someone (for example 'my company' or 'her adoption agency'). Not a generic category of businesses or people, such as 'insurance companies' or 'antique dealers'."""


class Place(BaseModel):
    """A physical or geographic location such as a city, address, building, room or region."""


class Project(BaseModel):
    """A piece of ongoing work with a goal, such as a software project, home renovation or research effort."""


class Device(BaseModel):
    """A physical piece of hardware or equipment, such as a computer, phone, GPU, router or appliance."""


class Service(BaseModel):
    """An online service, platform, API, hosted application or subscription."""


class Product(BaseModel):
    """A purchasable item or product line referred to as something bought, sold or owned, when it is not better described as a device."""


class Media(BaseModel):
    """A creative work such as a game, show, film, book, song or album."""


class Event(BaseModel):
    """Something that happens at a particular time, such as a meeting, trip, release, outage or appointment."""


class Plan(BaseModel):
    """An intended future action or arrangement that has not happened yet."""


ENTITY_KINDS: dict[str, type[BaseModel]] = {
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

KIND_LABELS: frozenset[str] = frozenset(ENTITY_KINDS)


def kind_for_labels(labels: Iterable[str]) -> str | None:
    """Lowercase kind name of the first ENTITY_KINDS key present in labels, else None."""
    present = set(labels)
    for name in ENTITY_KINDS:
        if name in present:
            return name.lower()
    return None
