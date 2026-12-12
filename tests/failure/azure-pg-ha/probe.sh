#!/usr/bin/env bash
# probe.sh <run> — send one order with the run's seed data and show the response; check the seed rows exist.
set -euo pipefail
cd "$(dirname "$0")"
. "run/$1/meta.env"
set -a; . ./.env.pgha; set +a
body=$(printf '{"customerId":"%s000000000001","allowPartialFulfillment":true,"lines":[{"materialId":"%s","warehouseId":"22222222-2222-2222-2222-222222222222","locationId":"%s","quantity":1}]}' "$PREFIX" "$MATERIAL" "$LOCATION")
curl -s -m 10 -w '\nHTTP %{http_code}\n' -X POST http://127.0.0.1:8080/api/v1/orders \
  -H 'Content-Type: application/json' -H 'X-Organization-Id: 11111111-1111-1111-1111-111111111111' \
  -H 'X-Actor-Id: 66666666-6666-6666-6666-666666666601' -H 'X-Roles: SALES_ORDER_WRITE' \
  -H 'X-Warehouse-Scope: 22222222-2222-2222-2222-222222222222' -H "Idempotency-Key: probe-$(date +%s%N)" \
  -d "$body" | cut -c1-500
PGSSLMODE=require psql -XAt \
  -c "select 'materials', count(*) from materials where id = '$MATERIAL'" \
  -c "select 'customers', count(*) from customers where id::text like '$PREFIX%'" \
  -c "select 'balances', count(*) from inventory_balances where material_id = '$MATERIAL'"
