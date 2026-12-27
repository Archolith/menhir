## 2026-12-27 - FalkorDB fence writes are all or nothing

- On FalkorDB an error part way through no longer leaves an episode marked READY without its receipt, or a fence claimed or released in some namespaces and not others.
- A seal, release or epoch bump now updates every affected namespace or none of them.
- A memory release still skips a namespace that no longer lists the operation.
