"""Remote-project identity helpers.

A project whose identity is bound to a remote host (``binding_host`` starts with
``remote:``) must not be read from or written to disk by server-side readers.
The set of remote project names comes from
:meth:`menhir.infrastructure.memory_graph_adapter_structure.StructureMixin.remote_structure_project_names`.
"""

from __future__ import annotations

from menhir.infrastructure.graph_backend import GraphOperationNotImplemented


class RemoteProjectsUnknown(RuntimeError):
    """The graph adapter cannot say which projects are remote, so disk access is not safe."""

    def __init__(self, adapter: str) -> None:
        super().__init__(
            f"{adapter} cannot list remote-bound structure projects; refusing to touch a "
            "project's recorded root on disk without knowing whether it is a client's path."
        )


def remote_project_names(graph_adapter) -> set[str]:
    """Return the set of structure project names bound to a remote host.

    Fails closed: an adapter that cannot answer raises ``RemoteProjectsUnknown`` rather than
    returning an empty set, because "no remote projects" would let a caller touch the server's
    disk at a client-reported root.
    """
    try:
        lookup = graph_adapter.remote_structure_project_names
    except AttributeError as exc:
        raise RemoteProjectsUnknown(type(graph_adapter).__name__) from exc
    try:
        return set(lookup())
    except GraphOperationNotImplemented as exc:
        raise RemoteProjectsUnknown(type(graph_adapter).__name__) from exc


def is_remote_project(graph_adapter, name: str) -> bool:
    """Return True when *name* is in the remote project set."""
    return name in remote_project_names(graph_adapter)


def refuse_if_remote(graph_adapter, name: str) -> None:
    """Raise ``ProjectIdentityRefused`` for a remote project, or when that cannot be known."""
    from menhir.domain.project_identity import ProjectIdentityRefused

    try:
        remote = is_remote_project(graph_adapter, name)
    except RemoteProjectsUnknown as exc:
        raise ProjectIdentityRefused(f"Project {name} refused: {exc}") from exc
    if remote:
        raise ProjectIdentityRefused(
            f"Project {name} is a remote checkout; it is updated only by "
            "observation upload (menhir sync --send-observation)."
        )
