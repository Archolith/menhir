## 2026-12-22 - A slow graph query no longer stalls other requests

- Some graph queries ran on the server's main loop, so every other request waited until they finished. Recall's check for facts that a current value replaces, queueing or retrying an episode, recording a failed enrichment, the check before a FalkorDB publish, the scalar evidence check and verifier setup at startup now run on a worker thread.
