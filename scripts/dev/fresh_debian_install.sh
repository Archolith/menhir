#!/usr/bin/env bash
# Raw-install check: install Menhir from PyPI on a bare Debian container exactly as the README
# says, run `menhir up --compose-neo4j`, and smoke it over REST.
#
# Runs on a Linux Docker host (here: ubuntu-server). Harness: a privileged docker:dind daemon
# plus a Debian container sharing its network namespace, so ports the inner daemon publishes
# (Neo4j 7687) appear on the Debian container's localhost exactly as on a real host, and nothing
# binds on the outer host.
#
#   ssh ubuntu-server 'bash -s' < scripts/dev/fresh_debian_install.sh
#
# Env knobs:
#   DEBIAN_IMAGE   debian:trixie (Debian 13, Python 3.13). debian:bookworm has only 3.11.
#   MENHIR_SPEC    archolith-menhir (pip requirement: pin with ==X.Y.Z, or a wheel URL)
#   INSTALL_MODE   venv   = python3 -m venv first, then the README lines inside it (default)
#                  readme = the README install line verbatim against the system Python; on
#                           Debian 12+ this fails by design (no `python`, PEP 668)
#   LLM_ENV_FILE   path ON THE DOCKER HOST to a 0600 file with LOCAL_LLM_BASE_URL,
#                  LOCAL_LLM_API_KEY, LOCAL_LLM_CHAT_MODEL, LOCAL_LLM_EMBED_MODEL. Set it for the
#                  full smoke (enrichment, entities_linked, recall). Unset: --allow-degraded,
#                  which checks install, Neo4j, serve, write acceptance and namespace delete.
#   READY_TIMEOUT  seconds to wait for /api/ready (default 900: first run pulls Neo4j + APOC
#                  and the 92 MB rerank model)
#   KEEP=1         leave the containers up for inspection (remove with the printed command)
#   EVIDENCE_ROOT  default ~/menhir-fresh-install
set -uo pipefail
# Under `bash -s` this script arrives on stdin; a docker command that reads stdin would eat it.
docker() { command docker "$@" </dev/null; }

DEBIAN_IMAGE=${DEBIAN_IMAGE:-debian:trixie}
DIND_IMAGE=${DIND_IMAGE:-docker:29-dind}
MENHIR_SPEC=${MENHIR_SPEC:-archolith-menhir}
INSTALL_MODE=${INSTALL_MODE:-venv}
READY_TIMEOUT=${READY_TIMEOUT:-900}
KEEP=${KEEP:-0}
LLM_ENV_FILE=${LLM_ENV_FILE:-}
RUN_ID=${RUN_ID:-$(date -u +%Y%m%dT%H%M%SZ)-$$}
EVIDENCE_ROOT=${EVIDENCE_ROOT:-$HOME/menhir-fresh-install}
EVIDENCE=$EVIDENCE_ROOT/$RUN_ID
DIND=menhir-fi-$RUN_ID-dind
OS=menhir-fi-$RUN_ID-os
SOCK_VOL=menhir-fi-$RUN_ID-sock

mkdir -p "$EVIDENCE"
SUMMARY=$EVIDENCE/summary.txt
declare -a RESULTS=()
FAILED=0

log() { printf '[%s] %s\n' "$(date -u +%H:%M:%S)" "$*" | tee -a "$EVIDENCE/run.log" >&2; }
record() {  # record <PASS|FAIL|SKIP> <step> <detail>
    RESULTS+=("$(printf '%-4s %-22s %s' "$1" "$2" "$3")")
    [ "$1" = FAIL ] && FAILED=1
    log "$1 $2: $3"
}
COMPLETED=0
finish() {
    [ "$COMPLETED" = 1 ] || [ "$FAILED" = 1 ] || record FAIL incomplete "script ended before the last step"
    {
        echo "run_id=$RUN_ID image=$DEBIAN_IMAGE spec=$MENHIR_SPEC mode=$INSTALL_MODE llm=$([ -n "$LLM_ENV_FILE" ] && echo yes || echo no)"
        printf '%s\n' "${RESULTS[@]}"
        echo "evidence=$EVIDENCE"
    } | tee "$SUMMARY"
    if [ "$KEEP" = 1 ]; then
        echo "kept: docker rm -f -v $OS $DIND && docker volume rm $SOCK_VOL"
    else
        docker rm -f -v "$OS" "$DIND" >/dev/null 2>&1
        docker volume rm "$SOCK_VOL" >/dev/null 2>&1
    fi
    exit "$FAILED"
}
trap finish EXIT
trap 'record FAIL interrupted "signal"; exit 1' INT TERM

