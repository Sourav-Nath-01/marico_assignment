# Deliverable B: Technology architecture

This document has three parts:

* **Part 1** describes what is built in this repository.
* **Part 2** is a proposed production architecture for 5 lakh (500,000) calls a day.
* **Part 3** compares the two side by side.

Every statement carries one of these labels:

| Label | Meaning |
|---|---|
| **TESTED (SIMULATED)** | Built, and exercised by automated tests and the browser run with scripted model and speech providers. |
| **RUN LIVE (6 calls)** | Run with real Anthropic and Sarvam credentials on six test calls, 2026-12-10 (`voice_architecture.md` §9c), and tested against fakes. Not measured at volume. |
| **PROPOSED** | Not built and not load-tested: design only. |

The detailed engineering documents remain the reference:

* `docs/business_logic.md`: intelligence and recommendations;
* `docs/order_management.md`: orders, reservation and the outbox;
* `docs/conversation_design.md`: the agent;
* `docs/voice_architecture.md`: voice and the API;
* `docs/architecture_decisions.md`: the decisions behind them.

---

## Part 1: The prototype as built

### 1.1 Stack

| Layer | Technology | Status |
|---|---|---|
| Data | Python 3.12, SQLite (STRICT tables, foreign keys, integrity triggers, schema v5), loaded from the workbook by a strict, idempotent loader | TESTED |
| Business logic | Pure Python domain modules with immutable Pydantic models. Covers due-ness, recommendations, SKU resolution, quantity, stock, pricing, alternatives and cross-sell | TESTED |
| Orders | `OrderService`: cart, deterministic read-back, two-key confirmation, atomic reservation, idempotency, transactional outbox, mock distributor OMS | TESTED |
| Agent | `CallAgent` (`app/agent/`), a manual tool loop over 25 tools (19 strict). It has a state machine enforced in code, deterministic guards, and Anthropic Messages API and scripted providers | TESTED (SIMULATED); Anthropic provider RUN LIVE (6 calls) |
| Speech | `SpeechToText` and `TextToSpeech` protocols, with Sarvam Saaras v4 and Bulbul v3 adapters and scripted stand-ins | Scripted: TESTED. Sarvam: RUN LIVE (6 calls) |
| API | FastAPI with a `CallManager` (per-call lock, one SQLite worker thread) and per-stage latency metrics | TESTED |
| Console | React, Vite and TypeScript. Turn-based voice: one recorded utterance per turn as 16 kHz WAV | TESTED (SIMULATED) in Chrome with a fake microphone |
| Default model | `claude-opus-5-5`, effort `low`. Automatic prompt caching of the growing prefix is enabled by default through `MARICO_AGENT_PROMPT_CACHING` (default 1). It uses top-level `cache_control` with the 5-minute TTL and no explicit breakpoints. Setting the variable to 0 disables it through configuration | RUN LIVE (6 calls): 92.0% of all input tokens were read from the cache over 75 requests |

**What the prototype is not.** These limits apply to everything in Part 1:

* **Recommendations are rule-based, not machine learning.** Due-ness, ranking, quantity and cross-sell are deterministic formulas over the workbook (`business_logic.md` §4–9). No model has been trained, and none should be trained on 100 synthetic retailers. ML is proposed future work (`E_ai_ml_strategy.md`), with these rules as the baseline it must beat.
* **The model decides wording and tool order; code decides facts.** Prices, stock, quantities, totals, eligibility and confirmation all come from deterministic code. The model cannot change them.
* **Real providers are verified on six calls only.** On 2026-12-10 six browser calls ran with real credentials and a real microphone: Saaras transcribed, Claude answered through the tools, Bulbul spoke, and three orders were confirmed (`voice_architecture.md` §9c).
  * Every demo, test and other figure in this repository uses the scripted providers or local fakes.
  * In SIMULATED mode the transcript is a scripted line, and the "speech" is a chime.
