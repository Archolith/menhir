## 2026-12-29 - Counting and scalar reads of large namespaces no longer stop at 30 seconds

- The background job that reads stored turns for counts and values now waits up to 120 seconds for one model reply, instead of 30. A page of up to 500 turns could take longer than 30 seconds, so a large namespace failed and the same page was sent, and paid for, again on every run.
- This matters most on the first runs after upgrading, when each namespace's stored turns are read once more. `MENHIR_PERSONAL_MEMORY_CHAT_TIMEOUT_S` still sets the limit; `0` keeps the general 30 seconds.
