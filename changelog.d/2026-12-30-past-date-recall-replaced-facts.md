## 2026-12-30 - Questions about a past date keep memories whose value changed later

- "What was X as of <date>" dropped a memory when its value had been replaced after that date, because recall looked only at the facts that are still active. It now also counts the replaced facts, so the memory stays in the results. Memories whose facts all began after the date are still left out, and questions about the present are unchanged (#1898).
