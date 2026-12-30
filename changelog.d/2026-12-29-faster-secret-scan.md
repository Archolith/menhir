## 2026-12-29 - Faster replies: the secret scan sets up its detectors once

- Every reply is scanned for passwords and keys before it leaves. The scan set up all its detectors again for each piece of text, which took a large part of the time of calls such as `query_structure`, `review_inbox` and the list tools. It now sets them up once. What it finds and removes is unchanged.
