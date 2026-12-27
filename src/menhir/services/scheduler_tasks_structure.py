"""Structure-graph refresh job.

Part of menhir.services.scheduler_tasks; re-exported by that facade.
"""

from __future__ import annotations

import asyncio
import os
from menhir.infrastructure.project_identity_binding import binding_host
from menhir.infrastructure.structure_write_fence import (
    STALE_WRITER_SECONDS,
    WRITE_AUTH_SYSTEM,
    IdentityClaim,
    WriteAttribution,
)
from menhir.services.scheduler_protocols import SchedulerGraphAdapter
from menhir.services.scheduler_tasks_core import logger
from menhir.services.remote_projects import RemoteProjectsUnknown, remote_project_names
from menhir.services.scheduler_tasks_telemetry import _write_project_index

#: Background writes have no request, so no caller to attribute: a stable system label.
_WATCHER_ATTRIBUTION = WriteAttribution(
    by="system", source="system:watcher", auth=WRITE_AUTH_SYSTEM
)


def claim_for_background_scan(
    graph_adapter: SchedulerGraphAdapter, name: str, root_path: str
) -> tuple[IdentityClaim | None, dict[str, str]]:
    """The identity an unattended scan of *root_path* writes under, or None and why it may not scan."""
    from menhir.infrastructure.repo_topology import classify_root
    from menhir.services.project_identity_service import settle_project_identity

    # CF-257 phase 0. The watcher is unattended and re-scans every known project on a timer,
    # so if a recorded root_path ever became a worktree -- a checkout moved, a directory
    # replaced -- it would refresh the canonical project from the wrong copy on every cycle
    # with nobody watching. The ingest guard cannot cover this: it runs at claim time, and
    # this path re-scans an already-claimed project. Reported like `path_missing`, never
    # raised: one unscannable project must not stop the sweep.
    topology = classify_root(root_path)
    if not topology.may_scan:
        logger.warning("Structure watcher refused %s at %s: %s", name, root_path, topology.detail)
        return None, {"status": f"identity_refused: {topology.kind.value}", "detail": topology.detail}
    # CF-257. The watcher writes through the same adapter method as everything else, so it
    # must settle identity too -- it re-scans every known project on a timer, which is exactly
    # why leaving it out produced 1,816 id-less nodes rather than a handful. It never mints:
    # an unattended job inventing an identity is the silent-mint failure this design refuses.
    try:
        claim, resolution = settle_project_identity(graph_adapter, root_path=root_path, display_name=name)
    except Exception as exc:  # noqa: BLE001 - one project must not stop the sweep
        return None, {"status": f"identity_error: {exc}"}
    if claim is None:
        return None, {"status": "identity_needs_decision", "reason": resolution.reason}
    return claim, {}


