"""What goes into a snapshot bundle, what is left out, and what blocks the sync entirely.

Plan: ``.agent/plans/menhir-mcp-snapshot-ingest-2026-09-16.md`` (product and bundle contract).

Three outcomes, and the difference between the last two is the whole point:

``INCLUDE``
    The file's current working-tree bytes go into the bundle.

``OMIT``
    Deliberately left out and **declared in the manifest**. The server cannot observe the
    difference between "never uploaded" and "deleted upstream" by looking at the extracted tree,
    and structure writes prune, so an undeclared omission would eventually delete real rows.

``REFUSE``
    The sync does not happen. Reserved for content whose upload is itself the harm -- a real
    ``.env``, private key material -- because unlike a wrong graph row, an uploaded secret cannot
    be taken back by fixing the next sync.

**Why exclusions mirror the scanner.** Directories the server-side scanner would skip anyway are
dropped here so the bundle stays small, and the sets are IMPORTED from
:mod:`menhir.infrastructure.project_scanner` rather than restated. If they drifted, the bundle
would either carry megabytes the scan ignores or -- much worse -- omit something the scan expects,
and the P3 shadow-scan parity gate would fail for a reason no one could see in this file.

**Why secret detection is mostly a name denylist, and what that costs.** Names, key-file prefixes
and conventional secret directories (``.ssh/``, ``.aws/``, ``.gnupg/``, ``.secrets/``) are checked
before a file is read. It will refuse a harmless ``fixtures/dummy.pem``. That asymmetry is
deliberate: the false positive is visible and approvable in one command, the false negative is
invisible either way, and a rules-based sanitizer is the security-critical component here -- it
fails open and the failure is one-directional.

A name cannot see a secret in ``config/settings.py``, so the bytes of every file that would be
bundled are also checked for an armored private key, an AWS access key id and common access tokens
(#814). Test suites carry realistic fake ones, so a file that must be sent anyway is approved by
its content hash in `.menhir-sync` (see ``snapshot.sync_scope``); any edit voids the approval.
"""

from __future__ import annotations

import base64
import posixpath
import re
from dataclasses import dataclass, field
from enum import Enum

from menhir.infrastructure.project_scanner_core import (
    _ALWAYS_SKIP_DIRS,
    _ROOT_ONLY_SKIP_DIRS,
)
from menhir.snapshot.protocol import OmissionReason

__all__ = [
    "REDACTED_SECRET",
    "Decision",
    "PathVerdict",
    "SelectionPolicy",
    "excluded_dir_reason",
    "is_local_receipt",
    "redact_secret_text",
    "secret_content_label",
    "secret_risk_label",
    "secret_text_found",
]


class Decision(Enum):
    INCLUDE = "include"
    OMIT = "omit"
    REFUSE = "refuse"


@dataclass(frozen=True)
class PathVerdict:
    decision: Decision
    #: For OMIT, an :class:`~menhir.snapshot.protocol.OmissionReason`. For REFUSE, a short stable
    #: label. Empty for INCLUDE.
    reason: str = ""
    #: Human sentence for the local report. Never sent to the server.
    explanation: str = ""


#: Directories whose contents the server-side scanner skips. Imported, never restated -- see the
#: module docstring.
EXCLUDED_DIR_NAMES = frozenset(_ALWAYS_SKIP_DIRS)
ROOT_ONLY_EXCLUDED_DIR_NAMES = frozenset(_ROOT_ONLY_SKIP_DIRS)

#: Menhir's own per-checkout identity and sync receipts. They are host-local by construction and
#: `.agent/project-id` is gitignored by design, so this normally matches nothing -- it exists for
#: the repository that tracked one anyway, where uploading it would hand the server a second
#: claim on an identity it already owns.
_RECEIPT_PATHS = frozenset({".agent/project-id"})
_RECEIPT_DIRS = frozenset({".menhir"})

#: Real dotenv files. The example/template forms below are explicitly fine -- refusing them would
#: block the sync of nearly every repository for no gain.
_ENV_SAFE_SUFFIXES = (".example", ".sample", ".template", ".dist", ".defaults")

