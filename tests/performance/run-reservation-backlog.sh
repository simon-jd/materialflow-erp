#!/usr/bin/env bash
# Run the opt-in expiry comparison on a disposable local PostgreSQL database.
set -euo pipefail

project_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
output=${1:?Usage: run-reservation-backlog.sh NEW_RESULTS_DIRECTORY}
mkdir -- "$output"
export MF_BACKLOG_OUTPUT
MF_BACKLOG_OUTPUT=$(cd "$output" && pwd)
export MF_BACKLOG_PORT=${MF_BACKLOG_PORT:-27140}
[[ $MF_BACKLOG_PORT =~ ^271[0-9]{2}$ ]] || { echo 'Expected a port in 27100-27199' >&2; exit 2; }
export MF_BACKLOG_PASSWORD
MF_BACKLOG_PASSWORD=$(openssl rand -hex 20)
pg=$(mktemp -d)
container=
cleanup() {
    if [[ -n "$container" ]]; then
        docker stop "$container" >/dev/null || return
    fi
    rm -rf -- "$pg"
}
trap cleanup EXIT
container=$(POSTGRES_PASSWORD="$MF_BACKLOG_PASSWORD" docker run -d --rm \
    --name "pv2-mf-backlog-$$" --user "$(id -u):$(id -g)" --cpus 1.5 --memory 1g \
    --blkio-weight 10 -p "127.0.0.1:${MF_BACKLOG_PORT}:5432" \
    --mount "type=bind,source=$pg,destination=/var/lib/postgresql/data" \
    -e POSTGRES_PASSWORD -e POSTGRES_USER=pv2 -e POSTGRES_DB=pv2_expiry \
    postgres:17.11-alpine -c max_parallel_workers_per_gather=0 -c max_connections=12)
for attempt in {1..30}; do
    if docker exec "$container" pg_isready -q -h 127.0.0.1 -U pv2 -d pv2_expiry; then
        break
    fi
    sleep 1
done
docker exec "$container" pg_isready -h 127.0.0.1 -U pv2 -d pv2_expiry

cd "$project_root"
mvn -B -ntp -pl apps/erp-core -am -Dtest=ReservationBacklogIT \
    -Dsurefire.failIfNoSpecifiedTests=false test
test -s "$MF_BACKLOG_OUTPUT/real-after.json"