async def refresh_structure_graphs(
    graph_adapter: SchedulerGraphAdapter,
) -> dict[str, object]:
    """Re-scan all known projects whose file fingerprint has changed."""
    from menhir.infrastructure.project_scanner import ProjectScanner
    from menhir.infrastructure.scan_memory import memory_of
    from menhir.infrastructure.structure_write_fence import StructureWritesFrozen

    projects = await asyncio.to_thread(graph_adapter.list_structure_projects)
    if not projects:
        return {"projects_known": 0, "scanned": 0, "skipped": 0, "errors": 0}

    try:
        remote_names = remote_project_names(graph_adapter)
    except RemoteProjectsUnknown as exc:
        # Fail closed: without the remote set no project's recorded root may be touched.
        logger.warning("Structure watcher scanned nothing: %s", exc)
        return {
            "projects_known": len(projects),
            "scanned": 0,
            "skipped": 0,
            "errors": len(projects),
            "details": [
                {"project": p.get("name", ""), "status": "remote_check_unavailable"}
                for p in projects
            ],
        }

    scanner = ProjectScanner()
    scanned = 0
    skipped = 0
    errors = 0
    details: list[dict[str, str]] = []

    for proj in projects:
        name = proj.get("name", "")
        root_path = proj.get("root_path", "")
        if name in remote_names:
            skipped += 1
            details.append({"project": name, "status": "remote"})
            continue
        bound_host = str(proj.get("bound_host", "") or "")
        if bound_host and bound_host.casefold() != binding_host().casefold():
            # #104: another host's checkout -- its root is not this machine's to touch.
            skipped += 1
            details.append({"project": name, "status": "other_host", "host": bound_host})
            continue
        if not root_path or not await asyncio.to_thread(os.path.isdir, root_path):
            errors += 1
            details.append({"project": name, "status": "path_missing"})
            continue

        claim, refused = await asyncio.to_thread(claim_for_background_scan, graph_adapter, name, root_path)
        if claim is None:
            undecided = refused["status"] == "identity_needs_decision"
            skipped += undecided
            errors += not undecided
            details.append({"project": name, **refused})
            continue
        # A new scan number stops the save that is using the current one. A large project takes many
        # minutes to save, so starting over every cycle would never let it finish.
        writers = await asyncio.to_thread(graph_adapter.describe_active_writers, claim.project_id)
        if any(writer["age_s"] <= STALE_WRITER_SECONDS for writer in writers):
            skipped += 1
            details.append({"project": name, "status": "save_in_progress"})
            continue
        try:
            scan_generation = await asyncio.to_thread(
                graph_adapter.begin_structure_scan, claim
            )
            folders = await asyncio.to_thread(graph_adapter.get_scan_folders, claim.project_id)
            scan = await asyncio.to_thread(
                scanner.scan, root_path, name, memory=memory_of(root_path), **folders
            )
        except Exception as exc:
            errors += 1
            details.append({"project": name, "status": f"scan_error: {exc}"})
            logger.warning("Structure watcher scan failed for %s: %s", name, exc)
            continue
        scan.project_id = claim.project_id
        scan.identity_generation = claim.generation
        scan.scan_generation = scan_generation

        nested = [str(n.rel_path) for n in (getattr(scan, "nested_repos", None) or [])]
        try:
            stored_fp = await asyncio.to_thread(
                graph_adapter.get_scan_fingerprint, name, project_id=claim.project_id
            )
            skip = bool(stored_fp and stored_fp == scan.scan_fingerprint)
            if skip and nested:
                # An unchanged umbrella still rewrites when its nested-repo links are wrong.
                skip = not await asyncio.to_thread(
                    graph_adapter.nested_links_wrong, name, scan.root_path, nested, claim.host
                )
        except Exception as exc:  # noqa: BLE001 - one project must not stop the sweep
            errors += 1
            details.append({"project": name, "status": f"skip_check_error: {exc}"})
            logger.warning("Structure watcher skip check failed for %s: %s", name, exc)
            continue
        if skip:
            try:
                refresh = getattr(graph_adapter, "refresh_indexed_binding", None)
                if refresh is not None:
                    await asyncio.to_thread(
                        refresh, name, scan.scan_fingerprint, scan.indexed_commit,
                        scan.indexed_repository, scan.indexed_dirty,
                        claim=claim, scan_generation=scan_generation,
                        attribution=_WATCHER_ATTRIBUTION,
                    )
            except Exception as exc:
                errors += 1
                details.append({"project": name, "status": f"binding_error: {exc}"})
                continue
            skipped += 1
            continue

        try:
            # write_project_structure MERGEs thousands of nodes/edges — a heavy synchronous Neo4j
            # write. Offload it (like scanner.scan above) so the maintenance loop never freezes the
            # asyncio event loop while re-writing a large project's structure.
            counts = await asyncio.to_thread(
                graph_adapter.write_project_structure, scan, "watcher", "system",
                attribution=_WATCHER_ATTRIBUTION,
            )
            scanned += 1
            details.append({
                "project": name,
                "status": "refreshed",
                "entities": str(counts.get("entities", 0)),
                "edges": str(counts.get("edges", 0)),
            })
        except StructureWritesFrozen:
            # CF-257 phase 2. A migration holds the fence. Reported like `path_missing` and
            # `identity_refused` rather than raised: the sweep must not die because a migration is
            # in progress, and the next cycle picks the project up once the fence lifts.
            skipped += 1
            details.append({"project": name, "status": "frozen_for_migration"})
            continue
        except Exception as exc:
            errors += 1
            details.append({"project": name, "status": f"write_error: {exc}"})
            logger.warning("Structure watcher write failed for %s: %s", name, exc)

    # Write project index for hooks integration. A synchronous JSON write to the
    # user's home directory -- offload it like every other I/O in this job so the
    # maintenance loop never freezes the event loop for its duration.
    await asyncio.to_thread(_write_project_index, projects)

    return {
        "projects_known": len(projects),
        "scanned": scanned,
        "skipped": skipped,
        "errors": errors,
        "details": details,
    }
