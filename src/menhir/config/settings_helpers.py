"""Helper functions for environment-backed settings."""

from __future__ import annotations

import logging
import os
from urllib.parse import ParseResult

from menhir.config.loopback import _LOOPBACK_HOSTS as _LOOPBACK_HOSTS, is_loopback_host

logger = logging.getLogger(__name__)


def _parse_int(
    raw: str, *, env_var: str, minimum: int | None = None, maximum: int | None = None
) -> int:
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(
            f"Environment variable {env_var}={raw!r} cannot be parsed as an integer"
        ) from None
    if minimum is not None and value < minimum:
        raise ValueError(
            f"Environment variable {env_var}={raw!r} is below the minimum {minimum}"
        )
    if maximum is not None and value > maximum:
        raise ValueError(
            f"Environment variable {env_var}={raw!r} is above the maximum {maximum}"
        )
    return value


def _parse_float(raw: str, *, env_var: str, minimum: float | None = None) -> float:
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(
            f"Environment variable {env_var}={raw!r} cannot be parsed as a float"
        ) from None
    if minimum is not None and value < minimum:
        raise ValueError(
            f"Environment variable {env_var}={raw!r} is below the minimum {minimum}"
        )
    return value


def _getenv(primary: str, *aliases: str, default: str, keep_empty: bool = False) -> str:
    """Return the first non-blank set env var from primary then aliases, else default.

    keep_empty exists because an empty value in the OAuth scope lists / allowed
    algorithms / trusted proxy peers removes a privilege (CF-102, see ``_as_tuple``
    in config/oauth.py), so a default must not restore it. It also keeps an empty
    MENHIR_AUTO_MERGE_MODE / MENHIR_AUTO_DELETE_MODE: the blank is rejected by the
    parser, so both auto switches fail closed. MENHIR_STARTUP_SCOPE and
    MENHIR_RUNTIME_MODE are also kept empty so a blank is rejected by validation
    instead of starting as full/production.
    """
    for key in (primary, *aliases):
        val = os.getenv(key)
        if val is None:
            continue
        if keep_empty or val.strip():
            return val
    return default


def parse_client_tools(raw: str) -> dict[str, frozenset[str]]:
    """Parse MENHIR_CLIENT_TOOLS into {client_name: {allowed_tool, ...}}.

    Format: ``client-name=tool1|tool2|tool3,other=toolA|toolB``. Clients are
    separated by commas; the tool names for one client are separated by ``|``
    (a comma would collide with the client separator). Client names are matched
    case-insensitively (they arrive via the X-Menhir-Client-Name header); tool
    names are kept verbatim so they match the registered tool ids exactly.

    A client mapped to a non-empty set is restricted to exactly those tools:
    ``tools/list`` hides the rest and invocation of a hidden tool is refused.
    A client with no entry (the default for every client) is unrestricted, so
    existing behavior is preserved. Malformed entries are skipped rather than
    crashing startup; an entry whose tool list is empty after parsing is
    dropped (an empty allowlist would silently hide every tool).
    """
    mapping: dict[str, frozenset[str]] = {}
    for entry in (raw or "").split(","):
        entry = entry.strip()
        if not entry or "=" not in entry:
            continue
        client, _, tools_raw = entry.partition("=")
        client = client.strip().lower()
        tools = frozenset(t.strip() for t in tools_raw.split("|") if t.strip())
        if client and tools:
            mapping[client] = mapping.get(client, frozenset()) | tools
    return mapping

def parse_client_namespaces(raw: str) -> dict[str, str]:
    """Parse MENHIR_CLIENT_NAMESPACES into {client_name: namespace}.

    Format: ``client-name=namespace,other=ns2``. Client names are matched
    case-insensitively (they arrive via the X-Menhir-Client-Name header).
    Malformed entries are skipped rather than crashing startup.
    """
    mapping: dict[str, str] = {}
    for entry in (raw or "").split(","):
        entry = entry.strip()
        if not entry or "=" not in entry:
            continue
        client, _, namespace = entry.partition("=")
        client, namespace = client.strip().lower(), namespace.strip()
        if client and namespace:
            mapping[client] = namespace
    return mapping


_TRUTHY = ("true", "1", "yes")


def parse_bool_env(raw: str) -> bool:
    """Parse an env-var string into a bool using the one canonical truthy set.

    This is the single source of truth for boolean env parsing in menhir --
    every ``MENHIR_*_ENABLED``-style flag in this module goes through it, so
    a value like ``on`` either counts everywhere or nowhere (previously
    ``MENHIR_CLIENT_TOKENS_ENABLED=on`` disagreed: ``True`` via
    ``api.client_token_store.client_tokens_enabled()``'s own ad hoc set that
    included ``on``, ``False`` via this module's set that didn't -- see
    SSOT-07). ``on`` is intentionally not truthy: no flag in this codebase
    documents it as an accepted value, only ``1``/``true``/``yes``.
    """
    return raw.strip().lower() in _TRUTHY


