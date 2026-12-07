# Architecture decisions

Status: Phase 0 (project foundation) and Phase 1 (data foundation) are implemented.
Everything marked *design* below is agreed but **not implemented**; it will be built
only in the phase that is approved for it.

## AD-01 Deterministic business logic, LLM for language

The LLM understands speech and chooses which tool to call; it never decides whether
an order is valid. Identity, do-not-call, SKU resolution, units, stock, price,
cart state, read-back and confirmation are deterministic backend code. A tool result
is the only way the agent learns a fact; the agent cannot change backend state
except through validated tools, and no tool accepts a discount, a price or a stock level
from the model.

## AD-02 Retailer campaign eligibility (retailer level)

```
LatestOrderAge(r, D) = MIN over r's supplied retailer-SKU records of (D − last_order_date)  [days]
                     = MIN(Days_Since_Last_Order) + (D − 2026-11-20)
due(r, D)            ⇔ LatestOrderAge(r, D) ≥ Purchase_Frequency_Days(r)
```

**What LatestOrderAge means.** `Purchase_History` holds one summary record per
retailer-SKU (10 SKUs per retailer), not a complete transaction ledger. LatestOrderAge
is therefore the age of the *latest recorded SKU purchase in the supplied history*,
not necessarily the retailer's latest overall purchase (they may have bought other SKUs,
or through other channels, that the data does not show).

Due counts before do-not-call, calling-window and other campaign restrictions:

| Business date D | Due (≥, adopted) | Strict > (not adopted) | Rejected "any SKU older than frequency" |
|---|---|---|---|
| 2026-11-20 | **21** | 18 | 99 |
| 2026-12-07 | **85** | 83 | 100 |
| 2026-12-08 | **88** | 85 | 100 |

* The comparison is inclusive (`≥`); the verified 21 / 85 / 88 only reproduce with `≥`.
* Campaign eligibility is a retailer-level decision. SKU-level recommendation ranking
  (which SKUs to mention, how much) is a separate component and must not be used to
  decide whether a retailer is called.
* Full eligibility (later phase) = due ∧ not do-not-call ∧ inside calling window ∧
  usual SKUs in stock at the mapped distributor ∧ no recent call, subject to the
  callback rules below.
* Implemented now: the data accessor `repository.latest_order_ages(conn, as_of)` and
  tests pinning 21 / 85 / 88 and the rejected alternative. The default business and
  snapshot dates remain 2026-11-20.

### Callback priority (*design*, no campaign engine in this phase)

A callback the retailer asked for (e.g. "call me after 5 PM") is a retailer-initiated
commitment, so it takes priority over the *commercial* scheduling rules, but never over
*compliance* rules.

| A requested callback **may override** | A requested callback **may never override** |
|---|---|
| Normal replenishment due-ness (the retailer is called even if not "due") | Do-not-call status (dataset flag or any later do-not-call record) |
| The normal no-recent-call restriction (calling again soon after the last call) | A later explicit request to stop calling, which cancels every pending callback |
| | Applicable calling-time restrictions (the agreed time must itself be a permitted calling time) |
| | Required consent or permissions (e.g. recording or AI-disclosure consent) |

Order of evaluation, when it is built: compliance gates first (do-not-call, stop-calling
request, permitted hours, consent), then the callback, then normal due-ness and
recent-call rules. If a compliance gate blocks a requested callback, it is not placed;
it is recorded for a human to follow up.

## AD-03 Pack sizes and volume requests (Saffola Gold correction)

The README's "Saffola Gold is represented as 1-litre packs; 10 litres = 10 units" is
incomplete: P006 (1 litre, `1-litre pack`) and P007 (5 litre, `5-litre pack`) both
exist; 45 retailers have P007 history, 47 have P006, 21 have both.

When a retailer asks for a volume (e.g. "10 litre Saffola Gold") without naming the
pack, the agent must:

1. ask whether they want 10 × 1-litre packs or 2 × 5-litre packs;
2. resolve the SKU from the answer;
3. check stock at the retailer's **mapped** distributor (e.g. D005 has 0 of both; D009
   has 1 × 1-litre but 28 × 5-litre);
4. never assume a litre→pack conversion.

