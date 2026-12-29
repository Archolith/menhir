## 2026-12-29 - Faster `review_inbox` on large graphs

- `review_inbox` and the merge-proposal list read every node in the graph to find the namespace of a few entities. They now use the entity index, and read the whole graph only for ids that are not entities. The results are unchanged.
