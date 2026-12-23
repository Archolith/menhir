## 2026-12-22 - REST memory delete reports the erasure outcome's reason (#1583)

- `src/menhir/api/routes_mutations.py`: `DELETE /api/memory/{uuid}` now calls `backend.erase_memory(uuid)` and replies `{"uuid", "deleted", "reason"}`, with `deleted` true only for a reason in `DELETION_SUCCEEDED_REASONS` and an unfinished namespace erase still refused through `raise_if_refused`. When the outcome has `incomplete_reasons`, the reply carries them too.
- `docs/your-data.md`: Note in the `delete_memory` bullet that the REST reply carries `deleted`, the erasure saga's `reason` and any `incomplete_reasons`.
- `tests/test_api_routes.py`: Update `test_delete_memory` in `TestDeleteAndFlag` to the new reply body and add cases for each erasure reason, an unknown reason, `incomplete_reasons`, and the refused `namespace_erase_unfinished` reply.
- `tests/test_cf165_product_e2e.py`: Correct a docstring that named the old `delete_memory` call path.
