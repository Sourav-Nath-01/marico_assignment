# Order management engine (Phase 3)

The engine captures retailer orders deterministically and safely: carts, a canonical
read-back, an explicit confirmation contract, atomic stock reservation against the
inventory snapshot, idempotent confirmation, and a transactional outbox delivered to a
**mock** distributor OMS. It contains no LLM, speech, API or real distributor integration.
The future voice agent calls it; it never interprets speech itself.

| Module | Role |
|---|---|
| `backend/app/data/schema_orders.sql` | Order tables, indexes and integrity triggers (schema v4 = `schema.sql` + this file; v5 adds `schema_calls.sql`, see `conversation_design.md`) |
| `backend/app/data/migrate.py` | In-place, non-destructive v2 / v3 / v4 → v5 migration (`python -m app.data.migrate`) |
| `backend/app/data/migrations/` | Frozen v2 schema and the frozen v2 → v3, v3 → v4 and v4 → v5 scripts |
| `backend/app/data/loader.py` | Reference-data loader; rejects an inventory refresh that would leave confirmed reservations uncovered (§2a) |
| `backend/app/domain/orders.py` | Pure models: statuses, transitions, result codes, views, read-back summary, confirmation contract |
| `backend/app/services/order_management.py` | `OrderService`: cart, read-back, confirm, cancel, expire |
| `backend/app/services/oms.py` | `MockDistributorOms` and the outbox consumer `process_outbox` |
| `backend/app/services/order_demo.py` | End-to-end demo on a throwaway copy of the database (scenario 6: a refresh below reservations is rejected) |

## 1. Lifecycle

```
            add / update / remove (cart_version + 1)
               +-----+
               v     |
  create --> DRAFT --+--prepare_readback--> AWAITING_CONFIRMATION --CONFIRM (all lines OK)--> CONFIRMED
               ^                                   |
               +-- cart change, DECLINE, token  ---+--- retailer now do-not-call, or mapped
               |   expired, stock or price         |    distributor changed -----------------> NEEDS_REVIEW
               |   changed at confirmation         |
  DRAFT / AWAITING_CONFIRMATION --cancel--> CANCELLED       --expire--> EXPIRED
```

| From | Allowed to |
|---|---|
| DRAFT | DRAFT, AWAITING_CONFIRMATION, CANCELLED, EXPIRED, NEEDS_REVIEW |
| AWAITING_CONFIRMATION | DRAFT, AWAITING_CONFIRMATION (new read-back), CONFIRMED, CANCELLED, EXPIRED, NEEDS_REVIEW |
| CONFIRMED, CANCELLED, EXPIRED, NEEDS_REVIEW | nothing (closed) |

`require_transition` enforces the table in code. The trigger `trg_orders_closed_are_immutable`
enforces "closed means unchangeable" in the database. CONFIRMED is reachable only from
AWAITING_CONFIRMATION, so only from a read-back.

**Order status and integration status are separate.** `order_status` is the business
state above. `integration_status` describes delivery to the OMS:

| Value | Meaning |
|---|---|
| `NOT_APPLICABLE` | The order is not confirmed, so there is nothing to send. |
| `PENDING_SUBMISSION` | Queued in the outbox and not yet sent. |
| `SUBMISSION_FAILED_WILL_RETRY` | The last attempt failed. The order is still confirmed and reserved. |
| `ACKNOWLEDGED_BY_MOCK_OMS` | The mock received it. No real distributor system exists. |

A confirmed order is never described as delivered to the distributor.

## 2. Tables (schema version 4)

Schema version 5 (Phase 4) leaves these tables, indexes and triggers unchanged. It adds
the call-record tables and two do-not-call triggers on `orders` (no new order for a
suppressed retailer, no confirmation of its open order); both are defined in
`schema_calls.sql` and described in `conversation_design.md` §3.

Every table is STRICT and has foreign keys. Money is INTEGER rupees. Timestamps are UTC
`YYYY-MM-DDTHH:MM:SS.mmmZ`, enforced by CHECK: `strftime(...) IS value`.

