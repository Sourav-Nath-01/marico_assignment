-- Marico GT telecalling agent - call records (added in schema version 5).
--
-- Current schema (v5) = schema.sql (reference data) + schema_orders.sql (orders,
-- v3/v4) + this file. A v4 database is upgraded IN PLACE by
-- `python -m app.data.migrate`, which applies the frozen migrations/v4_to_v5.sql
-- (the same statements as this file). Existing orders and reservations are not
-- touched.
--
-- These are operational records written by the AI agent (app.agent). They are not
-- workbook data: the loader never writes them, a workbook reload cannot erase
-- them, and the controlled rebuild refuses to run while any holds a row.
--
-- * No conversation transcript is stored: only call outcomes and the structured
--   facts below (short summaries the agent wrote, capped at 500 characters).
-- * A do-not-call request is a permanent suppression. It takes precedence over
--   the workbook (whose Do_Not_Call flag may say "No"), over callbacks and over
--   replenishment: triggers stop new calls, callbacks and orders for the retailer.
--   Lifting a suppression needs an authorised process, which does not exist yet.
-- * Timestamps are UTC 'YYYY-MM-DDTHH:MM:SS.mmmZ' TEXT, as in schema_orders.sql.

-- One row per call attempt, including an attempt blocked before any conversation.
-- The counters support cost and latency monitoring; no prompt or reply text is kept.
CREATE TABLE IF NOT EXISTS call_sessions (
    call_id            TEXT    PRIMARY KEY CHECK (call_id GLOB 'CALL-?*'),
    retailer_id        TEXT    NOT NULL REFERENCES retailers (retailer_id),
    channel            TEXT    NOT NULL CHECK (channel IN ('TEXT_SIMULATION', 'VOICE')),
    status             TEXT    NOT NULL CHECK (status IN ('BLOCKED', 'IN_PROGRESS', 'ENDED')),
    blocked_reason     TEXT    CHECK (blocked_reason IS NULL OR blocked_reason IN ('DO_NOT_CALL')),
    final_state        TEXT,
    outcome            TEXT    CHECK (outcome IS NULL OR outcome IN (
        'BLOCKED_DO_NOT_CALL', 'DO_NOT_CALL_REQUESTED', 'WRONG_PARTY', 'RETAILER_UNAVAILABLE',
        'PERMISSION_DECLINED', 'ESCALATED', 'ORDER_CONFIRMED', 'CALLBACK_REQUESTED', 'NO_ORDER',
        'ENDED_WITHOUT_CLOSING')),
    identity_status    TEXT    NOT NULL CHECK (identity_status IN (
        'NOT_ATTEMPTED', 'PENDING', 'CONFIRMED_RETAILER', 'AUTHORISED_REPRESENTATIVE', 'WRONG_PARTY',
        'RETAILER_UNAVAILABLE')),
    consent_status     TEXT    NOT NULL CHECK (consent_status IN ('NOT_ASKED', 'GRANTED', 'DECLINED')),
    starting_language  TEXT,
    final_language     TEXT,
    order_ids_json     TEXT    NOT NULL DEFAULT '[]' CHECK (json_valid(order_ids_json)),
    llm_provider       TEXT    NOT NULL,
    llm_model          TEXT,
    llm_requests       INTEGER NOT NULL DEFAULT 0 CHECK (llm_requests >= 0),
    input_tokens       INTEGER NOT NULL DEFAULT 0 CHECK (input_tokens >= 0),
    output_tokens      INTEGER NOT NULL DEFAULT 0 CHECK (output_tokens >= 0),
    cache_read_tokens  INTEGER NOT NULL DEFAULT 0 CHECK (cache_read_tokens >= 0),
    cache_write_tokens INTEGER NOT NULL DEFAULT 0 CHECK (cache_write_tokens >= 0),
    tool_calls         INTEGER NOT NULL DEFAULT 0 CHECK (tool_calls >= 0),
    tool_errors        INTEGER NOT NULL DEFAULT 0 CHECK (tool_errors >= 0),
    started_at         TEXT    NOT NULL CHECK (strftime('%Y-%m-%dT%H:%M:%fZ', started_at) IS started_at),
    ended_at           TEXT    CHECK (ended_at IS NULL OR strftime('%Y-%m-%dT%H:%M:%fZ', ended_at) IS ended_at),
    CHECK ((status = 'BLOCKED') = (blocked_reason IS NOT NULL)),
    CHECK ((status = 'IN_PROGRESS') = (ended_at IS NULL)),
    CHECK ((status = 'IN_PROGRESS') = (outcome IS NULL)),
    CHECK (status != 'BLOCKED' OR (outcome = 'BLOCKED_DO_NOT_CALL' AND identity_status = 'NOT_ATTEMPTED'))
) STRICT;

