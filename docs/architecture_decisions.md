# Architecture decisions

Status: Phase 0 (project foundation), Phase 1 (data foundation), Phase 2 (retailer
intelligence and recommendation engine, detailed in `business_logic.md`), Phase 3
(order management engine, detailed in `order_management.md`), Phase 4 (text
conversational agent, detailed in `conversation_design.md`) and Phase 5 (demo API, console
and turn-based voice, detailed in `voice_architecture.md`) are implemented. The agent and
the voice path have been exercised with scripted providers (SIMULATED), fake provider
servers and, on 2026-12-10, six live calls with real Anthropic and Sarvam credentials
(`voice_architecture.md` §9c).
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
* Implemented: the data accessor `repository.latest_order_ages(conn, as_of)`, the pure
  functions in `app/domain/replenishment_due.py` (Phase 2), and tests pinning
  21 / 85 / 88 and the rejected alternative. The default business and snapshot dates
  remain 2026-11-20.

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

Phase 4 implements the recording side only: a callback request stores the retailer's own
words, a conservative interpretation (or none) and whether it falls inside the usual
calling window, with status `PENDING_HUMAN_SCHEDULING`. Nothing is scheduled or dialled.
A do-not-call record cancels pending callbacks and blocks new ones (AD-10).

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

Refinement (Phase 2 corrections): a volume or weight is converted into packs only when
the SKU is already uniquely resolved, the volume is explicit, it divides exactly by the
pack size into a positive whole number, and the units are compatible (Parachute 500 ml
+ "1 litre" = 2 packs). The conversion is never used to choose between SKUs, a
fractional pack is `QUANTITY_UNCLEAR`, and a converted count is read back to the
retailer (`retailer_confirmation_required`). Details: `business_logic.md` section 7.

## AD-04 Speech and language support

Sarvam is used behind provider adapters (one interface for STT, one for TTS) so a
language can be served by a different provider without touching agent logic.

| Capability | Position (from review) | Status in this repo |
|---|---|---|
| Saaras v4 STT | Supports Assamese | Adapter implemented (Phase 5) for Hindi, English, Hinglish (translit) and auto-detect; tested against a fake server, and run live on 35 turns on 2026-12-10 (`voice_architecture.md` §9c) |
| Bulbul v3 TTS (default; v4 Flash configurable) | Bulbul does not currently list Assamese | Adapter implemented for hi-IN and en-IN; tested against a fake server, and run live (41 syntheses) on 2026-12-10 |
| Voice languages offered | Hindi, English, Hinglish | Others are refused or explained, never silently switched (`voice_architecture.md` §3) |
| Assamese voice output | Needs a tested alternative TTS, or a human callback | Open |
| Odia | Endpoint-specific language code must be tested per endpoint | Open |

Quantities heard in any language reach the backend only as a `ProposedQuantity`
(original expression, one canonical amount and unit, confidence); the backend validates
it and asks for clarification below the confidence threshold. The threshold (0.85) is a
provisional interpretation threshold, not a calibrated probability of correctness, and it
never relaxes validation: ambiguity and box / carton quantities still need clarification,
invalid quantities are still rejected, stock is still checked independently, and the LLM
never confirms an order. Contract: `business_logic.md` section 7.

The product must never advertise full 10-language voice support until both STT and TTS
have been tested for each language. Coverage needed: Hindi 30 retailers, Tamil 15,
Gujarati / Marathi / Telugu 10 each, Assamese / Bengali / Kannada / Malayalam / Odia 5 each.

Phase 5 note: Saaras returns no transcript confidence. The adapter passes the
auto-detect language probability, or 0.0 for an empty transcript, as
`transcript_confidence`, and None otherwise. The 0.85 quantity-interpretation threshold
above is unchanged, and the agent's 0.6 low-confidence guard applies to the transcript
value (`voice_architecture.md` §4).

## AD-05 Claude API integration (Phase 4, implemented; not yet run against the live API)