def parse_csv_env(raw: str) -> tuple[str, ...]:
    """Parse a comma-delimited setting once at snapshot construction."""
    return tuple(item.strip() for item in raw.split(",") if item.strip())


# ---------------------------------------------------------------------------
# Loopback auth safety guard
# ---------------------------------------------------------------------------

def validate_no_auth_bind_safety(
    *,
    host: str,
    auth_keys_present: bool,
    allow_insecure_remote_no_auth: bool = False,
    oauth_enabled: bool = False,
    client_tokens_enabled: bool = False,
) -> None:
    """Raise ``ValueError`` if no-key auth would bind to a non-loopback host.

    When no bearer keys are configured AND neither OAuth nor the per-client token
    tier is enabled, the server can only safely bind to loopback addresses.
    Non-loopback hosts require an authenticated mode (static keys, OAuth
    resource-server, or the enforced per-client token tier), or an explicit
    opt-in via ``MENHIR_ALLOW_INSECURE_REMOTE_NO_AUTH``.
    """
    if auth_keys_present:
        return

    if oauth_enabled:
        return

    if client_tokens_enabled:
        return

    if is_loopback_host(host):
        return

    if allow_insecure_remote_no_auth:
        logger.warning(
            "MENHIR_ALLOW_INSECURE_REMOTE_NO_AUTH is set — binding no-key server "
            "to %s.  This is unsafe outside isolated lab networks.",
            host,
        )
        return

    raise ValueError(
        f"Refusing to bind no-key/open-auth server to {host!r}. "
        f"Set MENHIR_API_KEY (or MENHIR_AGENT_KEY / MENHIR_OPERATOR_KEY / "
        f"MENHIR_READONLY_KEY) for auth, or bind to a loopback address "
        f"(127.0.0.1, localhost, ::1). "
        f"To explicitly allow remote no-auth, set "
        f"MENHIR_ALLOW_INSECURE_REMOTE_NO_AUTH=1 (unsafe)."
    )


def assert_bind_safe(settings: object, *, host: str | None = None) -> None:
    """SSOT bind-safety check: resolve the auth mode once, then enforce it.

    The single entry point for the bind guard. Both settings construction
    (``__post_init__``) and the CLI ``serve`` command call this, so the guard can
    never disagree with the mode the middleware actually enforces — a class of
    drift that previously caused OAuth-only remote binds to be wrongly refused
    (S-001) and one CLI path to omit the OAuth/client-token signals entirely.
    """
    from menhir.config.auth_mode import resolve_auth_mode

    mode = resolve_auth_mode(settings)
    validate_no_auth_bind_safety(
        host=host if host is not None else getattr(settings, "api_host", ""),
        auth_keys_present=mode.is_authenticated,
        allow_insecure_remote_no_auth=bool(
            getattr(settings, "allow_insecure_remote_no_auth", False)
        ),
    )


#: Stand-in for a URI that cannot be parsed well enough to prove it carries no credential.
UNPARSEABLE_URI = "[unparseable-uri]"

#: Schemes whose addresses have no legitimate `@` outside the authority.
_NEO4J_BOLT_SCHEMES = frozenset(
    {"neo4j", "neo4j+s", "neo4j+ssc", "bolt", "bolt+s", "bolt+ssc"}
)


def _authority_may_be_truncated(parsed: ParseResult) -> bool:
    """Whether an ``@`` outside the authority may be the end of a password.

    A `/`, `?` or `#` in the password ends the authority before the `@`, so
    `neo4j://admin:pa/ss@host` parses as authority `admin:pa`.
    """
    if parsed.scheme.lower() in _NEO4J_BOLT_SCHEMES:
        return True
    try:
        _ = parsed.port  # urlparse validates the port only on attribute access
    except ValueError:
        return True
    # `admin:/ss@host`: the password starts with the delimiter, so the port reads as empty.
    return parsed.netloc.endswith(":")