* **This is not production telephony.** Voice runs in a browser, one recorded utterance per turn. There is no dialler, no phone network, no streaming speech and no barge-in.
* **Inventory is a snapshot.** Stock is the workbook's `Distributor_Inventory` sheet, loaded once. Reservations are made against that snapshot; no live distributor stock feed exists.
* **"Confirmed" is not "acknowledged".** CONFIRMED means the retailer agreed to the read-back and the order was written, stock reserved and an outbox event recorded, all in one transaction. Delivery to a distributor OMS is a separate, later step. The only receiver is a mock OMS, run by `python -m app.services.order_demo` and the tests, never during a console call.

### 1.2 Components

```
 Browser console (React)                     FastAPI (app/api)                        Phase 1-4 core
 ------------------------                    ------------------                       --------------
 Demo calls / retailers   --- REST --->  routes (no SQL) -> CallManager  ----->  CallAgent.handle_turn
 Speak / Stop & send (WAV)                 audio validation                        |  state machine, guards
 transcript, intelligence,                 STT (Saaras | scripted)                 v
 order, exceptions panels  <-- JSON ---    TTS (Bulbul | scripted chime)      ToolRegistry (25 tools)
                                                                                   |
                                 +-----------------------+------------------------+-------------------+
                                 v                       v                        v                   v
                      Retailer intelligence     OrderService (cart,       CallRecords (DNC,      SQLite schema v5
                      (due-ness, recs, SKU,     read-back, confirm,       callbacks, complaints,  + triggers
                      qty, stock, cross-sell)   reserve, outbox)          escalations, insights)
                                                         |
                                                         v
                                                oms_outbox --> process_outbox --> MockDistributorOms
```

### 1.3 End-to-end call flow (TESTED in SIMULATED mode)

1. **Start (`POST /api/calls/start`).**
   * The retailer's do-not-call status is checked first: the workbook flag, then any recorded suppression.
   * A blocked retailer gets a `BLOCKED` call record. No opening line, speech or model request follows. Tests count zero provider requests.
2. **Opening.** The backend speaks a fixed template: an AI disclosure, then "am I speaking with {retailer}?". The model does not write it.
3. **Identity, then permission.** Both are model tool calls. Each is accepted only when a deterministic classifier agrees with the retailer's latest words. Personalisation is blocked until both gates pass (`conversation_design.md` §3).
4. **Each turn.**
   * Audio is validated, transcribed (or the scripted line is used) and passed to `CallAgent.handle_turn` with its confidence.
   * The model calls tools. The registry checks the allowlist, the state, the strict schema and the confidence, then calls the engines.
   * Output guards check the reply: no rupee amount that is not in a tool result, no confirmation claim, no discount or delivery promise.
   * Text-to-speech runs; in SIMULATED mode this is a chime.
5. **Read-back and confirmation.**
   * The backend renders the read-back from the order engine's structured summary.
   * A deterministic interpreter decides CONFIRM, DECLINE, MODIFY or UNCLEAR from the retailer's words.
   * Only then can the confirmation token be used. The model never sees the token.
6. **End.**
   * One outcome is stored by precedence: do-not-call > wrong party > escalation > confirmed order > callback > …
   * Unconfirmed drafts are cancelled.
   * The console shows the transcript, every tool call with its result code, the order, and the exceptions.

### 1.4 Intelligence flow (TESTED)

```
workbook -> loader -> SQLite --> RetailerContext (current data | purchase summary | stock snapshot, kept apart)
                                   |-> due-ness: LatestOrderAge >= Purchase_Frequency_Days      (business_logic §4)
                                   |-> recommendations: exclude, rank by pressure,
                                   |     suggest min(max(cycle, MOQ), snapshot stock)           (business_logic §5)
                                   |-> cross-sell: dataset tag -> explicit rule -> validated
                                   |     against history and stock                              (business_logic §9)
                                   '-> SKU resolution, quantity normalisation, stock check      (business_logic §6-8)
```

Every figure the agent can quote comes from a tool result. For example, R039 is offered Saffola Oats 1 kg × 7 because the engine computed `ceil(17 × 11 / 30) = 7`. The model does not choose the quantity.

