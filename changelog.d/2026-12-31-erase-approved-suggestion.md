## 2026-12-31 - Erasing the evidence of an approved suggestion erases the suggestion too

- Approving a suggestion that states a value stores copies of its words as evidence messages. Erasing one of those messages with `delete_memory` left the suggestion itself, with its name, text and value, in the graph. Erasing any of them now removes the suggestion and the others, and the erased suggestion cannot be approved again. Rejecting a suggestion works as before (#1974).