CREATE INDEX IF NOT EXISTS idx_call_sessions_retailer ON call_sessions (retailer_id, started_at);

-- Do-not-call suppressions requested by the retailer. At most one per retailer;
-- never updated or deleted.
CREATE TABLE IF NOT EXISTS contact_suppressions (
    suppression_id       TEXT    PRIMARY KEY CHECK (suppression_id GLOB 'DNC-?*'),
    retailer_id          TEXT    NOT NULL UNIQUE REFERENCES retailers (retailer_id),
    source               TEXT    NOT NULL CHECK (source IN ('RETAILER_REQUEST_ON_CALL')),
    call_id              TEXT    REFERENCES call_sessions (call_id),
    corroborated_by_rule INTEGER NOT NULL CHECK (corroborated_by_rule IN (0, 1)),
    created_at           TEXT    NOT NULL CHECK (strftime('%Y-%m-%dT%H:%M:%fZ', created_at) IS created_at)
) STRICT;

-- Complaints the retailer raised on a call (unverified retailer statements).
CREATE TABLE IF NOT EXISTS complaints (
    complaint_id       TEXT    PRIMARY KEY CHECK (complaint_id GLOB 'CMP-?*'),
    retailer_id        TEXT    NOT NULL REFERENCES retailers (retailer_id),
    call_id            TEXT    NOT NULL REFERENCES call_sessions (call_id),
    category           TEXT    NOT NULL CHECK (category IN (
        'WRONG_QUANTITY', 'WRONG_PRODUCT', 'DAMAGED_PRODUCT', 'DELIVERY_DELAY', 'PRICING_OR_BILLING',
        'SERVICE', 'OTHER')),
    summary            TEXT    NOT NULL CHECK (length(summary) BETWEEN 1 AND 500),
    retailer_reference TEXT    CHECK (retailer_reference IS NULL OR length(retailer_reference) BETWEEN 1 AND 100),
    status             TEXT    NOT NULL CHECK (status IN ('OPEN')),
    created_at         TEXT    NOT NULL CHECK (strftime('%Y-%m-%dT%H:%M:%fZ', created_at) IS created_at)
) STRICT;

CREATE INDEX IF NOT EXISTS idx_complaints_retailer ON complaints (retailer_id);

-- Hand-offs to a human sales representative. A complaint always has one.
CREATE TABLE IF NOT EXISTS escalations (
    escalation_id TEXT    PRIMARY KEY CHECK (escalation_id GLOB 'ESC-?*'),
    retailer_id   TEXT    NOT NULL REFERENCES retailers (retailer_id),
    call_id       TEXT    NOT NULL REFERENCES call_sessions (call_id),
    reason        TEXT    NOT NULL CHECK (reason IN (
        'HUMAN_REQUESTED', 'COMPLAINT', 'COMMERCIAL_REQUEST', 'AGENT_CANNOT_HELP', 'AGENT_SERVICE_FAILURE')),
    complaint_id  TEXT    UNIQUE REFERENCES complaints (complaint_id),
    summary       TEXT    NOT NULL CHECK (length(summary) BETWEEN 1 AND 500),
    priority      TEXT    NOT NULL CHECK (priority IN ('NORMAL', 'HIGH')),
    status        TEXT    NOT NULL CHECK (status IN ('OPEN')),
    created_at    TEXT    NOT NULL CHECK (strftime('%Y-%m-%dT%H:%M:%fZ', created_at) IS created_at),
    CHECK ((reason = 'COMPLAINT') = (complaint_id IS NOT NULL))
) STRICT;

CREATE INDEX IF NOT EXISTS idx_escalations_retailer ON escalations (retailer_id);

