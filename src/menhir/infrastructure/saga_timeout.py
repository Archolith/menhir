"""The saga mutation timeout, in a module with no imports so any repository can use it."""

from __future__ import annotations

#: Transaction timeout applied to SAGA MUTATIONS only (CF-211). Not a global default:
#: saga mutations should not occupy the server indefinitely, while unrelated long-running reads,
#: scans and maintenance queries must not start failing because of it.
#:
#: **Recovery does not depend on this value.** Ownership is not aged out on elapsed time -- an
#: abandonment requires positive evidence that the writer process is dead (see
#: operation_owner.classify_ownership). An earlier version of this comment said recovery "needs a
#: provable bound on the mutations whose ownership it ages out"; that theorem was withdrawn, and
#: nothing in the safety argument now rests on this number.
#:
#: 30s is well above any observed saga mutation. Raising it is safe (recompute the ownership TTL
#: from mutation_window_seconds() so healthy writers are not asked to renew unnecessarily);
#: lowering it risks aborting legitimate work on a large hub.
SAGA_MUTATION_TIMEOUT_S = 30.0
