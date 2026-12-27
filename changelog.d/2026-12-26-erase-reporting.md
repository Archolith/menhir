## 2026-12-26 - Clearer results for erases that did not fully work (#882)

- When a memory erase could not start, or content was still found after it, the reply now says so.
  Before, if a linked copy had appeared in the meantime, the reply could describe the erase of that
  copy instead. The background sweep still erases the copy.
- The scheduled erase retry job lists erases that ended but left something behind under
  `finished_incomplete`. Before, they were listed under `finished` with the complete ones.
