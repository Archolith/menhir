"""Local project graph preview, without the server runtime."""

from pathlib import Path

from .snapshot.observation import encode_observation
from .snapshot.observation_scan import scan_observation


def preview(path: Path) -> bytes:
    """Return the exact structural observation JSON without contacting a server."""
    return encode_observation(scan_observation(path))
