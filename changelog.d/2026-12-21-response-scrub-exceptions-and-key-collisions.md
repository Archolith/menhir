## 2026-12-21 - Scrub HTTPException details/headers and fail closed on redacted dict-key collisions (#1464, #1484)

- `src/menhir/api/scrub_route.py`: Catch `StarletteHTTPException` in `ScrubbingAPIRoute`, scrub `exc.detail` and `exc.headers` before re-raising, and withhold with HTTP 500 `WITHHELD_MESSAGE` on `PayloadScrubFailed`.
- `src/menhir/domain/payload_scrub.py`: Fail closed (`PayloadScrubFailed`) when redacting dictionary string keys produces a key collision, preventing silent entry loss.
- `tests/test_api_response_scrub.py` and `tests/test_payload_scrub.py`: Add regression tests for HTTPException detail/header scrubbing, detector failure withholding on exceptions, and redacted dict-key collision withholding.
