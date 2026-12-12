#!/usr/bin/env bash
# Operator side of the Azure PostgreSQL Flexible Server HA failover drill.
# Runs on the operator machine (needs az, ssh, scp); the load generator and sampler run on the lab VM.
# Required environment:
#   SUBSCRIPTION_ID RG SERVER   the lab subscription, resource group and server name
#   VM_HOST SSH_KEY             lab VM address and private key (user azureuser)
#   RUN VARIANT SERIES OUT      run id, client variant (baseline|tuned), failover types such as
#                               "Forced Planned Forced", evidence output directory
# Optional: RATE (orders/s, 10), SETTLE (s of steady load before each failover, 120),
#           RECOVER (s observed after each failover, 240), HEALTHY_TIMEOUT (s, 2400),
#           SSH_KNOWN_HOSTS (a dedicated known_hosts file for the lab VM),
#           ACTIVITY_MAX_EVENTS (activity-log events to fetch, 1000; az's own default is 50)
# For every failover: wait until the server is Ready and HA Healthy, let the load settle, trigger the
# failover with az, observe recovery, then take a database reconciliation snapshot.
set -euo pipefail
: "${SUBSCRIPTION_ID:?}" "${RG:?}" "${SERVER:?}" "${VM_HOST:?}" "${SSH_KEY:?}" "${RUN:?}" "${VARIANT:?}" "${SERIES:?}" "${OUT:?}"
RATE=${RATE:-10}; SETTLE=${SETTLE:-120}; RECOVER=${RECOVER:-240}; HEALTHY_TIMEOUT=${HEALTHY_TIMEOUT:-2400}
ACTIVITY_MAX_EVENTS=${ACTIVITY_MAX_EVENTS:-1000}
SSH_OPTS=(-o StrictHostKeyChecking=accept-new -o ServerAliveInterval=15 -o ConnectTimeout=10 -o BatchMode=yes)
[ -z "${SSH_KNOWN_HOSTS:-}" ] || SSH_OPTS+=(-o "UserKnownHostsFile=$SSH_KNOWN_HOSTS")
vm() { ssh -i "$SSH_KEY" "${SSH_OPTS[@]}" "azureuser@$VM_HOST" "$@"; }
azq() { az "$@" --subscription "$SUBSCRIPTION_ID"; }
now_ms() { date +%s%3N; }
log() { echo "$(date -u +%FT%TZ) $*" | tee -a "$OUT/drill.log"; }
mkdir -p "$OUT"

server_state() {
  azq postgres flexible-server show -g "$RG" -n "$SERVER" -o json \
    --query "{state:state, ha:highAvailability.state, mode:highAvailability.mode, zone:availabilityZone, standbyZone:highAvailability.standbyAvailabilityZone, sku:sku.name, version:version, location:location}"
}

# server_state with retries: a transient az error must not end the series (set -e). Prints '{}'
# after 3 failed attempts.
state_or_empty() {
  local s
  for _ in 1 2 3; do
    if s=$(server_state 2>> "$OUT/drill.log") && [ -n "$s" ]; then tr -d '\n ' <<<"$s"; return 0; fi
    sleep 5
  done
  log "server_state failed 3 times" >&2
  echo '{}'
}

# Background poller: server and HA state every 5 s for the whole run.
poll_states() {
  while [ ! -e "$OUT/.stop-poll" ]; do
    s=$(server_state 2>/dev/null | tr -d '\n ') || s=''
    [ -n "$s" ] || s='{}'
    echo "{\"t\":$(now_ms),\"server\":$s}" >> "$OUT/server-states.jsonl"
    sleep 5
  done
}

wait_ready_healthy() {
  local start; start=$(date +%s)
  while :; do
    s=$(state_or_empty)
    if [ "$(jq -r .state <<<"$s")" = Ready ] && [ "$(jq -r .ha <<<"$s")" = Healthy ]; then
      echo $(( $(date +%s) - start )); return 0
    fi
    if [ $(( $(date +%s) - start )) -gt "$HEALTHY_TIMEOUT" ]; then return 1; fi
    sleep 15
  done
}

