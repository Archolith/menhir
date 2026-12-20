"""Authoritative graph-backend configuration resolver shared by setup, preflight, and startup (#109)."""

from __future__ import annotations

import importlib.metadata
import importlib.util
import os
from pathlib import Path

from dotenv import dotenv_values
from dotenv.main import DotEnv

from menhir.infrastructure.paths import state_dir

#: Supported graph backends selectable via `--backend` or `MENHIR_GRAPH_BACKEND`.
SETUP_BACKENDS = ("falkor", "neo4j")
VALID_GRAPH_BACKENDS = frozenset(SETUP_BACKENDS)

#: Qualified embedded FalkorDBLite distribution version.
FALKOR_REQUIRED_VERSION = "0.11.0"
FALKOR_EXTRA_SPEC = f"falkordblite=={FALKOR_REQUIRED_VERSION}"


def resolve_env_file(home: Path) -> Path:
    """Return the active `.env` file path, respecting an explicit `ENV_FILE` override."""

    explicit = os.getenv("ENV_FILE", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    return home / ".env"


def load_env_mapping(env_path: Path) -> dict[str, str]:
    """Read raw values from *env_path* without expanding references."""

    if not env_path.is_file():
        return {}
    raw = dotenv_values(env_path, interpolate=False)
    return {
        str(k): str(v).strip()
        for k, v in raw.items()
        if k and v is not None and str(v).strip()
    }


def _expanded_env(env_path: Path | None) -> dict[str, str | None]:
    """Preview startup interpolation without exporting file contents to the process."""
    if env_path is None or not env_path.is_file():
        return {}
    return DotEnv(env_path, override=False).dict()


def _backend_from_env_file(env_path: Path) -> str:
    values = _expanded_env(env_path)
    return (values.get("MENHIR_GRAPH_BACKEND") or "").strip()


def _read_proc_env_key(key: str) -> str:
    """Read a known configuration key from process env using literal env-var names."""

    if key == "MENHIR_GRAPH_BACKEND":
        return os.getenv("MENHIR_GRAPH_BACKEND", "").strip()
    if key == "MENHIR_FALKOR_PATH":
        return os.getenv("MENHIR_FALKOR_PATH", "").strip()
    if key == "MENHIR_STATE_DIR":
        return os.getenv("MENHIR_STATE_DIR", "").strip()
    if key == "WORKSPACE_ROOT":
        return os.getenv("WORKSPACE_ROOT", "").strip()
    raise ValueError(f"Unsupported env setting key: {key!r}")


def resolve_env_setting(
    key: str,
    env_path: Path | None = None,
    *,
    env_values: dict[str, str] | None = None,
) -> str | None:
    """Resolve *key* with runtime precedence: process env > active *env_path* > None."""

    from_proc = _read_proc_env_key(key)
    if from_proc:
        return from_proc
    mapping = env_values if env_values is not None else (load_env_mapping(env_path) if env_path else {})
    val = mapping.get(key, "").strip()
    return val or None


def detect_prior_backend(env_path: Path) -> str | None:
    """Return the existing configured backend, or None only for a genuinely fresh install.

    Precedence:
    1. Explicit `MENHIR_GRAPH_BACKEND` in process env or expanded from *env_path*.
    2. Any pre-existing *env_path* on disk is conservatively treated as an existing `neo4j`
       installation (even if it relies on default `NEO4J_URI` without setting `NEO4J_URI`).
    3. Otherwise `None` (fresh install).
    """

    explicit = _read_proc_env_key("MENHIR_GRAPH_BACKEND") or _backend_from_env_file(env_path)
    if explicit:
        return explicit.lower()
    if env_path.is_file():
        return "neo4j"
    return None


def validate_graph_backend(value: str, *, source: str = "MENHIR_GRAPH_BACKEND") -> str:
    """Normalize and validate a graph backend name ('falkor' or 'neo4j')."""

    normalized = value.strip().lower()
    if normalized not in VALID_GRAPH_BACKENDS:
        if source == "--backend":
            raise ValueError(f"--backend must be one of {', '.join(SETUP_BACKENDS)}.")
        raise ValueError(
            f"Unsupported {source}={normalized!r}; expected one of "
            f"{sorted(VALID_GRAPH_BACKENDS)}"
        )
    return normalized


def resolve_effective_backend(
    *,
    explicit_backend: str | None = None,
    env_path: Path | None = None,
    settings: object | None = None,
    include_process_env: bool = True,
) -> str:
    """Return the validated effective runtime graph backend ('falkor' or 'neo4j').

    Precedence when ``include_process_env=True`` (setup/CLI preflight):
    process env ``MENHIR_GRAPH_BACKEND`` > ``explicit_backend`` > ``settings.graph_backend``
    > active ``env_path`` > default ``'neo4j'``.

    When ``include_process_env=False`` (runtime callers holding an already-loaded ``settings``
    object): ``explicit_backend`` > ``settings.graph_backend`` > ``env_path`` > ``'neo4j'``.
    """

    if include_process_env:
        from_proc = os.getenv("MENHIR_GRAPH_BACKEND", "").strip()
        if from_proc:
            return validate_graph_backend(from_proc)
    if explicit_backend and explicit_backend.strip():
        return validate_graph_backend(explicit_backend, source="--backend")
    if settings is not None:
        from_settings = str(getattr(settings, "graph_backend", "") or "").strip()
        if from_settings:
            return validate_graph_backend(from_settings)
    if env_path is not None:
        from_file = _backend_from_env_file(env_path)
        if from_file:
            return validate_graph_backend(from_file)
    return "neo4j"


def resolve_default_falkor_db_path(env_path: Path | None = None) -> Path:
    """Return the default embedded FalkorDBLite `.rdb` path using runtime state-dir precedence.

    Respects `MENHIR_STATE_DIR` and legacy `WORKSPACE_ROOT` from BOTH process environment and
    *env_path* so setup and runtime always agree on the database file location.
    """

    return _default_falkor_path(_expanded_env(env_path))


def _default_falkor_path(values: dict[str, str | None]) -> Path:
    root = state_dir(defaults=values)
    if not root.is_absolute():
        raise ValueError(
            "FalkorDBLite requires an absolute path for the selected MENHIR_STATE_DIR or WORKSPACE_ROOT. "
            "Set MENHIR_FALKOR_PATH to the absolute path of the existing database "
            "so hooks and the server open the same file."
        )
    return (root / "menhir.rdb").resolve()


def resolve_falkor_db_path(raw: str | None = None, *, env_path: Path | None = None) -> Path:
    """Resolve and validate an explicit or default embedded FalkorDBLite `.rdb` path."""

    candidate = (raw or "").strip()
    if candidate:
        # The CLI accepts relative --falkor-path and persists an absolute path.
        resolved = Path(candidate).expanduser().resolve()
    else:
        # A pinned file takes precedence even if the unused default is relative.
        values = _expanded_env(env_path)
        configured = os.getenv("MENHIR_FALKOR_PATH", values.get("MENHIR_FALKOR_PATH") or "").strip()
        if configured:
            path = Path(configured).expanduser()
            if not path.is_absolute():
                raise ValueError("MENHIR_FALKOR_PATH must be an absolute path.")
            resolved = path.resolve()
        else:
            resolved = _default_falkor_path(values)
    if resolved.is_dir():
        raise ValueError(f"--falkor-path must be a file path, not a directory: {resolved}")
    return resolved


def validate_backend_options(
    *,
    effective_backend: str,
    explicit_backend: str | None,
    compose_neo4j: bool,
    falkor_path: str | None,
    create_env: bool,
    provider: str | None = None,
) -> None:
    """Validate backend option compatibility before any `.env` mutation occurs."""

    if explicit_backend is not None and explicit_backend not in SETUP_BACKENDS:
        raise ValueError(f"--backend must be one of {', '.join(SETUP_BACKENDS)}.")
    process_backend = os.getenv("MENHIR_GRAPH_BACKEND", "").strip().lower() or None
    if explicit_backend is not None and process_backend is not None and process_backend != explicit_backend:
        raise ValueError(
            f"Process environment sets MENHIR_GRAPH_BACKEND={process_backend!r}, which overrides "
            f"--backend {explicit_backend!r}. Unset MENHIR_GRAPH_BACKEND in your shell or pass "
            f"--backend {process_backend}."
        )
    if (
        provider is not None
        or compose_neo4j
        or explicit_backend is not None
        or (falkor_path is not None and falkor_path.strip())
    ) and not create_env:
        raise ValueError("--provider, --compose-neo4j, and --backend need the .env step; drop --no-env.")
    if compose_neo4j and effective_backend == "falkor":
        raise ValueError(
            "--compose-neo4j cannot be combined with embedded FalkorDBLite (MENHIR_GRAPH_BACKEND=falkor); "
            "embedded FalkorDBLite needs no Neo4j container."
        )
    if falkor_path and falkor_path.strip() and effective_backend != "falkor":
        raise ValueError(
            "--falkor-path requires --backend falkor (or MENHIR_GRAPH_BACKEND=falkor already configured)."
        )
    if falkor_path and falkor_path.strip():
        process_falkor_path = os.getenv("MENHIR_FALKOR_PATH", "").strip()
        if process_falkor_path:
            requested_resolved = Path(falkor_path.strip()).expanduser().resolve()
            process_resolved = Path(process_falkor_path).expanduser().resolve()
            if requested_resolved != process_resolved:
                raise ValueError(
                    f"Process environment sets MENHIR_FALKOR_PATH={process_falkor_path!r}, which overrides "
                    f"--falkor-path {falkor_path!r}. Unset MENHIR_FALKOR_PATH in your shell or pass the matching path."
                )


def falkor_runtime_status() -> tuple[bool, str | None]:
    """Return ``(ok, installed_version)`` for the qualified FalkorDBLite runtime."""

    try:
        installed_version = importlib.metadata.version("falkordblite")
    except importlib.metadata.PackageNotFoundError:
        installed_version = None
    try:
        module_ok = importlib.util.find_spec("redislite.falkordb_client") is not None
    except ModuleNotFoundError:
        module_ok = False
    ok = module_ok and installed_version == FALKOR_REQUIRED_VERSION
    return ok, installed_version