| Table | Purpose | Key constraints |
|---|---|---|
| `orders` | One row per order (the cart is the order while it is DRAFT) | PK `order_id`. FK retailer and distributor. Status CHECK. `cart_version >= 0`. `confirmed_at` set iff CONFIRMED. `closed_at` set iff CANCELLED / EXPIRED / NEEDS_REVIEW. A CONFIRMED total is > 0. |
| `order_lines` | Lines in sellable units at the billing price | PK (`order_id`, `sku_id`): one line per SKU. `quantity_units > 0`. `line_total_inr = quantity_units * unit_billing_price_inr`. |
| `confirmation_challenges` | Read-backs awaiting a decision | `token_sha256` UNIQUE (64 hex). `summary_json` (canonical read-back) and its SHA-256. Bound to order, retailer and `cart_version`. `expires_at > created_at`. Partial UNIQUE index: one ACTIVE challenge per order. |
| `inventory_reservations` | Stock held by confirmed orders | UNIQUE (`order_id`, `sku_id`). FK to the order line and to `distributor_inventory` (`distributor_id`, `sku_id`). Snapshot date recorded. |
| `confirmation_idempotency` | Recorded confirmation outcomes | PK `idempotency_key`. Request SHA-256. Stored response JSON. |
| `oms_outbox` | ORDER_CONFIRMED messages | UNIQUE (`order_id`, `event_type`). Payload and its SHA-256. PENDING / FAILED / ACKNOWLEDGED. `attempts`, `last_error`, acknowledgement reference. |
| `order_events` | Audit trail of every change and transition | Event-type CHECK. From and to status. Cart version. Detail JSON. |

Triggers are the database-level backstop. The tests drive raw SQL that bypasses the service
and show that each one holds:

| Trigger | Guarantee |
|---|---|
| `trg_inventory_reservations_checked` | A reservation must match its order's distributor and its line's quantity. The reserved total per distributor-SKU can never exceed `snapshot_available_units`. |
| `trg_inventory_reservations_never_updated` / `_never_deleted` | No reservation is changed or released (no automatic release exists) |
| `trg_orders_never_deleted` | Orders are never deleted |
| `trg_orders_closed_are_immutable` | Confirmed, cancelled, expired and review orders never change |
| `trg_order_lines_{insert,update,delete}_open_only` | Lines change only while the order is DRAFT or AWAITING_CONFIRMATION |
| `trg_oms_outbox_confirmed_orders_only` | Only a confirmed order can be queued for the OMS |
| `trg_distributor_inventory_update_covers_reservations` (v4) | An UPDATE can neither set a snapshot below the units reserved for that distributor-SKU nor move a reserved row to another key. The NEW key is checked as well, because `UPDATE OR REPLACE` can delete a conflicting row without firing delete triggers. |
| `trg_distributor_inventory_insert_covers_reservations` (v4) | An INSERT (also `INSERT OR REPLACE` / `REPLACE`, which replace a row without firing update or delete triggers) cannot write a snapshot below the reserved units |
| `trg_distributor_inventory_keeps_reserved_rows` (v4) | A snapshot row with reservations cannot be deleted |

`distributor_inventory` (the snapshot) is never written by the engine. Only the loader
writes it, and §2a explains what happens when a refresh meets confirmed reservations.

### 2a. Inventory refresh vs confirmed reservations (schema v4)

**Invariant.** For every distributor-SKU, `snapshot_available_units` ≥ the sum of
`inventory_reservations.quantity_units` (units held by confirmed orders). A reserved
distributor-SKU always keeps its snapshot row.

**Policy: fail closed.** Nothing is cancelled, released or re-allocated automatically.

1. **Loader check (structured).** Inside the load transaction (`BEGIN IMMEDIATE`), before
   any row is written, `load_dataset` sums the reservations per distributor-SKU and
   compares them with the proposed snapshot.
   - A conflict is a reserved distributor-SKU whose proposed units are lower than the
     reserved units, or whose row is missing from the new snapshot.
   - Any conflict raises `InventoryReconciliationError`. The transaction rolls back, so
     every table is exactly as before: the previous snapshot, every other change in the
     same workbook (other SKUs, prices, retailers), and all orders, reservations, outbox
     messages and events.
   - The error lists **every** conflict as a `ReservationConflict`: `distributor_id`,
     `sku_id`, `previous_snapshot_units`, `previous_snapshot_date`,
     `proposed_snapshot_units` (`null` if the row was removed), `proposed_snapshot_date`,
     `reserved_units` and `shortfall_units`.
   - `as_dict()` adds `error: INVENTORY_RECONCILIATION_CONFLICT`, `policy: fail_closed`,
     `changes_applied: false`, `orders_cancelled: 0` and `reservations_released: 0`.
   - `python -m app.data.loader` prints the error and the JSON, and exits with code **3**.