_SECRET_BASENAMES = frozenset(
    {
        ".envrc",
        ".netrc",
        "_netrc",
        ".pgpass",
        ".npmrc",
        ".pypirc",
        ".htpasswd",
        "id_rsa",
        "id_dsa",
        "id_ecdsa",
        "id_ed25519",
        "credentials",
        ".git-credentials",
        "kubeconfig",
        "credentials.json",
        "secrets.json",
        "secrets.yaml",
        "secrets.yml",
    }
)

_SECRET_EXTENSIONS = frozenset(
    {
        ".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".ppk", ".kdbx", ".asc",
        ".kubeconfig", ".tfvars", ".tfstate", ".ovpn",
    }
)

#: Name endings the single-extension check above cannot see.
_SECRET_NAME_SUFFIXES = (".tfstate.backup", ".tfvars.json")

#: Terraform state under any name: `terraform.tfstate.1700000000.backup` from `state mv`/`rm`.
_SECRET_NAME_INFIXES = (".tfstate.",)

#: SSH private keys, including renamed copies (`id_rsa_work`, `id_ed25519.old`). The public half
#: ends in `.pub` and is fine to share.
_SECRET_KEY_PREFIXES = ("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519")

#: Extensions that mark a source or text file named after a key type (`id_rsa.go`,
#: `id_ed25519_test.py`) rather than a renamed key. Such a file is still content-checked below,
#: so a real key saved as `id_rsa.txt` is refused for its contents.
#: Code extensions. `sync_scope` builds its default scope from this list too, and a test checks that
#: everything that scope sends is here, so a key-named source file is never refused by name.
SOURCE_CODE_SUFFIXES = frozenset(
    {
        ".c", ".cc", ".cjs", ".clj", ".cpp", ".cs", ".cts", ".cxx", ".dart", ".ex", ".exs",
        ".fs", ".go", ".groovy", ".h", ".hh", ".hpp", ".hs", ".hxx", ".java", ".jl", ".js",
        ".jsx", ".kt", ".kts", ".lua", ".m", ".mjs", ".ml", ".mts", ".php", ".pl", ".ps1",
        ".py", ".r", ".rb", ".rs", ".scala", ".sh", ".sql", ".svelte", ".swift", ".ts", ".tsx",
        ".vue", ".zig",
    }
)
_KEY_NAMED_SOURCE_EXTENSIONS = SOURCE_CODE_SUFFIXES | frozenset(
    {
        # Docs, markup and config.
        ".adoc", ".cfg", ".csv", ".html", ".ini", ".json", ".md", ".rst", ".toml", ".txt",
        ".xml", ".yaml", ".yml",
    }
)

#: Cloud service-account key files (`service-account.json`, `service_account-prod.json`).
_SERVICE_ACCOUNT_PREFIXES = ("service-account", "service_account")

#: Paths whose basename alone is generic, so the parent directory decides.
_SECRET_PATH_SUFFIXES = (".docker/config.json", ".kube/config")

#: Directories that conventionally hold credentials. Everything under them is refused.
_SECRET_DIR_NAMES = frozenset({".ssh", ".aws", ".azure", ".gnupg", ".secrets"})

#: Credential stores that live one level inside a shared config directory, so the name alone
#: (`gcloud`, `gh`) is not enough. gcloud keeps tokens in several files there, not only its
#: application default credentials.
_SECRET_DIR_PATHS = (".config/gcloud", ".config/gh")

