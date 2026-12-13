"""Setup error/item types and provider/compose key tables.

Part of menhir.cli.setup; re-exported by that facade.
"""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from menhir.config.settings_model import MemorySettings

class SetupError(RuntimeError):
    """Raised when setup cannot preserve an existing local configuration safely."""


@dataclass(frozen=True)
class SetupItem:
    name: str
    status: str
    detail: str
    required: bool = True


SETUP_PROVIDERS = ("local", "openai")


_PROVIDER_KEYS: dict[str, dict[str, str | None]] = {
    "local": {
        "LLM_CHAT_PROVIDER": "local",
        "GRAPHITI_LLM_PROVIDER": "local",
        "GRAPHITI_EMBED_PROVIDER": "local",
        "LOCAL_LLM_BASE_URL": None,
        "LOCAL_LLM_CHAT_MODEL": None,
        "LOCAL_LLM_EMBED_MODEL": None,
    },
    "openai": {
        "LLM_CHAT_PROVIDER": "openai",
        "GRAPHITI_LLM_PROVIDER": "openai",
        "GRAPHITI_EMBED_PROVIDER": "openai",
        "OPENAI_API_KEY": None,
        "OPENAI_CHAT_MODEL": None,
        "OPENAI_EMBED_MODEL": None,
    },
}


_PROVIDER_DEFAULTS = {
    "local": {
        "LOCAL_LLM_BASE_URL": MemorySettings.local_llm_base_url,
        "LOCAL_LLM_CHAT_MODEL": MemorySettings.local_llm_chat_model,
    },
    "openai": {
        "OPENAI_CHAT_MODEL": MemorySettings.openai_chat_model,
        "OPENAI_EMBED_MODEL": MemorySettings.openai_embed_model,
    },
}


COMPOSE_NEO4J_KEYS: dict[str, str | None] = {
    "NEO4J_URI": "bolt://localhost:7687",
    "NEO4J_USER": "neo4j",
    "NEO4J_PASSWORD": "password",
    "NEO4J_DATABASE": "neo4j",
}


def _restrict_secret_file(path: Path) -> list[str]:
    """Tighten a secret-bearing file's ACL on Windows, where ``chmod`` cannot (CF-43).

    ``os.chmod`` on win32 toggles ONE bit -- the read-only attribute -- and does nothing to the
    ACL. So ``env_path.chmod(0o600)`` above is correct and sufficient on POSIX and inert on the
    platform this project is primarily developed on: the file stays readable by every account on
    the machine. The finding was closed on the POSIX half alone.

    `icacls` is the supported way to do this without a pywin32 dependency: strip inheritance and
    grant only the current user. Best-effort by design -- a setup command must not fail because
    an ACL could not be tightened, and the caller is told either way rather than being left to
    assume it worked.
    """
    if sys.platform != "win32":
        return []

    user = os.environ.get("USERNAME") or ""
    if not user:
        return [f"WARNING: could not restrict {path}: USERNAME is unset"]
    domain = os.environ.get("USERDOMAIN") or ""
    # Joined rather than interpolated: a literal backslash inside an f-string is an escape
    # sequence waiting to be mangled, and DOMAIN\user is exactly the shape icacls expects.
    principal = "\\".join([domain, user]) if domain else user

    try:
        completed = subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{principal}:F"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return [f"WARNING: could not restrict {path} to {principal}: {exc}"]

    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip().splitlines()
        return [
            f"WARNING: could not restrict {path} to {principal}: "
            f"icacls exited {completed.returncode}: {detail[0] if detail else 'no output'}"
        ]
    return [f"restricted {path} to {principal} (ACL)"]