rm -f "$OUT/.stop-poll"
server_state > "$OUT/server-before.json"
{
  echo "run=$RUN variant=$VARIANT series=$SERIES rate=$RATE settle=$SETTLE recover=$RECOVER"
  echo "az: $(az version -o json | jq -r '."azure-cli"')"
  echo "operator_clock_ms=$(now_ms) vm_clock_ms=$(vm date +%s%3N) operator_clock_after_ms=$(now_ms)"
} > "$OUT/drill-params.txt"

log "variant $VARIANT: restarting stack"
vm "~/pgha/vm.sh up $VARIANT" >> "$OUT/drill.log" 2>&1
vm "~/pgha/vm.sh seed $RUN" >> "$OUT/drill.log" 2>&1
poll_states & poller=$!
load_running=0
# On any exit (also an error under set -e): stop the poller and, if the load is still running, the
# load generator and sampler on the VM, so nothing keeps writing orders after the script is gone.
on_exit() {
  touch "$OUT/.stop-poll"
  if [ "$load_running" = 1 ]; then
    log "exiting with the load still running: stopping it on the VM"
    vm "~/pgha/vm.sh stop $RUN" >> "$OUT/drill.log" 2>&1 || log "vm.sh stop failed"
  fi
}
trap on_exit EXIT
load_running=1
vm "~/pgha/vm.sh start $RUN $RATE" >> "$OUT/drill.log" 2>&1
run_start=$(date -u +%FT%TZ)

k=0
for type in $SERIES; do
  k=$((k + 1))
  if ! waited=$(wait_ready_healthy); then log "failover $k: server not Ready/Healthy in time"; break; fi
  log "failover $k ($type): Ready+Healthy after ${waited}s wait, settling ${SETTLE}s"
  sleep "$SETTLE"
  if ! vm "~/pgha/vm.sh check $RUN" >> "$OUT/drill.log" 2>&1; then
    log "failover $k: steady-state check failed, aborting the series"; break
  fi
  before=$(state_or_empty)
  t0=$(now_ms)
  set +e
  azq postgres flexible-server restart -g "$RG" -n "$SERVER" --failover "$type" -o none 2> "$OUT/failover-$k-az.err"
  rc=$?
  set -e
  t1=$(now_ms)
  log "failover $k ($type): az returned rc=$rc after $(( (t1 - t0) / 1000 ))s; observing ${RECOVER}s"
  sleep "$RECOVER"
  after=$(state_or_empty)
  vm "~/pgha/vm.sh reconcile $RUN f$k" > "$OUT/reconcile-f$k.json" 2>> "$OUT/drill.log" || log "reconcile f$k failed"
  echo "{\"k\":$k,\"type\":\"$type\",\"variant\":\"$VARIANT\",\"wait_healthy_s\":$waited,\"t_cmd_start\":$t0,\"t_cmd_end\":$t1,\"rc\":$rc,\"before\":$before,\"after\":$after}" >> "$OUT/failovers.jsonl"
done

vm "~/pgha/vm.sh stop $RUN" >> "$OUT/drill.log" 2>&1
load_running=0
vm "~/pgha/vm.sh finish $RUN" > "$OUT/reconcile-final.json" 2>> "$OUT/drill.log"
touch "$OUT/.stop-poll"; wait "$poller" || true
run_end=$(date -u +%FT%TZ)
scp -i "$SSH_KEY" "${SSH_OPTS[@]}" -q "azureuser@$VM_HOST:pgha/run/$RUN/*" "$OUT/"
rm -f "$OUT"/*.pid "$OUT/STOP" "$OUT/.stop-poll"
azq monitor activity-log list -g "$RG" --start-time "$run_start" --end-time "$run_end" \
  --max-events "$ACTIVITY_MAX_EVENTS" -o json --query "[].{time:eventTimestamp, op:operationName.value, status:status.value, sub:subStatus.value, caller:caller==null}" \
  > "$OUT/activity-log.json" || log "activity log query failed"
n_events=$(jq length "$OUT/activity-log.json" 2>/dev/null || echo 0)
if [ "$n_events" -ge "$ACTIVITY_MAX_EVENTS" ]; then
  log "WARNING: activity log has $n_events events = --max-events; the oldest failovers may be missing"
fi
server_state > "$OUT/server-after.json" || log "final server_state failed"
log "run $RUN done: $(wc -l < "$OUT/failovers.jsonl" 2>/dev/null || echo 0) failovers written ($k started)"
