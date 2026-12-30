"""Shared runtime state and helper utilities."""

from __future__ import annotations

import asyncio
import threading
from dataclasses import dataclass, field, fields
from typing import TYPE_CHECKING

from menhir.config import MemorySettings, redact_uri_credentials
from menhir.core.reader_identity import normalize_reader_id
from menhir.core.runtime_preflight import RuntimeCapabilities
from menhir.domain.bootstrap_scope import bootstrap_selection
from menhir.services import MaintenanceScheduler

if TYPE_CHECKING:
    from menhir.core.bootstrap import BuildArtifacts
    from menhir.domain.session import MemorySession
    from menhir.extensions import RuntimeExtensions

_BootstrapReceiptKey = tuple[str, str, str | None]


@dataclass
class RuntimeState:
    """Typed runtime state container."""

    built: object | None = None
    session: object | None = None
    scheduler: MaintenanceScheduler | None = None
    init_task: asyncio.Task[tuple[object, object]] | None = None
    init_extensions: RuntimeExtensions | None = None
    startup_runtime_task: asyncio.Task[None] | None = None
    orphan_recovery_task: asyncio.Task[None] | None = None
    unmatched_history_clear_task: asyncio.Task[None] | None = None
    self_release_task: asyncio.Task[None] | None = None
    keyword_warm_task: asyncio.Task[None] | None = None
    shutdown_task: asyncio.Task[None] | None = None
    flagged_bootstrap_reads: dict[_BootstrapReceiptKey, str] = field(default_factory=dict)
    _flagged_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    capabilities: RuntimeCapabilities | None = None

    def clear_all(self) -> None:
        self.built = None
        self.session = None
        self.scheduler = None
        self.init_task = None
        self.init_extensions = None
        self.startup_runtime_task = None
        self.orphan_recovery_task = None
        self.unmatched_history_clear_task = None
        self.self_release_task = None
        self.keyword_warm_task = None
        self.shutdown_task = None
        with self._flagged_lock:
            self.flagged_bootstrap_reads = {}
        self.capabilities = None

    def __getitem__(self, key: str) -> object:
        if not hasattr(self, key):
            raise KeyError(key)
        value = getattr(self, key)
        if value is None:
            raise KeyError(key)
        return value

    def __setitem__(self, key: str, value: object) -> None:
        if not hasattr(self, key):
            raise KeyError(key)
        setattr(self, key, value)

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and hasattr(self, key) and getattr(self, key) is not None

    def get(self, key: str, default: object = None) -> object:
        if not hasattr(self, key):
            return default
        value = getattr(self, key)
        return default if value is None else value

    def clear(self) -> None:
        self.clear_all()

    def items(self) -> list[tuple[str, object]]:
        return [(f.name, getattr(self, f.name)) for f in fields(self)]

    def __iter__(self):
        return iter(self.items())

    def update(self, values: object) -> None:
        items = values.items() if hasattr(values, "items") else values
        for key, value in items:
            self[key] = value


@dataclass
class RuntimeContext:
    """Holds all runtime state for a menhir process."""

    built: BuildArtifacts
    session: MemorySession
    scheduler: MaintenanceScheduler | None = None
    capabilities: RuntimeCapabilities | None = None


_state = RuntimeState()
_init_lock = asyncio.Lock()


def _graphiti_search_driver(built: object) -> tuple[object, object] | None:
    """The Graphiti driver and its search operations, or None when Graphiti is unavailable."""
    graphiti = getattr(getattr(built, "graphiti_client", None), "client", None)
    driver = getattr(graphiti, "driver", None)
    if driver is None:
        return None
    return driver, getattr(driver, "search_ops", None)


def _annotate_runtime_failures(failures: list[str], settings: MemorySettings) -> list[str]:
    annotated: list[str] = []
    for failure in failures:
        if failure == "Neo4j connectivity check failed.":
            annotated.append(
                f"{failure} Expected {redact_uri_credentials(settings.neo4j_uri)}. "
                "Start Docker and the menhir-neo4j container (`menhir up --compose-neo4j`)."
            )
            continue
        annotated.append(failure)
    return annotated


def _bootstrap_receipt_key(
    reader_id: str, workspace: str | None, namespace: str | None = None
) -> _BootstrapReceiptKey:
    """Identify one bootstrap receipt slot (CF-238).

    The tuple is (reader, bootstrap selection, tenant). `namespace` is part of the KEY, not only
    of the version string it stores: without it two clients pinned to different silos share one
    slot under the same reader id, and each one's record overwrites the other's, so both are
    told to bootstrap again forever. Keeping it in the version as well is what stops the
    opposite failure -- a receipt reported as fresh for content the client never saw.

    Every caller must build the key from the SAME inputs. Folding a namespace into the
    `workspace` argument on one side and not the other produces two different slots, which is
    the shape of the defect this replaced.
    """
    normalized_reader_id = normalize_reader_id(reader_id)
    selection_key, _ = bootstrap_selection(workspace)
    # Use structural identity and the exact resolved filter. Omission is not
    # an explicitly scoped empty silo, and a named backend filter is exact.
    return normalized_reader_id, selection_key, namespace


def _remember_flagged_bootstrap_read(
    reader_id: str,
    flagged_version: str,
    workspace: str | None = None,
    namespace: str | None = None,
) -> None:
    receipt_key = _bootstrap_receipt_key(reader_id, workspace, namespace)
    with _state._flagged_lock:
        _state.flagged_bootstrap_reads[receipt_key] = str(flagged_version)


def _has_recent_flagged_bootstrap_read(
    reader_id: str,
    flagged_version: str,
    workspace: str | None = None,
    namespace: str | None = None,
) -> bool:
    receipt_key = _bootstrap_receipt_key(reader_id, workspace, namespace)
    with _state._flagged_lock:
        last_seen_version = _state.flagged_bootstrap_reads.get(receipt_key)
    return last_seen_version is not None and last_seen_version == str(flagged_version)
