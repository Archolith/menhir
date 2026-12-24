## 2026-12-24 - the subject export refuses during an erase (#884)

- `export_subject_data` reads the erasure fences before the suppression record and again before the manifest. An active in-scope fence, a moved epoch or a failed fence read raises `ExportRefused`. The bundle is built in a staging folder and moved in when complete, so a refusal leaves the output folder as it was. A blank namespace filter means `default`. Nothing in the product calls this service yet.
- Explorer node and graph reads for both engines live in `infrastructure/explorer_reads.py`.