#: An armored private key with a body: the header, then base64 after only what can sit between
#: them in a real file. That is runs of whitespace and line breaks of any length, line breaks
#: written as escapes at any depth (`\n` in JSON, `\\n` in JSON inside JSON, `\u000a`) or as XML
#: character references (`&#10;`), a backslash line continuation, quotes and `+` from a key split
#: across string literals, and armor header lines (`Proc-Type:`, `DEK-Info:`, `Version:` and the
#: like) of an encrypted or PGP key. Nothing at all may sit between them either (a key with its
#: line breaks removed). Source that only spells the header, or puts a placeholder after it (a
#: test, a parser), does not match. The runs are possessive, so a long line of spaces cannot make
#: the search backtrack.
_PEM_SEPARATOR = (
    rb"(?:[ \t\r\n\"'`+,;(]++|\\++[rn]|\\++u000[aAdD]|\\++(?=[\r\n])"
    rb"|&#(?:1[03]|[xX]0*[aAdD]);"
    rb"|[A-Za-z][A-Za-z0-9-]{1,40}:[^\r\n\\\"&]*+)"
)
_PRIVATE_KEY_BLOCK = re.compile(
    rb"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----" + _PEM_SEPARATOR + rb"{0,40}?"
    rb"[A-Za-z0-9+/=]{40,}"
)
#: An armored key that was base64-encoded again, as a Kubernetes Secret's `tls.key` or a
#: kubeconfig's `client-key-data` holds it. Nothing is decoded: the file, with line breaks
#: removed, is searched for the base64 forms of `PRIVATE KEY` at each of the three byte offsets.
def _base64_forms(needle: bytes) -> tuple[bytes, ...]:
    """The base64 characters *needle* always produces, at each of the three byte offsets.

    A needle encoded inside a longer value lands at offset 0, 1 or 2 of a 3-byte group; the
    characters touched only by the needle's own bits are the same whatever surrounds it.
    """
    forms = []
    for offset in range(3):
        encoded = base64.b64encode(b"\0" * offset + needle)
        forms.append(encoded[-(-8 * offset // 6) : 8 * (offset + len(needle)) // 6])
    return tuple(forms)


#: `PRIVATE KEY` base64-encoded at any offset: a key encoded alone, after a certificate in one
#: combined bundle, or with other bytes before its header (#814 review round 7).
_ENCODED_PRIVATE_KEY = re.compile(b"|".join(_base64_forms(b"PRIVATE KEY")))
#: Line breaks inside an encoded value, real or written as escapes, so a wrapped value still reads
#: as one run.
_ENCODED_BREAKS = re.compile(rb"\s+|\\[nr]")
#: AWS access key ids. AWS documents ids ending in EXAMPLE for use in examples, so those pass.
#: Bounded by "not an id character" rather than `\b`, so `KEY_AKIA...` and `AKIA..._prod` match.
_AWS_ACCESS_KEY_ID = re.compile(
    rb"(?<![A-Z0-9])(?:AKIA|ASIA|ABIA|ACCA)[0-9A-Z]{16}(?![A-Z0-9])"
)

#: Access tokens refused in the bytes of a file that would be sent (#814). A test fixture that
#: needs one is approved by content hash in `.menhir-sync`, so these can block without a
#: realistic fake token in a test suite blocking every sync.
_FILE_TOKEN_PATTERN = re.compile(
    rb"(?<![A-Za-z0-9_])(?:"
    rb"github_pat_[A-Za-z0-9_]{22,}"
    rb"|(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{36,}"
    rb"|(?:glpat|gldt|glft|glsoat|glrt)-[A-Za-z0-9_\-]{20,}"
    rb"|xox[abposr]-[0-9]+-[A-Za-z0-9-]{10,}"
    rb"|(?:sk|rk)_live_[A-Za-z0-9]{24,}"
    rb"|sk-ant-[A-Za-z0-9_\-]{32,}"
    rb"|sk-proj-[A-Za-z0-9_\-]{32,}"
    rb"|AIza[0-9A-Za-z_\-]{35}"
    rb")"
)

#: Credentials removed from the free text an observation carries (signatures, docstring lines,
#: descriptions, routes, dependency names) before it leaves the machine, and refused by the server
#: if one is still there. Wider than the file check above, because a false match here only blanks
#: a few characters of a signature instead of blocking a sync.
_TEXT_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----.*?"
        r"(?:-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----|\Z)",
        re.DOTALL,
    ),
    re.compile(r"LS0tLS1CRUdJTi[A-Za-z0-9+/=]{6,}"),
    re.compile(r"(?<![A-Z0-9])(?:AKIA|ASIA|ABIA|ACCA)[0-9A-Z]{16}(?![A-Z0-9])"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{30,}"),
    re.compile(r"\b(?:glpat|gldt|glft|glsoat|glrt)-[A-Za-z0-9_\-]{20,}"),
    re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{12,}"),
    re.compile(r"\b(?:sk|rk)_live_[A-Za-z0-9]{16,}"),
    re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_\-]{32,}"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{35}"),
)
_TEXT_SECRET_PATTERN = re.compile(
    "|".join(f"(?:{pattern.pattern})" for pattern in _TEXT_SECRET_PATTERNS), re.DOTALL
)
#: No longer than any pattern's shortest match (a test pins this), so redacting a cell can never
#: push it past its length cap and make an otherwise valid observation invalid.
REDACTED_SECRET = "[redacted secret]"