def redact_uri_credentials(uri: str | None) -> str:
    """Strip userinfo from a URI so the value is safe to disclose to a caller or write to a log.

    ``NEO4J_URI`` and the LLM base URLs are supported in the ``scheme://user:password@host:port``
    form, so any surface that echoes one back -- an MCP resource payload, a provider-config dict,
    an operator-facing failure string -- discloses the credential verbatim.

    Unconditional by design: this is NOT gated on ``MENHIR_PRIVACY_REDACT``. That toggle governs
    display of memory *content*; a credential must never be disclosed regardless of its setting.

    A URI with no ``@`` anywhere is returned byte-for-byte, so the common case never mangles the
    operator's exact string. Only when an ``@`` appears is the URI rebuilt, and a URI we cannot
    rebuild safely degrades to ``UNPARSEABLE_URI`` rather than passing through -- a value we
    cannot parse is a value we cannot prove is credential-free. That covers a value with an ``@``
    and no authority at all (``admin:pass@host``, where ``admin`` parses as the scheme), a
    ``neo4j``/``bolt`` address (either with ``+s`` or ``+ssc``) whose ``@`` sits outside the
    authority, userinfo that was present while an ``@`` is still left in the path, params, query
    or fragment, and an authority whose port is unreadable or empty: a delimiter in the password
    truncates the authority before the ``@``, so the credential is not in ``netloc`` and cannot
    be stripped.

    One limit remains: ``https://tok/en@host`` has the same shape as the legitimate
    ``https://host/path@x``, so it is returned unchanged.

    A second limit, left as is for the same reason: ``https://user:123/rest@host`` has the same
    shape as the legitimate ``https://host:443/a@b`` (the port reads as ``123`` and the ``@`` sits
    in the path), so a password that starts with digits followed by ``/``, ``?`` or ``#`` is
    returned unchanged and is NOT redacted.
    """
    from urllib.parse import urlparse, urlunparse

    if not uri:
        return ""
    try:
        parsed = urlparse(uri)
    except ValueError:
        return UNPARSEABLE_URI

    # No `@` anywhere means there is no credential separator to find: keep the exact string.
    if "@" not in uri:
        return uri

    # `admin:pass@host` parses as scheme `admin` with an empty authority, so the password sits
    # in the path and there is no authority to strip it from.
    if not parsed.netloc:
        return UNPARSEABLE_URI

    if "@" not in parsed.netloc:
        return UNPARSEABLE_URI if _authority_may_be_truncated(parsed) else uri

    try:
        host = parsed.hostname or ""
        port = parsed.port
    except ValueError:
        # urlparse defers validation: a malformed port raises on attribute access, not on parse.
        return UNPARSEABLE_URI
    if not host:
        return UNPARSEABLE_URI

    # Userinfo was present, but another `@` is left in a component the rebuild keeps, so the
    # redacted value would still disclose part of the credential.
    if any("@" in part for part in (parsed.path, parsed.params, parsed.query, parsed.fragment)):
        return UNPARSEABLE_URI

    # `hostname` strips the brackets from an IPv6 literal; without them the rebuilt authority
    # would read `::1:7687`, where the port is indistinguishable from another hextet.
    authority = f"[{host}]" if ":" in host else host
    if port is not None:
        authority = f"{authority}:{port}"
    return urlunparse(parsed._replace(netloc=authority))


#: Stand-in left in the authority when userinfo was present and removed. Purely an operator
#: signal: "a credential was configured here", which a silently-cleaned URI cannot convey.
USERINFO_MASK = "***:***"


def redact_uri_for_display(uri: str | None) -> str:
    """Reduce a URI to scheme, authority and path for operator-facing DISPLAY (CF-97).

    Strictly stronger than :func:`redact_uri_credentials`: userinfo is stripped by delegating to
    it, and then the query and fragment are dropped as well. A credential does not have to sit in
    the ``user:pass@`` slot -- ``https://backend.example/path?token=<secret>`` has no userinfo at
    all, so the credential-grade redactor returns it verbatim and it prints in full.

    **Two different jobs, deliberately two functions.** ``redact_uri_credentials`` promises to
    return a userinfo-free URI byte-for-byte, and callers rely on that: `_normalize_embed_stamp_base`
    persists its output as the `embed_version` stamp that decides which rows get re-embedded, and
    the provider-config payloads echo an operator's exact string back. Dropping the query there
    would silently change a stored identity. This function is for surfaces where the value is only
    ever read by a human -- diagnostics blocks, preflight reports -- and is never used to address
    anything.

    Fails closed the same way its base does: an unparseable URI degrades to ``UNPARSEABLE_URI``
    rather than passing through.

    Userinfo is replaced by ``USERINFO_MASK`` rather than simply deleted. The base function
    deletes it, which is right for a value that may be re-read as configuration; here the reader
    is a human debugging a deployment, and ``http://host:8099`` cannot be distinguished from a URL
    that never had a credential at all. The query and fragment carry no such marker -- there is no
    established one, and inventing a second notation for a display string is not worth it.
    """
    from urllib.parse import urlparse, urlunparse

    if not uri:
        return ""
    try:
        had_userinfo = "@" in urlparse(uri).netloc
    except ValueError:
        return UNPARSEABLE_URI

    base = redact_uri_credentials(uri)
    if not base or base == UNPARSEABLE_URI:
        return base
    try:
        parsed = urlparse(base)
    except ValueError:
        return UNPARSEABLE_URI

    if had_userinfo:
        parsed = parsed._replace(netloc=f"{USERINFO_MASK}@{parsed.netloc}")
    elif not parsed.query and not parsed.fragment:
        return base
    return urlunparse(parsed._replace(query="", fragment=""))
