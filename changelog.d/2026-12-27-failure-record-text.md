## 2026-12-27 - Erasing a memory clears failure text in its namespace

- Erasing a memory now also clears the error text, model reply previews and tracebacks saved in the
  failure records of the same namespace, because that text can quote the erased memory (#895). A
  message being processed during the erase stores its failure without text. When each failure
  happened, its stage, classification and error type are kept.
- Failure records written before this version have no namespace. The first erase clears their text
  too, unless the message is known to live in another namespace.
- The background retry job's failure records now name the retry decision instead of copying the
  message's error, and the `episode_failed` and `circuit_breaker_requeue` lifecycle events keep only
  the error type. A failed model call in an episode's trace (`episode_task_events`) now stores an
  error code instead of the provider's error text. Erasing a memory clears the older copies too.
- The failed message's own last error in the graph (`processing_error`) is cleared too. Only the
  fixed words that decide whether the message is retried are kept, so retries do not change. The
  queue health report can then show "error text cleared" as the top cause.
- Erases that finished before this version are not repeated. Failure text they left stays until
  the next memory erase in that namespace.
