-- Synthetic SKU with stock for far more orders than a drill sends, plus synthetic customers.
-- psql variables: material, location, sku, prefix (12-hex-digit-short uuid prefix), customers.
INSERT INTO materials (id, organization_id, sku, name, base_unit)
VALUES (:'material', '11111111-1111-1111-1111-111111111111', :'sku', 'Synthetic HA drill SKU', 'PIECE');
INSERT INTO price_rules (id, organization_id, source, material_id, unit_price, discount_rate, rule_version, valid_from)
VALUES (gen_random_uuid(), '11111111-1111-1111-1111-111111111111', 'STANDARD', :'material', 10.0000, 0, 1,
        TIMESTAMPTZ '2026-01-01T00:00:00Z');
INSERT INTO inventory_balances (id, organization_id, warehouse_id, material_id, location_id, on_hand)
VALUES (gen_random_uuid(), '11111111-1111-1111-1111-111111111111', '22222222-2222-2222-2222-222222222222',
        :'material', :'location', 10000000);
INSERT INTO customers (id, organization_id, code, name, region_code)
SELECT (:'prefix' || lpad(n::text, 12, '0'))::uuid, '11111111-1111-1111-1111-111111111111',
       :'sku' || '-C' || n, 'Synthetic HA drill customer ' || n, 'WEST'
  FROM generate_series(0, :customers - 1) n;
INSERT INTO credit_accounts (id, organization_id, customer_id, credit_limit)
SELECT gen_random_uuid(), '11111111-1111-1111-1111-111111111111', c.id, 100000000.00
  FROM customers c WHERE c.code LIKE :'sku' || '-C%';
-- Customer codes are unique per organization: codes carry the run's SKU, and no ON CONFLICT clause,
-- so a reused run id fails loudly instead of silently seeding nothing.