Full description: `conversation_design.md` §10 and §12.

* `LLMProvider` protocol with two implementations: `AnthropicProvider` (Messages API,
  official `anthropic` SDK) and `ScriptedProvider` (fixed responses, used by tests, the
  scenario runner and the demo without credentials). Only `app/agent/anthropic_provider.py`
  imports the SDK; a test enforces this boundary.
* Model `claude-opus-5-5` (configurable, `MARICO_AGENT_MODEL`), `output_config.effort`
  `low` by default; `thinking` is not sent (always on for this model). `tool_choice` is
  always `auto`; forced `any` / `tool` is never sent.
* All 25 tool schemas are strict-mode compatible (`additionalProperties: false`, every
  property required, optional values nullable, no keywords strict mode rejects). The 19
  tools that take arguments are sent with `strict: true`; the 6 without arguments are
  not, because the API accepts at most 20 strict tools per request and rejects the whole
  request (HTTP 400) above that. Their only valid input is `{}`, which their Pydantic
  model enforces anyway. A test keeps the strict set within the API's documented schema
  limits, and another checks each schema against its Pydantic argument model, which
  enforces the numeric and length limits.
* Manual tool loop: every content block is handled by its `type`; every `stop_reason`
  (`end_turn`, `tool_use`, `max_tokens`, `pause_turn`, `refusal`, `stop_sequence`) has a
  defined path; assistant content is appended back unchanged (thinking included); every
  `tool_use` gets exactly one `tool_result` with its `tool_use_id`, in one user turn.
  Limits: 8 model calls per retailer turn, 6 tools per response.
* The system prompt and tool list are frozen per call; per-turn call state is a
  mid-conversation system message (`MARICO_AGENT_STATE_NOTES=user_text` for models
  without it). Automatic prompt caching is on.
* Server-side refusal fallbacks (beta) are **off** by default and need an explicit
  `MARICO_AGENT_REFUSAL_FALLBACKS=1`. Without them a refusal is a provider error, so the
  requested model always answers. With them, each response logs the requested and served
  model, whether a fallback was used and its trigger; usage is summed over every attempt
  in `usage.iterations`; per-call model and fallback counts are logged at call end (not
  stored: that would need schema v6).
* Errors (timeout, connection, rate limit, overload, 5xx, authentication, bad request,
  missing credentials, malformed response, refusal) map to `ProviderError` codes; a
  failed turn keeps state and order, and repeated failures end the call in a controlled
  way.
* The application only checks whether a credential is present (never its value).
  Application authentication (the SDK: `ANTHROPIC_API_KEY`, then `ANTHROPIC_AUTH_TOKEN`,
  then profiles, then the `ant auth login` profile) is separate from Claude Code's
  login, and an exported API key overrides the CLI sign-in (`ant auth status` shows the
  active one). Credentials are not configured on the build machine, so the provider is
  tested against a fake client only, and other models have not been benchmarked. No paid
  requests have been made.

## AD-06 Order and inventory guarantees (Phase 3, implemented)

Full description: `order_management.md`. Schema version 3 adds `orders`, `order_lines`,
`confirmation_challenges`, `inventory_reservations`, `confirmation_idempotency`,
`oms_outbox` and `order_events` (`schema_orders.sql`). Schema version 4 adds three
triggers on `distributor_inventory` that protect confirmed reservations from inventory
refreshes.