-- Callback requests for a human to schedule. Nothing schedules them automatically:
-- PENDING_HUMAN_SCHEDULING is the only open status. The retailer's own words are
-- kept with the system's interpretation (which may be absent).
CREATE TABLE IF NOT EXISTS callback_requests (
    callback_id                TEXT PRIMARY KEY CHECK (callback_id GLOB 'CBK-?*'),
    retailer_id                TEXT NOT NULL REFERENCES retailers (retailer_id),
    call_id                    TEXT NOT NULL REFERENCES call_sessions (call_id),
    reason                     TEXT NOT NULL CHECK (reason IN (
        'RETAILER_BUSY', 'RETAILER_UNAVAILABLE', 'HUMAN_REQUESTED', 'OTHER')),
    requested_time_text        TEXT NOT NULL CHECK (length(requested_time_text) BETWEEN 1 AND 200),
    interpretation_status      TEXT NOT NULL CHECK (interpretation_status IN ('INTERPRETED', 'NOT_INTERPRETED')),
    interpreted_day            TEXT CHECK (interpreted_day IS NULL OR interpreted_day IN ('SAME_DAY', 'NEXT_DAY')),
    interpreted_earliest_local TEXT CHECK (interpreted_earliest_local IS NULL
        OR strftime('%H:%M', interpreted_earliest_local) IS interpreted_earliest_local),
    interpreted_latest_local   TEXT CHECK (interpreted_latest_local IS NULL
        OR strftime('%H:%M', interpreted_latest_local) IS interpreted_latest_local),
    interpretation_note        TEXT NOT NULL CHECK (length(interpretation_note) > 0),
    escalation_id              TEXT REFERENCES escalations (escalation_id),
    status                     TEXT NOT NULL CHECK (status IN ('PENDING_HUMAN_SCHEDULING', 'CANCELLED_DO_NOT_CALL')),
    created_at                 TEXT NOT NULL CHECK (strftime('%Y-%m-%dT%H:%M:%fZ', created_at) IS created_at),
    closed_at                  TEXT CHECK (closed_at IS NULL OR strftime('%Y-%m-%dT%H:%M:%fZ', closed_at) IS closed_at),
    CHECK ((status = 'PENDING_HUMAN_SCHEDULING') = (closed_at IS NULL)),
    CHECK ((interpretation_status = 'INTERPRETED')
           = (interpreted_earliest_local IS NOT NULL OR interpreted_latest_local IS NOT NULL
              OR interpreted_day IS NOT NULL)),
    CHECK (interpreted_earliest_local IS NULL OR interpreted_latest_local IS NULL
           OR interpreted_earliest_local < interpreted_latest_local)
) STRICT;

CREATE INDEX IF NOT EXISTS idx_callback_requests_pending ON callback_requests (retailer_id)
    WHERE status = 'PENDING_HUMAN_SCHEDULING';

-- Market information the retailer volunteered (e.g. a competitor promotion).
-- Unverified; never used to change prices or offers.
CREATE TABLE IF NOT EXISTS market_insights (
    insight_id   TEXT PRIMARY KEY CHECK (insight_id GLOB 'INS-?*'),
    retailer_id  TEXT NOT NULL REFERENCES retailers (retailer_id),
    call_id      TEXT NOT NULL REFERENCES call_sessions (call_id),
    insight_type TEXT NOT NULL CHECK (insight_type IN (
        'COMPETITOR_ACTIVITY', 'RETAILER_STOCK_POSITION', 'DEMAND_SIGNAL', 'OTHER')),
    summary      TEXT NOT NULL CHECK (length(summary) BETWEEN 1 AND 500),
    basis        TEXT NOT NULL CHECK (basis IN ('RETAILER_STATEMENT_UNVERIFIED')),
    created_at   TEXT NOT NULL CHECK (strftime('%Y-%m-%dT%H:%M:%fZ', created_at) IS created_at)
) STRICT;

-- ---------------------------------------------------------------------------
-- Integrity triggers
-- ---------------------------------------------------------------------------

-- A conversation can only start for a contactable retailer: workbook Do_Not_Call
-- = No and no suppression. A blocked attempt is recorded as BLOCKED.
CREATE TRIGGER IF NOT EXISTS trg_call_sessions_contactable_only
BEFORE INSERT ON call_sessions
WHEN NEW.status != 'BLOCKED'
 AND (EXISTS (SELECT 1 FROM contact_suppressions WHERE retailer_id = NEW.retailer_id)
      OR (SELECT do_not_call FROM retailer_preferences WHERE retailer_id = NEW.retailer_id) IS NOT 0)
BEGIN
    SELECT RAISE(ABORT, 'retailer must not be called (do-not-call): no conversation may start');
END;

-- Finished call records never change and no call record is deleted.
CREATE TRIGGER IF NOT EXISTS trg_call_sessions_finished_are_immutable
BEFORE UPDATE ON call_sessions
WHEN OLD.status != 'IN_PROGRESS' OR NEW.call_id IS NOT OLD.call_id OR NEW.retailer_id IS NOT OLD.retailer_id
BEGIN
    SELECT RAISE(ABORT, 'finished call records cannot be modified');
END;

CREATE TRIGGER IF NOT EXISTS trg_call_sessions_never_deleted
BEFORE DELETE ON call_sessions
BEGIN
    SELECT RAISE(ABORT, 'call records are never deleted');
END;

-- Suppressions are permanent here.
CREATE TRIGGER IF NOT EXISTS trg_contact_suppressions_never_updated
BEFORE UPDATE ON contact_suppressions
BEGIN
    SELECT RAISE(ABORT, 'do-not-call suppressions cannot be changed without an authorised review process');
END;

CREATE TRIGGER IF NOT EXISTS trg_contact_suppressions_never_deleted
BEFORE DELETE ON contact_suppressions
BEGIN
    SELECT RAISE(ABORT, 'do-not-call suppressions cannot be changed without an authorised review process');
END;

