WITH stock AS (
    SELECT b.id, b.on_hand, b.reserved,
           (SELECT coalesce(sum(quantity - shipped_quantity), 0)
              FROM inventory_reservations
             WHERE inventory_balance_id = b.id AND status IN ('ACTIVE','PARTIALLY_SHIPPED')) AS open_qty,
           (SELECT coalesce(sum(CASE WHEN movement_type = 'RESERVE' THEN quantity ELSE -quantity END),0)
              FROM inventory_ledger WHERE inventory_balance_id = b.id) AS ledger_qty
      FROM inventory_balances b
), credit AS (
    SELECT c.id, c.credit_reserved,
           (SELECT coalesce(sum(total_amount), 0) FROM sales_orders
             WHERE customer_id = c.customer_id AND status = 'RESERVED') AS order_amount,
           (SELECT coalesce(sum(CASE WHEN entry_type = 'RESERVE' THEN amount ELSE -amount END),0)
              FROM credit_ledger WHERE credit_account_id = c.id) AS ledger_amount
      FROM credit_accounts c
), entries AS (
    SELECT reference_id AS id, 'inventory-' || inventory_balance_id AS kind
      FROM inventory_ledger WHERE movement_type = 'RELEASE'
    UNION ALL SELECT order_id, 'credit' FROM credit_ledger WHERE entry_type = 'RELEASE'
    UNION ALL SELECT aggregate_id, 'outbox' FROM outbox_events WHERE event_type = 'SalesOrderReservationExpired'
    UNION ALL SELECT aggregate_id, 'audit' FROM audit_log WHERE action = 'SalesOrderReservationExpired'
), per_order AS (
    SELECT o.id, o.status, o.order_number, count(e.kind) AS effects
      FROM sales_orders o LEFT JOIN entries e ON o.id = e.id GROUP BY o.id
)
SELECT (SELECT sum(abs(reserved - open_qty)) FROM stock) AS inventory_open_delta,
       (SELECT sum(abs(reserved - ledger_qty)) FROM stock) AS inventory_ledger_delta,
       (SELECT sum(abs(credit_reserved - ledger_amount)) FROM credit) AS credit_ledger_delta,
       (SELECT sum(abs(credit_reserved - order_amount)) FROM credit) AS missing_order_credit,
       (SELECT count(*) FROM per_order WHERE effects <> CASE WHEN status = 'EXPIRED' THEN 5 ELSE 0 END)
           AS wrong_effect_count,
       (SELECT count(*) FROM (SELECT id, kind FROM entries GROUP BY id, kind HAVING count(*) > 1) d)
           AS duplicate_effect_keys,
       (SELECT count(*) FROM entries WHERE kind LIKE 'inventory-%') AS inventory_releases,
       (SELECT count(*) FROM entries WHERE kind = 'credit') AS credit_releases,
       (SELECT count(*) FROM entries WHERE kind = 'outbox') AS expiry_events,
       (SELECT count(*) FROM entries WHERE kind = 'audit') AS expiry_audits,
       (SELECT count(*) FROM per_order WHERE order_number LIKE 'BAD-%'
            AND (effects <> 0 OR status <> 'RESERVED')) AS changed_bad_orders,
       (SELECT count(*) FROM inventory_reservations r
          JOIN sales_order_lines l ON l.id = r.order_line_id
          JOIN sales_orders o ON o.id = r.order_id
         WHERE CASE WHEN o.status = 'EXPIRED'
             THEN r.status <> 'EXPIRED' OR r.version <> 1 OR l.allocated_quantity <> 0 OR l.version <> 1
             ELSE r.status <> 'ACTIVE' OR r.version <> 0 OR l.allocated_quantity <> 1 OR l.version <> 0 END)
           AS inconsistent_lines
