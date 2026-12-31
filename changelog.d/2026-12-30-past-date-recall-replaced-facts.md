## 2026-12-30 - Questions about a past date keep memories whose value changed later

- "What was X as of <date>" dropped a memory when its value had been replaced after that date, because recall looked only at the facts that are still active. It now also counts the replaced facts, so the memory stays in the results. Memories whose facts are all known to begin after the date are still left out; if a replaced fact has no recorded start, the memory is kept. Questions about the present are unchanged (#1898).