### 1.5 Order flow (TESTED)

`DRAFT → AWAITING_CONFIRMATION → CONFIRMED`, or `CANCELLED` / `EXPIRED` / `NEEDS_REVIEW` (`order_management.md` §1).

Confirmation is one `BEGIN IMMEDIATE` transaction. In order, it:

1. verifies the token hash, expiry and `cart_version`;
2. re-checks stock net of reservations, and prices;
3. inserts the reservations;
4. sets CONFIRMED;
5. consumes the token;
6. records the idempotency key;
7. writes the outbox event.

Any failure rolls back the whole transaction. Races of 2–8 concurrent confirmations confirm exactly the feasible number.

### 1.6 Integration flow (TESTED against the mock OMS)

* **Outbox event.** An `ORDER_CONFIRMED` event (retailer, distributor, lines, prices, totals and a SHA-256 of the payload) is written inside the confirm transaction.
* **Delivery.** `process_outbox` sends pending and failed events, oldest first. It holds no database lock while sending and gives up after `max_attempts` (5).
* **Mock receiver.** The mock OMS is idempotent by `order_id`. It can simulate an outage and a lost acknowledgement.
* **Separate statuses.** The order's business status and its integration status are kept apart. A confirmed order is never described as delivered (`order_management.md` §9–10).
* **Visible record.** The console's Order panel shows the stored `ORDER_CONFIRMED` payload as JSON, with its SHA-256 and delivery state (PENDING, not delivered). This is the structured order record the brief asks for. It is read from `oms_outbox`, not rebuilt for display (`tests/test_api.py` checks that the hash matches the payload).
* **Gaps.**
  * No real distributor OMS exists.
  * The console never delivers the event. A SIMULATED call runs on a private database copy that is deleted when the call ends, so a delivery button would have nothing to deliver to. The delivery path (outage, retry, lost acknowledgement, deduplication) runs in `python -m app.services.order_demo` and `tests/test_oms_outbox.py`.

### 1.7 What was measured (SIMULATED; LIVE on six calls)

| Measure | Value | Source |
|---|---|---|
| Backend time per turn, excluding providers | p50 13 ms, p95 38 ms (145 turns) | `voice_architecture.md` §10 |
| HTTP round trip | text p50 18 / p95 44 ms; voice p50 24 / p95 51 ms | same |
| Model requests per call | mean 12.63, range 3–21 (the 30 scripted calls that reach the model) | `calculations/measured_inputs.json` |
| Retailer turns / tool calls per call | mean 5.0 (1–9) / 8.1 (2–12) | same |
| Input characters sent per call | mean 351,440, of which about 258,000 are the system prompt (6,765 characters) and tool definitions (13,667 characters) re-sent with each of the 12.63 requests | same |
| Characters the agent speaks per call | mean 803, range 209–1,724 | same |
| Database rows written per call | mean 8.87, range 1–20 (inserts only; updates are not counted) | same |
| Browser run (SIMULATED, 2026-12-09) | 13 demos, 10 voice uploads, 74 playbacks, 0 console errors | `docs/screenshots/e2e_result.json` |
| LIVE run (real credentials, 2026-12-10) | 6 calls, 35 voice turns, 75 Claude requests, 3 orders confirmed, 0 provider errors | `voice_architecture.md` §9c |
| LIVE time per voice turn | p50 11.4 s, p95 15.4 s; at p50, speech-to-text 0.47 s, model 4.3 s, text-to-speech 5.4 s | same |

The calls are replayed by `docs/submission/calculations/measure_scripted_calls.py`. They are scripted model responses running through the real orchestrator, tools and engines. That makes the request count, tool count and the characters *sent* real properties of the prototype. A live model may take more or fewer tool rounds, so the counts are a basis for estimates, not a measurement of live use.

LIVE latency and token use have been observed on six calls only (`voice_architecture.md` §9c). Transcription accuracy, and latency and cost at volume, are **unknown** until a pilot measures them (roadmap stage E1).

---

