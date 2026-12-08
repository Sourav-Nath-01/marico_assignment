-- Marico GT telecalling agent - order-management tables (added in schema version 3)
-- and the inventory refresh guard (added in schema version 4, at the end).
--
-- Current schema (v4) = schema.sql (reference data, unchanged since v2) + this file.
-- Older databases are upgraded IN PLACE by `python -m app.data.migrate`, which
-- applies the frozen migrations/v2_to_v3.sql and migrations/v3_to_v4.sql (the
-- same statements as this file) in one transaction. Never by a rebuild: these
-- rows are operational records, not workbook data, and cannot be recreated from
-- the workbook.
--
-- * The loader never writes these tables; the controlled rebuild refuses to run
--   while any of them holds a row.
-- * Money is whole Indian rupees (INTEGER) at the distributor billing price. No
--   discounts, taxes, schemes or delivery charges exist in the data.
-- * Timestamps are UTC 'YYYY-MM-DDTHH:MM:SS.mmmZ' TEXT; the CHECKs accept only
--   that exact form, so text order is time order.
-- * An order's distributor is the retailer's mapped distributor
--   (retailers.distributor_id), copied by the order service at creation and
--   re-verified at confirmation. It is never taken from the caller.
-- * distributor_inventory is never modified. Confirmed orders hold stock in
--   inventory_reservations; available-to-reserve = snapshot units minus the
--   reserved units. Reservations are never released automatically: in this
--   phase they cannot be updated or deleted at all (triggers below).

CREATE TABLE IF NOT EXISTS orders (
    order_id        TEXT    PRIMARY KEY CHECK (order_id GLOB 'ORD-?*'),
    retailer_id     TEXT    NOT NULL REFERENCES retailers (retailer_id),
    distributor_id  TEXT    NOT NULL REFERENCES distributors (distributor_id),
    status          TEXT    NOT NULL CHECK (status IN
        ('DRAFT', 'AWAITING_CONFIRMATION', 'CONFIRMED', 'CANCELLED', 'EXPIRED', 'NEEDS_REVIEW')),
    cart_version    INTEGER NOT NULL CHECK (cart_version >= 0),  -- +1 on every change of the lines
    total_value_inr INTEGER NOT NULL CHECK (total_value_inr >= 0),
    created_at      TEXT    NOT NULL CHECK (strftime('%Y-%m-%dT%H:%M:%fZ', created_at) IS created_at),
    updated_at      TEXT    NOT NULL
        CHECK (strftime('%Y-%m-%dT%H:%M:%fZ', updated_at) IS updated_at AND updated_at >= created_at),
    confirmed_at    TEXT    CHECK (confirmed_at IS NULL OR strftime('%Y-%m-%dT%H:%M:%fZ', confirmed_at) IS confirmed_at),
    closed_at       TEXT    CHECK (closed_at IS NULL OR strftime('%Y-%m-%dT%H:%M:%fZ', closed_at) IS closed_at),
    status_reason   TEXT,
    CHECK ((status = 'CONFIRMED') = (confirmed_at IS NOT NULL)),
    CHECK ((status IN ('CANCELLED', 'EXPIRED', 'NEEDS_REVIEW')) = (closed_at IS NOT NULL)),
    CHECK (status != 'CONFIRMED' OR total_value_inr > 0)
) STRICT;

CREATE INDEX IF NOT EXISTS idx_orders_retailer ON orders (retailer_id);
CREATE INDEX IF NOT EXISTS idx_orders_open ON orders (updated_at)
    WHERE status IN ('DRAFT', 'AWAITING_CONFIRMATION');

-- One line per SKU per order (primary key). Quantities are sellable units of the
-- SKU's Selling_Unit; the price is the distributor billing price, never MRP.
CREATE TABLE IF NOT EXISTS order_lines (
    order_id               TEXT    NOT NULL REFERENCES orders (order_id),
    sku_id                 TEXT    NOT NULL REFERENCES products (sku_id),
    quantity_units         INTEGER NOT NULL CHECK (quantity_units > 0),
    unit_billing_price_inr INTEGER NOT NULL CHECK (unit_billing_price_inr > 0),
    line_total_inr         INTEGER NOT NULL CHECK (line_total_inr = quantity_units * unit_billing_price_inr),
    created_at             TEXT    NOT NULL CHECK (strftime('%Y-%m-%dT%H:%M:%fZ', created_at) IS created_at),
    updated_at             TEXT    NOT NULL
        CHECK (strftime('%Y-%m-%dT%H:%M:%fZ', updated_at) IS updated_at AND updated_at >= created_at),
    PRIMARY KEY (order_id, sku_id)
) STRICT;

