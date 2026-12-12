-- Database side of the reconciliation for one drill run (psql variables: material, run_id).
-- Prints one JSON object: order, idempotency, outbox and inbox totals for orders of this run's SKU.
-- vm.sh exports the per-key list (idempotency key -> order) separately for the request-level check.
WITH run_orders AS (
  SELECT DISTINCT o.id, o.order_number
    FROM sales_orders o JOIN sales_order_lines l ON l.order_id = o.id
   WHERE l.material_id = :'material'),
run_events AS (
  SELECT e.* FROM outbox_events e JOIN run_orders o ON o.id = e.aggregate_id)
SELECT json_build_object(
  'orders', (SELECT count(*) FROM run_orders),
  'orders_distinct_number', (SELECT count(DISTINCT order_number) FROM run_orders),
  'orders_without_idempotency_record', (SELECT count(*) FROM run_orders o WHERE NOT EXISTS (
      SELECT 1 FROM idempotency_records r WHERE r.resource_id = o.id
         AND r.idempotency_key LIKE :'run_id' || '-%')),
  'idempotency_by_status', (SELECT coalesce(json_object_agg(status, n), '{}') FROM (
      SELECT status, count(*) n FROM idempotency_records WHERE idempotency_key LIKE :'run_id' || '-%' GROUP BY status) s),
  'idempotency_completed_shared_order', (SELECT count(*) FROM (
      SELECT resource_id FROM idempotency_records WHERE idempotency_key LIKE :'run_id' || '-%'
         AND resource_id IS NOT NULL GROUP BY resource_id HAVING count(*) > 1) d),
  'outbox_by_status', (SELECT coalesce(json_object_agg(status, n), '{}') FROM (
      SELECT status, count(*) n FROM run_events GROUP BY status) s),
  'outbox_published_all_topics', (SELECT count(*) FROM outbox_events WHERE status = 'PUBLISHED'
                                     AND topic = 'materialflow.domain-events.v1'),
  'outbox_max_attempts', (SELECT coalesce(max(attempt_count), 0) FROM run_events),
  'outbox_events_with_retries', (SELECT count(*) FROM run_events WHERE attempt_count > 1),
  'inbox_rows', (SELECT count(*) FROM consumer_inbox i JOIN run_events e ON e.id = i.event_id),
  'inbox_distinct', (SELECT count(DISTINCT (i.event_id, i.consumer_name)) FROM consumer_inbox i
                       JOIN run_events e ON e.id = i.event_id),
  'inbox_by_consumer', (SELECT coalesce(json_object_agg(consumer_name, n), '{}') FROM (
      SELECT i.consumer_name, count(*) n FROM consumer_inbox i JOIN run_events e ON e.id = i.event_id
       GROUP BY i.consumer_name) s),
  'reserved', (SELECT reserved FROM inventory_balances WHERE material_id = :'material'),
  'server_in_recovery', pg_is_in_recovery(),
  'server_version', current_setting('server_version'),
  'checked_at', now());
