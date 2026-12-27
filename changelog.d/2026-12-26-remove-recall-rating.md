## 2026-12-26 - Recall rating is removed (#1397)

- The `rate_recall` MCP tool and the `recall_id` in recall responses are gone.
- Nothing writes `recall_receipts` rows any more. Existing rows hold no memory text and go when they
  age out (90 days by default); as before, no erase removes them.
- The opt-in recall query log (`MENHIR_TELEMETRY_RECORD_RECALL_QUERIES`) still works.
- UPGRADE STEP: a client policy file that names `rate_recall` stops the server at startup. Remove
  the name, then from a source checkout of this version run
  `python scripts/update_client_policy.py <policy> --out <new policy>` with `PYTHONPATH=src` set. It
  rewrites the policy and recomputes its `canonical_digest` (without `--out` it is a dry run).
  Without `PYTHONPATH=src` the script uses the installed Menhir, and an older one can add the name
  back.
  Deploy that policy together with this version and set `MENHIR_CLIENT_POLICY_DIGEST` to the printed
  digest. Keep the old policy and digest: rolling back to an older version needs both.
