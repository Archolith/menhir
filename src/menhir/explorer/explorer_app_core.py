"""Shared templates, response type, and packet request for the explorer app.

Part of menhir.explorer.app; re-exported by that facade.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from fastapi import HTTPException
from fastapi.responses import JSONResponse as _BaseJSONResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ConfigDict, Field

FEATURE_WINDOWS: dict[str, int | None] = {"7d": 168, "30d": 720, "all": None}


class QueryFilteredPacketRequest(BaseModel):
    """Bounded request for a production-selected, typed benchmark packet."""

    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=1000)
    limit: int = Field(default=10, ge=1, le=20)
    max_chars: int = Field(default=6_000, ge=2_000, le=16_000)
    max_general: int = Field(default=4, ge=0, le=10)


def _scrub_or_withhold(value: Any) -> Any:
    """Credential-scrub (#577) data headed for a browser; fail closed with a 500, no text."""
    from menhir.domain.payload_scrub import WITHHELD_MESSAGE, PayloadScrubFailed, scrub_payload

    try:
        return scrub_payload(value)
    except PayloadScrubFailed:
        raise HTTPException(status_code=500, detail=WITHHELD_MESSAGE) from None


class JSONResponse(_BaseJSONResponse):
    """Explorer JSON response: every string leaf is credential-scrubbed before serialising."""

    def __init__(self, content: Any = None, *args: Any, **kwargs: Any) -> None:
        super().__init__(_scrub_or_withhold(content), *args, **kwargs)


class _ScrubbingTemplates(Jinja2Templates):
    """Jinja2Templates that credential-scrubs the render context (the request is untouched)."""

    def TemplateResponse(self, *args: Any, **kwargs: Any) -> Any:  # noqa: N802
        if args and isinstance(args[0], str):  # legacy (name, context)
            if len(args) > 1:
                args = (args[0], _scrub_or_withhold(args[1]), *args[2:])
            elif "context" in kwargs:
                kwargs["context"] = _scrub_or_withhold(kwargs["context"])
        else:
            if len(args) > 2:
                args = (*args[:2], _scrub_or_withhold(args[2]), *args[3:])
            elif "context" in kwargs:
                kwargs["context"] = _scrub_or_withhold(kwargs["context"])
        return super().TemplateResponse(*args, **kwargs)


TEMPLATES = _ScrubbingTemplates(directory=str(Path(__file__).with_name("templates")))


STATIC_DIR = Path(__file__).with_name("static")
