"""Envelope validation for staged observations.

The envelope is the client-supplied context that travels with an observation upload:
host label, client root, optional name and scan start time. It is stored on the
principal-owned upload record and handed to the apply backend; it is never used to
read the client filesystem.

There is no existing project-name rule in this repo; the name rule below is the
envelope's own rule, not a reuse of any archive or graph naming rule.
"""

from __future__ import annotations

import re
import socket
from dataclasses import dataclass

from menhir.infrastructure.project_identity_binding import remote_host

_HOST_LABEL_ERROR = "observation.host_label"
_ROOT_PATH_ERROR = "observation.root_path"
_NAME_ERROR = "observation.name"
_SCAN_STARTED_AT_ERROR = "observation.scan_started_at"

_NAME_RE = re.compile(r"[A-Za-z0-9._-]{1,128}")


class EnvelopeError(ValueError):
    """A refused envelope field, carrying a stable code and message."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ObservationEnvelope:
    """Normalized client context for one observation upload."""

    host_label: str
    root_path: str
    name: str
    scan_started_at: int


def default_host_label() -> str:
    """A sanitized, lowercase hostname guaranteed to satisfy :func:`remote_host`.

    Invalid characters become ``-``, leading non-alphanumerics are stripped, the
    result is truncated to 64 characters, and an empty result falls back to
    ``client``. ``remote_host`` accepts exactly ``[a-z0-9][a-z0-9.-]{0,63}``.
    """

    sanitized = re.sub(r"[^a-z0-9.-]", "-", socket.gethostname().lower())
    stripped = sanitized.lstrip("-.")
    label = stripped[:64] or "client"
    remote_host(label)  # raise only if something is fundamentally wrong
    return label


def _default_name(root_path: str) -> str:
    stripped = root_path.rstrip("/\\")
    return stripped.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]


def validate_envelope(
    host_label: str,
    root_path: str,
    scan_started_at: int,
    name: str | None = None,
) -> ObservationEnvelope:
    """Validate and normalize an observation envelope.

    Raises :class:`EnvelopeError` with one of the ``observation.*`` codes.
    """
    try:
        remote_host(host_label)
    except ValueError as exc:
        raise EnvelopeError(_HOST_LABEL_ERROR, str(exc)) from exc

    if type(root_path) is not str or not root_path:
        raise EnvelopeError(_ROOT_PATH_ERROR, "root_path must be a non-empty string")
    if len(root_path) > 1024:
        raise EnvelopeError(_ROOT_PATH_ERROR, "root_path must be at most 1024 characters")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in root_path):
        raise EnvelopeError(_ROOT_PATH_ERROR, "root_path must not contain control characters")

    if name is None or name == "":
        name = _default_name(root_path)
    if type(name) is not str or not _NAME_RE.fullmatch(name) or name in (".", ".."):
        raise EnvelopeError(_NAME_ERROR, "name must match [A-Za-z0-9._-]{1,128} and not be '.' or '..'")

    if type(scan_started_at) is not int or isinstance(scan_started_at, bool) or scan_started_at <= 0:
        raise EnvelopeError(_SCAN_STARTED_AT_ERROR, "scan_started_at must be a positive int")

    return ObservationEnvelope(
        host_label=host_label,
        root_path=root_path,
        name=name,
        scan_started_at=scan_started_at,
    )
