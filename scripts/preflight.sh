#!/usr/bin/env bash
set -euo pipefail

# Run from the repo root, located via this script's directory.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR/.."

PYTHON="${PYTHON:-python}"
RUFF_PINNED="0.15.14"
PREFLIGHT_STATUS="failed"
total_start="${SECONDS}"

cleanup() {
  local total_elapsed=$((SECONDS - total_start))
  if [[ "${PREFLIGHT_STATUS}" == "ok" ]]; then
    echo "preflight complete in ${total_elapsed}s"
  else
    echo "preflight FAILED in ${total_elapsed}s" >&2
  fi
}
trap cleanup EXIT

run_step() {
  local step="$1"
  shift
  local start="${SECONDS}"
  echo "preflight: $step"
  if ! "$@"; then
    local elapsed=$((SECONDS - start))
    echo "preflight FAILED at: $step (after ${elapsed}s)" >&2
    exit 1
  fi
  echo "preflight: $step done in $((SECONDS - start))s"
}

echo "preflight: using Python interpreter: $PYTHON"

# Warn, never fail, if the ruff used here differs from the CI-pinned version.
# scripts/quality_ratchet.py finds ruff with shutil.which("ruff") and falls back to
# sys.executable -m ruff; preflight invokes ruff as "$PYTHON -m ruff".
ruff_cmd=(ruff)
if ! command -v ruff >/dev/null 2>&1; then
  ruff_cmd=("$PYTHON" -m ruff)
fi
ruff_version=""
if ! ruff_version="$("${ruff_cmd[@]}" --version 2>/dev/null)"; then
  ruff_version=""
fi
if [[ -z "$ruff_version" ]]; then
  echo "preflight warning: ruff is not installed for $PYTHON (python -m ruff); ruff steps will fail" >&2
elif [[ "${ruff_version#ruff }" != "$RUFF_PINNED" ]]; then
  echo "preflight warning: ruff version $ruff_version differs from CI-pinned $RUFF_PINNED" >&2
fi

run_step "lint F811" "${ruff_cmd[@]}" check --select F811 --output-format concise .
run_step "lint F821,ASYNC (src)" "${ruff_cmd[@]}" check --select F821,ASYNC --output-format concise src
run_step "quality ratchet" "$PYTHON" scripts/quality_ratchet.py

pytest_args=(-q -p no:cacheprovider)
if [[ -n "${PREFLIGHT_BASETEMP:-}" ]]; then
  pytest_args+=(--basetemp "$PREFLIGHT_BASETEMP")
fi
run_step "guard tests" "$PYTHON" -m pytest "${pytest_args[@]}" \
  tests/infrastructure/test_graph_access_inventory.py \
  tests/infrastructure/test_graph_backend_sync_guards.py \
  tests/test_cf127_tenancy_scope_predicate.py \
  tests/test_auto_mutation_census.py \
  tests/test_openai_call_discipline.py

PREFLIGHT_STATUS="ok"
