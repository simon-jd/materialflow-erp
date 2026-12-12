#!/usr/bin/env bash
# Lab-VM side of the PostgreSQL HA failover drill. Lives in ~/pgha next to compose.yml, .env.pgha
# (git-ignored: PGHA_HOST, PGHOST, PGUSER, PGDATABASE, PGPASSWORD, MATERIALFLOW_DB_PASSWORD,
# POSTGRES_PASSWORD) and the images loaded from the tarball. Called over ssh by drill.sh.
#   vm.sh up <baseline|tuned>      (re)start the stack with that client variant, wait until healthy
#   vm.sh seed <run>               synthetic SKU + customers for run <run>
#   vm.sh start <run> <rate>       start load generator and sampler in the background
#   vm.sh stop <run>               stop them and wait until in-flight requests finish
#   vm.sh check <run>              steady-state guard (>= 95 % 2xx in the last minute), exit 1 otherwise
#   vm.sh reconcile <run> <tag>   database reconciliation snapshot -> run/<run>/reconcile-<tag>.json
#   vm.sh finish <run>             replay failed requests, export idempotency keys, Kafka offsets and
#                                  committed consumer offsets, versions
#   vm.sh versions <run>           (re)write run/<run>/versions.txt
set -euo pipefail
cd "$(dirname "$0")"
set -a; . ./.env.pgha; set +a
export PGSSLMODE=require PGCONNECT_TIMEOUT=5
compose() { docker compose --env-file .env.pgha --env-file variant.env -f compose.yml "$@"; }
wait_healthy() {
  for _ in $(seq 1 120); do
    if curl -fsS -m 2 http://127.0.0.1:8080/actuator/health >/dev/null 2>&1 &&
       curl -fsS -m 2 http://127.0.0.1:8084/actuator/health >/dev/null 2>&1; then return 0; fi
    sleep 5
  done
  echo "stack not healthy after 10 min" >&2; compose ps >&2; return 1
}
write_versions() {
  {
    echo "uname: $(uname -srm)"
    echo "docker: $(docker version --format '{{.Server.Version}}')"
    echo "compose: $(docker compose version --short)"
    echo "python: $(python3 --version)"
    echo "psql: $(psql --version)"
    echo "server: $(psql -X -A -t -c 'select version()')"
    compose images
    for img in acr-mf-erp-core:pgha acr-mf-event-relay:pgha; do
      echo "$img source revision: $(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$img" 2>/dev/null || echo unknown)"
    done
    # No "| head" here: with pipefail an early-closing reader kills java with SIGPIPE and ends finish
    # (the tuned variant prints a JAVA_TOOL_OPTIONS line first).
    jv=$(compose exec -T erp-core java -version 2>&1 || true)
    grep -v '^Picked up' <<<"$jv" | sed -n 1p
    echo "variant: $(grep PGHA_VARIANT variant.env)"
  } > "$1/versions.txt" 2>&1
}
cmd=$1; shift
case "$cmd" in
  up)
    cp "$1.env" variant.env
    compose up -d --force-recreate --remove-orphans
    wait_healthy
    echo "up: variant=$1"
    ;;
  seed)
    run=$1; d=run/$run; mkdir -p "$d"
    material=$(python3 -c 'import uuid; print(uuid.uuid4())')
    location=$(python3 -c 'import uuid; print(uuid.uuid4())')
    prefix=$(python3 -c 'import uuid; print(str(uuid.uuid4())[:24])')
    psql -X -q -v ON_ERROR_STOP=1 -v material="$material" -v location="$location" -v sku="PGHA-$run" \
      -v prefix="$prefix" -v customers=50 -f seed.sql
    printf 'MATERIAL=%s\nLOCATION=%s\nPREFIX=%s\n' "$material" "$location" "$prefix" > "$d/meta.env"
    echo "seeded $run"
    ;;
  start)
    run=$1; rate=$2; d=run/$run; . "$d/meta.env"; rm -f "$d/STOP"
    nohup python3 loadgen.py --rate "$rate" --run-id "$run" --material "$MATERIAL" --location "$LOCATION" \
      --customer-prefix "$PREFIX" --customers 50 --out "$d/requests.jsonl" --stop-file "$d/STOP" \
      > "$d/loadgen.log" 2>&1 &
    echo $! > "$d/loadgen.pid"
    nohup python3 sampler.py --out "$d/samples.jsonl" --stop-file "$d/STOP" > "$d/sampler.log" 2>&1 &
    echo $! > "$d/sampler.pid"
    echo "started $run at $rate req/s"
    ;;
  stop)
    run=$1; d=run/$run; touch "$d/STOP"
    for p in loadgen sampler; do
      pid=$(cat "$d/$p.pid"); while kill -0 "$pid" 2>/dev/null; do sleep 1; done
    done
    echo "stopped $run: $(wc -l < "$d/requests.jsonl") requests"
    ;;
  check)
    # Steady-state guard: at least 95 % 2xx among requests sent in the last 60 s (excluding the last 15 s).
    run=$1; d=run/$run
    python3 - "$d/requests.jsonl" <<'PY'