2. **Database guard (backstop).** The three v4 triggers above enforce the same rule for
   every other writer: a raw `sqlite3` connection, foreign keys off,
   `INSERT OR REPLACE`, `REPLACE`, upsert, `UPDATE OR REPLACE`, re-keying a row, or
   `DELETE`. Each attempt is rejected with `RAISE(ABORT)`.
3. **What still works.** An increase is accepted. So is a decrease that still covers the
   reservations, down to exactly the reserved units (available-to-reserve then becomes
   0). A refresh of unreserved SKUs is accepted, and re-importing an unchanged snapshot
   is a no-op (`changed = False`; not a byte written).
4. **Concurrency.** The check runs under the same write lock as confirmation, so a reload
   and a confirmation serialise. Either the confirmation commits first and the reload is
   refused, or the reload commits first and the confirmation re-checks stock and returns
   `STOCK_CHANGED` with nothing reserved. Both orders are tested on separate connections.
5. **Resolution is manual.** Correct the inventory source, or resolve the affected confirmed
   orders through an authorised review workflow (none exists yet), then load again.

### Migration to v5 (from v2, v3 or v4)

`python -m app.data.migrate` upgrades a v2, v3 or v4 database **in place**. The steps are
frozen scripts, and applied DDL is never edited: v2 → v3 is `migrations/v2_to_v3.sql` (the
order tables), v3 → v4 is `migrations/v3_to_v4.sql` (the three inventory guard triggers)
and v4 → v5 is `migrations/v4_to_v5.sql` (the Phase 4 call records). An older database
goes straight to v5 in one transaction.

1. Version gate: v5 with the exact current schema → no-op. v2, v3 or v4 → continue.
   Anything else (0, 1, 6, 99, …) is refused.
2. Every object (table, index, view, trigger) must equal the frozen schema of the source
   version: `migrations/schema_v2.sql`, plus `v2_to_v3.sql` for v3, plus `v3_to_v4.sql`
   for v4. Unknown or modified objects are refused and listed.
3. `integrity_check` and `foreign_key_check` must pass. No distributor-SKU may already hold
   fewer snapshot units than its confirmed reservations: the v4 rule is never installed
   over data that breaks it, and such a database is refused with the shortfalls listed.
4. Backup to `backend/var/backups/<name>.v<source>.<UTC stamp>.db` with SQLite's backup
   API. The copy is verified: integrity, version, row counts and per-table content SHA-256.
5. One `BEGIN IMMEDIATE` transaction:
   - re-check the version and schema under the write lock;
   - run every statement of every remaining step;
   - set `PRAGMA user_version = 5` and metadata `schema_version = 5`;
   - before COMMIT, verify the exact v5 schema, foreign keys and the reservation rule;
     every pre-existing table, order tables included, must have an unchanged content
     digest, row counts must be unchanged, and new tables must be empty.

   Any failure rolls everything back.

The migration only creates objects. The scripts contain no DROP, ALTER, UPDATE, DELETE or
INSERT, and a test enforces this. Tests also prove that frozen v2 + the three scripts = the
current schema files, that v3 → v4 adds exactly the three triggers, and that v4 → v5 adds
only the call-record objects, editing nothing already applied.

The ordinary loader keeps working. It never writes order tables, and it reads
`inventory_reservations` only for the check in §2a. A reload that would delete a product,
retailer or inventory row still referenced by an order fails its foreign-key check (or the
§2a check) and rolls back. The destructive `--rebuild` remains for databases without order
data (e.g. v1). It refuses whenever any order table holds a row.

## 3. Cart rules

* `create_draft(retailer_id)`:
  - The distributor is copied from `retailers.distributor_id`.
  - `claimed_distributor_id` is only *checked*. A mismatch raises
    `DistributorMismatchError`.
  - Do-not-call retailers get `RETAILER_DO_NOT_CALL` and no order.
* `add_item`, `update_quantity`, `increase_quantity`, `decrease_quantity`, `remove_item`,
  `get_order`, `stock_for_order`.
* One line per SKU: adding a SKU that is already in the cart returns `DUPLICATE_SKU_LINE`
  (use `update_quantity`).
* **Cart version** increases by 1 only when the lines actually change: add, quantity change,
  removal, or a price refresh at read-back. A refused change, or an update to the same
  quantity (`NO_CHANGE`), keeps the version. Every content change:
  - invalidates the active read-back;
  - returns the order to DRAFT;
  - records an event.
