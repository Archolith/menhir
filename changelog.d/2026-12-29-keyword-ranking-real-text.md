## 2026-12-29 - Keyword search ranks the way Neo4j does

- Keyword search now scores results with Neo4j's own formula, on both databases. Rare words count for more, and repeated words in a query count each time.
- The word counts cover the whole database, not one namespace. Menhir keeps them in memory, never stores them, and can use counts that are some minutes old.
- Filler words such as "the" and "of" count again in the score. On entities they also find rows, as they do in Neo4j.
- The first keyword search after start can wait while the words are counted. Menhir counts them in the background after start, so this is usually over before the first search.
- The order and the choice of recall results can change, on both databases.
