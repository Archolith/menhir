## 2026-12-26 - Counts stay right after an erase meets a counting-version change

- After erasing a memory while the counting version was changing, one event could be counted twice. The next counting pass now keeps one of the two readings and retires the other. That repair itself needs no model call.
- With count matching on, an item from the old version could stay uncounted because it was never decided again. Later counting passes now decide it, within the usual limits on attempts and model calls.