CREATE INDEX IF NOT EXISTS idx_order_lines_sku ON order_lines (sku_id);

-- A read-back the retailer is asked to confirm. Only the SHA-256 of the token is
-- stored. At most one ACTIVE challenge per order; it is bound to the order, the
-- retailer and the cart version, and expires.
CREATE TABLE IF NOT EXISTS confirmation_challenges (
    challenge_id   TEXT    PRIMARY KEY CHECK (challenge_id GLOB 'CHL-?*'),
    order_id       TEXT    NOT NULL REFERENCES orders (order_id),
    retailer_id    TEXT    NOT NULL REFERENCES retailers (retailer_id),
    cart_version   INTEGER NOT NULL CHECK (cart_version >= 1),
    token_sha256   TEXT    NOT NULL UNIQUE
        CHECK (length(token_sha256) = 64 AND token_sha256 NOT GLOB '*[^0-9a-f]*'),
    summary_sha256 TEXT    NOT NULL
        CHECK (length(summary_sha256) = 64 AND summary_sha256 NOT GLOB '*[^0-9a-f]*'),
    summary_json   TEXT    NOT NULL CHECK (json_valid(summary_json)),
    status         TEXT    NOT NULL CHECK (status IN ('ACTIVE', 'CONSUMED', 'DECLINED', 'INVALIDATED', 'EXPIRED')),
    created_at     TEXT    NOT NULL CHECK (strftime('%Y-%m-%dT%H:%M:%fZ', created_at) IS created_at),
    expires_at     TEXT    NOT NULL
        CHECK (strftime('%Y-%m-%dT%H:%M:%fZ', expires_at) IS expires_at AND expires_at > created_at),
    closed_at      TEXT    CHECK (closed_at IS NULL OR strftime('%Y-%m-%dT%H:%M:%fZ', closed_at) IS closed_at),
    closed_reason  TEXT,
    CHECK ((status = 'ACTIVE') = (closed_at IS NULL))
) STRICT;

CREATE UNIQUE INDEX IF NOT EXISTS idx_challenges_one_active_per_order
    ON confirmation_challenges (order_id) WHERE status = 'ACTIVE';

-- Stock held by confirmed orders against the synthetic snapshot. One row per
-- confirmed order line; the snapshot itself is never changed.
CREATE TABLE IF NOT EXISTS inventory_reservations (
    reservation_id TEXT    PRIMARY KEY CHECK (reservation_id GLOB 'RSV-?*'),
    order_id       TEXT    NOT NULL,
    sku_id         TEXT    NOT NULL,
    distributor_id TEXT    NOT NULL,
    quantity_units INTEGER NOT NULL CHECK (quantity_units > 0),
    snapshot_date  TEXT    NOT NULL CHECK (date(snapshot_date) IS snapshot_date),
    created_at     TEXT    NOT NULL CHECK (strftime('%Y-%m-%dT%H:%M:%fZ', created_at) IS created_at),
    UNIQUE (order_id, sku_id),
    FOREIGN KEY (order_id, sku_id) REFERENCES order_lines (order_id, sku_id),
    FOREIGN KEY (distributor_id, sku_id) REFERENCES distributor_inventory (distributor_id, sku_id)
) STRICT;

CREATE INDEX IF NOT EXISTS idx_reservations_stock ON inventory_reservations (distributor_id, sku_id);

-- One row per confirmation submission whose outcome was recorded (the token was
-- verified). A retry with the same key and the same request replays the stored
-- response; the same key with a different request is a conflict.
CREATE TABLE IF NOT EXISTS confirmation_idempotency (
    idempotency_key TEXT    PRIMARY KEY CHECK (length(idempotency_key) BETWEEN 8 AND 128),
    order_id        TEXT    NOT NULL REFERENCES orders (order_id),
    request_sha256  TEXT    NOT NULL
        CHECK (length(request_sha256) = 64 AND request_sha256 NOT GLOB '*[^0-9a-f]*'),
    result_code     TEXT    NOT NULL CHECK (length(result_code) > 0),
    response_json   TEXT    NOT NULL CHECK (json_valid(response_json)),
    created_at      TEXT    NOT NULL CHECK (strftime('%Y-%m-%dT%H:%M:%fZ', created_at) IS created_at)
) STRICT;