* **A quantity is never changed to fit stock.** `INSUFFICIENT_STOCK` returns the request and
  the stock (snapshot, reserved and available-to-reserve units), and leaves the cart
  unchanged. The agent must ask the retailer and then send the quantity they accept.
* A cart stays a draft until it is read back and explicitly confirmed.

### Validation (reusing Phase 2)

| Check | While drafting | At read-back | Inside the confirm transaction |
|---|---|---|---|
| SKU exists (exact SKU ID; free text goes through `SkuResolver` first and must be RESOLVED) | ✓ (`UnknownSkuError`) | ✓ | ✓ |
| Positive whole sellable units (`require_sellable_units`) | ✓ | ✓ | ✓ |
| Unit is the SKU's selling unit (`classify_unit`). Box, carton, dozen or measures → `INCOMPATIBLE_UNIT`; convert with `normalize_quantity`, which asks for clarification | ✓ when given | n/a | n/a |
| MOQ (`products.moq_units`) | ✓ | ✓ | ✓ |
| Billing price from Product_Master (`estimate_line`; never MRP) | priced | refreshed and reported | must equal the read-back |
| Mapped distributor and not do-not-call | at creation | ✓ → NEEDS_REVIEW | ✓ → NEEDS_REVIEW |
| Stock: snapshot − reserved ≥ quantity | provisional | provisional | **authoritative** |

Historical quantities and recommendations (Phase 2) are only suggestions. They enter a cart
through `add_item` like any other quantity and pass every check. No discounts, taxes,
schemes or delivery charges are applied.

## 4. Read-back and confirmation challenge

`prepare_readback(order_id)` takes these steps:

1. Invalidate any active challenge of the order.
2. Revalidate the retailer and every line.
3. Refresh line prices to the current billing price. A change bumps the cart version and is
   reported in `price_refreshes`.
4. Build a `ReadbackSummary` from stored data only. Its canonical JSON (sorted keys) and
   SHA-256 are stored with the challenge, and `readback_text` is generated from it. The voice
   layer may translate the wording but must not change figures.
5. Create the challenge:
   - token: `secrets.token_urlsafe(32)` (256 bits);
   - only its SHA-256 is stored;
   - bound to `order_id`, `retailer_id` and `cart_version`;
   - expires after `MARICO_CONFIRMATION_TTL_SECONDS` (default 300);
   - the order moves to AWAITING_CONFIRMATION.

The raw token is returned once, as a pydantic `SecretStr`. It does not appear in `repr` or
JSON dumps.

A challenge stops working when:

* a new read-back is prepared;
* any cart change is made;
* it is declined;
* it is consumed by a confirmation;
* it expires;
* the order is cancelled, expired or sent to review;
* stock or price changed at confirmation.

## 5. Confirmation contract (for the future agent)

```python
ConfirmationRequest(
    order_id: str,               # non-empty
    retailer_id: str,            # must own the order and the token
    cart_version: int,           # strict int >= 1, the version that was read back
    decision: "CONFIRM" | "DECLINE" | "UNCLEAR",   # exact values; "yes", "haan", "ok" are rejected
    confirmation_token: str | None,
    idempotency_key: str,        # 8-128 chars [A-Za-z0-9._:-], one per submission
)
```

The agent decides the decision; the engine never interprets speech. Malformed requests
raise `pydantic.ValidationError`. Business outcomes are `ConfirmationResult.code`:

| Code | When | State change | Recorded for replay |
|---|---|---|---|
| `CONFIRMED` | CONFIRM, every line passes | Reservations, CONFIRMED, challenge consumed, outbox row | yes |
| `DECLINED` | DECLINE | DRAFT, challenge DECLINED, nothing reserved | yes |
| `UNCLEAR` | UNCLEAR | Event only. Challenge stays ACTIVE and the order is **not** confirmed. | yes |
| `STOCK_CHANGED` / `PRICE_CHANGED` | A line fails the final check | DRAFT, challenge INVALIDATED, **nothing reserved** | yes |
| `NEEDS_REVIEW` | Retailer now do-not-call, or mapping changed | NEEDS_REVIEW, challenge INVALIDATED | yes |
| `CHALLENGE_EXPIRED` | Token past `expires_at` | DRAFT, challenge EXPIRED | yes |
| `TOKEN_MISSING`, `INVALID_TOKEN` (wrong, another order's, another retailer's) | | none | no |
| `CHALLENGE_NOT_ACTIVE` | Token superseded, declined, invalidated or expired earlier | none | no |
| `CART_VERSION_MISMATCH` | Request version ≠ read-back version | none | no |
| `ALREADY_CONFIRMED` | Token already consumed (new key) | none | no |
| `IDEMPOTENCY_CONFLICT` | Key reused for a different request | none | no |

