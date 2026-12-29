"""
menhir - Provenance, governed context, and code-impact analysis for coding agents.
"""

from importlib.metadata import PackageNotFoundError, version

from menhir.env_file import install_dotenv_guard

# Before anything can import graphiti_core: graphiti_core up to 0.32.x called a bare
# load_dotenv() at import (1.0.1 does not); the guard stays for any dependency that does.
install_dotenv_guard()

try:
    # Single source of truth: the installed package's own metadata (which
    # setuptools populates from pyproject.toml's [project].version). Avoids
    # the drift a second hardcoded literal here would eventually cause (see
    # SSOT-13: two modules each hardcoded their own, already-diverged
    # version instead of reading this).
    __version__ = version("archolith-menhir")
except PackageNotFoundError:
    # Not installed (e.g. running from a source checkout without `pip install -e .`).
    __version__ = "0.0.0-dev"
