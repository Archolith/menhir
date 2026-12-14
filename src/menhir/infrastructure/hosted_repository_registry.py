"""Hosted-repository registry (plan phase P3a, subset of plan section 3.2).

A repository can be marked *hosted* by an operator action, before any checkout
of it is scanned. Hosted state lives on its own nodes, separate from project
identity:

    (:Repository {repository_id, hosted, hosted_at, hosted_by, unhosted_at?})
        <-[:ALIAS_OF]- (:RepositoryAlias {kind: 'remote', key, key_version: 1,
                            alias_key, raw, observed_at, source: 'operator'})

``key`` is ``remote_key(remote_url)`` from
:mod:`menhir.domain.repository_identity` -- the same normalization Beacon uses,
so different spellings of one remote (https vs scp form, ``.git``, case) host
the same repository.

Uniqueness: ``Repository.repository_id`` is unique, and
``(RepositoryAlias.kind, RepositoryAlias.key)`` is unique. Both backends Menhir
runs support composite uniqueness -- Neo4j does, and FalkorDB does through the
native ``GRAPH.CONSTRAINT ... PROPERTIES n`` form used in
:mod:`menhir.infrastructure.falkor_schema` (the existing composite constraints
on ``(bound_host, root_key)`` and ``(structure_project_id, structure_path)``
already rely on it) -- so the composite constraint is used directly, with no
synthetic single-property substitute. A synthetic ``alias_key``
(``kind + ':' + key``) is still stored on every alias: it makes the merge key
readable in logs and leaves a portable fallback if a future backend lacks
composite uniqueness, but it is not the constrained property.

Every function takes a graph store ``neo4j`` -- any object with
``execute(query, params)``, the same surface
:mod:`menhir.infrastructure.project_identity_binding` uses. Timestamps go
through :mod:`menhir.infrastructure.cypher_dialect` (``dialect_for`` /
``now`` / ``now_params``) so the same Cypher runs on Neo4j (its own clock function)
and FalkorDB (a bound ISO string).

Unhosting an unknown remote raises ``ValueError`` (a not-found result is not
returned): hosting is an explicit operator act, so naming a repository that
was never hosted is an operator error worth surfacing, not an empty answer.
"""

from __future__ import annotations

import uuid
from typing import Any, Protocol
from urllib.parse import urlsplit

from menhir.domain.repository_identity import remote_key
from menhir.infrastructure.cypher_dialect import dialect_for
from menhir.infrastructure.schema import HOSTED_REPOSITORY_CONSTRAINTS

__all__ = [
    "HostedRepositoryRegistry",
    "HOSTED_REPOSITORY_CONSTRAINTS",
    "ensure_hosted_repository_schema",
    "host_repository",
    "is_hosted",
    "list_hosted_repositories",
    "unhost_repository",
]

_KIND_REMOTE = "remote"
_KEY_VERSION = 1
_SOURCE_OPERATOR = "operator"


def _alias_key(kind: str, key: str) -> str:
    return f"{kind}:{key}"


def _scrub_raw(remote_url: str) -> str:
    """The stored ``raw`` form: the caller's URL with any userinfo/query/fragment dropped.

    ``raw`` is provenance for an operator, never a credential store, so a token
    embedded in a remote URL must not land in the graph.
    """
    text = (remote_url or "").strip()
    if "://" not in text:
        return text
    parts = urlsplit(text)
    host = parts.hostname or ""
    try:
        port = parts.port
    except ValueError:
        return text
    netloc = f"{host}:{port}" if port else host
    return f"{parts.scheme}://{netloc}{parts.path}"


class _Store(Protocol):
    """The slice of a graph store the registry uses."""

    def execute(
        self, query: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]: ...


def _clean(value: object) -> object:
    if value is None or isinstance(value, (str, int, float, bool, list, dict)):
        return value
    isoformat = getattr(value, "isoformat", None)
    if callable(isoformat):
        try:
            return isoformat()
        except Exception:
            return str(value)
    return str(value)


