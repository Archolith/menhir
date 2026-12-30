"""Credential detection and redaction for memory text (issue #577).

This is defence in depth, not a guarantee. A detector misses things: secrets in
formats it has no plugin for, split or re-encoded secrets, and anything an LLM
restates in different words. It also uses no entropy plugins, so an unlabelled
random token is not found. Treat a clean scan as "nothing recognised", never as
"nothing sensitive".

Pure module: no network, no I/O, and secret values are never logged.
"""
from __future__ import annotations

import re
import threading
from dataclasses import dataclass

from detect_secrets.core.scan import scan_line
from detect_secrets.settings import Settings, cache_bust, configure_settings_from_baseline, get_settings

_PLUGINS: tuple[str, ...] = (
    "ArtifactoryDetector",
    "AWSKeyDetector",
    "AzureStorageKeyDetector",
    "BasicAuthDetector",
    "CloudantDetector",
    "DiscordBotTokenDetector",
    "IbmCloudIamDetector",
    "IbmCosHmacDetector",
    "JwtTokenDetector",
    "KeywordDetector",
    "MailchimpDetector",
    "NpmDetector",
    "OpenAIDetector",
    "PrivateKeyDetector",
    "PypiTokenDetector",
    "SendGridDetector",
    "SlackDetector",
    "SoftlayerDetector",
    "SquareOAuthDetector",
    "StripeDetector",
    "TelegramBotTokenDetector",
    "TwilioKeyDetector",
)

_CONFIG: dict[str, list[object]] = {
    "plugins_used": [{"name": name} for name in _PLUGINS],
    "filters_used": [],
}

# GitHub and GitLab tokens are matched here, not by detect-secrets: its GitHubTokenDetector and
# GitLabTokenDetector capture only the prefix (`ghp`, `glpat`), so redacting their hit left the
# token body in place (GHSA-ppqh-gffg-6j74), and it knows no fine-grained `github_pat_` tokens.
# Each pattern accepts every token those plugins accept, and longer ones; the hit is the full match.
_GITHUB_TOKEN_KIND = "GitHub Token"
_GITLAB_TOKEN_KIND = "GitLab Token"
_FULL_TOKEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (_GITHUB_TOKEN_KIND, re.compile(r"\bgithub_pat_[A-Za-z0-9_]{60,}")),
    (_GITHUB_TOKEN_KIND, re.compile(r"(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{36,}")),
    (_GITLAB_TOKEN_KIND, re.compile(r"(?:glpat|gldt|glft|glsoat|glrt)-[A-Za-z0-9_\-]{20,}")),
    (_GITLAB_TOKEN_KIND, re.compile(r"glcbt-(?:[0-9a-fA-F]{2}_)?[A-Za-z0-9_\-]{20,}")),
)

# detect-secrets scans one line at a time, so a PEM body (base64 lines with no marker of their own)
# would survive a redaction of the header line. The whole armored block is matched here, and an
# unterminated one (a truncated paste) runs to the end of the text.
_PRIVATE_KEY_KIND = "Private Key"
_PEM_BLOCK = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----"
    r".*?(?:-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----|\Z)",
    re.DOTALL,
)

# detect-secrets keeps its settings in a process-global. They are set up once and kept: setting them up
# for each string cost about ten times the scan itself, and a reply holds hundreds of strings. The lock
# covers one string at a time, so a large reply does not hold up other scans.
_SCAN_LOCK = threading.RLock()
_settings: Settings | None = None


def _use_own_settings() -> None:
    """Make detect-secrets use ``_CONFIG``. Call with ``_SCAN_LOCK`` held."""
    global _settings
    if _settings is not None and get_settings() is _settings:
        return
    _settings = None
    cache_bust()
    _settings = configure_settings_from_baseline(_CONFIG)


@dataclass(frozen=True)
class SecretHit:
    kind: str
    value: str


def detect_secrets(text: str) -> list[SecretHit]:
    """Return the distinct credentials recognised in ``text``, in first-seen order."""
    hits: list[SecretHit] = []
    seen: set[tuple[str, str]] = set()

    blocks = [m.group(0) for m in _PEM_BLOCK.finditer(text)]

    def add(kind: str, value: str) -> None:
        if value and (kind, value) not in seen:
            seen.add((kind, value))
            hits.append(SecretHit(kind=kind, value=value))

    for block in blocks:
        add(_PRIVATE_KEY_KIND, block)
    with _SCAN_LOCK:
        _use_own_settings()
        for line in text.splitlines():
            for found in scan_line(line):
                if not any(found.secret_value in block for block in blocks):
                    add(found.type, found.secret_value)
            for kind, pattern in _FULL_TOKEN_PATTERNS:
                for m in pattern.finditer(line):
                    add(kind, m.group(0))
    return hits