import json, sys, time
now = time.time() * 1000
r = [json.loads(l) for l in open(sys.argv[1])]
w = [x for x in r if now - 75000 <= x["t"] <= now - 15000]
ok = sum(1 for x in w if 200 <= x["s"] < 300)
print(f"steady check: {ok}/{len(w)} 2xx in the last minute")
sys.exit(0 if w and ok >= 0.95 * len(w) else 1)
PY
    ;;
  reconcile)
    run=$1; tag=$2; d=run/$run; . "$d/meta.env"
    psql -X -A -t -q -v ON_ERROR_STOP=1 -v material="$MATERIAL" -v run_id="$run" -f reconcile.sql \
      > "$d/reconcile-$tag.json"
    cat "$d/reconcile-$tag.json"
    ;;
  finish)
    run=$1; d=run/$run; . "$d/meta.env"
    # Let the relay drain before the final snapshot.
    sleep 30
    keys() { psql -X -q -v ON_ERROR_STOP=1 -c "\\copy (SELECT r.idempotency_key, r.status, r.response_status, r.resource_id, o.order_number FROM idempotency_records r LEFT JOIN sales_orders o ON o.id = r.resource_id WHERE r.idempotency_key LIKE '${run}-%') TO '$1' WITH (FORMAT csv, HEADER true)"; }
    # Final state before anything is retried: the reconciliation and the key -> order list.
    psql -X -A -t -q -v ON_ERROR_STOP=1 -v material="$MATERIAL" -v run_id="$run" -f reconcile.sql > "$d/reconcile-final.json"
    keys "$d/keys.csv"
    # Then resend each failed request once with its key: keys that already had an order must return
    # that same order (idempotent), keys without one create it now.
    python3 loadgen.py --run-id "$run" --material "$MATERIAL" --location "$LOCATION" --customer-prefix "$PREFIX" \
      --customers 50 --out "$d/replay.jsonl" --stop-file "$d/STOP" --replay "$d/requests.jsonl"
    sleep 10
    keys "$d/keys-after-replay.csv"
    psql -X -A -t -q -v ON_ERROR_STOP=1 -v material="$MATERIAL" -v run_id="$run" -f reconcile.sql > "$d/reconcile-after-replay.json"
    # Kafka keeps no volume, so the topic only holds what was published since the broker container
    # started. Bracket the end offset with the outbox's published count over that same window: a
    # relay duplicate shows up as an end offset above the published count.
    since=$(docker inspect -f '{{.State.StartedAt}}' "$(compose ps -q kafka)")
    published() { psql -X -A -t -q -v ON_ERROR_STOP=1 -c "SELECT count(*) FROM outbox_events WHERE topic = 'materialflow.domain-events.v1' AND status = 'PUBLISHED' AND published_at >= '$since'"; }
    # Wait (max 5 min) until the relay is idle: no unpublished events and an unchanged count for 10 s.
    for _ in $(seq 60); do
      a=$(published); sleep 10; b=$(published)
      open=$(psql -X -A -t -q -c "SELECT count(*) FROM outbox_events WHERE topic = 'materialflow.domain-events.v1' AND status IN ('PENDING', 'CLAIMED')")
      [ "$a" = "$b" ] && [ "$open" = 0 ] && break
    done
    pub_before=$(published)
    compose exec -T kafka /opt/kafka/bin/kafka-get-offsets.sh --bootstrap-server localhost:9092 \
      --topic materialflow.domain-events.v1 > "$d/kafka-offsets.txt"
    pub_after=$(published)
    printf 'kafka_started_at=%s\npublished_before_offsets=%s\npublished_after_offsets=%s\n' \
      "$since" "$pub_before" "$pub_after" > "$d/kafka-window.env"
    # Committed consumer offsets: with lag 0 the consumer read every record, a relay duplicate
    # included (consumer_inbox's primary key makes a duplicate row impossible, so the row count
    # alone shows nothing about duplicate deliveries).
    compose exec -T kafka /opt/kafka/bin/kafka-consumer-groups.sh --bootstrap-server localhost:9092 \
      --describe --all-groups > "$d/kafka-consumer-groups.txt" 2>&1 || echo "consumer group describe failed" >&2
    write_versions "$d"
    cat "$d/reconcile-final.json"
    ;;
  versions)
    d=run/$1; write_versions "$d"; cat "$d/versions.txt"
    ;;
  *) echo "unknown command $cmd" >&2; exit 2;;
esac
