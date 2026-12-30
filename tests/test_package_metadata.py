"""Installed-distribution metadata must match the public package contract."""

from importlib.metadata import version

import pytest

import menhir


@pytest.mark.unit
def test_runtime_version_uses_distribution_metadata() -> None:
    assert menhir.__version__ == version("archolith-menhir")
