# Preview a project locally

From a Menhir checkout with Python 3.12 or newer, run these commands in your environment.

```sh
python -m pip install ./scanner
python -m menhir_scanner /path/to/project
```

Editable installs (`pip install -e scanner`) are not supported: the build vendors and
rewrites menhir modules into the wheel, so the install stops with a message asking you
to use `pip install ./scanner`.

A successful scan prints one JSON observation on stdout and its size on stderr.
The observation carries everything the scanner extracts, so a server can rebuild the
same scan: paths, directory purposes, file descriptions, the project description from
your README, symbol names, signatures, the first line of each docstring, decorators,
overloads as separate rows, dependency names, routes, imports, test and call edges.
No file contents or source bodies are sent. Text that looks like a credential (a private key, an AWS key id, a GitHub, GitLab, Slack, Stripe, Anthropic, OpenAI or Google token) is replaced with `[redacted secret]` in that free text before it is sent, and a server refuses an observation that still holds one. A signature ends where the declaration's
body begins (Python uses the unparsed header; tree-sitter languages cut at the body
node, collapsed to one line and capped at 160 characters). A declaration with no body,
such as an interface method, keeps its first source line. Review the output before
sharing, because it may reveal sensitive project details. A scan with an oversized or
control-character field is refused whole, never trimmed. A preview stays local even
with server credentials configured. To save it, redirect stdout to a file outside the
project. Inside a Git work tree that does not ignore the directory, the scan covers
tracked files (with their uncommitted edits) and untracked files Git does not ignore.
Elsewhere it walks the directory with the root's own `.gitignore`. Git mode needs the
git executable; without it the scan uses the walk with the root `.gitignore`, and any
other git failure (timeout, non-zero exit, unreadable index) refuses. Both modes omit
secret-named files (`.env`, private keys), symlinks and junctions, names that cannot
be represented on every platform, case-collision groups and files over 2 MB, and
count them in `omitted_files`. Local `ingest_project` selects files the same way.

For a Python application, use the same entry point directly.

```python
from pathlib import Path
from menhir_scanner import preview

payload = preview(Path.cwd())
```

## Send a project to a server

Supply the direct Menhir server base URL in `MENHIR_BACKEND_URL` and an agent-tier
credential in `MENHIR_AGENT_KEY` through the process environment (`MENHIR_OPERATOR_KEY`
is used only when no agent key is set). Use HTTPS for remote servers. Run the following
command with your project key in place of `my-project`.

```sh
python -m menhir_scanner /path/to/project --send-observation my-project --name my-project
```

This scans the directory again, so any edits since preview affect the upload. The
server validates the staged metadata and then applies it: the project's structure graph
is written as if it had been ingested on the server. `--host-label` names this machine
in the project's identity. The checkout's git remote must already be registered on the
server with `host_repository` (an operator action); otherwise the apply is refused with
`observation.unhosted`. The receiving server must have observation receive mode enabled.
An incompatible server causes an error without falling back to source archive upload.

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
