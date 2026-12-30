#!/usr/bin/env bash
# Standalone native dump/load rehearsal, not a tool for existing databases.
set -euo pipefail
umask 077

engine=/var/lib/neo4j
image_digest=sha256:cc4a557fe6ca37e102b27f2955cacc761d5eb7429d1c7d44da85f3cf28f80fea
version=2026.11.0
if [[ $# != 0 || ! -f /.dockerenv || "$(id -un)" != neo4j ||
      "$(ls /sys/class/net)" != lo || "${NEO4J_EDITION:-}" != community ]]; then
    echo "Use only the pinned disposable Neo4j container, as neo4j with no network or arguments." >&2
    exit 2
fi

root=$(mktemp -d /tmp/menhir-neo4j-stage0.XXXXXXXX)
active=
run() {
    local role=$1 command=$2
    shift 2
    # Don't use the default configuration or inherit any configuration/credentials.
    env -i HOME="$root" PATH="$engine/bin:/opt/java/openjdk/bin:/usr/bin:/bin" \
        JAVA_HOME=/opt/java/openjdk NEO4J_HOME="$engine" NEO4J_CONF="$root/$role/conf" \
        LANG=C.UTF-8 "$command" "$@"
}
cleanup() {
    local result=$?
    if [[ -n "$active" ]]; then
        run "$active" timeout 60 neo4j stop >&2 || true
        if (( result != 0 )); then
            tail -n 40 "$root/$active/logs/neo4j.log" "$root/$active/logs/debug.log" >&2 || true
        fi
    fi
    chmod u+w "$root/frozen" 2>/dev/null || true
    rm -rf -- "$root"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

configure() {
    local dir="$root/$1"
    mkdir -p "$dir"/{conf,data,logs,run}
    cp "$engine"/conf/{server-logs.xml,user-logs.xml,neo4j-admin.conf} "$dir/conf/"
    cat > "$dir/conf/neo4j.conf" <<EOF
server.directories.data=$dir/data
server.directories.transaction.logs.root=$dir/data/transactions
server.directories.logs=$dir/logs
server.directories.run=$dir/run
server.bolt.enabled=true
server.bolt.listen_address=127.0.0.1:17687
server.bolt.advertised_address=127.0.0.1:17687
server.http.enabled=false
server.https.enabled=false
server.memory.heap.initial_size=128m
server.memory.heap.max_size=256m
server.memory.pagecache.size=64m
dbms.security.auth_enabled=false
dbms.usage_report.enabled=false
EOF
    grep '^server.jvm.additional=' "$engine/conf/neo4j.conf" >> "$dir/conf/neo4j.conf"
}
query() {
    local role=$1
    shift
    run "$role" timeout 45 cypher-shell --address bolt://127.0.0.1:17687 \
        --database neo4j --format plain --non-interactive --fail-fast "$@"
}
start() {
    [[ -z "$active" ]]
    active=$1
    run "$active" timeout 60 neo4j start
    [[ "$(query "$active" \
        'CALL dbms.components() YIELD versions, edition RETURN versions[0] + ":" + edition AS engine;')" \
        == $'engine\n"2026.11.0:community"' ]]
}
stop() {
    run "$active" timeout 60 neo4j stop
    active=
}
hash() {
    sha256sum < "$1" | cut -d ' ' -f 1
}
store_hash() (
    cd "$root/$1/data"
    find databases/neo4j transactions/neo4j -type f \
        ! -name database_lock ! -name store_lock -print0 |
        sort -z | xargs -0 sha256sum | sha256sum | cut -d ' ' -f 1
)
verify() {
    local result
    result=$(query "$1" --param "{claimed: $2}" <<'CYPHER'
MATCH (n)
WITH collect(n) AS actual, {
  uuid:'pending', group_id:'', namespace:'', ingest_key:'new-retry',
  ingest_request_sha256:'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb',
  processing_state:'PENDING', processing_attempts:0
} AS pending
WITH actual, [
  {label:'Episodic', props:{uuid:'old', group_id:'', namespace:'default', ingest_key:'old-retry',
                            ingest_request_sha256:'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'}},
  {label:'Episodic', props: CASE WHEN $claimed THEN pending{.*,
    processing_state:'ENRICHING', processing_attempts:1, processing_owner:'fixture-worker',
    processing_lease_expires_at:'2026-01-01T00:00:00+00:00'} ELSE pending END},
  {label:'Episodic', props:{uuid:'group-only', group_id:''}},
  {label:'Episodic', props:{uuid:'named', group_id:'SampleTeam', namespace:'SampleTeam'}},
  {label:'Entity', props:{uuid:'structure', group_id:'', structure_project:'demo'}},
  {label:'Entity', props:{uuid:'view', group_id:'default', namespace:'default', view_kind:'scalar_state',
                          ss_view_key_current:'legacy-view:default:fixture'}},
  {label:'CountingConsolidationWatermark', props:{group_id:'default', epoch:7}},
  {label:'EvidenceNamespaceFence', props:{namespace_key:'default', erasure_epoch:3}},
  {label:'TurnEvidence', props:{turn_id:'fixture-turn', turn_key:'fixture-turn-key', namespace:'default'}}
] AS expected
RETURN size(actual) = size(expected) AND
  all(e IN expected WHERE any(n IN actual WHERE labels(n) = [e.label] AND properties(n) = e.props)) AND
  COLLECT { MATCH (a)-[r]->(b)
    RETURN {source:a.uuid, target:b.turn_id, kind:type(r), props:properties(r)} } =
    [{source:'old', target:'fixture-turn', kind:'ADMITTED_ON', props:{}}] AS exact;
SHOW CONSTRAINTS YIELD name, type, labelsOrTypes, properties
ORDER BY name
RETURN collect({name:name, type:type, labels:labelsOrTypes, props:properties}) = [
  {name:'fixture_ingest_key', type:'UNIQUENESS', labels:['Episodic'], props:['ingest_key']},
  {name:'fixture_turn_key', type:'UNIQUENESS', labels:['TurnEvidence'], props:['turn_key']}
] AS exact;
CYPHER
)
    if [[ "$result" != $'exact\nTRUE\nexact\nTRUE' ]]; then
        printf 'Synthetic fixture mismatch (%s claimed=%s):\n%s\n' "$1" "$2" "$result" >&2
        return 1
    fi
}

for role in source trial rollback; do configure "$role"; done
[[ "$(run source neo4j-admin --version)" == "$version" ]]
start source
query source >/dev/null <<'CYPHER'
CREATE CONSTRAINT fixture_ingest_key FOR (n:Episodic) REQUIRE n.ingest_key IS UNIQUE;
CREATE CONSTRAINT fixture_turn_key FOR (n:TurnEvidence) REQUIRE n.turn_key IS UNIQUE;
CREATE (old:Episodic {uuid:'old', group_id:'', namespace:'default', ingest_key:'old-retry',
                      ingest_request_sha256:'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'}),
       (:Episodic {uuid:'pending', group_id:'', namespace:'', ingest_key:'new-retry',
                   ingest_request_sha256:'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb',
                   processing_state:'PENDING', processing_attempts:0}),
       (:Episodic {uuid:'group-only', group_id:''}),
       (:Episodic {uuid:'named', group_id:'SampleTeam', namespace:'SampleTeam'}),
       (:Entity {uuid:'structure', group_id:'', structure_project:'demo'}),
       (:Entity {uuid:'view', group_id:'default', namespace:'default', view_kind:'scalar_state',
                 ss_view_key_current:'legacy-view:default:fixture'}),
       (:CountingConsolidationWatermark {group_id:'default', epoch:7}),
       (:EvidenceNamespaceFence {namespace_key:'default', erasure_epoch:3}),
       (evidence:TurnEvidence {turn_id:'fixture-turn', turn_key:'fixture-turn-key', namespace:'default'}),
       (old)-[:ADMITTED_ON]->(evidence);
CYPHER
verify source false
stop

source_sha=$(store_hash source)
frozen="$root/frozen"
mkdir "$frozen"
run source timeout 60 neo4j-admin database dump neo4j --to-path="$frozen"
archive_sha=$(hash "$frozen/neo4j.dump")
{
    printf 'scope=synthetic-single-user-graph\nengine=Neo4j Community %s\nexpected_base_image_digest=%s\n' "$version" "$image_digest"
    printf 'frozen_utc=%s\nfixture=9-nodes-1-edge-2-constraints\n' "$(date -u +%FT%TZ)"
    printf 'source_store_sha256=%s\narchive_sha256=%s\n' "$source_sha" "$archive_sha"
} > "$frozen/manifest"
manifest_sha=$(hash "$frozen/manifest")
chmod u-w "$frozen" "$frozen/neo4j.dump" "$frozen/manifest"
verify_frozen() {
    [[ $(hash "$frozen/neo4j.dump") == "$archive_sha" &&
       $(hash "$frozen/manifest") == "$manifest_sha" &&
       $(store_hash source) == "$source_sha" ]]
}
restore() {
    [[ -z "$active" ]]
    verify_frozen
    run "$1" timeout 60 neo4j-admin database load neo4j --from-path="$frozen"
    verify_frozen
}
restore trial
start trial
verify trial false
query trial >/dev/null <<'CYPHER'
MATCH (n:Episodic {uuid:'pending'})
SET n.processing_state='ENRICHING', n.processing_attempts=1,
    n.processing_owner='fixture-worker', n.processing_lease_expires_at='2026-01-01T00:00:00+00:00';
CYPHER
stop

start trial
verify trial true
stop
trial_sha=$(store_hash trial)
if run trial timeout 60 neo4j-admin database load neo4j --from-path="$frozen" \
    >"$root/refused.log" 2>&1; then
    echo 'Unexpectedly replaced an existing trial database.' >&2
    exit 1
fi
grep -i 'already exists' "$root/refused.log"
[[ $(store_hash trial) == "$trial_sha" ]]
verify_frozen

restore rollback
start rollback
verify rollback false
stop
verify_frozen

cat "$frozen/manifest"
printf 'manifest_sha256=%s\nresult=passed\n' "$manifest_sha"
