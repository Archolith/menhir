# Projection extension conformance

The decision timeline is a separately installable example for Menhir’s experimental projection extension interface. Its source records and Views are synthetic. Use a disposable Neo4j instance for the checks.

## Run the installed example

From a Menhir checkout in a fresh virtual environment, install Menhir and the example as separate distributions. Use a Menhir build that contains the extension runtime from #1058.

```sh
python -m pip install . ./examples pytest pytest-asyncio
docker compose -f docker-compose.test.yml up -d
python -m pytest --run-online -q -rs "tests/test_decision_timeline_extension.py::test_decision_timeline_scope_conformance[installed]"
```

The test uses the disposable Neo4j instance at `bolt://127.0.0.1:7688` by default. For a different disposable instance, set `MENHIR_TEST_NEO4J_URI` and the matching test credentials. The installed test checks the package import paths. It also restarts the host and rechecks the surviving Views and erased records.

## Apply the check to your extension

Declare the extension contract version you built against: `ProjectionExtension(..., extension_api=EXTENSION_API_VERSION)`, importing `EXTENSION_API_VERSION` from `menhir.extensions`. Menhir refuses an extension whose `extension_api` differs from its own at registration, before the runtime starts. The number is separate from the package version and goes up only when the extension contract changes.

Also declare `semantic_hash`, a string naming your definition's semantics at its version. The runtime publishes the definition with it when the scheduler starts, so your extension no longer has to. Change the hash only together with a version bump: a different hash at the same version stops startup. If your extension already published its definition itself before this field existed, use exactly the string it passed to `publish_definition` then; any other string at that version stops startup until you either restore it or bump the version.

When you bump the version, pending work queued under the older version is kept for review rather than run or dropped. Pass `on_retained_work=policy` to decide it: after startup, the definition's lane asks `policy(token)` about each item in a background job, and `policy(token)` returns `"migrate"` to requeue that exact work under the new version, `"retire"` to queue removal of its target, or `None` to leave it pending for an operator. Without a policy, all of it stays pending, and so do its targets: until that work is migrated or retired (by the policy after a later start, or by an operator with `menhir projections`; see the operations runbook), a new write that dirties the same target is refused with `StaleProjectionWorkError`. A host still running the older version publishes nothing and resolves nothing; its lane stays idle until it is upgraded.

Views written with `views.record(...)` or a built-in method such as `views.record_counter(...)` respect an erase without any work from your extension: Menhir reads the erase state of the token's namespace before it calls your materializer, and refuses the write if an erase started since. The token stays pending and is tried again later. Read your rows inside the materializer, not before it.

Register your extension through `menhir.api.server.create_app(extensions=(your_extension,))`. While the HTTP lifespan is running against a disposable graph, call the installed helper with adapters for one test target. Scheduler start publishes your definition; an `initialize()` like the example's is only for tests that run without the scheduler.

```python
from projection_conformance import verify_scoped_erasure

await verify_scoped_erasure(
    put=put_test_record,
    erase=erase_test_record,
    current=read_projected_markers,
    assert_erased=assert_source_and_history_erased,
)
```

- `put_test_record(namespace, record_id, marker)` creates or replaces a record, then queues its projection.
- `erase_test_record(namespace, record_id)` erases the source and any historical Views carrying it, then queues the surviving projection.
- `read_projected_markers(namespace)` returns the current marker strings in a sorted tuple, with an empty tuple for a missing View.
- `assert_source_and_history_erased(namespace, record_id, markers)` queries the underlying storage and raises if the erased record or either historical marker persists.

The helper tests two namespaces with the same record ID. It checks for cross-namespace leakage, updates one record to create View history, then checks that erasure preserves each surviving record. Caller authorization and all extension-owned storage paths remain the host and author’s responsibility.
