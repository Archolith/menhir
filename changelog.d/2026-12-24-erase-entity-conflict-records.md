## 2026-12-24 - erasing an entity removes its fact edges' invalidation conflicts (#895)

- Erasing an Entity deletes the fact edges attached to it. The conflict records that copied those edges' text were left behind because cleanup only knew edges whose episodes named the erased id; they now go by edge uuid or by the entities they connect.
- Kept-edge conflict records now store the endpoint entity ids of both facts, so a conflict whose cause edge was never saved is still found when either endpoint is erased. Existing records keep working through their edge ids.
- Facts that named a dropped edge as their ended-by link lose that link.
- On FalkorDB, erasing one memory deleted every edge-invalidation conflict record in the same namespace, resolved ones included. It now deletes only the records about the erased memory.
