"""Multi-line secrets, policy transitions of minted ScrubbedText, placeholder safety, key scrubbing."""

from __future__ import annotations

import asyncio
import threading

import pytest

from menhir.domain.payload_scrub import scrub_payload
from menhir.domain.secret_scrub import (
    ScrubbedText,
    SecretHit,
    SecretRefused,
    detect_secrets,
    prepare_memory_text,
    redact,
)

pytestmark = pytest.mark.unit

BODY = "MIIEowIBAAKCAQEAu1SU1LfVLPHCozMxH2Mo4lgOEePzNm0tRgeLezV6ffAt0gun"
PEM = f"-----BEGIN RSA PRIVATE KEY-----\n{BODY}\nabcDEFghiJKLmnoPQRstuVWXyz0123456789+/AAAA\n-----END RSA PRIVATE KEY-----"
AWS = "AKIAIOSFODNN7EXAMPLE"


def test_pem_body_lines_are_redacted_not_just_the_header() -> None:
    out, hits = redact(f"before\n{PEM}\nafter")
    assert hits
    assert BODY not in out and "abcDEFghi" not in out and "BEGIN RSA" not in out
    assert out.startswith("before\n") and out.endswith("\nafter")


def test_unterminated_pem_is_redacted_to_the_end() -> None:
    out, _ = redact(f"x\n-----BEGIN PRIVATE KEY-----\n{BODY}\n")
    assert BODY not in out


@pytest.mark.parametrize("chosen", ["redact", "refuse"])
def test_off_minted_text_is_rescanned_under_a_stricter_policy(chosen: str) -> None:
    minted_off = prepare_memory_text(f"key {AWS}", policy="off")
    assert str(minted_off) == f"key {AWS}"
    if chosen == "refuse":
        with pytest.raises(SecretRefused):
            prepare_memory_text(minted_off, policy="refuse")
    else:
        out = prepare_memory_text(minted_off, policy="redact")
        assert AWS not in out and out.policy == "redact"


def test_minted_text_is_still_idempotent_and_off_accepts_anything() -> None:
    clean = prepare_memory_text(f"key {AWS}", policy="redact")
    assert prepare_memory_text(clean, policy="redact") is clean
    assert prepare_memory_text(clean, policy="off") is clean
    off = prepare_memory_text("x", policy="off")
    assert prepare_memory_text(off, policy="off") is off
    assert isinstance(prepare_memory_text(off, policy="redact"), ScrubbedText)


def test_shorter_hit_cannot_corrupt_an_earlier_placeholder(monkeypatch: pytest.MonkeyPatch) -> None:
    from menhir.domain import secret_scrub

    hits = [SecretHit("AWS Access Key", AWS), SecretHit("Secret Keyword", "RED")]
    monkeypatch.setattr(secret_scrub, "detect_secrets", lambda _text: hits)
    out, _ = redact(f"{AWS} and RED")
    assert out == "[REDACTED:AWS Access Key] and [REDACTED:Secret Keyword]"


def test_dict_keys_are_scrubbed() -> None:
    assert AWS not in str(scrub_payload({AWS: "v", "ok": 1, 7: "n"}))


def test_concurrent_scans_do_not_interleave_settings() -> None:
    errors: list[str] = []

    def work() -> None:
        for _ in range(30):
            if [h.value for h in detect_secrets(f"key {AWS}")] != [AWS]:
                errors.append("missed")

    threads = [threading.Thread(target=work) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []


def test_backend_and_route_scrub_run_off_the_event_loop() -> None:
    from menhir.core.backend_scrub import wrap_backend

    seen: list[int] = []

    class Backend:
        async def recall(self) -> dict[str, str]:
            return {"c": f"key {AWS}"}

    import menhir.core.backend_scrub as module

    real = module.scrub_payload

    def spy(value):
        seen.append(threading.get_ident())
        return real(value)

    module.scrub_payload = spy
    try:
        loop_thread: list[int] = []

        async def run() -> dict[str, str]:
            loop_thread.append(threading.get_ident())
            return await wrap_backend(Backend()).recall()

        result = asyncio.run(run())
    finally:
        module.scrub_payload = real
    assert AWS not in result["c"]
    assert seen and seen[0] != loop_thread[0]


def test_backend_operations_return_only_json_shaped_values() -> None:
    """Why _walk need not descend into object attributes: ScrubbingBackend results are builtins.

    Every awaited MemoryBackend operation is annotated with dict/list/str/int/bool; the other
    scrub_payload callers pass JSON-decoded bodies, hook rows (dicts) and template-context dicts.
    """
    import re
    from pathlib import Path

    import menhir.core.backend_protocol as protocol

    returns: set[str] = set()
    for path in Path(protocol.__file__).parent.glob("backend_protocol*.py"):
        returns.update(re.findall(r"async def \w+\([^)]*\)\s*->\s*(\w+)", path.read_text("utf-8")))
    assert returns and returns <= {"dict", "list", "str", "int", "bool", "float", "None"}
