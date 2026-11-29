#!/usr/bin/env bash
# Decide whether this run needs the online and cross-platform test jobs.
#
# Writes code=true|false to $GITHUB_OUTPUT (stdout when unset). code=false only for a pull request
# whose every changed file is docs-only: under docs/ or .agent/, or a top-level *.md. Everything
# else is code=true, including pushes, manual runs, an empty diff, and any error (set -e fails the
# step, which fails the job), so a detection problem can never skip tests.
#
# Docs-only PRs still run lint and the Ubuntu offline suite, which hold every test that reads real
# docs (test_docs_tool_references, test_canonical_self_contract_docs, test_registry_completeness,
# ...). Online and other-platform jobs read no real docs; tests/test_ci_pr_scope.py pins the rules.
#
# Run from the checkout of a pull_request event: HEAD is GitHub's merge commit and HEAD^1 the base
# tip, so the checkout needs fetch-depth: 2.
set -euo pipefail

out="${GITHUB_OUTPUT:-/dev/stdout}"

if [ "${GITHUB_EVENT_NAME:-}" != "pull_request" ]; then
    echo "code=true" >> "$out"
    echo "pr_scope: ${GITHUB_EVENT_NAME:-unknown} event, running everything" >&2
    exit 0
fi

files=$(git diff --name-only HEAD^1 HEAD)
code=false
reason="every changed file is docs-only"
if [ -z "$files" ]; then
    code=true
    reason="empty diff"
fi
while IFS= read -r f; do
    [ -n "$f" ] || continue
    case "$f" in
        docs/*|.agent/*) continue ;;
        */*) ;;
        *.md) continue ;;
    esac
    code=true
    reason="code change: $f"
    break
done <<< "$files"

echo "code=$code" >> "$out"
echo "pr_scope: code=$code ($reason)" >&2