The same rule generalises: any product with several pack sizes is clarified, and
box / case / carton / peti quantities are clarified because the catalogue has no
case-pack data. `parse_pack_size` deliberately rejects anything that is not a plain
`<number> <ml|l|litre|g|kg>` label.

## AD-04 Speech and language support

Sarvam is used behind provider adapters (one interface for STT, one for TTS) so a
language can be served by a different provider without touching agent logic.

| Capability | Position (from review) | Status in this repo |
|---|---|---|
| Saaras v4 STT | Supports Assamese | Not yet tested (no Sarvam credentials) |
| Bulbul v4 Flash TTS | Does not currently list Assamese | Not yet tested |
| Assamese voice output | Needs a tested alternative TTS, or a human callback | Open |
| Odia | Endpoint-specific language code must be tested per endpoint | Open |

The product must never advertise full 10-language voice support until both STT and TTS
have been tested for each language. Coverage needed: Hindi 30 retailers, Tamil 15,
Gujarati / Marathi / Telugu 10 each, Assamese / Bengali / Kannada / Malayalam / Odia 5 each.

## AD-05 Claude API integration (later phase)

* Model `claude-opus-5-5`; `tool_choice` is always `auto`. Forced `any` / `tool` is never
  used (it is rejected by this model).
* Strict tool schemas (`strict: true`) only after each schema is checked for strict-mode
  compatibility.
* Every response content block is handled by its `type` (text, thinking, tool_use, …);
  code never assumes the first or only block is text, and checks `stop_reason`
  (including `refusal`) before acting.
* The full assistant `content`, including thinking blocks, is appended back to the
  conversation unmodified in tool-use round trips.
* The model cannot override backend validation: tools validate every argument and
  return errors as tool results; order confirmation requires a backend-issued token.
* Other models are benchmarked only when API credentials are available (none are
  configured at the time of writing; no paid requests have been made).

## AD-06 Order and inventory guarantees (*design*, not implemented)

The Phase 1 schema prepares for this: composite inventory key `(distributor_id, sku_id)`,
a `distributors` table usable as a foreign-key target, STRICT typing, and a loader that
upserts instead of delete-and-reload (so rows referenced by orders are never dropped;
a reload that would orphan them fails and rolls back).

Planned additions (a later schema version, v3 or above; v2 is the 2026-12-08 constraint fix):