| Guarantee | Mechanism |
|---|---|
| No order without explicit confirmation | CONFIRMED is reachable only from AWAITING_CONFIRMATION, i.e. after a read-back, and only by `confirm()` with a valid challenge token and the exact decision `CONFIRM`. UNCLEAR and DECLINE never confirm. |
| Distributor is never caller-supplied | `orders.distributor_id` is copied from `retailers.distributor_id`. A claimed distributor is only checked. A changed mapping at read-back or confirmation sends the order to NEEDS_REVIEW. |
| No order exceeding stock | Available to reserve = snapshot − reserved units, re-checked inside the confirm transaction. The trigger `trg_inventory_reservations_checked` makes over-reservation impossible at database level. |
| Atomic reservation across all lines; no partial order | One `BEGIN IMMEDIATE` transaction runs: checks, all reservations, CONFIRMED, challenge consumed, idempotency record, outbox row, COMMIT. A failing line reserves nothing and returns the order to DRAFT. |
| Snapshot never modified | Reservations live in their own table. `distributor_inventory` is written only by the workbook loader. |
| Idempotent confirmation | `confirmation_idempotency`: same key and request → stored response replayed. Same key with a different request → conflict. A consumed token → `ALREADY_CONFIRMED`. |
| Cart version invalidation | Every content change increments `cart_version`, invalidates the active challenge and returns the order to DRAFT. A challenge is bound to one cart version. |
| Token binding | `secrets.token_urlsafe(32)`, of which only the SHA-256 is stored. Bound to order, retailer and cart version. Expires (`MARICO_CONFIRMATION_TTL_SECONDS`). One active challenge per order (partial unique index). |
| Confirmed orders immutable; no automatic release | Triggers forbid changing closed orders and their lines, deleting orders, and updating or deleting reservations. Cancelling a confirmed order returns `HUMAN_REVIEW_REQUIRED`. |
| Confirmed orders never lost by integration failures | Transactional outbox, at-least-once delivery, idempotent (mock) receiver, failures recorded and retried, nothing deleted. |
| Confirmed reservations survive inventory refreshes (fail closed) | Invariant: snapshot ≥ reserved units for every distributor-SKU. Before writing, the loader compares the new snapshot with the reservations inside its transaction. Any shortfall, or a removed reserved row, raises `InventoryReconciliationError` with every conflict (distributor, SKU, old and proposed snapshot, reserved units), rolls back the whole import and exits the CLI with code 3. Nothing is cancelled or released. v4 triggers enforce the rule for direct SQL too (UPDATE, INSERT / REPLACE / upsert, `UPDATE OR REPLACE`, re-keying, DELETE). |

How the build differs from the earlier plan, and why:

* **No `reserved_units` column on `distributor_inventory`.** The snapshot must never be
  modified, and the loader owns that table. A separate reservation table keeps the
  workbook image exact: validator X05 still passes with orders present.
* **The cart is the order in DRAFT** rather than a separate `carts` table. This gives one
  identity from draft to confirmed order and one version counter.
* **The idempotency key is supplied by the caller** and stored with a request fingerprint,
  instead of keying on the token alone. This distinguishes a retry from a conflicting
  request.
* **No `call_sessions` table in Phase 3.** Sessions belong to the conversational phase;
  schema v5 (Phase 4) adds it with the other call records (AD-10).
* **Separate `confirmation_challenges` table.** It keeps a history of every read-back and
  its fate (consumed, declined, invalidated, expired).

Resolved after the Phase 3 review: a newer inventory snapshot must cover the existing
reservations, or it is rejected as a whole (fail closed, above). Automatic cancellation,
release or re-allocation was deliberately not built.

Still open:

* the authorised workflow for cancelling confirmed orders and releasing stock (it is also
  how a rejected refresh is resolved today, by hand);
* whether a distributor's figure already nets out shipped orders. Nothing records shipments
  yet, so the rule compares with all confirmed reservations;
* a real distributor OMS integration.

Phase 2 recommendations and stock checks read the snapshot only. A suggestion is still
not a reservation: only a confirmation reserves.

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
* **Schema version 3** (Phase 3) adds the order tables of `schema_orders.sql`. **Schema
  version 4** (Phase 3 review) appends three inventory guard triggers to it. **Schema
  version 5** (Phase 4) adds the call records of `schema_calls.sql` (AD-10). The reference
  DDL in `schema.sql` is unchanged since v2, and DDL that is already applied is never
  edited: each version is a new, frozen step.