## Part 2: Proposed production architecture for 5 lakh calls a day (PROPOSED)

Nothing in Part 2 is built or load-tested. The figures are estimates from the stated assumptions; they are not measurements. Vendor limits (calls per second, concurrent streams, model rate limits) depend on contracts and must be confirmed with each vendor.

### 2.1 Assumptions

Every figure in §2.2 is recomputed by `docs/submission/calculations/estimates.py` (standard library only) from the values below. "Measured" means measured on the prototype's scripted calls, not on live traffic.

| # | Assumption | Value | Basis |
|---|---|---|---|
| A1 | Connected calls per day | 500,000 | The brief: "5 lakh outlets called in a day", read as 500,000 *connected* calls. If it means 500,000 dialled numbers, connected calls are about 350,000 at A5, and every load figure below scales by 0.7. |
| A2 | Share of calls in the peak two hours | 40% | Illustrative. The synthetic data agrees: 40 of 100 retailers have a 17:00–19:00 calling window. |
| A3 | Average connected call length | 180 s | Illustrative. The prototype has no live call durations. |
| A4 | Calling day | 10:00–19:00 (9 h) | The dataset's calling windows span 10:00–19:00. |
| A5 | Answer rate per attempt | 70% | Illustrative; to be measured in the pilot. |
| A6 | Maximum attempts per outlet per day | 3 | Illustrative policy. |
| A7 | Ring time: unanswered / answered | 30 s / 10 s | Illustrative. |
| A8 | Burst headroom | 1.5× | Allows for uneven arrivals within the peak, retries and failover. |
| A9 | Model requests per call | 12.63 | Measured (SIMULATED). |
| A10 | Tokens per call | about 130,000 input (86% billed as cache reads) and 2,300 output | Measured characters ÷ 3.0 characters per token; 150 thinking tokens per request (assumed), which are output when generated and input on later requests; a 95% cache-hit ratio (assumed, not measured). See `D_business_impact.md` §5.2. |
| A11 | Agent utterances per call | 6 | Measured: 5 retailer turns, each answered once, plus the opening line. |
| A12 | Records and events per call | 28 records, 29 events | Measured basis, defined in §2.2 under "Events". |

### 2.2 Capacity calculations

**Peak arrival rate.**

```
λ_peak = 500,000 × 40% / 7,200 s = 27.8 connected calls starting per second
```

**Concurrent calls at peak.** By Little's law, L = λ × W:

```
L = 27.78 × 180 s = 5,000 concurrent calls
```

* With 1.5× headroom: **7,500 concurrent calls**. This is a capacity figure for calls in progress, not for telephony channels (see below).
* Random variation is small: the Poisson standard deviation is √5,000 ≈ 71.
* Outside the peak, 300,000 calls over 7 h gives 11.9 calls per second, or about 2,140 concurrent.

**Dial attempts.**

```
attempts per outlet           = 1 + 0.3 + 0.3² = 1.39       (stop at an answer or after 3 attempts)
outlets reached               = 1 − 0.3³ = 97.3%
attempts per connected call   = 1.39 / 0.973 = 1.4286 = 1 / 0.70
```

* The attempt cap does not change attempts per connected call, which is 1/0.70 for any cap. The cap changes how many outlets must be scheduled: 500,000 / 0.973 ≈ 514,000 a day.
* That is about 714,000 attempts a day.
* At peak: 27.78 / 0.70 = **39.7 attempts per second**, or 59.5 with headroom. This is the outbound calls-per-second rate the telephony provider must support.

**Telephony channels.** A channel is busy while a call rings as well as while it talks.

| Channel use | Calculation | Channels |
|---|---|---|
| Talking | 27.78/s × 180 s | 5,000 |
| Ringing, then unanswered | (39.68 − 27.78)/s × 30 s | 357 |
| Ringing, then answered | 27.78/s × 10 s | 278 |
| **Total** | | **5,635** (8,452 with headroom) |

**Speech.**

* About 5,000 concurrent streaming speech-to-text sessions (7,500 with headroom).
* Text-to-speech: 27.78 × 6 utterances = **167 syntheses per second** at peak.