def _row_to_dict(row: dict[str, Any]) -> dict[str, Any]:
    return {str(k): _clean(v) for k, v in dict(row).items()}


def _key_or_refuse(remote_url: str, *, action: str) -> str:
    key = remote_key(remote_url or "")
    if not key:
        raise ValueError(
            f"refusing to {action} repository: remote_url {remote_url!r} produces an "
            "empty remote key (no usable host/path, or an invalid port); nothing was changed"
        )
    return key


def ensure_hosted_repository_schema(store: _Store) -> dict[str, Any]:
    """Create the hosted-repository uniqueness constraints if absent (Neo4j).

    The phase-one bootstrap already creates them on both backends (FalkorDB derives its
    native constraints from ``PHASE_ONE_REQUIRED_CONSTRAINTS``), so on a native backend this
    is a no-op. Neo4j runs the DDL in
    :data:`menhir.infrastructure.schema.HOSTED_REPOSITORY_CONSTRAINTS`.
    """
    if dialect_for(store).native:
        return {"status": "ok", "skipped": True}
    for statement in HOSTED_REPOSITORY_CONSTRAINTS:
        store.execute(statement, {})
    return {"status": "ok", "skipped": False}


def host_repository(store: _Store, remote_url: str, *, hosted_by: str) -> dict[str, Any]:
    """Mark the repository named by *remote_url* as hosted, idempotently.

    One ``MERGE`` on the alias ``(kind, key)`` is the whole write, so two
    concurrent hosts of the same remote converge on one alias and one
    ``:Repository`` instead of racing a check-then-create. A second call (in
    any spelling of the same remote) returns the existing ``repository_id``;
    re-hosting an unhosted repository sets ``hosted`` true again on that same
    node. Refuses an empty remote key with ``ValueError``.
    """
    key = _key_or_refuse(remote_url, action="host")
    dialect = dialect_for(store)
    now_expr = dialect.now("now")
    params: dict[str, Any] = {
        "kind": _KIND_REMOTE,
        "key": key,
        "alias_key": _alias_key(_KIND_REMOTE, key),
        "key_version": _KEY_VERSION,
        "raw": _scrub_raw(remote_url),
        "repository_id": str(uuid.uuid4()),
        "hosted_by": (hosted_by or "").strip() or _SOURCE_OPERATOR,
    }
    params.update(dialect.now_params("now"))
    rows = store.execute(
        f"""
        MERGE (a:RepositoryAlias {{kind: $kind, key: $key}})
          ON CREATE SET a.alias_key = $alias_key, a.key_version = $key_version,
                        a.raw = $raw, a.observed_at = {now_expr}, a.source = 'operator'
          ON MATCH SET a.alias_key = $alias_key, a.raw = $raw,
                       a.observed_at = {now_expr}, a.source = 'operator'
        MERGE (a)-[:ALIAS_OF]->(r:Repository)
          ON CREATE SET r.repository_id = $repository_id, r.hosted = true,
                        r.hosted_at = {now_expr}, r.hosted_by = $hosted_by
          ON MATCH SET r.hosted = true, r.hosted_at = {now_expr},
                       r.hosted_by = $hosted_by, r.unhosted_at = null
        RETURN r.repository_id AS repository_id, r.hosted AS hosted,
               r.hosted_at AS hosted_at, r.hosted_by AS hosted_by,
               r.unhosted_at AS unhosted_at, a.kind AS kind, a.key AS key,
               a.key_version AS key_version, a.raw AS raw, a.alias_key AS alias_key,
               a.observed_at AS observed_at, a.source AS source
        """,
        params,
    )
    if not rows:  # pragma: no cover - MERGE always returns a row
        raise RuntimeError(f"hosting {remote_url!r} returned no row")
    result = _row_to_dict(rows[0])
    result["remote_key"] = key
    return result