-- Do-not-call takes precedence over pending callbacks (closed in the same statement).
CREATE TRIGGER IF NOT EXISTS trg_contact_suppressions_cancel_callbacks
AFTER INSERT ON contact_suppressions
BEGIN
    UPDATE callback_requests SET status = 'CANCELLED_DO_NOT_CALL', closed_at = NEW.created_at
    WHERE retailer_id = NEW.retailer_id AND status = 'PENDING_HUMAN_SCHEDULING';
END;

-- ... over new callbacks ...
CREATE TRIGGER IF NOT EXISTS trg_callback_requests_not_suppressed
BEFORE INSERT ON callback_requests
WHEN NEW.status != 'PENDING_HUMAN_SCHEDULING'
  OR EXISTS (SELECT 1 FROM contact_suppressions WHERE retailer_id = NEW.retailer_id)
BEGIN
    SELECT RAISE(ABORT, 'a callback can only be requested as pending, for a retailer without a do-not-call suppression');
END;

-- ... and over new or confirmed orders (the Phase 3 order engine is unchanged; this is defence in depth).
CREATE TRIGGER IF NOT EXISTS trg_orders_insert_not_suppressed
BEFORE INSERT ON orders
WHEN EXISTS (SELECT 1 FROM contact_suppressions WHERE retailer_id = NEW.retailer_id)
BEGIN
    SELECT RAISE(ABORT, 'retailer has a do-not-call suppression: no new order may be created');
END;

CREATE TRIGGER IF NOT EXISTS trg_orders_confirm_not_suppressed
BEFORE UPDATE OF status ON orders
WHEN NEW.status = 'CONFIRMED' AND OLD.status != 'CONFIRMED'
 AND EXISTS (SELECT 1 FROM contact_suppressions WHERE retailer_id = NEW.retailer_id)
BEGIN
    SELECT RAISE(ABORT, 'retailer has a do-not-call suppression: the order cannot be confirmed');
END;

-- A callback request changes only once, from pending to cancelled by do-not-call.
CREATE TRIGGER IF NOT EXISTS trg_callback_requests_only_cancelled
BEFORE UPDATE ON callback_requests
WHEN OLD.status != 'PENDING_HUMAN_SCHEDULING' OR NEW.status != 'CANCELLED_DO_NOT_CALL'
  OR NEW.callback_id IS NOT OLD.callback_id OR NEW.retailer_id IS NOT OLD.retailer_id
  OR NEW.call_id IS NOT OLD.call_id OR NEW.reason IS NOT OLD.reason
  OR NEW.requested_time_text IS NOT OLD.requested_time_text
  OR NEW.interpretation_status IS NOT OLD.interpretation_status
  OR NEW.interpreted_day IS NOT OLD.interpreted_day
  OR NEW.interpreted_earliest_local IS NOT OLD.interpreted_earliest_local
  OR NEW.interpreted_latest_local IS NOT OLD.interpreted_latest_local
  OR NEW.interpretation_note IS NOT OLD.interpretation_note
  OR NEW.escalation_id IS NOT OLD.escalation_id OR NEW.created_at IS NOT OLD.created_at
BEGIN
    SELECT RAISE(ABORT, 'a callback request can only be cancelled by a do-not-call suppression');
END;

CREATE TRIGGER IF NOT EXISTS trg_callback_requests_never_deleted
BEFORE DELETE ON callback_requests
BEGIN
    SELECT RAISE(ABORT, 'call records are never deleted');
END;

-- Complaints, escalations and market insights are append-only.
CREATE TRIGGER IF NOT EXISTS trg_complaints_append_only_update
BEFORE UPDATE ON complaints
BEGIN
    SELECT RAISE(ABORT, 'complaints are append-only');
END;

CREATE TRIGGER IF NOT EXISTS trg_complaints_append_only_delete
BEFORE DELETE ON complaints
BEGIN
    SELECT RAISE(ABORT, 'complaints are append-only');
END;

CREATE TRIGGER IF NOT EXISTS trg_escalations_append_only_update
BEFORE UPDATE ON escalations
BEGIN
    SELECT RAISE(ABORT, 'escalations are append-only');
END;

CREATE TRIGGER IF NOT EXISTS trg_escalations_append_only_delete
BEFORE DELETE ON escalations
BEGIN
    SELECT RAISE(ABORT, 'escalations are append-only');
END;

CREATE TRIGGER IF NOT EXISTS trg_market_insights_append_only_update
BEFORE UPDATE ON market_insights
BEGIN
    SELECT RAISE(ABORT, 'market insights are append-only');
END;

CREATE TRIGGER IF NOT EXISTS trg_market_insights_append_only_delete
BEFORE DELETE ON market_insights
BEGIN
    SELECT RAISE(ABORT, 'market insights are append-only');
END;