**Model.**

* Requests: 27.78 × 12.63 = **351 per second** (526 with headroom); 6.3 million a day.
* Input tokens: about **216 million per minute** at peak, 86% of them cache reads at the assumed 95% hit ratio. That is about 65 billion a day.
* Output tokens, thinking included: about **3.8 million per minute**; 1.1 billion a day.
* These volumes need a capacity agreement with the model provider before launch. Default rate limits cannot be assumed. Whether cache reads count toward input-token limits must be confirmed for the chosen model.

**Events.** An event is published for every record a call persists, plus one when the call ends. Per call, from the measurement:

| Record | Per call | Basis |
|---|---|---|
| Domain rows: call session, orders, lines, reservations, idempotency, outbox, order events, callbacks, complaints, suppressions | 8.87 | Measured inserts on the prototype's tables |
| Transcript utterances (retailer turns, agent replies, opening) | 11 | 2 × 5 turns + 1. The prototype keeps these in memory; production would store them. |
| Tool-call audit records | 8.1 | Measured tool calls. The prototype keeps these in memory. |
| Call ended | 1 | |
| **Total** | **28.97** | |

27.78 × 28.97 = **805 events per second** (1,207 with headroom); 14.5 million a day.

**Database writes.** The same records, without the call-ended event: 27.97 per call, so **777 inserts per second** at peak (1,165 with headroom) and 14 million rows a day. At an assumed 1 KB per row before indexes, that is about 14 GB a day. This is a lower bound: the measurement counts inserts, not updates. Of the total, the prototype itself writes only the 8.87 domain rows per call (246 per second). No audio is stored, as in the prototype.

**Orders.** The connected-call conversion rate is assumed for illustration at 10%, 20% or 30%:

| Conversion | Orders per day | Peak orders per second |
|---|---|---|
| 10% | 50,000 | 2.8 |
| 20% | 100,000 | 5.6 |
| 30% | 150,000 | 8.3 |

**Latency budget.**

* The prototype makes about 2.5 *sequential* model requests per retailer turn (12.63 requests over 5 turns).
* A proposed target of p95 ≤ 1.5 s from the end of the retailer's speech to the first agent audio cannot be met with 2.5 sequential round trips.
* Production must therefore:
  * pre-compute context and recommendations before dialling, and pass them into the call state;
  * reduce the number of tool rounds;
  * stream the model's output and the speech synthesis.

**Reconciliation with the figures reported earlier.** Each figure was recomputed rather than carried over.

| Figure reported earlier | Recomputed | Derivation | Verdict |
|---|---|---|---|
| 40 attempts per second | 39.7 | 27.78 connected calls per second ÷ 0.70 answer rate | Supported (rounded) |
| 5,635 channels | 5,635 | 5,000 talking + 357 unanswered ringing + 278 answered ringing | Supported. With headroom it is 8,452. |
| 7,500 capacity | 7,500 | 5,000 concurrent calls × 1.5 | Supported, as *concurrent calls*. It is not the channel count; channels with headroom are 8,452. |
| 350 requests per second | 351 | 27.78 × 12.63 measured requests per call | Supported |
| 556 events per second | 805 | 27.78 × 28.97 records and events per call | **Corrected.** 556 came from an assumed 20 events per call. The measured basis gives 28.97. |
| 550 inserts per second | 777 | 27.78 × 27.97 | **Corrected**, for the same reason |
| 100,000 input tokens per call | about 130,000 | 351,440 characters ÷ 3.0 characters per token, plus earlier thinking carried as input (150 tokens per request) | **Corrected.** The earlier 3.5 characters per token did not allow for the larger 4.7+ tokenizer, and earlier thinking was not counted as input. |

### 2.3 Target architecture

