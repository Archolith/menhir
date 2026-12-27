"""Router-wide credential scrub for JSON REST responses (#577).

Op calls through ``_get_backend`` are already scrubbed, but several REST routes read the graph
adapter directly. ``ScrubbingAPIRoute`` is the choke point: every JSON response body is passed
through ``scrub_payload`` before it leaves, and a detector failure withholds the output.
"""
from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Mapping
from typing import Any, Callable, Coroutine

from fastapi import HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from starlette.exceptions import HTTPException as StarletteHTTPException

from menhir.domain.payload_scrub import WITHHELD_MESSAGE, PayloadScrubFailed, scrub_payload
from menhir.domain.secret_scrub import resolve_policy

# RFC 9110 HTTP field-name token characters.
_HTTP_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")


def _scrub_http_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Scrub HTTP header values while enforcing HTTP protocol validity (fail-closed)."""
    if resolve_policy() == "off":
        return dict(headers)
    out: dict[str, str] = {}
    seen_lower: set[str] = set()
    for raw_name, raw_value in headers.items():
        if not isinstance(raw_name, str) or not isinstance(raw_value, str):
            raise PayloadScrubFailed(WITHHELD_MESSAGE)
        scrubbed_name = scrub_payload(raw_name)
        if (
            not isinstance(scrubbed_name, str)
            or scrubbed_name != raw_name
            or not _HTTP_HEADER_NAME_RE.fullmatch(scrubbed_name)
        ):
            raise PayloadScrubFailed(WITHHELD_MESSAGE)
        lower_name = scrubbed_name.lower()
        if lower_name in seen_lower:
            raise PayloadScrubFailed(WITHHELD_MESSAGE)
        seen_lower.add(lower_name)
        scrubbed_value = scrub_payload(raw_value)
        if (
            not isinstance(scrubbed_value, str)
            or "\r" in scrubbed_value
            or "\n" in scrubbed_value
            or "\x00" in scrubbed_value
        ):
            raise PayloadScrubFailed(WITHHELD_MESSAGE)
        try:
            scrubbed_value.encode("latin-1")
        except UnicodeEncodeError as exc:
            raise PayloadScrubFailed(WITHHELD_MESSAGE) from exc
        out[scrubbed_name] = scrubbed_value
    return out


def _scrub_http_exception(exc: StarletteHTTPException) -> HTTPException:
    """Scrub ``HTTPException`` detail and headers before FastAPI renders the error response.

    Raises ``HTTPException(500, WITHHELD_MESSAGE)`` on ``PayloadScrubFailed`` so both bare
    FastAPI apps and Menhir's ``register_exception_handlers`` produce their standard error
    envelope and request ID handling without exposing unsanitized details.
    """
    try:
        scrubbed_detail = scrub_payload(exc.detail)
        scrubbed_headers = (
            _scrub_http_headers(exc.headers) if exc.headers is not None else None
        )
    except PayloadScrubFailed:
        return HTTPException(status_code=500, detail=WITHHELD_MESSAGE)
    return HTTPException(
        status_code=exc.status_code,
        detail=scrubbed_detail,
        headers=scrubbed_headers,
    )


def _scrub_response(response: Response) -> Response:
    media_type = getattr(response, "media_type", None) or ""
    body = getattr(response, "body", None)
    if "application/json" not in media_type or not isinstance(body, (bytes, bytearray)):
        return response
    try:
        original = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return response
    try:
        scrubbed = scrub_payload(original)
    except PayloadScrubFailed:
        raise HTTPException(status_code=500, detail=WITHHELD_MESSAGE) from None
    if scrubbed == original:
        return response
    headers = {
        k: v for k, v in response.headers.items() if k.lower() not in ("content-length", "content-type")
    }
    content: Any = scrubbed
    if not isinstance(response, JSONResponse):
        content = json.dumps(
            scrubbed, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode("utf-8")
    rebuilt = type(response)(
        content=content,
        status_code=response.status_code,
        headers=headers,
        background=response.background,
    )
    return rebuilt


class ScrubbingAPIRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original_handler = super().get_route_handler()

        async def scrubbing_handler(request: Request) -> Response:
            try:
                response = await original_handler(request)
            except StarletteHTTPException as exc:
                scrubbed_exc = await asyncio.to_thread(_scrub_http_exception, exc)
                raise scrubbed_exc from exc
            return await asyncio.to_thread(_scrub_response, response)

        return scrubbing_handler
