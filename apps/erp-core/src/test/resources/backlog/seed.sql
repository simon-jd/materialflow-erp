-- Run inside a transaction in a fresh, test-only Flyway schema.
DELETE FROM outbox_events;
DELETE FROM audit_log;
DELETE FROM credit_ledger;
DELETE FROM inventory_ledger;
DELETE FROM inventory_reservations;
DELETE FROM sales_order_lines;
DELETE FROM sales_orders;

INSERT INTO customers (id, organization_id, code, name, region_code)
SELECT '33333333-3333-3333-3333-333333333334', organization_id, 'BAD', 'Missing credit', region_code
  FROM customers WHERE code = 'CUST-001' ON CONFLICT DO NOTHING;
INSERT INTO credit_accounts (id, organization_id, customer_id, credit_limit)
SELECT '77777777-7777-7777-7777-777777777778', organization_id, id, 100000
  FROM customers WHERE code = 'BAD' ON CONFLICT DO NOTHING;

CREATE TEMP TABLE seed_orders ON COMMIT DROP AS
SELECT n, md5('order-' || n)::uuid AS id, c.organization_id, c.id AS customer_id,
       CASE WHEN n < 0 THEN 'BAD-' || -n ELSE 'OK-' || n END AS number,
       TIMESTAMPTZ '@anchor@' - INTERVAL '1 hour' + (n-1) * INTERVAL '100 milliseconds' AS due
  FROM generate_series(-@bad@, @healthy@) AS g(n)
  JOIN customers c ON c.code = CASE WHEN n < 0 THEN 'BAD' ELSE 'CUST-001' END
 WHERE n <> 0;

UPDATE inventory_balances SET on_hand = @healthy@ + @bad@ + 1000, reserved = @healthy@ + @bad@,
    version = 0, updated_at = TIMESTAMPTZ '@anchor@';
UPDATE credit_accounts SET credit_reserved = CASE WHEN customer_id = '33333333-3333-3333-3333-333333333333'
    THEN 2 * @healthy@ ELSE 0 END, version = 0, updated_at = TIMESTAMPTZ '@anchor@';

INSERT INTO sales_orders (id, organization_id, order_number, customer_id, applicant_id, status,
                          allow_partial_fulfillment, total_amount, created_at, updated_at)
SELECT id, organization_id, number, customer_id, '66666666-6666-6666-6666-666666666601',
       'RESERVED', false, 2, due - INTERVAL '2 hours', due - INTERVAL '2 hours'
  FROM seed_orders;

CREATE TEMP TABLE seed_lines ON COMMIT DROP AS
SELECT s.*, b.id AS balance_id, b.material_id, b.warehouse_id, b.location_id,
       md5('line-' || s.n || b.id)::uuid AS line_id,
       row_number() OVER (PARTITION BY s.id ORDER BY b.id) AS position
  FROM seed_orders s CROSS JOIN inventory_balances b;

INSERT INTO sales_order_lines (id, organization_id, order_id, line_number, material_id,
                               requested_warehouse_id, location_id, unit, ordered_quantity,
                               allocated_quantity, unit_price, discount_rate, net_amount, price_source,
                               price_rule_version, created_at, updated_at)
SELECT line_id, organization_id, id, position, material_id, warehouse_id, location_id, 'PIECE',
       1, 1, 1, 0, 1, 'STANDARD', 1, due - INTERVAL '2 hours', due - INTERVAL '2 hours'
  FROM seed_lines;

INSERT INTO inventory_reservations (id, organization_id, order_id, order_line_id, inventory_balance_id,
                                    quantity, status, expires_at, fencing_token, created_at, updated_at)
SELECT md5('reservation-' || line_id)::uuid, organization_id, id, line_id, balance_id,
       1, 'ACTIVE', due, 1, due - INTERVAL '2 hours', due - INTERVAL '2 hours'
  FROM seed_lines;

INSERT INTO inventory_ledger (id, organization_id, inventory_balance_id, reference_type, reference_id,
                              movement_type, quantity, on_hand_after, reserved_after, reason, actor_id, created_at)
SELECT md5('reserve-' || line_id)::uuid, organization_id, balance_id, 'SALES_ORDER', id, 'RESERVE',
       1, @healthy@ + @bad@ + 1000, row_number() OVER (PARTITION BY balance_id ORDER BY n),
       'Fixture', '66666666-6666-6666-6666-666666666601', due - INTERVAL '2 hours'
  FROM seed_lines;

-- The only deliberate inconsistency. The earlier orders have inventory but no credit hold.
INSERT INTO credit_ledger (id, organization_id, credit_account_id, order_id, entry_type,
                           amount, balance_reserved, balance_used, reason, actor_id, created_at)
SELECT md5('hold-' || id)::uuid, organization_id, '77777777-7777-7777-7777-777777777777',
       id, 'RESERVE', 2, n * 2, 0, 'Fixture', '66666666-6666-6666-6666-666666666601', due - INTERVAL '2 hours'
  FROM seed_orders WHERE n > 0;
