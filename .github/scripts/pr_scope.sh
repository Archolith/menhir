#!/usr/bin/env bash
# Decide which tests one CI job runs. Usage: pr_scope.sh offline|online|platform
#
# Writes to $GITHUB_OUTPUT (stdout when unset):
#   run=true|false    whether the job runs its tests at all
#   selection=<file>  the only test files to run, one per line; empty means every test
#
# A push to a pull request runs only the tests it can affect (scripts/select_tests.py), on Ubuntu
# with Python 3.12. The merge queue then runs everything, Windows and Python 3.13 included, on the
# exact commit that becomes main. Everything runs, on every platform, for:
#   - any other event: merge queue, push, manual run;
#   - a release/* pull request;
#   - a forge without a merge queue (Forgejo), where the pull request run is the last one;
#   - a change select_tests.py cannot map to tests, and any failure of that script.
#
# A docs-only pull request (every changed file under docs/ or .agent/, or a top-level *.md) skips
# the online and platform jobs, which read no real docs. The offline job always runs: it holds the
# tests that do (test_docs_tool_references, test_registry_completeness, ...).
#
# Any git error fails the step, which fails the job, so a detection problem can never skip tests.
# tests/test_ci_pr_scope.py pins the rules. Run from the checkout of a pull_request event: HEAD is
# GitHub's merge commit and HEAD^1 the base tip, so the checkout needs fetch-depth: 2.
set -euo pipefail

job="${1:?usage: pr_scope.sh offline|online|platform}"
case "$job" in offline | online | platform) ;; *) echo "pr_scope: unknown job $job" >&2; exit 2 ;; esac
out="${GITHUB_OUTPUT:-/dev/stdout}"
report="${GITHUB_STEP_SUMMARY:-/dev/null}"
picker="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)/scripts/select_tests.py"

finish() { # run selection reason
    printf 'run=%s\nselection=%s\n' "$1" "$2" >> "$out"
    echo "pr_scope: $job run=$1 selection=${2:-everything} ($3)" >&2
    exit 0
}

docs_only() { # files
    local f
    while IFS= read -r f; do
        case "$f" in
            docs/* | .agent/*) ;;
            */*) return 1 ;;
            *.md) ;;
            *) return 1 ;;
        esac
    done <<< "$1"
}

if [ "${GITHUB_EVENT_NAME:-}" != "pull_request" ]; then
    finish true "" "${GITHUB_EVENT_NAME:-unknown} event"
fi

files=$(git diff --name-only HEAD^1 HEAD)
if [ -n "$files" ] && [ "$job" != offline ] && docs_only "$files"; then
    echo "Tests skipped: every changed file is docs-only." >> "$report"
    finish false "" "docs-only"
fi

if [ "${GITHUB_SERVER_URL:-}" != "https://github.com" ]; then
    finish true "" "no merge queue on this forge"
fi
case "${GITHUB_HEAD_REF:-}" in release/*) finish true "" "release pull request" ;; esac

python=""
for candidate in python3 python; do
    if "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2> /dev/null; then
        python="$candidate"
        break
    fi
done
args=(--base HEAD^1 --repo "$(git rev-parse --show-toplevel)")
if [ "$job" = online ]; then args+=(--online); fi
if [ "$job" != platform ]; then args+=(--summary "$report"); fi
if [ -z "$python" ] || ! picked=$("$python" "$picker" "${args[@]}"); then
    echo "::warning::could not pick the affected tests, so every test runs"
    finish true "" "select_tests.py failed"
fi

if [ "$picked" = everything ]; then
    finish true "" "select_tests.py asked for every test"
fi
if [ "$job" = platform ]; then
    echo "Tests skipped on this push: this platform runs in the merge queue, before the change reaches main." >> "$report"
    finish false "" "runs in the merge queue"
fi
if [ -z "$picked" ]; then
    # No online test is near the change. The offline list always holds the repository-reading tests,
    # so an empty one means the picker went wrong.
    if [ "$job" = online ]; then finish false "" "no online test affected"; fi
    finish true "" "select_tests.py picked nothing"
fi
list="${RUNNER_TEMP:-$(mktemp -d)}/selected-tests.txt"
printf '%s\n' "$picked" > "$list"
finish true "$list" "affected tests only"
