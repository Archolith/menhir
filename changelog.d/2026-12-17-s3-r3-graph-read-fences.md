## 2026-12-17 - Fix: fence adjacency and frontier provenance (S3 R3)

- Require recorded ownership for scoped adjacency reads (a legacy link with no stamp of its own still counts between two same-silo memories), exclude withheld or retired endpoints, and count each eligible physical edge once under the recall's captured time cutoff.
- Verify joined episode, receipt, turn, and artifact-evidence contributors before they can influence frontier recall. A missing or withheld projection does not confer direct observation.
- No reinforcement write scope, facet admission, or namespace storage change.