```
           Nightly batch (per business date)                         Compliance data
 SQL/ERP -> eligibility: due ∧ ¬DNC ∧ window ∧ stock    <----------  DNC registry scrub, suppressions,
           -> precomputed context + recommendations (cache)            consent records
                        |
                        v
 Campaign scheduler --> dial queue (per calling window, priority: callbacks > due; retries delayed)
                        |  pacing: min(free channels, agreed attempts/s), per-outlet attempt cap
                        v
 CPaaS / SIP trunk <--> Media bridge (8 kHz audio, voice-activity detection, barge-in) <--> streaming STT / TTS
                                        |
                                        v
                    Agent workers (stateless; CallAgent per call; session in Redis + Postgres)
                        |             |                         |
                        v             v                         v
               LLM gateway       Domain services           Human escalation queue
               (rate limits,     (intelligence, orders,    (callbacks, complaints,
               fallback model,   call records)             live transfer for HIGH)
               per-call budget)       |
                                      v
                         PostgreSQL (primary + standby + replicas, partitioned by day)
                                      |  transactional outbox
                                      v
                         Event bus (partitioned by retailer_id) --> OMS adapters per distributor
                                                                --> analytics / CRM / dashboards
 Observability: one trace ID per call across telephony -> STT -> agent -> model -> TTS; metrics; alerts
```

### 2.4 Components (all PROPOSED)

| Component | Design | Sizing (from §2.2) |
|---|---|---|
| **Campaign scheduler and dial queue** | Nightly eligibility per business date: due, not do-not-call, inside the calling window, usual SKUs in stock, no recent call (AD-02). Requested callbacks go first, but never ahead of compliance gates (AD-02 callback priority). Separate delayed queues hold retries and callbacks. The dispatcher paces dialling to free channels and the agreed calls per second. | About 714,000 attempts a day. The 17:00–19:00 bucket holds about 286,000 attempts. The queue holds the full day's list (well under a million small items). |
| **Telephony and media** | A CPaaS or SIP trunk with number masking. A media bridge streams 8 kHz audio to speech recognition and plays synthesised speech. Voice-activity and end-of-turn detection, and barge-in. Calls are recorded only with consent. | About 8,450 channels and about 60 attempts per second at peak with headroom. Bridge instances are a planning figure (about 500 streams each, so about 17 plus spares) to be replaced by load-test results. |
| **Speech** | Streaming speech-to-text and text-to-speech behind the existing protocols. Each language is enabled only after end-to-end testing. A second vendor serves as failover. | About 5,000 concurrent recognition streams (7,500 with headroom) and 167 syntheses per second. |
| **Agent workers** | Stateless async workers, each running one `CallAgent` per call. Session state is checkpointed so that a worker failure can resume or close a call cleanly. Workers run in at least two availability zones. | Planning figure of 100 concurrent calls per worker, so 75 workers plus spares. To be replaced by load-test results. |
| **LLM gateway** | Holds the credentials, rate-limits per tenant and model, enforces per-call request and token budgets, and routes to a fallback model on refusal or outage. Records usage per call (already stored in the prototype). The deterministic fallback text is already built. | 351 requests per second (526 with headroom). Reducing requests per call from 12.63 cuts load and cost in proportion. |
| **Database** | PostgreSQL: a primary with a synchronous standby, plus read replicas for dashboards. Call tables are partitioned by day. Reservations use row-level locks per distributor-SKU (`SELECT … FOR UPDATE`) instead of SQLite's single writer. The schema, triggers and idempotency rules carry over. | About 777 inserts per second at peak (1,165 with headroom); about 14 GB a day. Order writes are small (≤ 8.3 orders per second). |
| **Cache** | Redis. It holds the precomputed retailer context and recommendations per business date, the catalogue and calling windows. Do-not-call status is **not** served from cache: the database is checked again at dial time and at call start. Stock is never cached for confirmation, which always re-checks inside the transaction. (Prompt caching is separate, at the model provider. Today only the tool definitions are identical across calls, because the system prompt names the retailer in its first lines. Moving those lines after the static text is a cost optimisation: `D_business_impact.md` §6.) | 500,000+ contexts a day. |
| **Event processing** | The outbox relay publishes to a partitioned event log keyed by `retailer_id`. Consumers handle the OMS per distributor, analytics, the callback scheduler and CRM. All consumers are idempotent on `order_id` or `event_id`, as the mock OMS already is. | 805 events per second (1,207 with headroom); 14.5 million a day; 7-day retention. |
| **Orders (asynchronous delivery)** | Confirmation stays synchronous and transactional, inside the call, exactly as built: validate, reserve, set CONFIRMED and write the outbox event in one transaction. Submission to the distributor is asynchronous: the outbox relay delivers the event, and the order shows PENDING_SUBMISSION until the OMS acknowledges it. The agent never tells the retailer that an order is with the distributor (AD-12). | 2.8–8.3 confirmations per second at peak; each holds a write transaction for milliseconds. |
| **Distributor OMS adapters** | One adapter per distributor system, behind the `DistributorOms` interface the mock implements. Each maps the canonical payload to the distributor's format, records the acknowledgement, and moves failures to an operator queue after `max_attempts`. | Number of distributors × their own limits. |
| **Idempotency** | Every boundary is safe to repeat. Dial attempts carry an attempt ID, so a scheduler retry cannot ring the same outlet twice. Confirmation takes an idempotency key: the same key and request replays the stored response, and a used token with a new key returns `ALREADY_CONFIRMED` without creating anything (built, `order_management.md` §7). Outbox events carry `event_id`, and OMS delivery deduplicates on `order_id` (built against the mock). Event consumers store processed `event_id`s. | — |
| **Observability** | One trace ID per call across every stage. Per-stage latency (the prototype already records `stt_ms`, `llm_ms`, `agent_ms`, `tts_ms`, `total_ms`). Dashboards: answer rate, permission rate, conversion, escalation rate, do-not-call requests, provider errors, p95 latency per stage, tokens and cost per call. Alerts on error rates and latency. Logs carry no personal data (as in the prototype). | — |
| **Retries** | See §2.5. | — |
| **Human escalation** | Complaints (HIGH severity) and requests for a person are transferred live while agents are available; otherwise they become a callback within a service level. Other exceptions go to a work queue (already recorded as `PENDING_HUMAN_SCHEDULING` in the prototype). | Formula: escalations × handling minutes ÷ productive minutes per person-day. At an illustrative 5% escalation rate and 6 minutes each, that is 25,000 escalations and about 476 person-days a day. Live transfer of all of them at peak would need about 500 concurrent people, which is why only HIGH-severity cases are transferred live. |
| **Security and compliance** | A secrets manager for all keys (none in code, as in the prototype). Encryption in transit and at rest. Role-based access and an audit trail for lifting a suppression or releasing a reservation. Data-retention limits. Telecom (TRAI commercial-communication) and data-protection (DPDP Act) obligations: **to be confirmed with legal**. This document asserts no specific rule. | — |

