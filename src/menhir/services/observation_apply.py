"""Apply a client-supplied project observation to the structure graph.

The observation is already a complete, validated scan description.  Applying it
must not inspect the checkout again: the client owns the filesystem facts and
the server only settles the remote identity and publishes the supplied scan.
"""

from __future__ import annotations

from menhir.infrastructure.structure_write_fence import (
    WRITE_AUTH_SELF_DECLARED,
    StaleIdentityClaim,
    StaleObservation,
    StaleStructureScan,
    StructureNameConflict,
    StructureNameOwned,
    StructureWritesFrozen,
    WriteAttribution,
)
from menhir.services.project_identity_service import (
    RemoteCheckoutRefused,
    settle_remote_checkout,
)
from menhir.snapshot.observation import ObservationError, observation_to_scan


def _refusal(code: str, exc: Exception) -> dict[str, object]:
    """Build the stable refusal response for an expected apply failure."""
    return {"applied": False, "code": code, "message": str(exc) or code}


MAX_ATTEMPTS = 3


def apply_observation(
    graph_adapter,
    observation: dict,
    *,
    host_label: str,
    root_path: str,
    name: str,
    scan_started_at: int,
    principal: str,
    upload_id: str,
    write_auth: str = WRITE_AUTH_SELF_DECLARED,
) -> dict:
    """Apply one remote observation without reading the checkout.

    ``write_auth`` is how far ``principal`` can be trusted (``verified`` or ``self_declared``);
    the caller captures it from the request while still on the request's context, because this
    function runs on a worker thread. It is recorded with the publication, never inferred here.

    The graph adapter methods used here are synchronous, like the methods used
    by ``scan_and_write_project``; consequently this function is synchronous
    as well.

    A plain scan-generation or claim supersession (not a stale observation and
    not a name collision) only means another apply took a newer generation
    between ours being issued and published. The whole sequence is retried, up
    to ``MAX_ATTEMPTS`` attempts with the same observation and
    ``scan_started_at``, so the observation-order check decides who wins
    rather than generation issue order. The result reports ``attempts``.
    """
    result: dict = {}
    for attempt in range(1, MAX_ATTEMPTS + 1):
        result = _apply_once(
            graph_adapter,
            observation,
            host_label=host_label,
            root_path=root_path,
            name=name,
            scan_started_at=scan_started_at,
            principal=principal,
            upload_id=upload_id,
            write_auth=write_auth,
        )
        result["attempts"] = attempt
        if result.get("code") != "observation.stale_scan":
            break
    return result


def _nested_links_wrong(graph_adapter, scan, *, name: str, root_path: str, host: str) -> bool:
    nested = [str(n.rel_path) for n in (scan.nested_repos or [])]
    return bool(nested) and graph_adapter.nested_links_wrong(name, root_path, nested, host)


def _apply_once(
    graph_adapter,
    observation: dict,
    *,
    host_label: str,
    root_path: str,
    name: str,
    scan_started_at: int,
    principal: str,
    upload_id: str,
    write_auth: str = WRITE_AUTH_SELF_DECLARED,
) -> dict:
    """One settle -> begin scan -> fingerprint -> write/refresh sequence."""
    attribution = WriteAttribution(
        by=principal, source=f"observation:{upload_id}", auth=write_auth
    )
    try:
        claim = settle_remote_checkout(
            graph_adapter,
            host_label=host_label,
            root_path=root_path,
            repository=observation["repository"],
        )
        scan_generation = graph_adapter.begin_structure_scan(claim)
        scan = observation_to_scan(observation, name=name, root_path=root_path)
        scan.project_id = claim.project_id
        scan.identity_generation = claim.generation
        scan.scan_generation = scan_generation

        stored_fingerprint = graph_adapter.get_scan_fingerprint(
            name, project_id=claim.project_id
        )
        # An unchanged observation still writes when the umbrella's nested links are wrong.
        if stored_fingerprint == scan.scan_fingerprint and not _nested_links_wrong(
            graph_adapter, scan, name=name, root_path=root_path, host=claim.host
        ):
            graph_adapter.refresh_indexed_binding(
                name,
                scan.scan_fingerprint,
                scan.indexed_commit,
                scan.indexed_repository,
                scan.indexed_dirty,
                claim=claim,
                scan_generation=scan_generation,
                observation_at=scan_started_at,
                attribution=attribution,
            )
            return {
                "applied": True,
                "outcome": "skipped",
                "project_id": claim.project_id,
                "scan_generation": scan_generation,
                "counts": {},
            }

        counts = graph_adapter.write_project_structure(
            scan,
            f"observation:{upload_id}",
            principal,
            host=claim.host,
            observation_at=scan_started_at,
            attribution=attribution,
        )
        return {
            "applied": True,
            "outcome": "written",
            "project_id": claim.project_id,
            "scan_generation": scan_generation,
            "counts": counts,
        }
    except RemoteCheckoutRefused as exc:
        return _refusal("observation.unhosted", exc)
    except StaleObservation as exc:
        return _refusal("observation.stale_order", exc)
    except StructureNameOwned as exc:
        return _refusal("observation.name_owned", exc)
    except StructureNameConflict as exc:
        return _refusal("observation.name_conflict", exc)
    except (StaleStructureScan, StaleIdentityClaim) as exc:
        return _refusal("observation.stale_scan", exc)
    except StructureWritesFrozen as exc:
        return _refusal("observation.frozen", exc)
    except ObservationError as exc:
        return _refusal("observation.invalid", exc)
    except ValueError as exc:
        return _refusal("observation.invalid", exc)