CREATE INDEX IF NOT EXISTS idx_confirmation_idempotency_order ON confirmation_idempotency (order_id);

-- Transactional outbox: written in the same transaction that confirms the order,
-- delivered later (at least once) by the OMS consumer. Integration status lives
-- here, separate from the order status.
CREATE TABLE IF NOT EXISTS oms_outbox (
    event_id           TEXT    PRIMARY KEY CHECK (event_id GLOB 'EVT-?*'),
    order_id           TEXT    NOT NULL REFERENCES orders (order_id),
    event_type         TEXT    NOT NULL CHECK (event_type IN ('ORDER_CONFIRMED')),
    payload_json       TEXT    NOT NULL CHECK (json_valid(payload_json)),
    payload_sha256     TEXT    NOT NULL
        CHECK (length(payload_sha256) = 64 AND payload_sha256 NOT GLOB '*[^0-9a-f]*'),
    status             TEXT    NOT NULL CHECK (status IN ('PENDING', 'FAILED', 'ACKNOWLEDGED')),
    attempts           INTEGER NOT NULL CHECK (attempts >= 0),
    last_error         TEXT,
    last_attempt_at    TEXT    CHECK (last_attempt_at IS NULL
        OR strftime('%Y-%m-%dT%H:%M:%fZ', last_attempt_at) IS last_attempt_at),
    external_reference TEXT,   -- acknowledgement reference returned by the (mock) OMS
    acknowledged_at    TEXT    CHECK (acknowledged_at IS NULL
        OR strftime('%Y-%m-%dT%H:%M:%fZ', acknowledged_at) IS acknowledged_at),
    created_at         TEXT    NOT NULL CHECK (strftime('%Y-%m-%dT%H:%M:%fZ', created_at) IS created_at),
    UNIQUE (order_id, event_type),
    CHECK ((status = 'ACKNOWLEDGED') = (acknowledged_at IS NOT NULL AND external_reference IS NOT NULL)),
    CHECK (status != 'FAILED' OR (attempts > 0 AND last_error IS NOT NULL)),
    CHECK ((status = 'PENDING') = (attempts = 0))
) STRICT;

CREATE INDEX IF NOT EXISTS idx_oms_outbox_undelivered ON oms_outbox (created_at) WHERE status != 'ACKNOWLEDGED';

-- Append-only audit trail of every order transition and cart change.
CREATE TABLE IF NOT EXISTS order_events (
    event_seq    INTEGER PRIMARY KEY,
    order_id     TEXT    NOT NULL REFERENCES orders (order_id),
    event_type   TEXT    NOT NULL CHECK (event_type IN (
        'ORDER_CREATED', 'LINE_ADDED', 'LINE_UPDATED', 'LINE_REMOVED', 'PRICES_REFRESHED',
        'READBACK_PREPARED', 'CONFIRMATION_INVALIDATED', 'CONFIRMATION_EXPIRED', 'CONFIRMATION_UNCLEAR',
        'DECLINED', 'STOCK_CHANGED', 'PRICE_CHANGED', 'CONFIRMED', 'CANCELLED', 'EXPIRED',
        'SENT_TO_REVIEW', 'CANCELLATION_REVIEW_REQUESTED')),
    from_status  TEXT,
    to_status    TEXT    NOT NULL,
    cart_version INTEGER NOT NULL CHECK (cart_version >= 0),
    detail_json  TEXT    NOT NULL CHECK (json_valid(detail_json)),
    created_at   TEXT    NOT NULL CHECK (strftime('%Y-%m-%dT%H:%M:%fZ', created_at) IS created_at)
) STRICT;

CREATE INDEX IF NOT EXISTS idx_order_events_order ON order_events (order_id, event_seq);

-- ---------------------------------------------------------------------------
-- Integrity triggers: the guarantees below hold even if application code is wrong.
-- ---------------------------------------------------------------------------

