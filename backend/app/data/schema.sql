-- Marico GT telecalling agent - reference data schema.
--
-- Current schema (version 4) = this file + schema_orders.sql (order management).
-- The statements in this file are unchanged since version 2; app/data/migrations/
-- holds the frozen v2 schema and the v2 -> v3 and v3 -> v4 migration scripts.
--
-- v2 (2026-12-08): stock status must match the 0 / 1-15 / >=16 unit bands exactly;
-- calling windows must be valid 24-hour HH:MM times. SQLite cannot alter CHECK
-- constraints in place, so a v1 database is upgraded by a controlled rebuild
-- (python -m app.data.loader --rebuild), never by CREATE TABLE IF NOT EXISTS.
-- v3 (2026-12-08): order tables added by a non-destructive in-place migration
-- (python -m app.data.migrate); a rebuild would lose orders and is refused once
-- any order data exists.
-- v4 (2026-12-08): triggers stop an inventory refresh from lowering a snapshot
-- below the units reserved by confirmed orders (fail closed).
--
-- * Source: Marico_Synthetic_Data.xlsx, loaded by app/data/loader.py.
-- * Every table is STRICT, so SQLite enforces declared column types.
-- * Foreign keys are enforced per connection (repository.connect() sets
--   PRAGMA foreign_keys = ON).
-- * Dates are ISO-8601 TEXT ('YYYY-MM-DD'); times are 'HH:MM' TEXT; money is
--   whole Indian rupees (INTEGER) because every source price is a whole rupee.
-- * Order, cart, reservation and confirmation tables reference the keys declared
--   here; they are defined in schema_orders.sql.

CREATE TABLE IF NOT EXISTS dataset_metadata (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
) STRICT;

-- No distributor master exists in the workbook. This table is derived from the
-- distributor IDs used in Retailer_Master and Distributor_Inventory so that both
-- (and future orders) can reference distributors through a foreign key.
CREATE TABLE IF NOT EXISTS distributors (
    distributor_id TEXT PRIMARY KEY CHECK (length(distributor_id) > 0)
) STRICT;

CREATE TABLE IF NOT EXISTS products (
    sku_id                        TEXT    PRIMARY KEY CHECK (length(sku_id) > 0),
    brand                         TEXT    NOT NULL CHECK (length(brand) > 0),
    product_name                  TEXT    NOT NULL CHECK (length(product_name) > 0),
    pack_size                     TEXT    NOT NULL CHECK (length(pack_size) > 0),
    pack_quantity                 INTEGER NOT NULL CHECK (pack_quantity > 0),
    pack_unit                     TEXT    NOT NULL CHECK (pack_unit IN ('ml', 'g')),
    category                      TEXT    NOT NULL CHECK (length(category) > 0),
    mrp_inr                       INTEGER NOT NULL CHECK (mrp_inr > 0),
    distributor_billing_price_inr INTEGER NOT NULL
        CHECK (distributor_billing_price_inr > 0 AND distributor_billing_price_inr <= mrp_inr),
    selling_unit                  TEXT    NOT NULL CHECK (length(selling_unit) > 0),
    moq_units                     INTEGER NOT NULL CHECK (moq_units >= 1),
    UNIQUE (product_name, pack_quantity, pack_unit)
) STRICT;

CREATE TABLE IF NOT EXISTS retailers (
    retailer_id                 TEXT    PRIMARY KEY CHECK (length(retailer_id) > 0),
    retailer_name               TEXT    NOT NULL CHECK (length(retailer_name) > 0),  -- NOT unique
    city                        TEXT    NOT NULL CHECK (length(city) > 0),
    state                       TEXT    NOT NULL CHECK (length(state) > 0),
    preferred_language          TEXT    NOT NULL CHECK (length(preferred_language) > 0),
    outlet_type                 TEXT    NOT NULL CHECK (length(outlet_type) > 0),
    retailer_segment            TEXT    NOT NULL CHECK (length(retailer_segment) > 0),
    distributor_id              TEXT    NOT NULL REFERENCES distributors (distributor_id),
    synthetic_contact_id        TEXT    NOT NULL UNIQUE CHECK (length(synthetic_contact_id) > 0),
    estimated_monthly_sales_inr INTEGER NOT NULL CHECK (estimated_monthly_sales_inr >= 0)
) STRICT;

CREATE INDEX IF NOT EXISTS idx_retailers_distributor ON retailers (distributor_id);