* **v2 / v3 / v4 → v5 is an in-place, non-destructive migration**,
  `python -m app.data.migrate`, never a rebuild, because order and call data cannot be
  recreated from the workbook. It:
  - refuses any version other than 2, 3 or 4 (5 is a no-op);
  - refuses any object that differs from the frozen schema of the source version
    (`migrations/schema_v2.sql`, plus `v2_to_v3.sql` for v3, plus `v3_to_v4.sql` for v4);
  - refuses a database whose reservations already exceed its snapshot;
  - takes and verifies a backup;
  - applies the remaining frozen steps (`v2_to_v3.sql`, `v3_to_v4.sql`, `v4_to_v5.sql`)
    and the version change in one transaction;
  - before COMMIT, verifies the exact v5 schema, that the content of every pre-existing
    table, orders and reservations included, is unchanged, and that the new tables are
    empty.

  A normal load of a v2, v3 or v4 database is refused with a pointer to the migration.
  The working database was upgraded from v4 to v5 this way (it held no orders or
  reservations; tests cover the migration with orders and reservations present).
* A v1 database (no order data can exist) is upgraded only by the explicit
  `python -m app.data.loader --rebuild`. The rebuild:
  1. refuses if:
     - the database holds unknown tables or views, or triggers other than the current
       schema's (unknown objects are never deleted);
     - any order or call-record table holds a row;
     - it has an unknown version;
     - it fails `integrity_check`;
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
  exactly schema version 5, `schema.sql` + `schema_orders.sql` + `schema_calls.sql`" (X06). Audit outputs contain no
  timestamps, so regenerating them is deterministic and a test fails if they are stale.

## AD-09 Environment

* Python 3.12.3 (the system `python3.12` interpreter) in a project venv `.venv/`.
  System Python is untouched. Python 3.10 (pyenv global) reached end of life in October 2026.
* The developer shell sources ROS 2 Jazzy, which exports `PYTHONPATH` and leaks ROS
  packages into every interpreter, including the venv (pytest tried to auto-load a ROS
  plugin and failed). Run project commands with `env -u PYTHONPATH` (see README).

## AD-10 Call records and do-not-call (Phase 4, schema v5)

Full description: `conversation_design.md` §3, §8 and §11.

* Call outcomes and the structured facts of a call live in their own tables
  (`call_sessions`, `contact_suppressions`, `callback_requests`, `complaints`,
  `escalations`, `market_insights`), written only through `app/services/call_records.py`.
  They are operational records, not workbook data: the loader never writes them.
* **Do-not-call takes precedence over everything.** A retailer may not be called if the
  workbook flag says so *or* a suppression row exists. A suppression is permanent
  (triggers forbid UPDATE and DELETE), cancels the retailer's pending callbacks, and
  triggers refuse new live calls, new callbacks, new orders and the confirmation of an
  open order for that retailer, also for direct SQL. Unconfirmed drafts are cancelled
  through the order engine; confirmed orders and reservations are never touched.
* **A workbook reload cannot erase a suppression**: the loader's upsert leaves call tables
  alone, and the controlled rebuild refuses while any call record exists. Lifting a
  suppression needs an authorised process that does not exist yet.
  `tests/test_dnc_persistence.py` proves it end to end: suppression recorded, the
  original workbook loader run again, suppression intact, next call blocked with zero
  LLM requests.
* Complaints, escalations, callbacks and insights are append-only (a callback may only be
  cancelled). A complaint and its HIGH escalation are written in one transaction.
* **No transcript is stored.** Only outcomes, counters (LLM requests, tokens, tool calls,
  errors) and short summaries (≤ 500 characters) the agent wrote are kept. The model
  history exists in memory for the duration of the call only.

## AD-11 Agent safety boundary (Phase 4)

Full description: `conversation_design.md` §2, §4, §6 and §9.