-- Orders are never deleted; confirmed, cancelled, expired and review orders never change.
CREATE TRIGGER IF NOT EXISTS trg_orders_never_deleted
BEFORE DELETE ON orders
BEGIN
    SELECT RAISE(ABORT, 'orders are never deleted');
END;

CREATE TRIGGER IF NOT EXISTS trg_orders_closed_are_immutable
BEFORE UPDATE ON orders
WHEN OLD.status IN ('CONFIRMED', 'CANCELLED', 'EXPIRED', 'NEEDS_REVIEW')
BEGIN
    SELECT RAISE(ABORT, 'order is closed: confirmed, cancelled, expired and review orders cannot be modified');
END;

-- Lines change only while the order is open (DRAFT or AWAITING_CONFIRMATION).
CREATE TRIGGER IF NOT EXISTS trg_order_lines_insert_open_only
BEFORE INSERT ON order_lines
WHEN (SELECT status FROM orders WHERE order_id = NEW.order_id) IS NOT 'DRAFT'
 AND (SELECT status FROM orders WHERE order_id = NEW.order_id) IS NOT 'AWAITING_CONFIRMATION'
BEGIN
    SELECT RAISE(ABORT, 'order lines can only change while the order is open');
END;

CREATE TRIGGER IF NOT EXISTS trg_order_lines_update_open_only
BEFORE UPDATE ON order_lines
WHEN (SELECT status FROM orders WHERE order_id = OLD.order_id) NOT IN ('DRAFT', 'AWAITING_CONFIRMATION')
  OR NEW.order_id IS NOT OLD.order_id OR NEW.sku_id IS NOT OLD.sku_id
BEGIN
    SELECT RAISE(ABORT, 'order lines can only change while the order is open');
END;

CREATE TRIGGER IF NOT EXISTS trg_order_lines_delete_open_only
BEFORE DELETE ON order_lines
WHEN (SELECT status FROM orders WHERE order_id = OLD.order_id) NOT IN ('DRAFT', 'AWAITING_CONFIRMATION')
BEGIN
    SELECT RAISE(ABORT, 'order lines can only change while the order is open');
END;

-- A reservation must match its order line and distributor, and the reserved
-- total of a distributor-SKU can never exceed the snapshot units.
CREATE TRIGGER IF NOT EXISTS trg_inventory_reservations_checked
BEFORE INSERT ON inventory_reservations
BEGIN
    SELECT RAISE(ABORT, 'reservation distributor is not the order distributor')
    WHERE NEW.distributor_id IS NOT (SELECT distributor_id FROM orders WHERE order_id = NEW.order_id);
    SELECT RAISE(ABORT, 'reservation quantity differs from the order line')
    WHERE NEW.quantity_units IS NOT
          (SELECT quantity_units FROM order_lines WHERE order_id = NEW.order_id AND sku_id = NEW.sku_id);
    SELECT RAISE(ABORT, 'reservation exceeds the snapshot stock available to reserve')
    WHERE NEW.quantity_units + (SELECT COALESCE(SUM(quantity_units), 0) FROM inventory_reservations
                                WHERE distributor_id = NEW.distributor_id AND sku_id = NEW.sku_id)
          > (SELECT snapshot_available_units FROM distributor_inventory
             WHERE distributor_id = NEW.distributor_id AND sku_id = NEW.sku_id);
END;

-- No automatic release: changing or removing a reservation needs an authorised
-- review workflow, which does not exist in this phase.
CREATE TRIGGER IF NOT EXISTS trg_inventory_reservations_never_updated
BEFORE UPDATE ON inventory_reservations
BEGIN
    SELECT RAISE(ABORT, 'reservations cannot be changed or released without an authorised review workflow');
END;

CREATE TRIGGER IF NOT EXISTS trg_inventory_reservations_never_deleted
BEFORE DELETE ON inventory_reservations
BEGIN
    SELECT RAISE(ABORT, 'reservations cannot be changed or released without an authorised review workflow');
END;

-- Only a confirmed order can be sent to the OMS.
CREATE TRIGGER IF NOT EXISTS trg_oms_outbox_confirmed_orders_only
BEFORE INSERT ON oms_outbox
WHEN (SELECT status FROM orders WHERE order_id = NEW.order_id) IS NOT 'CONFIRMED'
BEGIN
    SELECT RAISE(ABORT, 'only a confirmed order can be queued for the OMS');
END;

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
