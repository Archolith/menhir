## 2026-12-27 - Erasing a memory clears failure text in its namespace

- Erasing a memory now also clears the error text, model reply previews and tracebacks saved in the
  failure records of the same namespace, because that text can quote the erased memory (#895). A
  message being processed during the erase stores its failure without text. When each failure
  happened, its stage, classification and error type are kept.
- Failure records written before this version have no namespace. The first erase clears their text
  too, unless the message is known to live in another namespace.
- The background retry job's failure records now name the retry decision instead of copying the
  message's error, and the `episode_failed` lifecycle event keeps only the error type.
- The failed message's own last error in the graph (`processing_error`) is not cleared yet.