* **State machine in code.** Ten states (plus `SALES_DECLINED`); only tools change state,
  every change is checked against `TRANSITIONS`, and each tool has an allowlist of
  states. The prompt describes the rules but does not enforce them.
* **Gates before anything personal.** Do-not-call check before the call starts (no model
  request for a blocked retailer); fixed AI-disclosure greeting; identity and permission
  are accepted only when a deterministic classifier agrees with the model; retailer
  context, recommendations and order tools need both.
* **Restricted tool registry.** Allowlist, state check, strict validation, low-confidence
  block for order changes, duplicate suppression within a turn, audit. No tool takes a
  retailer, distributor, price, stock, status or token; the trusted values come from the
  session and the engines. `app/agent` contains no SQL (test-enforced).
* **Two-key, strict confirmation.** A confirmation reaches the Phase 3 engine only when
  the model *and* the deterministic interpreter of the latest retailer words both say
  CONFIRM, after a read-back delivered in an earlier turn. The interpreter accepts only
  an explicit instruction to place the order ("Yes, confirm the order", "Haan, confirm kar
  dijiye", "Bilkul, order place kar do"). A bare yes / OK / theek hai, a hedge, a question
  or silence is UNCLEAR: the challenge stays active and the backend asks an explicit
  follow-up question. A change request ("Yes, but change 10 to 15") is MODIFY, sent to
  the engine as DECLINE so that the Phase 3 contract is unchanged: the token is voided
  and the change goes through the normal cart tools to a fresh read-back. The engine
  (token, cart version, expiry, stock, price) remains the sole authority. The raw token
  stays in the session (`SecretStr`) and never reaches the model, a log or a record
  (test-enforced).
* **Canonical, localized read-back.** The backend renders the read-back from the engine's
  structured summary with deterministic English, Hindi and Hinglish templates (product,
  pack, SKU, quantity, unit billing price, line total, total) and speaks it itself; the
  model never translates or restates a figure. Other languages are refused explicitly
  (`READBACK_LANGUAGE_UNSUPPORTED`), never silently replaced by Hindi or English.
* **Output guards.** Replies claiming an unconfirmed order, promising delivery or a
  discount, or quoting a rupee amount no tool produced are withheld (one corrective round)
  and then replaced by a fixed clarification. A reply that restates read-back figures
  is replaced by the canonical read-back.
* **Fail closed.** The agent refuses to start unless the database is exactly schema v5
  with every trigger and foreign keys enforced. Provider failures keep the call state;
  repeated failures end the call with a fixed message and, for a verified retailer, an
  escalation to a person.
* **Logs** carry tool names, result codes, timings, request IDs, token counts and error
  codes; never utterances, replies, tokens or credentials (test-enforced).

## AD-12 Demo API and turn-based voice (Phase 5)

* **Turn-based browser voice, not telephony.** One recorded utterance per turn,
  REST speech-to-text and text-to-speech, and a text fallback at every turn. This was the
  most reliable way to demonstrate the agent end to end by the deadline. WebRTC,
  streaming and a dialler were left out deliberately (`voice_architecture.md` §11).
* **One channel-neutral agent.** Voice and text both call `CallAgent.handle_turn`; the API
  adds no business logic. A test checks, for every scenario, that the API reproduces the
  scenario runner's replies, final state, outcome and order, identical apart from the
  generated order IDs.
* **Routes hold no SQL.** `CallManager` and the Phase 1-4 services are the only path to
  the database. All SQLite work runs on one worker thread, and each call has its own lock.
* **SIMULATED calls use a private database copy** so scripted demos are reproducible.
  LIVE calls share one database so stock and do-not-call carry across calls.
* **Providers behind protocols.** `SpeechToText` and `TextToSpeech` are protocols, with
  Sarvam adapters and labelled scripted stand-ins. Provider failures map to typed errors
  with `text_fallback`. A TTS failure never fails a turn.
* **No audio retention.** Uploads are processed in memory and dropped; reply audio is
  returned once and not stored.
