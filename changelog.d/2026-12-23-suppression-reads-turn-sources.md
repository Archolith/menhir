## 2026-12-23 - Fix: "now" questions can leave out a replaced value learned from a user turn (#1252)

- `src/menhir/infrastructure/typed_assertion_write_repository.py`: `suppressible_provenance` compared an assertion's source id only with the uuid of the episode that mentions the memory. In production that id is a user turn's id, so the read found nothing and no replaced value was ever left out. It now also follows the turn's evidence projection and the episode the projection resolved to. An erased, withheld or out-of-namespace projection or turn closes that route; an assertion that names the episode itself works as before.
- `ADMITTED_ON` is not followed, because it also links an agent's own memory to the turn it cites.
- What changes for users: recall on a current-state question starts leaving out memories that say nothing but the replaced value. The checks from #568 and #1253 still decide which. `menhir retire` reads the same provenance without the text check, so its report can list more `scalar_replaced` memories; it still changes nothing.
- `tests/infrastructure/test_suppression_turn_source_live.py`: new, on Neo4j and FalkorDB, with the projection made by the real writer.