# Run a bash script inside the Debian container; stdout+stderr go to $EVIDENCE/<name>.log.
in_os() {  # in_os <name> <script> [extra docker exec args...]
    local name=$1 script=$2; shift 2
    docker exec "$@" "$OS" bash -lc "$script" >"$EVIDENCE/$name.log" 2>&1
}

# --- harness ----------------------------------------------------------------------------------
log "starting $DIND ($DIND_IMAGE) and $OS ($DEBIAN_IMAGE)"
# `dockerd` as the explicit command stops the entrypoint adding tcp://0.0.0.0:2375; the inner
# daemon listens only on a unix socket in a volume shared with the Debian container.
if ! docker run -d --privileged --name "$DIND" -v "$SOCK_VOL:/run/dind" "$DIND_IMAGE" \
        dockerd --host=unix:///run/dind/docker.sock >/dev/null; then
    record FAIL harness "docker run $DIND_IMAGE failed"; exit 1
fi
for _ in $(seq 60); do
    docker exec "$DIND" docker -H unix:///run/dind/docker.sock info >/dev/null 2>&1 && break
    sleep 2
done
if ! docker exec "$DIND" docker -H unix:///run/dind/docker.sock info >/dev/null 2>&1; then
    docker logs "$DIND" >"$EVIDENCE/dind.log" 2>&1
    record FAIL harness "inner Docker daemon never answered (dind.log)"; exit 1
fi
if ! docker run -d --name "$OS" --network "container:$DIND" -v "$SOCK_VOL:/run/dind" \
        -e DOCKER_HOST=unix:///run/dind/docker.sock "$DEBIAN_IMAGE" sleep infinity >/dev/null; then
    record FAIL harness "docker run $DEBIAN_IMAGE failed"; exit 1
fi
record PASS harness "dind + $DEBIAN_IMAGE sharing netns"

# --- machine prep (not part of the measured install) --------------------------------------
# What a user already has on a working Debian box: Python 3, curl, and Docker's CLI + compose
# plugin from Docker's own apt repository. No python-is-python3, no venv: the README is checked
# against a plain system.
PREP='set -e
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-pip ca-certificates curl openssl >/dev/null
install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc
. /etc/os-release
echo "deb [signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian $VERSION_CODENAME stable" > /etc/apt/sources.list.d/docker.list
apt-get update -qq
apt-get install -y -qq docker-ce-cli docker-compose-plugin >/dev/null
python3 --version; docker version --format "client {{.Client.Version}} server {{.Server.Version}}"; docker compose version'
if in_os prep "$PREP"; then
    record PASS prep "$(tr '\n' ' ' <"$EVIDENCE/prep.log" | tail -c 200)"
else
    record FAIL prep "see prep.log"; exit 1
fi

# --- the install line under test ----------------------------------------------------------
ACTIVATE=:
if [ "$INSTALL_MODE" = venv ]; then
    in_os venv 'python3 -m venv /opt/menhir-venv' || { record FAIL venv "see venv.log"; exit 1; }
    ACTIVATE='. /opt/menhir-venv/bin/activate'
fi
start=$(date +%s)
if in_os install "$ACTIVATE; python -m pip install '$MENHIR_SPEC'"; then
    record PASS install "README line in $(( $(date +%s) - start ))s ($INSTALL_MODE)"
