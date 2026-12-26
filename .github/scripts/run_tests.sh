#!/usr/bin/env bash
# Run pytest with the given options on the files pr_scope.sh picked ($TEST_SELECTION, one per line),
# or on everything when it is empty.
set -euo pipefail

if [ -z "${TEST_SELECTION:-}" ]; then
    exec pytest "$@"
fi
status=0
pytest "$@" "@$TEST_SELECTION" || status=$?
# 5: pytest collected nothing. Normal for a picked list only, when none of its files holds a test
# for this job or shard; a run of everything still fails on it.
if [ "$status" -eq 5 ]; then
    echo "::notice::none of the affected test files holds a test for this job"
    status=0
fi
exit "$status"
