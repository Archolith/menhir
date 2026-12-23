## 2026-12-23 - Fix: a pinned client cannot supersede, link or relocate a shared artifact (#941)

- `src/menhir/core/tenancy.py`: adds `foreign_object_write_refusal`, the ownership check for a write. It does one unscoped lookup and requires the stored namespace to be exactly the caller's, because artifact reads widen a scoped lookup to the shared default namespace. A shared object gets its own refusal, which says it can be read but not changed and that nothing was changed.
- `src/menhir/mcp/ownership.py`: exposes it to tools beside `foreign_object_refusal`.
- `src/menhir/mcp/tools/ops/supersede_artifact.py`: both artifacts must now be exactly the caller's. Before, a client pinned to one namespace could supersede two shared artifacts, which moved the old one to SUPERSEDED for every client.
- `src/menhir/mcp/tools/ops/relocate_artifact_source.py`: the artifact must be exactly the caller's.
- `src/menhir/mcp/tools/ops/link_artifacts.py`: the source must be exactly the caller's. The target may still be the caller's own or shared, as the domain's namespace rule allows, and is still refused when it is another client's.
- An artifact with no recorded namespace (a legacy row) is refused for every scoped caller, as `transition_artifact_status` already refuses it.
- Unpinned callers that pass no namespace are unchanged. An unpinned caller that passes a namespace now gets the exact rule too, as `transition_artifact_status` already gives it, so it can no longer supersede, relocate or link from a shared artifact under that namespace. Todo writes are unchanged: they still admit a shared todo.
- `tests/test_artifact_write_ownership.py`: new tests for the guard, the three tools, and the internal backend route's existing refusal of these writes for a pinned client. `tests/test_object_ownership_at_load.py`, `tests/mcp/test_error_contract_ops.py` and `tests/test_namespace_argument_discipline.py` now know the write guard and return a namespace from their fake lookups.