def unhost_repository(store: _Store, remote_url: str) -> dict[str, Any]:
    """Mark the repository named by *remote_url* as not hosted.

    Sets only ``hosted = false`` (plus ``unhosted_at``) on the ``:Repository``
    node. Nothing else is touched -- in particular existing projects and their
    ``:ProjectIdentity`` bindings are left exactly as they are. An unknown
    remote key raises ``ValueError`` (see the module docstring).
    """
    key = _key_or_refuse(remote_url, action="unhost")
    dialect = dialect_for(store)
    now_expr = dialect.now("now")
    params: dict[str, Any] = {"kind": _KIND_REMOTE, "key": key}
    params.update(dialect.now_params("now"))
    rows = store.execute(
        f"""
        MATCH (a:RepositoryAlias {{kind: $kind, key: $key}})-[:ALIAS_OF]->(r:Repository)
        SET r.hosted = false, r.unhosted_at = {now_expr}
        RETURN r.repository_id AS repository_id, r.hosted AS hosted,
               r.hosted_at AS hosted_at, r.hosted_by AS hosted_by,
               r.unhosted_at AS unhosted_at, a.kind AS kind, a.key AS key,
               a.key_version AS key_version, a.raw AS raw, a.alias_key AS alias_key,
               a.observed_at AS observed_at, a.source AS source
        """,
        params,
    )
    if not rows:
        raise ValueError(
            f"no hosted repository found for remote_url {remote_url!r} "
            f"(remote key {key!r}): not found; nothing was changed"
        )
    result = _row_to_dict(rows[0])
    result["remote_key"] = key
    return result


def list_hosted_repositories(
    store: _Store, include_unhosted: bool = False
) -> list[dict[str, Any]]:
    """Every hosted repository, ordered by remote key.

    With ``include_unhosted`` false (the default) only repositories whose
    ``hosted`` is true are returned; unhosted ones are excluded, not hidden
    behind a flag in the row.
    """
    rows = store.execute(
        """
        MATCH (a:RepositoryAlias {kind: $kind})-[:ALIAS_OF]->(r:Repository)
        WHERE $include_unhosted OR coalesce(r.hosted, false) = true
        RETURN r.repository_id AS repository_id, r.hosted AS hosted,
               r.hosted_at AS hosted_at, r.hosted_by AS hosted_by,
               r.unhosted_at AS unhosted_at, a.kind AS kind, a.key AS key,
               a.key_version AS key_version, a.raw AS raw, a.alias_key AS alias_key,
               a.observed_at AS observed_at, a.source AS source
        ORDER BY a.key
        """,
        {"kind": _KIND_REMOTE, "include_unhosted": bool(include_unhosted)},
    )
    out: list[dict[str, Any]] = []
    for row in rows or []:
        item = _row_to_dict(row)
        item["remote_key"] = item.get("key")
        out.append(item)
    return out


def is_hosted(store: _Store, key: str) -> bool:
    """True only if an alias for *key* exists and its repository is hosted.

    *key* is a remote key (``remote_key(url)`` output), not a URL. An empty
    key is never hosted.
    """
    if not key or not str(key).strip():
        return False
    rows = store.execute(
        """
        MATCH (a:RepositoryAlias {kind: $kind, key: $key})-[:ALIAS_OF]->(r:Repository)
        RETURN coalesce(r.hosted, false) AS hosted
        """,
        {"kind": _KIND_REMOTE, "key": str(key).strip()},
    )
    return bool(rows) and rows[0].get("hosted") is True


class HostedRepositoryRegistry:
    """The registry bound to one backend's store, handed out by ``GraphBackend.hosted_repositories``.

    Application code reaches the registry through the backend, not through a raw store.
    """

    def __init__(self, store: _Store) -> None:
        self._store = store

    def host(self, remote_url: str, *, hosted_by: str) -> dict[str, Any]:
        return host_repository(self._store, remote_url, hosted_by=hosted_by)

    def unhost(self, remote_url: str) -> dict[str, Any]:
        return unhost_repository(self._store, remote_url)

    def list(self, include_unhosted: bool = False) -> list[dict[str, Any]]:
        return list_hosted_repositories(self._store, include_unhosted)

    def is_hosted(self, key: str) -> bool:
        return is_hosted(self._store, key)
