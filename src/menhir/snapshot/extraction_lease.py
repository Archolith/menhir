"""Who is allowed to extract a snapshot, and for how long.

Plan: `.agent/plans/menhir-mcp-snapshot-ingest-2026-09-16.md` (P3).
Design: `.agent/plans/menhir-snapshot-p3-extraction-design-2026-09-17.md` (decision 4).

The lease stops two extractions of one project interleaving into one root. It binds **snapshot,
owner and generation** -- never a project name alone -- so that evidence is tied to the entity,
version and holder it proves, and a fact about owner A can never silently become a fact about
owner B.

**The generation is the whole mechanism**, and it is why a claim is an exclusive file create rather
than a write. Each claim writes `<generation>.json` with `O_CREAT|O_EXCL`: two workers that both
read "the last lease expired" both compute the same next generation, both attempt to create it, and
the filesystem lets exactly one succeed. That is a real compare-and-swap, and it is the same lesson
as the P2B quota fix -- reading state and then writing it is not a decision, it is a race.

**The store is the authority on time, not the holder.** `check` reads the stored lease and judges
against that, so a worker whose clock is wrong, or which was paused and resumed, is refused by
supersession before its own expiry is even considered.

**No process identity is recorded, deliberately.** A PID is reused, and a PID in another namespace
is a different process entirely, so "the holder must be dead by now" is an inference about a
distributed system dressed up as a fact. The only evidence of death this module accepts is a lease
that expired, which is durable and checkable by anyone.

**A crash must not block the phase.** There is no lock to be left held: an abandoned lease simply
expires and the project becomes claimable with no operator action. That is the argument against a
bare lock file, and it is asserted in `test_a_crashed_holder_does_not_block_the_project_forever`
rather than only claimed here.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

__all__ = [
    "ERR_LEASE_EXPIRED",
    "ERR_LEASE_HELD",
    "ERR_LEASE_NOT_HELD",
    "ERR_LEASE_SUPERSEDED",
    "ExtractionLease",
    "LeaseError",
    "LeaseStore",
]

ERR_LEASE_HELD = "snapshot.lease.held"
ERR_LEASE_EXPIRED = "snapshot.lease.expired"
ERR_LEASE_SUPERSEDED = "snapshot.lease.superseded"
ERR_LEASE_NOT_HELD = "snapshot.lease.not_held"

#: Long enough that an ordinary extraction never renews under load, short enough that a crashed
#: holder does not strand a project for an operator-visible length of time.
DEFAULT_LEASE_TTL_S = 15 * 60


class LeaseError(RuntimeError):
    """A refusal carrying a stable code. Never carries a project key or an upload id."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ExtractionLease:
    """Authority to extract one snapshot, for one owner, for a bounded time.

    Deliberately carries no process identity -- see the module docstring.
    """

    project_key: str
    upload_id: str
    owner: str
    generation: int
    expires_at: float


