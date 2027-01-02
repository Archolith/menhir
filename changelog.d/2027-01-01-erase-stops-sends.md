## 2027-01-01 - An erase stops background work from sending its text

- Background work now checks for an erase before every request it sends to the model or the embedder, including retries. That covers conflict scans and reviews, consolidation, compression of old memories, embedding repair, the `retire` judge, fact extraction, merge checks and rewriting facts after an erase.
- A memory still being processed when an erase starts in its namespace sends no more requests. If it was not the memory being erased, it is queued to run again later.
- Text already sent before the erase cannot be called back.
