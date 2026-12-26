## 2026-12-26 - Erasing a memory also removes its text from a memory that absorbed it and was compressed (#902)

- Conflict resolution can merge one memory's text into another. If the surviving memory was then compressed, erasing the merged-in memory used to leave the compressed summary, which could repeat the erased text.
- The surviving memory now goes back to its own full text, without the erased part, and is active again. This also covers a memory that was woken up with new context, or whose text was replaced by a longer duplicate; what was added after its own text was saved is dropped. If no text is left that is known to be clean, for example because it was compressed twice, its content is blanked.
- This applies to erases from now on. Erases that already ran are not repaired: they removed the link that shows which memories were affected.
- Still missed: text that was merged into one memory and then with it into another, if either was rewritten since. See `docs/your-data.md`.