`requires_fresh_readback` tells the agent when it must read back again before asking for
confirmation.

The Phase 4 agent keeps this contract unchanged. Its own interpreter also recognises a
change request ("Yes, but change 10 to 15"), which it submits as `DECLINE`. The challenge
is then DECLINED and its token can never be used again, the order returns to DRAFT, and
the change goes through the normal cart operations to a fresh read-back
(`docs/conversation_design.md` §6).

## 6. Atomic reservation

```
available_to_reserve(distributor, sku) = snapshot_available_units - SUM(inventory_reservations.quantity_units)
```

`confirm()` runs as **one** `BEGIN IMMEDIATE` transaction, in this order:

1. `BEGIN IMMEDIATE` (the write lock is taken before anything is read). The idempotency key
   is looked up first.
2. Load the order and validate its state.
3. Verify the challenge: token hash, order, retailer, status and expiry.
4. Verify `cart_version` (request = challenge = order).
5. Re-check every line's quantity, MOQ and stock net of active reservations.
6. Re-check every price against the read-back summary (whose stored hash is verified too).
7. Insert all reservations.
8. Set CONFIRMED and `confirmed_at`.
9. Consume the challenge.
10. Record the idempotency key and response.
11. Insert the outbox event.
12. COMMIT.

If any line fails at steps 5–6, steps 7–11 do not run:

* no reservation is written;
* the order returns to DRAFT;
* the challenge is invalidated;
* the structured `STOCK_CHANGED` / `PRICE_CHANGED` result (with available units or both
  prices) requires a fresh read-back.

An unexpected error at any step rolls back the whole transaction. There is never a partial
order.

**Concurrency.**

* Each connection sets `PRAGMA busy_timeout` (default 5000 ms; `connect(busy_timeout_ms=…)`).
  Concurrent confirmations queue on the write lock.
* The tests race 2–8 confirmations on separate connections in separate threads. When the
  demand exceeds the 19 units of P002 at D004, exactly the feasible number confirm, e.g. one
  of eight 12-unit orders. The same token sent concurrently with different keys creates one
  order.
* The reservation trigger is an independent backstop: even a buggy caller cannot reserve
  beyond the snapshot.

## 7. Idempotency

* Same key and same request: the stored response is returned with `replayed: true`. No
  second order, reservation, event, outbox or idempotency row is written. This also holds
  from another connection or after a restart. The replay is the original response; call
  `get_order` for the current integration status.
* Same key and a different request (decision, token, version or order) →
  `IDEMPOTENCY_CONFLICT`. Nothing is done.
* A consumed token with a new key → `ALREADY_CONFIRMED`. Nothing is created.
* Requests that changed nothing (wrong token, missing token, version mismatch) are not
  recorded. A retry recomputes the same answer, and the key is not bound.

## 8. Cancellation, expiry and review

* `cancel(order_id, reason=…)`:
  - DRAFT or AWAITING_CONFIRMATION → CANCELLED, and the challenge is invalidated;
  - CONFIRMED or NEEDS_REVIEW → `HUMAN_REVIEW_REQUIRED`. The order stays as it is,
    reservations stay held, and a `CANCELLATION_REVIEW_REQUESTED` event is recorded.
* `expire_order(order_id)` and `expire_stale_orders()` expire unconfirmed orders idle for
  `MARICO_DRAFT_ORDER_TTL_SECONDS` (default 24 h).
* There is **no automatic cancellation of confirmed orders and no automatic stock
  release**. Production needs an authorised workflow, which is not built. It would need:
  - an authenticated actor with a role;
  - a reason;
  - a dual check against the distributor's OMS state;
  - an audited release of reservations through a new, explicit migration (the triggers
    forbid it today).

## 9. Outbox and mock OMS

