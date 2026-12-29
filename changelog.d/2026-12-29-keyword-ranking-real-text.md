## 2026-12-29 - Keyword search ignores filler words and uses realistic text lengths

- Keyword search no longer scores filler words such as "the" and "of". A query made only of filler words still searches and scores them.
- Keyword search for entities now assumes the name and summary lengths found in real data, which changes how short and long entries compare.
- The order and the choice of recall results can change, on both databases.