class LeaseStore:
    def __init__(
        self,
        root: Path,
        *,
        ttl_s: float = DEFAULT_LEASE_TTL_S,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.root = Path(root)
        self.ttl_s = ttl_s
        self._clock = clock

    # -- layout -----------------------------------------------------------------------------

    def _project_dir(self, project_key: str) -> Path:
        # Hashed, never joined raw: `project_key` is caller-supplied, so using it as a path
        # component would hand an attacker the directory layout. The hash is not a secret and
        # does not need to be -- it exists to make the name structural.
        digest = hashlib.sha256(project_key.encode("utf-8")).hexdigest()[:32]
        return self.root / digest

    def _current(self, project_key: str) -> ExtractionLease | None:
        """The highest-generation lease on record, or None.

        Highest rather than most-recently-modified: mtime is a filesystem fact and generations are
        ours, and only one of those is monotonic under a clock change. The generation is the
        zero-padded file name, so only the highest file is opened -- the cost does not grow with
        how many leases the project has ever had.

        A highest file that cannot be parsed (a crash left it torn) still OCCUPIES its generation:
        it is returned as an already-expired lease with no holder. Skipping it would let the next
        claim compute that same generation, hit the exclusive create on the torn file and be
        refused as "held" forever. Treating it as expired evidence of nothing keeps invariant 11
        (an unreadable file is never trusted as a claim) while still moving the generation forward.
        """
        directory = self._project_dir(project_key)
        if not directory.is_dir():
            return None
        names = sorted(
            child.name
            for child in directory.iterdir()
            if child.suffix == ".json" and child.stem.isdigit()
        )
        if not names:
            return None
        top = directory / names[-1]
        try:
            raw = json.loads(top.read_text(encoding="utf-8"))
            return ExtractionLease(
                project_key=project_key,
                upload_id=str(raw["upload_id"]),
                owner=str(raw["owner"]),
                generation=int(raw["generation"]),
                expires_at=float(raw["expires_at"]),
            )
        except (OSError, ValueError, KeyError, TypeError):
            return ExtractionLease(
                project_key=project_key,
                upload_id="",
                owner="",
                generation=int(top.stem),
                expires_at=0.0,
            )

    @staticmethod
    def _payload(lease: ExtractionLease, expires_at: float) -> str:
        return json.dumps(
            {
                "upload_id": lease.upload_id,
                "owner": lease.owner,
                "generation": lease.generation,
                "expires_at": expires_at,
            },
            sort_keys=True,
        )

    def _stage(self, directory: Path, payload: str) -> Path:
        """Write `payload` completely to a sibling temp file and return it.

        The `.tmp` suffix keeps it invisible to `_current`, so a crash here leaves an ignorable
        stray file rather than a torn lease.
        """
        directory.mkdir(parents=True, exist_ok=True)
        staged = directory / f".{uuid.uuid4().hex}.tmp"
        with open(staged, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        return staged

    def _write_exclusive(self, lease: ExtractionLease) -> None:
        """Create this generation's file, or fail because someone else already did.

        The exclusive create (`os.link` of a fully written temp file, which fails if the target
        exists) is the entire concurrency control. Anything that reads and then writes --
        including "check it is free, then claim it" -- is the check-then-act that P2B's quota
        bug was. Linking a complete file, rather than `O_EXCL`-creating the target and writing
        into it, means no reader or crash can ever observe an empty or torn lease file.
        """
        directory = self._project_dir(lease.project_key)
        target = directory / f"{lease.generation:012d}.json"
        staged = self._stage(directory, self._payload(lease, lease.expires_at))
        try:
            os.link(staged, target)
        except FileExistsError as exc:
            raise LeaseError(
                ERR_LEASE_HELD, "another worker claimed this project first"
            ) from exc
        finally:
            staged.unlink(missing_ok=True)

    def _replace(self, lease: ExtractionLease, expires_at: float) -> None:
        """Atomically overwrite this generation's file; readers see the old or the new, never half."""
        directory = self._project_dir(lease.project_key)
        staged = self._stage(directory, self._payload(lease, expires_at))
        try:
            os.replace(staged, directory / f"{lease.generation:012d}.json")
        except BaseException:
            staged.unlink(missing_ok=True)
            raise

    def _prune(self, lease: ExtractionLease) -> None:
        """Delete files for generations below `lease`'s. Best effort.

        Generations stay monotonic because the HIGHEST file is never removed; everything beneath it
        is superseded history that no check can match, and keeping it only made `_current` slower.
        """
        directory = self._project_dir(lease.project_key)
        for child in directory.iterdir():
            if child.suffix == ".json" and child.stem.isdigit() and int(child.stem) < lease.generation:
                try:
                    child.unlink()
                except OSError:
                    pass

    # -- operations -------------------------------------------------------------------------

    def acquire(
        self, *, project_key: str, upload_id: str, owner: str
    ) -> ExtractionLease:
        """Claim the project for this snapshot and owner, or refuse."""
        now = self._clock()
        current = self._current(project_key)
        if current is not None and now < current.expires_at:
            raise LeaseError(ERR_LEASE_HELD, "this project is being extracted")

        generation = (current.generation if current else 0) + 1
        lease = ExtractionLease(
            project_key=project_key,
            upload_id=upload_id,
            owner=owner,
            generation=generation,
            expires_at=now + self.ttl_s,
        )
        self._write_exclusive(lease)
        self._prune(lease)
        return lease

    def check(self, lease: ExtractionLease) -> None:
        """Confirm `lease` is still authority, or raise.

        Order matters. Supersession is judged BEFORE expiry, because the stored lease is the
        authority on both and a holder whose clock is wrong -- paused, migrated, resumed -- would
        otherwise conclude from its own expiry that it is still fine.
        """
        current = self._current(lease.project_key)
        if current is None:
            raise LeaseError(ERR_LEASE_NOT_HELD, "no lease is held for this project")
        if current.generation != lease.generation:
            raise LeaseError(ERR_LEASE_SUPERSEDED, "this lease has been superseded")
        if current.owner != lease.owner or current.upload_id != lease.upload_id:
            # Same generation, different holder or different snapshot: not ours. Distinct from
            # supersession because it means the caller is holding evidence about something else
            # entirely, not an older turn of the same thing.
            raise LeaseError(
                ERR_LEASE_NOT_HELD, "this lease is not held by this caller"
            )
        if self._clock() >= current.expires_at:
            raise LeaseError(ERR_LEASE_EXPIRED, "this lease has expired")

    def renew(self, lease: ExtractionLease) -> ExtractionLease:
        """Extend a lease this caller still holds.

        Renewal is NOT a second chance to acquire: `check` runs first, so a holder that expired and
        was superseded cannot renew its way back into a project another worker is extracting.
        """
        self.check(lease)
        renewed = replace(lease, expires_at=self._clock() + self.ttl_s)
        self._replace(renewed, renewed.expires_at)
        return renewed

    def release(self, lease: ExtractionLease) -> None:
        """Give up a lease this caller still holds.

        `check` first, and that is the point of this method existing at all. A release keyed on the
        project alone lets a stale holder -- expired, superseded, waking up and tidying after
        itself -- free the CURRENT holder's lease while it is mid-extraction, after which a third
        worker claims the project underneath it.
        """
        self.check(lease)
        # Expired in place, NOT deleted. Deleting it was the first implementation and the
        # release/re-acquire test caught the consequence: with the file gone, `_current` sees
        # nothing and the next claim computes generation 1 again. A generation that can be reused
        # is not a version -- a stale lease object from the previous turn would match the new one
        # on generation, and the only thing still separating them would be the owner field.
        #
        # Leaving a tombstone keeps generations monotonic for the life of the project, so evidence
        # from turn N can never be mistaken for authority in turn N+1.
        self._replace(lease, 0.0)
