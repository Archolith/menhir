## 2026-12-28 - Correct the counts in a delete reply

- `delete_memory` counted every stored value that belonged to the memory, including ones that were already empty. It now counts only the ones it cleared.
- Deleting the same memory a second time said its stored records "still held its content" and were "now erased". It now says nothing was left to erase, or that only data derived from the memory was removed or hidden.
