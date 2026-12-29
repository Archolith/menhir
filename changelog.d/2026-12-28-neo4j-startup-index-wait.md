## 2026-12-28 - Neo4j startup waits for indexes that are still building

- On Neo4j, startup could refuse with "Phase-one schema remains absent or wrong-shaped" when a required index was only still being built, most likely on a store with many episodes. It now waits for as long as the build makes progress.
- If no index build advances for 60 seconds, startup still refuses, and the error names the index and how far it got. A missing, failed or wrong-shaped index or constraint refuses startup as before.