else
    record FAIL install "README line failed in $INSTALL_MODE mode: $(tail -n 3 "$EVIDENCE/install.log" | tr '\n' ' ')"
    [ "$INSTALL_MODE" = readme ] && log "hint: expected on Debian 12+ (no python, PEP 668); the default venv mode tests the rest of the path"
    exit 1
fi
in_os versions "$ACTIVATE; python -m pip show archolith-menhir 2>/dev/null | sed -n 1,2p; python -m pip freeze"

# --- menhir up --------------------------------------------------------------------------------
UP_FLAGS='--compose-neo4j --provider local'
EXEC_ENV=()
if [ -n "$LLM_ENV_FILE" ]; then
    [ -r "$LLM_ENV_FILE" ] || { record FAIL up "LLM_ENV_FILE $LLM_ENV_FILE not readable"; exit 1; }
    EXEC_ENV=(--env-file "$LLM_ENV_FILE")
else
    UP_FLAGS="$UP_FLAGS --allow-degraded"
fi

start_up() {  # start_up <logname>: background `menhir up`, then poll /api/ready
    local name=$1
    docker exec -d "${EXEC_ENV[@]}" "$OS" bash -lc \
        "$ACTIVATE; cd ~ && echo \$\$ > ~/menhir-up.pid && exec menhir up $UP_FLAGS > ~/$name.log 2>&1"
    sleep 2
    local deadline=$(( $(date +%s) + READY_TIMEOUT )) body=''
    while [ "$(date +%s)" -lt "$deadline" ]; do
        body=$(docker exec "$OS" curl -fsS -m 5 http://127.0.0.1:8100/api/ready 2>/dev/null) || body=''
        if [ -n "$body" ] && ! grep -q '"status": *"starting"' <<<"$body"; then
            echo "$body" >"$EVIDENCE/$name-ready.json"
            docker exec "$OS" cat "/root/$name.log" >"$EVIDENCE/$name.log" 2>&1
            return 0
        fi
        docker exec "$OS" sh -c 'kill -0 "$(cat ~/menhir-up.pid)"' 2>/dev/null || break  # up exited
        sleep 5
    done
    docker exec "$OS" cat "/root/$name.log" >"$EVIDENCE/$name.log" 2>&1
    return 1
}
stop_up() {
    docker exec "$OS" sh -c 'p=$(cat ~/menhir-up.pid); kill "$p"; for _ in $(seq 30); do kill -0 "$p" 2>/dev/null || exit 0; sleep 1; done; kill -9 "$p"' 2>/dev/null || true
}
caps_ok() {  # caps_ok <ready.json>: neo4j_ready and queue_writes_ready both true
    python3 - "$1" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
c = d.get("capabilities") or {}
missing = [k for k in ("neo4j_ready", "queue_writes_ready") if not c.get(k)]
print("status=%s enrichment_ready=%s missing=%s" % (d.get("status"), c.get("enrichment_ready"), missing))
sys.exit(1 if missing else 0)
PY
}

start=$(date +%s)
if start_up up1 && detail=$(caps_ok "$EVIDENCE/up1-ready.json"); then
    record PASS "menhir up" "ready in $(( $(date +%s) - start ))s; $detail"
else
    record FAIL "menhir up" "not ready in ${READY_TIMEOUT}s: $(tail -n 3 "$EVIDENCE/up1.log" | tr '\n' ' ')"
    exit 1
fi
docker exec "$DIND" docker -H unix:///run/dind/docker.sock ps --format '{{.Names}} {{.Image}} {{.Status}}' >"$EVIDENCE/inner-docker-ps.txt"
if grep -q '^menhir-neo4j ' "$EVIDENCE/inner-docker-ps.txt"; then
    record PASS neo4j "$(grep '^menhir-neo4j ' "$EVIDENCE/inner-docker-ps.txt")"
else
    record FAIL neo4j "menhir-neo4j not running in the inner daemon"
fi

# --- README smoke: operator key, restart through `menhir up`, write/recall/delete -----------
stop_up
in_os keys 'ENV_FILE=${MENHIR_STATE_DIR:-~/.menhir}/.env
echo "MENHIR_OPERATOR_KEY=$(openssl rand -hex 24)" >> "$ENV_FILE"
grep -q "^MENHIR_AGENT_KEY=" "$ENV_FILE" || echo "MENHIR_AGENT_KEY=$(openssl rand -hex 24)" >> "$ENV_FILE"
grep -c "^MENHIR_" "$ENV_FILE"' || { record FAIL keys "see keys.log"; exit 1; }
if start_up up2 && caps_ok "$EVIDENCE/up2-ready.json" >/dev/null; then
    record PASS restart "menhir up again after adding keys"
else
    record FAIL restart "second menhir up not ready: $(tail -n 3 "$EVIDENCE/up2.log" | tr '\n' ' ')"
    exit 1
fi

WAIT=true; [ -z "$LLM_ENV_FILE" ] && WAIT=false
SMOKE='set -e
ENV_FILE=${MENHIR_STATE_DIR:-~/.menhir}/.env
KEY=$(grep "^MENHIR_OPERATOR_KEY=" "$ENV_FILE" | cut -d= -f2)
H="Authorization: Bearer $KEY"
echo "== write"
curl -fsS -m 600 -X POST "http://127.0.0.1:8100/api/memory?wait='"$WAIT"'" -H "$H" -H "Content-Type: application/json" \
  -d "{\"episode\": \"Alice maintains the billing service and deploys it every Friday.\", \"source\": \"smoke\", \"namespace\": \"smoke\"}"
echo; echo "== recall"
curl -fsS -m 120 -X POST http://127.0.0.1:8100/api/recall -H "$H" -H "Content-Type: application/json" \
  -d "{\"query\": \"who maintains the billing service\", \"namespace\": \"smoke\"}"
echo; echo "== dry-run"
curl -fsS -m 120 -X DELETE "http://127.0.0.1:8100/api/namespace/smoke?dry_run=true" -H "$H"
echo; echo "== delete"
curl -fsS -m 120 -X DELETE "http://127.0.0.1:8100/api/namespace/smoke" -H "$H"
echo'
if in_os smoke "$SMOKE"; then
    write_line=$(sed -n '/^== write/{n;p}' "$EVIDENCE/smoke.log")
    if [ -n "$LLM_ENV_FILE" ]; then
        if grep -q '"status": *"ready"' <<<"$write_line" && ! grep -q '"entities_linked": *0[,}]' <<<"$write_line"; then
            record PASS write "ready, entities linked"
        else
            record FAIL write "$(head -c 300 <<<"$write_line")"
        fi
        if sed -n '/^== recall/{n;p}' "$EVIDENCE/smoke.log" | grep -qi 'alice'; then
            record PASS recall "Alice in results"
        else
            record FAIL recall "Alice not in recall output"
        fi
    else
        grep -q '"episode_id"' <<<"$write_line" && record PASS write "accepted (degraded: queued, not enriched)" \
            || record FAIL write "$(head -c 300 <<<"$write_line")"
        record SKIP recall "no LLM_ENV_FILE; enrichment not exercised"
    fi
    would=$(sed -n '/^== dry-run/{n;p}' "$EVIDENCE/smoke.log" | grep -o '"node_count": *[0-9]*' | grep -o '[0-9]*$')
    gone=$(sed -n '/^== delete/{n;p}' "$EVIDENCE/smoke.log" | grep -o '"deleted": *[0-9]*' | grep -o '[0-9]*$')
    if [ -n "$would" ] && [ "${would:-0}" -gt 0 ] && [ "$would" = "$gone" ]; then
        record PASS namespace "dry-run node_count=$would, deleted=$gone"
    else
        record FAIL namespace "dry-run node_count=${would:-?} vs deleted=${gone:-?}"
    fi
else
    record FAIL smoke "$(tail -n 4 "$EVIDENCE/smoke.log" | tr '\n' ' ')"
fi
stop_up
COMPLETED=1