CREATE TABLE IF NOT EXISTS retailer_preferences (
    retailer_id             TEXT    PRIMARY KEY REFERENCES retailers (retailer_id),
    -- Valid 24-hour 'HH:MM': hours 00-23, minutes 00-59.
    calling_window_start    TEXT    NOT NULL
        CHECK (calling_window_start GLOB '[01][0-9]:[0-5][0-9]' OR calling_window_start GLOB '2[0-3]:[0-5][0-9]'),
    calling_window_end      TEXT    NOT NULL
        CHECK (calling_window_end GLOB '[01][0-9]:[0-5][0-9]' OR calling_window_end GLOB '2[0-3]:[0-5][0-9]'),
    preferred_language      TEXT    NOT NULL CHECK (length(preferred_language) > 0),
    preferred_brands        TEXT    NOT NULL
        CHECK (json_valid(preferred_brands) AND json_type(preferred_brands) = 'array'
               AND json_array_length(preferred_brands) > 0),
    purchase_frequency_days INTEGER NOT NULL CHECK (purchase_frequency_days > 0),
    typical_order_value_inr INTEGER NOT NULL CHECK (typical_order_value_inr >= 0),
    cross_sell_tag          TEXT    NOT NULL CHECK (length(cross_sell_tag) > 0),  -- unverified hint
    do_not_call             INTEGER NOT NULL CHECK (do_not_call IN (0, 1)),
    CHECK (calling_window_start < calling_window_end)
) STRICT;

-- One row per retailer-SKU purchase SUMMARY. history_record_id is the source
-- Transaction_ID column; it does not identify an order or a transaction.
CREATE TABLE IF NOT EXISTS purchase_history (
    history_record_id                 TEXT    PRIMARY KEY CHECK (length(history_record_id) > 0),
    retailer_id                       TEXT    NOT NULL REFERENCES retailers (retailer_id),
    sku_id                            TEXT    NOT NULL REFERENCES products (sku_id),
    last_order_date                   TEXT    NOT NULL CHECK (date(last_order_date) IS last_order_date),
    last_order_quantity_units         INTEGER NOT NULL CHECK (last_order_quantity_units > 0),
    previous_order_quantity_units     INTEGER NOT NULL CHECK (previous_order_quantity_units >= 0),
    average_monthly_quantity_units    INTEGER NOT NULL CHECK (average_monthly_quantity_units >= 0),
    days_since_last_order_at_snapshot INTEGER NOT NULL CHECK (days_since_last_order_at_snapshot >= 0),
    UNIQUE (retailer_id, sku_id)
) STRICT;

CREATE INDEX IF NOT EXISTS idx_purchase_history_sku ON purchase_history (sku_id);

-- Distributor stock SNAPSHOT (not real-time). Composite key = one row per
-- distributor-SKU; future reservations reference this key.
CREATE TABLE IF NOT EXISTS distributor_inventory (
    distributor_id           TEXT    NOT NULL REFERENCES distributors (distributor_id),
    sku_id                   TEXT    NOT NULL REFERENCES products (sku_id),
    snapshot_available_units INTEGER NOT NULL CHECK (snapshot_available_units >= 0),
    stock_status             TEXT    NOT NULL
        CHECK (stock_status IN ('Available', 'Low stock', 'Out of stock')),
    snapshot_date            TEXT    NOT NULL CHECK (date(snapshot_date) IS snapshot_date),
    PRIMARY KEY (distributor_id, sku_id),
    -- Same bands as app.domain.models.stock_status_for_units (LOW_STOCK_MAX_UNITS = 15).
    CHECK (
           (stock_status = 'Out of stock' AND snapshot_available_units = 0)
        OR (stock_status = 'Low stock'    AND snapshot_available_units BETWEEN 1 AND 15)
        OR (stock_status = 'Available'    AND snapshot_available_units >= 16)
    )
) STRICT;

CREATE INDEX IF NOT EXISTS idx_distributor_inventory_sku ON distributor_inventory (sku_id);

CREATE TABLE IF NOT EXISTS call_scenarios (
    scenario_id                 TEXT PRIMARY KEY CHECK (length(scenario_id) > 0),
    scenario_name               TEXT NOT NULL UNIQUE CHECK (length(scenario_name) > 0),
    retailer_statement_or_setup TEXT NOT NULL CHECK (length(retailer_statement_or_setup) > 0),
    expected_agent_behaviour    TEXT NOT NULL CHECK (length(expected_agent_behaviour) > 0),
    pass_criteria               TEXT NOT NULL CHECK (length(pass_criteria) > 0)
) STRICT;
