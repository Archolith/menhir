## 2026-12-26 - Erased claims no longer come back

- Erasing a typed claim now erases every version of it, and marks the source message it was read from so Menhir never reads claims from that message again. The message and its other claims stay, and the message text is still stored until the message itself is erased.
- Erasing an entity does the same for the source message of every claim it deletes, so Menhir stops reading any message a claim about that entity came from.
- The delete reply names the marked messages (up to 10 ids). `erase_status` and the REST routes show the full list.
- Claims erased before this version are not covered: they can still be read again. Erasing the message itself is unchanged.
