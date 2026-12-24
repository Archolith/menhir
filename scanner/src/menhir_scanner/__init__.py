"""Local project graph preview, without the server runtime."""

from pathlib import Path

from .snapshot.observation_scan import encode_project


def preview(path: Path) -> bytes:
    """Return the exact structural observation JSON without contacting a server."""
    return encode_project(path)