def is_local_receipt(path: str) -> bool:
    """True for Menhir's own identity/sync receipts, which never travel."""
    if path in _RECEIPT_PATHS:
        return True
    head = path.split("/", 1)[0]
    return head in _RECEIPT_DIRS


def excluded_dir_reason(path: str) -> str | None:
    """Return a reason when *path* sits under a directory the scanner skips, else None.

    Root-only names (``results``, ``logs``, ``coverage``) are matched at the first segment only,
    for the reason the scanner records: pruning them at any depth would delete a legitimate
    ``src/<pkg>/logs/`` package from every project that has one.
    """
    segments = path.split("/")
    directories = segments[:-1]
    for segment in directories:
        if segment in EXCLUDED_DIR_NAMES:
            return OmissionReason.EXCLUDED_DIR
    if directories and directories[0] in ROOT_ONLY_EXCLUDED_DIR_NAMES:
        return OmissionReason.EXCLUDED_DIR
    return None


def _is_ssh_key_name(lowered: str) -> bool:
    """`id_rsa` and renamed copies (`id_rsa_work`, `id_ed25519.old`), but not `.pub` or source."""
    for prefix in _SECRET_KEY_PREFIXES:
        if lowered == prefix:
            return True
        # Anything but a letter after the key type is a renamed copy: `id_rsa_work`, `id_rsa.old`,
        # `id_rsa~`, `id_rsa2`, `id_rsa (copy)`. A letter makes another word (`id_rsax`).
        if lowered.startswith(prefix) and not lowered[len(prefix)].isalpha():
            # `.pub` anywhere after the key type is a public key, also as `id_rsa.pub.bak`.
            if ".pub" in lowered[len(prefix):]:
                return False
            return posixpath.splitext(lowered)[1] not in _KEY_NAMED_SOURCE_EXTENSIONS
    return False


def secret_risk_label(path: str) -> str | None:
    """Return a short label when *path* looks like secret material, else None."""
    basename = posixpath.basename(path)
    lowered = basename.lower()

    # `.env`, `.env.local`, `.env.production` -- but not `.env.example` and friends.
    # Also `prod.env`, `secrets.env` and `app.env.local`: the `.env` marker anywhere after the name.
    is_dotenv = lowered.startswith(".env") or lowered.endswith(".env") or ".env." in lowered
    if is_dotenv and not lowered.endswith(_ENV_SAFE_SUFFIXES):
        return "dotenv file (may hold real credentials)"
    if lowered in _SECRET_BASENAMES:
        return "credential file"
    if _is_ssh_key_name(lowered):
        return "private key or keystore material"
    if lowered.startswith(_SERVICE_ACCOUNT_PREFIXES) and lowered.endswith(".json"):
        return "credential file"
    suffix = posixpath.splitext(lowered)[1]
    if (
        suffix in _SECRET_EXTENSIONS
        or lowered.endswith(_SECRET_NAME_SUFFIXES)
        or any(infix in lowered for infix in _SECRET_NAME_INFIXES)
    ):
        return "private key or keystore material"
    lowered_path = path.lower()
    if any(lowered_path == tail or lowered_path.endswith("/" + tail)
           for tail in _SECRET_PATH_SUFFIXES):
        return "credential file"
    directories = lowered_path.split("/")[:-1]
    parent = "/".join(directories)
    if any(segment in _SECRET_DIR_NAMES for segment in directories) or any(
        f"/{tail}/" in f"/{parent}/" for tail in _SECRET_DIR_PATHS
    ):
        return "inside a directory that conventionally holds credentials"
    return None


