# Live regression for #1880 and #1881

Run explicitly on Windows in a fresh scratch directory with Git, JDK 21, the Menhir Python environment and Lean 4.34.1. Use a free loopback port 27683 and at least 5 GiB of spare disk space. Extract Neo4j Community 2026.11.0 for Windows under neo1880 in the scratch directory. Set the paths below to your checkout and Lean executable.

```powershell
$repo = "C:/src/menhir"
$lean = "C:/tools/lean/bin/lean.exe"
$env:PYTHONPATH = "$repo/src"
$fixture = "$repo/tests/fixtures/lean_rescan"
javac -proc:none -cp "neo1880/neo4j-community-2026.11.0/lib/*" -d . "$fixture/ColdIndexedGraph.java"
python -u "$fixture/compiler-rescan.py" compiled "$fixture/source" $lean > compiler-fixed.log
python -u "$fixture/livefix.py"
```

Use PowerShell 7 with UTF-8 output. Keep Python assertions enabled. The compiler step reads the three local modules before and after a body change. The live script starts a password-protected local database with a random data directory, writes the two projects through Menhir, then stops and reopens the database. It creates fresh temporary Git repositories. No existing database or shared service is required. The printed PASS and final shutdown 0 are both required. Scratch data stays available for inspection.

The four links are direct references among local Probe theorems. The compiler output is a fixture oracle. The artifact-only test varies its digest synthetically. A line shift tests formatting and uses the same references. Padding declarations select the folder path and are excluded from the oracle. These tests do not exercise bulk import or other graph engines.

The live test now also runs the bulk writer at a budget of three records. It injects an interruption after a committed batch, checks for stale reads, inserts an extra edge and a wrong flag, then replays and verifies the original links and corrected flag twice. Both the single and folder projects go through this exercise. The three-module test is intentionally small. The GLN scale run needs the separate snapshot and export-derived mapping.

The selective repair test also rejects attempts during a partial bulk import and with a different artifact. It injects an extra edge and a wrong statement flag, repairs one source, then repairs a source with no targets. The unrelated control relationship must keep its identity. The same test runs on both publication paths.