### 2.5 Retries and failure handling

| Failure | Handling | Status |
|---|---|---|
| Unanswered or busy | Retry later within the same calling window, up to the attempt cap, with jitter | PROPOSED |
| Model timeout, 429 or 5xx | SDK retries (2) and a per-call deadline, then a deterministic fallback text; the call can end politely | TESTED against fakes; not triggered in the live run (every request succeeded at the first attempt) |
| Speech provider error | Typed error with a text fallback (browser); production would fail over to a second vendor or a callback | Fallback BUILT; failover PROPOSED |
| OMS outage or lost acknowledgement | Outbox retries up to `max_attempts`; the idempotent receiver prevents duplicates; exhausted events are listed for an operator | TESTED (mock) |
| Confirmation race or stock change | `STOCK_CHANGED` / `PRICE_CHANGED`, then a fresh read-back; there is never a partial order | TESTED |
| Worker crash mid-call | Today the call ends and the Phase 3 expiry cleans up unconfirmed drafts. Production would add checkpointed sessions and clean close-out | Cleanup TESTED; checkpointing PROPOSED |

### 2.6 What changes from the prototype and what stays

* **Stays:**
  * the domain engines;
  * the confirmation contract;
  * the tool registry and guards;
  * the call-records model with its do-not-call precedence;
  * the outbox pattern.

  The channel changes, but `CallAgent.handle_turn` does not (`voice_architecture.md` §11).