_POLICIES = ("redact", "refuse", "off")
_MINT = object()


class SecretRefused(ValueError):
    """Raised under policy ``refuse``. Carries kinds only, never values."""

    def __init__(self, kinds: tuple[str, ...]) -> None:
        super().__init__(f"memory text contains credential(s): {', '.join(kinds)}")
        self.kinds = kinds


class ScrubbedText(str):
    """Text that has been through ``prepare_memory_text``.

    Only that function can make one (a token guards ``__new__``); ``kinds`` lists the
    credential kinds that were redacted, never the values.
    """

    kinds: tuple[str, ...]
    policy: str

    def __new__(
        cls, value: str, kinds: tuple[str, ...], _token: object = None, policy: str = "redact"
    ) -> "ScrubbedText":
        if _token is not _MINT:
            raise TypeError("ScrubbedText is created only by prepare_memory_text")
        obj = super().__new__(cls, value)
        obj.kinds = kinds
        obj.policy = policy
        return obj


def resolve_policy() -> str:
    """The configured policy (``MENHIR_SECRET_POLICY``); invalid values raise."""
    import os

    value = os.environ.get("MENHIR_SECRET_POLICY", "redact").strip().lower() or "redact"
    if value not in _POLICIES:
        raise ValueError("MENHIR_SECRET_POLICY must be 'redact', 'refuse' or 'off'")
    return value


def non_refusing_policy() -> str:
    """For worker and failure paths: never raise on legacy rows, but honour ``off``."""
    return "off" if resolve_policy() == "off" else "redact"


def prepare_memory_text(raw: str, *, policy: str | None = None) -> ScrubbedText:
    """The one handler every memory-text writer goes through. Idempotent.

    ``refuse`` raises ``SecretRefused`` (a ``ValueError``) when anything is recognised.
    """
    chosen = policy if policy is not None else resolve_policy()
    if chosen not in _POLICIES:
        raise ValueError("policy must be 'redact', 'refuse' or 'off'")
    # Text minted under 'off' was never scanned: only 'off' may accept it as is.
    if isinstance(raw, ScrubbedText) and (raw.policy != "off" or chosen == "off"):
        return raw
    if chosen == "off":
        return ScrubbedText(raw, (), _MINT, "off")  # operator opted out: store as given
    text, hits = redact(str(raw))
    kinds = tuple(dict.fromkeys(h.kind for h in hits))
    if hits and chosen == "refuse":
        raise SecretRefused(kinds)
    return ScrubbedText(text, kinds, _MINT, chosen)


#: Episode content is truncated before embedding so a pathological payload cannot blow the
#: embedder's window; 8,000 chars is far beyond any real turn.
EMBED_MAX_CHARS = 8000
#: Bump when the source-memory embedding input preparation changes semantics.
SOURCE_EMBEDDING_INPUT_VERSION = 1


def embed_input_text(text: str) -> str:
    """The text an episode embedder receives: redacted first, then truncated."""
    return prepare_memory_text(text, policy=non_refusing_policy())[:EMBED_MAX_CHARS]


def ensure_scrubbed(raw: str | None, *, policy: str | None = None) -> ScrubbedText | None:
    """Repository-boundary guard: a plain ``str`` is scrubbed here, never stored as is."""
    if raw is None:
        return None
    return prepare_memory_text(raw, policy=policy)


def redact(text: str) -> tuple[str, list[SecretHit]]:
    """Replace every detected value with ``[REDACTED:<kind>]``; return text and hits."""
    hits = detect_secrets(text)
    if not hits:
        return text, hits
    kind_of = {h.value: h.kind for h in reversed(hits)}
    ordered = sorted(kind_of, key=len, reverse=True)
    # One pass: a shorter hit can never match inside an earlier placeholder.
    pattern = re.compile("|".join(re.escape(v) for v in ordered))
    return pattern.sub(lambda m: f"[REDACTED:{kind_of[m.group(0)]}]", text), hits
