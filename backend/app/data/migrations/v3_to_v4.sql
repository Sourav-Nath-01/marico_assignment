-- FROZEN migration script: schema version 3 -> 4 (inventory refresh guard).
-- Applied by app/data/migrate.py inside the same single transaction as any earlier
-- step, together with PRAGMA user_version = 4; any failure rolls all of it back.
-- Its statements equal the "schema version 4" section of app/data/schema_orders.sql;
-- tests verify that v3 + this script produces exactly the current schema.
-- Do not edit after release.
-- ---------------------------------------------------------------------------
-- Added in schema version 4: confirmed reservations survive inventory refreshes.
-- A snapshot row can never hold fewer units than confirmed orders have reserved
-- against it, cannot be deleted while it has reservations, and cannot be moved to
-- another key. Every write path is covered: UPDATE (also UPDATE OR REPLACE, which
-- deletes a conflicting row without firing delete triggers, so the NEW key is
-- checked), INSERT (also INSERT OR REPLACE / REPLACE, which replace a row without
-- firing update or delete triggers) and DELETE. Fail closed: the statement (and
-- with it the whole loader transaction) is rejected; nothing is cancelled or
-- released automatically.
-- ---------------------------------------------------------------------------

CREATE TRIGGER IF NOT EXISTS trg_distributor_inventory_insert_covers_reservations
BEFORE INSERT ON distributor_inventory
WHEN NEW.snapshot_available_units < (SELECT COALESCE(SUM(quantity_units), 0) FROM inventory_reservations
                                     WHERE distributor_id = NEW.distributor_id AND sku_id = NEW.sku_id)
BEGIN
    SELECT RAISE(ABORT, 'inventory snapshot cannot drop below the units reserved by confirmed orders');
END;

CREATE TRIGGER IF NOT EXISTS trg_distributor_inventory_update_covers_reservations
BEFORE UPDATE ON distributor_inventory
WHEN NEW.snapshot_available_units < (SELECT COALESCE(SUM(quantity_units), 0) FROM inventory_reservations
                                     WHERE distributor_id = NEW.distributor_id AND sku_id = NEW.sku_id)
  OR ((NEW.distributor_id IS NOT OLD.distributor_id OR NEW.sku_id IS NOT OLD.sku_id)
      AND EXISTS (SELECT 1 FROM inventory_reservations
                  WHERE distributor_id = OLD.distributor_id AND sku_id = OLD.sku_id))
BEGIN
    SELECT RAISE(ABORT, 'inventory snapshot cannot drop below the units reserved by confirmed orders');
END;

CREATE TRIGGER IF NOT EXISTS trg_distributor_inventory_keeps_reserved_rows
BEFORE DELETE ON distributor_inventory
WHEN EXISTS (SELECT 1 FROM inventory_reservations
             WHERE distributor_id = OLD.distributor_id AND sku_id = OLD.sku_id)
BEGIN
    SELECT RAISE(ABORT, 'inventory snapshot rows with confirmed reservations cannot be deleted');
END;
