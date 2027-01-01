## 2027-01-01 - Code files no longer crowd memories out of recall's keyword search

- Indexed files, folders and symbols are left out of the keyword search for memories before it ranks them. Recall never showed them, but they could fill places that memories should have had, mostly in the default namespace of a database with a lot of indexed code.
- Memories that used to rank behind code rows move up, so recall can return a few more or different memories there. How a memory's words are scored does not change: word counts still cover the whole database. Code lookups (`query_structure`) are not affected.