def _holds_encoded_private_key(data: bytes) -> bool:
    if _ENCODED_PRIVATE_KEY.search(data):
        return True
    return _ENCODED_PRIVATE_KEY.search(_ENCODED_BREAKS.sub(b"", data)) is not None


def redact_secret_text(text: str) -> str:
    """*text* with every credential the text patterns recognise replaced by a marker.

    One pass over all patterns at once, so a replacement cannot create a new match for a pattern
    that already ran (the marker sits next to the following text). Repeated until stable as well,
    in case two matches overlap.
    """
    while True:
        redacted = _TEXT_SECRET_PATTERN.sub(REDACTED_SECRET, text)
        if redacted == text:
            return text
        text = redacted


def secret_text_found(text: str) -> bool:
    """True when *text* still holds something the text patterns recognise."""
    return _TEXT_SECRET_PATTERN.search(text) is not None


def secret_content_label(data: bytes) -> str | None:
    """A short label when *data* holds a private key, an AWS access key id or an access token."""
    if _PRIVATE_KEY_BLOCK.search(data) or _holds_encoded_private_key(data):
        return "file contains a private key"
    for match in _AWS_ACCESS_KEY_ID.finditer(data):
        if not match.group(0).endswith(b"EXAMPLE"):
            return "file contains an AWS access key id"
    if _FILE_TOKEN_PATTERN.search(data):
        return "file contains an access token"
    return None


@dataclass(frozen=True)
class SelectionPolicy:
    """Applies the rules above, with explicit per-path secret overrides.

    ``allowed_secret_paths`` is supplied per invocation rather than persisted. That is the
    conservative branch of the plan's open decision 3 -- a stored path override silently
    re-authorizes every future sync, and re-typing it is cheap next to uploading a key nobody meant
    to send. What does persist is a `.menhir-sync` approval, and only for one file's exact bytes:
    the bundler checks the digest, so an edit is refused again rather than re-authorized.
    """

    max_file_bytes: int
    allowed_secret_paths: frozenset[str] = field(default_factory=frozenset)

    def classify(self, path: str, size: int) -> PathVerdict:
        if is_local_receipt(path):
            return PathVerdict(
                Decision.OMIT, OmissionReason.RECEIPT, "Menhir's own local identity receipt."
            )
        excluded = excluded_dir_reason(path)
        if excluded:
            return PathVerdict(
                Decision.OMIT, excluded, "inside a directory the structure scanner skips."
            )
        secret = secret_risk_label(path)
        if secret and path not in self.allowed_secret_paths:
            return PathVerdict(Decision.REFUSE, "secret_risk", secret)
        if size > self.max_file_bytes:
            return PathVerdict(
                Decision.OMIT,
                OmissionReason.OVERSIZE,
                f"{size} bytes is over the {self.max_file_bytes}-byte per-file limit.",
            )
        return PathVerdict(Decision.INCLUDE)

    def classify_content(self, path: str, data: bytes) -> PathVerdict:
        """Refuse a file that :meth:`classify` included when its bytes hold a secret (#814).

        Run on the bytes that would be bundled, so nothing is read twice. The same per-run
        ``allowed_secret_paths`` override applies. A lasting approval of a fixture is bound to its
        bytes by the bundler (``.menhir-sync`` ``approve`` lines), not decided here.
        """
        secret = secret_content_label(data)
        if secret and path not in self.allowed_secret_paths:
            return PathVerdict(Decision.REFUSE, "secret_risk", secret)
        return PathVerdict(Decision.INCLUDE)
