## 2026-12-22 - Counting model calls no longer stalls other requests

- Each chat or embedding call made while an episode is enriched writes its usage to the graph before and after the call. Those writes ran on the server's main loop, so a slow graph made every other request wait. They now run on a worker thread. LLM budgets are still checked before each call is sent, and a call cancelled by shutdown still records its usage.