| Table | Key columns and constraints |
|---|---|
| `call_sessions` | `session_id` PK, `retailer_id` FK, `business_date`, `inventory_snapshot_date`, status |
| `carts` | `cart_id` PK, `session_id` FK UNIQUE, `retailer_id` + `distributor_id` (composite FK to the retailer's mapping), `version INTEGER NOT NULL` |
| `cart_lines` | PK (`cart_id`, `sku_id`), `quantity_units > 0` |
| `confirmation_tokens` | `token_id` PK, `token_hash` UNIQUE, `retailer_id`, `session_id`, `cart_id`, `cart_version`, `issued_at`, `expires_at > issued_at`, `consumed_at` NULL |
| `orders` | `order_id` PK, `confirmation_token_id` UNIQUE NOT NULL (idempotency key), `retailer_id`, `distributor_id`, `cart_version`, `total_value_inr`, `confirmed_at`, `inventory_snapshot_date` |
| `order_lines` | PK (`order_id`, `sku_id`), `unit_price_inr` (billing price at confirmation), `CHECK (line_value_inr = quantity_units * unit_price_inr)` |
| `distributor_inventory` | adds `reserved_units INTEGER NOT NULL DEFAULT 0 CHECK (0 <= reserved_units <= snapshot_available_units)` |
| `stock_reservations` | PK (`order_id`, `sku_id`), FK (`distributor_id`, `sku_id`) → inventory, `quantity_units > 0` |

| Guarantee | Mechanism |
|---|---|
| No order without explicit confirmation | Orders are created only by the confirm service, which consumes a valid token; `orders.confirmation_token_id` is NOT NULL |
| No order exceeding stock | Each line reserves with `UPDATE … SET reserved_units = reserved_units + q WHERE … AND snapshot_available_units - reserved_units >= q`; the CHECK constraint is the database-level backstop |
| Atomic reservation across all SKUs; full rollback | All lines, the order and the token consumption run in one `BEGIN IMMEDIATE` transaction (Postgres: row locks taken in `sku_id` order); any line that cannot be reserved rolls back everything |
| Idempotent confirmation | `orders.confirmation_token_id` is UNIQUE; a repeated confirmation with the same token returns the existing order instead of creating another |
| Cart version invalidation | Every cart mutation increments `carts.version` in the same transaction; a token whose `cart_version` differs is rejected and a new read-back is required |
| Token binding | A token is valid only for its retailer, session, cart and cart version, before `expires_at`, and only once (`consumed_at`) |

Open question for that phase: how a newer inventory snapshot interacts with existing
reservations (net of shipped orders or not).

## AD-07 Data freshness

* `MARICO_BUSINESS_DATE` (default **2026-11-20**, the dataset snapshot) is the simulated
  "today"; `MARICO_SNAPSHOT_DATE` defaults to 2026-11-20 and is verified against the data.
* A business date earlier than the snapshot is rejected.
* Inventory is always presented as "as of 2026-11-20". When the business date is later,
  `Settings.inventory_age_days` gives the age. The application must never call it
  real-time stock.

## AD-08 Data layer (Phase 1)

* SQLite with STRICT tables, foreign keys enforced on every connection, explicit
  transactions.
* **Schema version 2** (2026-12-08 review):
  - Stock status must match the unit bands exactly: 0 = Out of stock, 1–15 = Low stock,
    ≥ 16 = Available. The same rule is enforced in `schema.sql`, in `InventoryRecord`
    (`stock_status_for_units`, `LOW_STOCK_MAX_UNITS = 15`) and per row in validator V13.
    V13 does not depend on CHECK constraints, and it cannot pass just because a status
    category is absent.
  - Calling windows must be valid 24-hour `HH:MM` (hours 00–23, minutes 00–59); the
    start-before-end rule is kept.
  - `Product` rejects a `pack_size` that disagrees with `pack_quantity` / `pack_unit`.
* **Schema upgrades** never rely on `CREATE TABLE IF NOT EXISTS`, which does not alter
  existing tables. On every load, an existing database must have the current
  `user_version`, and its objects must match a reference database built from
  `schema.sql` exactly; otherwise the load is refused. Validator X06 checks the same
  thing.
* An older database is upgraded only by the explicit
  `python -m app.data.loader --rebuild`. The rebuild:
  1. refuses if the database holds anything but known Phase 1 tables (unknown tables,
     views or triggers are never deleted), has an unknown version, or fails
     `integrity_check`;
  2. backs it up to `backend/var/backups/` with SQLite's backup API and verifies the copy
     (integrity, version, per-table row counts);
  3. builds a fresh database from the workbook in a temporary file and verifies its
     schema, foreign keys, row counts and source SHA-256;
  4. atomically replaces the original, which is untouched until this step.
* Column names encode meaning: `snapshot_available_units`, `snapshot_date`,
  `days_since_last_order_at_snapshot`, `history_record_id` (source `Transaction_ID`, not a
  transaction), `cross_sell_tag` (unverified hint).
* `distributors` is derived from the IDs used in the workbook (there is no distributor master).
* `dataset_metadata` records the source file, its SHA-256, schema version and row counts.
  The loader touches it only when something changed, so a re-run is a no-op.
* Validator: 18 required checks (V01–V18) plus six integrity checks (X01–X06), including
  "database content exactly equals the parsed workbook" (X05) and "database schema is
  exactly schema.sql" (X06). Audit outputs contain no
  timestamps, so regenerating them is deterministic and a test fails if they are stale.

## AD-09 Environment

* Python 3.12.3 (system interpreter `/usr/bin/python3.12`) in a project venv `.venv/`.
  System Python is untouched. Python 3.10 (pyenv global) reached end of life in October 2026.
* The developer shell sources ROS 2 Jazzy, which exports `PYTHONPATH` and leaks ROS
  packages into every interpreter, including the venv (pytest tried to auto-load a ROS
  plugin and failed). Run project commands with `env -u PYTHONPATH` (see README).