* **Changes:**
  * SQLite → PostgreSQL;
  * in-process sessions → durable sessions and horizontal workers;
  * browser turn-based voice → telephony with streaming speech;
  * mock OMS → per-distributor adapters;
  * the per-retailer recording of callbacks → a real scheduler.

---

## Part 3: Implemented versus proposed

| Capability | Status | Evidence |
|---|---|---|
| Due-ness, recommendations, cross-sell, SKU / quantity / stock rules | TESTED | `tests/test_replenishment_due.py`, `test_recommendations.py`, `test_cross_sell.py`, `test_sku_resolver.py`, `test_quantity.py`, `test_inventory.py`; `business_logic.md` |
| Cart, read-back, strict confirmation, atomic reservation, idempotency | TESTED | `tests/test_order_*.py`, `tests/test_agent_confirmation.py`, `tests/test_agent_readback.py` |
| Outbox → mock OMS with retries and dedup | TESTED (mock only) | `tests/test_oms_outbox.py`; `order_management.md` §9 |
| Structured order record (outbox payload, SHA-256, delivery state) shown in the console | TESTED (API and SIMULATED browser run) | `tests/test_api.py`, `tests/test_oms_outbox.py`; `docs/screenshots/16_order_record_json.png` |
| Agent state machine, 25 tools, guards | TESTED (SIMULATED) | `tests/test_agent_*.py`; `tests/test_api_demos.py` replays all 31 scripted scenarios, including the 19 workbook Call_Scenarios |
| Do-not-call before any request; DNC cancels callbacks | TESTED | `tests/test_dnc_persistence.py`, `tests/test_callback_scenario.py` |
| Anthropic provider (live model) | RUN LIVE (6 calls) | 75 requests with real credentials, 2026-12-10 (`voice_architecture.md` §9c); the real `anthropic` SDK over a mock HTTP transport (request shape, credentials, errors): `tests/test_live_voice_path.py`, `tests/test_agent_provider.py` |
| Sarvam speech-to-text / text-to-speech | RUN LIVE (6 calls) | 35 transcriptions and 41 syntheses with real credentials, 2026-12-10, all HTTP 200; tested against a fake server |
| LIVE voice path: microphone → STT → agent → TTS → playback | RUN LIVE (6 calls) | six browser calls with a real microphone and three confirmed orders (`voice_architecture.md` §9c); API level with real adapters and SDK against fakes (`tests/test_live_voice_path.py`); one browser run against local fakes (`frontend/scripts/e2e_live_fake.mjs`). No credentials refused with `LLM_NOT_CONFIGURED`; no scripted fallback in LIVE |
| Browser console, turn-based voice | TESTED (SIMULATED; scripted transcription, chime playback) | `frontend/scripts/e2e.mjs`, all 13 demos, 2026-12-09; `docs/screenshots/` |
| Configuration | TESTED | `backend/app/settings.py`: every variable validated at startup and listed in `.env.example`; `tests/test_settings.py` |
| Voice languages | Hindi, English, Hinglish only; Hindi and English also run live | `voice_architecture.md` §3 |
| Order read-back and confirmation languages | English, Hindi, Hinglish; others refused | `conversation_design.md` §7 |
| Telephony, dialler, streaming speech | PROPOSED | — |
| Campaign scheduler, callback scheduling | PROPOSED (recording side built) | AD-02 |
| PostgreSQL, Redis, event bus, durable sessions | PROPOSED | — |
| Real distributor OMS | PROPOSED | — |
| Load at 5 lakh calls a day | PROPOSED, not load-tested | §2.2 is arithmetic only |
| Machine-learning recommendation, forecasting, bandits, fine-tuning, RAG, model-artefact registry | NOT BUILT; proposed with entry criteria. No trained models or weights exist | `E_ai_ml_strategy.md` |