* The ORDER_CONFIRMED payload carries:
  - `event_id`, `order_id`, `retailer_id`, `distributor_id`;
  - lines, each with `sku_id`, product name, pack size, quantity, unit billing price and
    line total;
  - `total_value_inr`, currency, price basis, `order_status`, `confirmed_at`, stock basis
    and snapshot date.

  It is written in the confirm transaction together with its SHA-256.
* `process_outbox(conn, oms, max_attempts=5)`:
  - sends each PENDING or FAILED event once per run, oldest first, and never holds a
    database lock while sending;
  - records success with a conditional update (`… AND status != 'ACKNOWLEDGED'`), so two
    consumers cannot double-record;
  - records each failure as FAILED with `attempts + 1` and `last_error`;
  - does not send a payload whose hash no longer matches.
* Events at `max_attempts` stay FAILED and are listed as exhausted for an operator. Nothing
  is deleted, so a confirmed order is never lost.
* `MockDistributorOms` is an idempotent receiver keyed by `order_id`. A repeated submission
  returns the original acknowledgement and never creates a second order.
  - `fail_next` simulates an outage (nothing received).
  - `lose_ack_next` simulates a lost reply (received, acknowledgement lost).

## 10. Failure and recovery

| Failure | Outcome | Recovery |
|---|---|---|
| Crash or error during any cart operation | Transaction rolled back; nothing partial | Retry the operation |
| Crash during `confirm` before COMMIT | Nothing reserved; order still AWAITING_CONFIRMATION; challenge ACTIVE; key unrecorded | Retry with the same key and token |
| Response lost after COMMIT | Order confirmed once | Retry with the same key → replayed result |
| Write lock not obtained within the busy timeout | `sqlite3.OperationalError`; nothing applied | Retry with the same key |
| Stock or price changed between read-back and confirm | `STOCK_CHANGED` / `PRICE_CHANGED`; nothing reserved | Agree a change, fresh read-back, confirm |
| Token expired | `CHALLENGE_EXPIRED`; order back to DRAFT | Fresh read-back |
| OMS outage | Event FAILED; order CONFIRMED and reserved | Next consumer run retries |
| OMS accepted but acknowledgement lost | Event FAILED; OMS holds the order | Retry gets the same acknowledgement; no duplicate |
| Retries exhausted | Event stays FAILED and is reported | Operator investigates and re-runs with a higher limit |
| Reload that would orphan an order | Load rolled back by the foreign-key check | Fix the data; orders are untouched |
| Inventory refresh below confirmed reservations (or removing a reserved row) | Whole load rolled back; `InventoryReconciliationError` lists every conflict; CLI exits 3 | Correct the source, or resolve the orders through an authorised workflow; then reload |
| Direct SQL lowering, replacing, re-keying or deleting a reserved snapshot row | Rejected by the v4 triggers; statement rolled back | None needed; the snapshot and reservations are untouched |

## 11. Snapshot limitations and risks

* Reservations are claims against the **synthetic 2026-11-20 snapshot**, not live
  inventory. They stop this system from overselling between its own orders. They do not
  prove physical stock, and fulfilment is not guaranteed.
* Draft-time stock checks are provisional. Only the confirmation transaction reserves.
* A refreshed snapshot that would not cover existing reservations is **rejected** (§2a).
  The previous snapshot stays in force until the data or the orders are resolved by hand.
  The rule compares the new snapshot with *all* confirmed reservations. Nothing records
  shipments, so it cannot tell whether a lower distributor figure already nets out
  delivered orders. A real integration must define that semantics before relaxing the
  rule.
* Reservations are never released in this phase. Confirmed orders hold stock until a future
  authorised workflow exists.
* Order timestamps are real UTC times. The business date stays simulated
  (`MARICO_BUSINESS_DATE`).
* SQLite serialises writers, which suits one process and moderate concurrency. A production
  multi-node deployment would use Postgres. The same design maps to row locks taken in
  `sku_id` order, or to `SELECT … FOR UPDATE`.

## 12. Commands (from `backend/`, prefixed with `env -u PYTHONPATH` if needed)

```bash
../.venv/bin/python -m app.data.migrate --check   # report the schema version
../.venv/bin/python -m app.data.migrate           # v2, v3 or v4 -> v5 in place (backup first; no-op at v5)
../.venv/bin/python -m app.services.order_demo    # end-to-end demo on a deleted copy of the database
../.venv/bin/python -m pytest tests/test_order_*.py tests/test_oms_outbox.py tests/test_migration.py \
    tests/test_inventory_reconciliation.py
```
