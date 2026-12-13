# Preview a project locally

From a Menhir checkout with Python 3.12 or newer, run these commands in your environment.

```sh
python -m pip install ./scanner
python -m menhir_scanner /path/to/project
```

A successful scan prints one JSON observation on stdout and its size on stderr.
Review paths, dependency names and symbol names before sharing. They may reveal
sensitive project details even when source bodies are excluded. A preview stays
local even with server credentials configured. To save it, redirect stdout to a file
outside the project. Git scans use the current contents of tracked files, including
uncommitted edits. Other directories use the scanner's filesystem ignore rules.

For a Python application, use the same entry point directly.

```python
from pathlib import Path
from menhir_scanner import preview

payload = preview(Path.cwd())
```

## Stage metadata on a server

Supply the direct Menhir server base URL in `MENHIR_BACKEND_URL` and its operator
credential in `MENHIR_OPERATOR_KEY` through the process environment. Use HTTPS for
remote servers. Run the following command with your project key in place of `my-project`.

```sh
python -m menhir_scanner /path/to/project --send-observation my-project
```

This scans the directory again, so any edits since preview affect the upload.
The receiving server must support observation staging. A receipt confirms validation
only. The graph stays unchanged. An incompatible server causes an error without
falling back to source archive upload.

## Verify a release

Run from the repository root. Install the resulting wheel into a clean environment
with Python 3.12 or newer, then exercise the installed command and API in isolation.

```sh
python -m build scanner
python -m pip install scanner/dist/archolith_menhir_scanner-0.1.0-py3-none-any.whl
python -I scanner/tests/wheel_smoke.py
```

The build hook packages an explicit list of shared scanner sources under
`menhir_scanner`. It rewrites imports in the build directory so installing or
removing the scanner cannot overwrite the server's `menhir` package. When adding a
scanner dependency, update the allowlist and rerun the wheel smoke test.
