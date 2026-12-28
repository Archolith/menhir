"""The web explorer is gone: no route, no setting, and a start-up note for a server that still asks."""

from __future__ import annotations

import ast
import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import menhir
from menhir.api import server
from menhir.config import MemorySettings, feature_flags
from menhir.config.feature_flags import (
    RETIRED,
    warn_removed_surfaces_enabled,
    warn_retired_settings_set_false,
)
from menhir.core import bootstrap

pytestmark = pytest.mark.unit

_ENV = "MENHIR_EXPLORER_ENABLED"
_SRC = Path(menhir.__file__).parent


@pytest.mark.parametrize("key", ["", "secret"])
@pytest.mark.parametrize("path", ["/explorer", "/explorer/api/features", "/explorer/static/explorer.js"])
def test_no_explorer_path_answers_even_with_the_old_setting_on(monkeypatch, path: str, key: str) -> None:
    monkeypatch.setenv(_ENV, "true")
    app = server.create_app(settings=MemorySettings(api_key=key))
    # No lifespan: routing alone decides, so no database is needed.
    client = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))
    assert client.get(path, headers={"Authorization": f"Bearer {key}"} if key else {}).status_code == 404


def test_the_settings_are_retired(monkeypatch) -> None:
    monkeypatch.setenv(_ENV, "true")
    assert not hasattr(MemorySettings.from_env(), "explorer_enabled")
    assert {"explorer_enabled", _ENV, "MENHIR_BENCH_RESULTS_ROOT"} <= RETIRED.keys()


@pytest.mark.parametrize("value", ["true", "1", " YES "])
def test_a_server_that_still_turns_it_on_is_told_once_by_name(caplog, value: str) -> None:
    with caplog.at_level(logging.WARNING, logger=feature_flags.logger.name):
        assert warn_removed_surfaces_enabled({_ENV: value, "MENHIR_OTHER": "true"}) == [_ENV]
    (record,) = caplog.records
    assert "explorer was removed" in record.getMessage() and "review_candidate" in record.getMessage()


@pytest.mark.parametrize("value", ["false", "0", "off", ""])
def test_leaving_it_off_is_silent(caplog, value: str) -> None:
    # Off is what the server does now, so neither retired-setting warning applies.
    with caplog.at_level(logging.WARNING, logger=feature_flags.logger.name):
        assert warn_removed_surfaces_enabled({_ENV: value}) == []
        assert warn_retired_settings_set_false({_ENV: value}) == []
    assert caplog.records == []


def test_start_up_runs_the_check(monkeypatch) -> None:
    class Reached(Exception):
        pass

    def reached() -> None:
        raise Reached

    monkeypatch.setattr(bootstrap, "warn_removed_surfaces_enabled", reached)
    with pytest.raises(Reached):
        bootstrap.build_memory_services(MemorySettings())


def test_the_server_does_not_import_the_labs() -> None:
    importers = []
    for path in _SRC.rglob("*.py"):
        if path.parent == _SRC / "explorer":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = (
                [node.module or ""] if isinstance(node, ast.ImportFrom)
                else [alias.name for alias in node.names] if isinstance(node, ast.Import)
                else []
            )
            importers += [str(path) for name in names if name.startswith("menhir.explorer")]
    assert importers == []
