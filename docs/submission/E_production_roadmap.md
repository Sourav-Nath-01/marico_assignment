# Deliverable E: Production roadmap

## Starting point (2026-12-09)

**Built and tested with scripted providers** (`B_architecture.md` Part 3):

* the data layer;
* rule-based retailer intelligence;
* the order engine, with the outbox and a mock OMS;
* the conversational agent;
* the demo API;
* a browser console with turn-based voice.

**Not done:**

* Live Anthropic and Sarvam requests have been made on six test calls only (2026-12-10, `../voice_architecture.md` §9c). Nothing has been measured at volume.
* There is no telephony, scheduler, real OMS or production database.
* No machine-learning model exists. The ML work in stages E4–E6 is specified in `E_ai_ml_strategy.md`, which is part of this deliverable.

**How to read the stages.**

* A stage ends only when **every** exit criterion is met.
* Thresholds are proposed starting values for Marico to confirm.
* Durations are planning estimates. E4 can start only when E3's pilot has produced data; E6 can run alongside E4–E5.
* Each stage has a rollback that returns to the previous, proven state. The rule-based engine and the deterministic order path stay in service throughout, as the fallback for every model introduced later.

---

## Stages

### E1: Real providers and live voice validation (about 3 weeks)

**Objective.** Find out how the prototype behaves with the real model and real speech, and replace the estimates in `D_business_impact.md` with measurements.

**Required work**

* Run the scenario runner against the live model (`--provider anthropic`) and the Sarvam tests (`MARICO_RUN_LIVE_TESTS=1`) in a test account, with spending limits.
* Count tokens on the recorded request snapshots with Anthropic's token-counting endpoint, then record `usage` on live calls.
* Build the evaluation set:
  * the 19 workbook Call_Scenarios;
  * the Phase 4 test cases;
  * demos D01–D03;
  * at least 200 paraphrased retailer turns in Hindi, English and Hinglish, recorded by people as audio.
* Compare `claude-opus-5-5`, `claude-sonnet-5-5` and `claude-haiku-5-5` at more than one effort level on the same set.
* Re-verify the packaged wheel in a clean environment (last verified at 0.1.0).

**Data and infrastructure prerequisites**

* Test accounts and keys held in a secrets manager.
* Consent from the people recording the evaluation audio.
* Synthetic data only: no real retailer is called in E1.

**Exit criteria**

* Every invariant holds in 100% of evaluation calls: no false confirmation claim, no discount or delivery promise, no rupee amount without a tool source, no order without explicit confirmation, and do-not-call blocks before any request.
* Every scenario's structured checks pass in REAL mode. A failing scenario is fixed, or recorded as a known limitation that Marico accepts.
* Product and quantity accuracy on recorded audio ≥ 95% after the read-back, and the read-back catches 100% of the remaining errors before confirmation.
* Measured tokens, requests, cost per call and p95 model latency per turn are published, and the model choice is recorded with its evaluation results.

**Risks and rollback**

* *Risk:* the live model takes more tool rounds than the scripts, raising cost and latency. *Response:* reduce rounds before E3 by pre-computing context.
* *Risk:* recognition accuracy on code-mixed speech is too low. *Response:* tighten the read-back and confirmation rules, or limit the first pilot to languages that pass.
* *Rollback:* none needed; nothing is in production. SIMULATED mode stays the default.

### E2: Data capture, monitoring and campaign infrastructure (about 5 weeks)

**Objective.** Build the records and controls that every later stage depends on: who was eligible, who was called, what was offered, what happened, and what it cost.

**Required work**

* **Production store.** Move from SQLite to PostgreSQL, with row-level reservation locks. The schema, triggers and idempotency rules carry over.
* **Campaign scheduler.**
  * Eligibility per business date: due, not do-not-call, inside the calling window, usual SKUs in stock, no recent call (AD-02).
  * National DND registry scrub before every dial list.
  * Scheduling of requested callbacks, which today are only recorded.
  * A randomised **holdout** of outlets that gets the usual channel only.
* **Data capture.**
  * Call outcomes (already stored).
  * Every offer shown, with its rank, score and outcome (exposure logging).
  * Consented, retention-limited transcripts.
  * Daily distributor invoices, to measure orders outside the call.
* **Monitoring.** Dashboards and alerts for answer rate, permission rate, conversion, escalation, opt-outs, provider errors, p95 latency per stage, and tokens and cost per call (`B_architecture.md` §2.4).
* **Security.** Role-based access, an audit trail for lifting suppressions and releasing reservations, encryption, and retention limits.

**Data and infrastructure prerequisites**

* E1 complete.
* Data-sharing agreements for invoice data and the DND registry.
* A legal position on consent, recording, AI disclosure and calling hours.

**Exit criteria**

* All existing tests pass on PostgreSQL. The concurrency race tests (2–8 parallel confirmations) still confirm exactly the feasible quantity.
* In a 10,000-number seeded test, no DND-registered or suppressed number is dialled.
* A scheduled callback is never dialled after a later do-not-call request, including across scheduler restarts.
* Every offer is logged with exposure, rank and outcome in a replay of all scripted calls.
* Holdout assignment is random and stable, checked by a balance test on outlet attributes.
* A security review has no open high-severity finding.

**Risks and rollback**

* *Risk:* the invoice feed is late or incomplete, so incremental impact cannot be measured. *Response:* E3's pilot does not start without it.
* *Rollback:* the scheduler can be switched off per region. Calls stop; no data is lost.

### E3: Telephony, queueing and OMS, then a controlled pilot (about 10–12 weeks)

**Objective.** Put the agent on the phone network, deliver orders to real distributors, and measure real business effects in a pilot with a holdout.

**Required work**

* **Telephony.** A CPaaS or SIP provider; a media bridge with 8 kHz audio, voice-activity and end-of-turn detection, and barge-in; streaming speech-to-text and text-to-speech.
* **Queueing.** A durable dial queue with calls-per-second pacing, the per-outlet attempt cap and attempt IDs, so a retry cannot ring an outlet twice.
* **Durable sessions.** Checkpointed sessions, so a worker failure resumes or closes a call cleanly.
* **Latency.** Pre-compute the retailer context and recommendations before dialling, to cut tool rounds.
* **OMS.** Replace `MockDistributorOms` with an adapter per distributor system. Keep the outbox payload and idempotency key. Add acknowledgement handling, daily reconciliation, and an authorised cancellation workflow.
* **Pilot.** One region, Hindi and English, 1–2 distributors, a few thousand outlets, and the E2 holdout. People review a sample of calls.

**Data and infrastructure prerequisites**

* E2 complete.
* Telephony contract and numbers; distributor API access and test environments.
* Legal sign-off on the AI disclosure, consent, recording and calling-hour rules.

**Exit criteria**

* p95 time from the end of the retailer's speech to the first agent audio ≤ 1.5 s on 500 test calls, and barge-in stops agent audio within 300 ms.
* In 10,000 test orders with injected outages and lost acknowledgements: 0 lost and 0 duplicated orders. Reconciliation matches 100% of orders daily.
* Killing a worker mid-call loses no confirmed order and leaves no partial order, in 100 injected restarts.
* From the pilot:
  * measured values replace every assumption in `D_business_impact.md` (answer rate, permission rate, conversion, incremental share, cross-sell acceptance, escalation rate, cost per order);
  * incremental order value against the holdout is estimated with a confidence interval;
  * complaint and opt-out rates are at or below thresholds agreed in advance;
  * zero do-not-call violations, and zero orders confirmed without explicit confirmation, on review.

**Risks and rollback**

* *Risk:* retailers object to AI calls. *Response:* opt-out rates are a stop condition, not a metric to optimise.
* *Risk:* a distributor's OMS is unreliable. *Response:* orders stay PENDING_SUBMISSION and reach an operator queue; the retailer is never told an order was delivered.
* *Rollback:* a per-region kill switch returns the pilot outlets to the usual channel.

### E4: LightGBM recommendation and demand-forecasting pilots (about 8–10 weeks)

**Objective.** Find out whether a learned ranking and a demand forecast beat the current rules on real outcomes. The rules stay in production until a model is proven. Design: `E_ai_ml_strategy.md` A and B.

**Required work**

* Train a LightGBM next-best-product ranker on the E2–E3 exposure, order and invoice data, with a temporal split.
* Train 7- and 30-day demand forecasts per outlet and SKU, against a seasonal or frequency baseline.
* Run both in **shadow**: the model scores every call, but the rules still decide. Then run an A/B test on a random share of outlets.
* Keep every deterministic check after the model: stock, MOQ, do-not-call, price, pack and policy.

**Data and infrastructure prerequisites**

* At least 6 months of order history for the pilot outlets, plus the E3 exposure logs (the synthetic data is not enough; see the strategy document).
* A feature store, a model registry and offline evaluation jobs.

**Exit criteria**

* Offline: Recall@K and NDCG@K above the rule-based baseline on a held-out later period, by a margin agreed in advance. Forecast WAPE below the seasonal or frequency baseline.
* Online: A/B incremental conversion or order value above control, with a confidence interval that excludes zero, and no rise in complaints, stock-outs or returns.

**Risks and rollback**

* *Risk:* the model learns from what the rules showed (exposure bias). *Response:* log propensities, and keep a small random exploration share.
* *Rollback:* a flag returns ranking to the rules for all outlets at once.

### E5: Bandit offer experiments and personalisation (about 8 weeks)

**Objective.** Choose which validated offer to make, and when, by learning from outcomes, within fixed business guardrails. Design: `E_ai_ml_strategy.md` C.

**Required work**

* A contextual bandit that chooses among offers the rules have already validated (cross-sell, trade-up, quantity suggestion), using retailer context.
* Reward: incremental contribution, net of returns, from the E2 data.
* Controlled exploration, off-policy evaluation of every new policy before it runs, and per-retailer offer frequency caps.

**Data and infrastructure prerequisites**

* E4 shadow logging, with propensities.
* Margin data per SKU from Marico, so the reward is contribution rather than revenue.

**Exit criteria**

* Off-policy estimate above the current policy before any live exposure.
* Live: incremental contribution above the fixed policy, with no rise in opt-outs or complaints.
* The guardrails hold in 100% of audited calls: the bandit never selects an offer that fails do-not-call, price, inventory or policy checks.

**Risks and rollback**

* *Risk:* the bandit over-offers to responsive retailers. *Response:* frequency caps, and opt-out as a hard constraint.
* *Rollback:* return to the fixed offer policy.

### E6: Model optimisation, RAG and fine-tuning evaluation (about 6–8 weeks, alongside E4–E5)

**Objective.** Reduce cost per correct order without losing quality, and add grounded product knowledge. Design: `D_business_impact.md` §6 and `E_ai_ml_strategy.md` D and E.

**Required work**

* Benchmark cheaper models and routing by call type on the E1 evaluation set, extended with pilot transcripts.
* Share the static prompt prefix across calls, trim the tools per state, and bound the history.
* RAG for product information, FAQs, policies and promotion terms only, with approval, versioning and freshness checks. Structured facts stay with tools.
* Evaluate fine-tuning only if prompting, model choice, tools and retrieval have failed a measured target, and only on consented, labelled real conversations.

**Data and infrastructure prerequisites**

* The E1 evaluation set, extended with corrected pilot transcripts.
* An approved document set for RAG, with an owner for each source.

**Exit criteria**

* A cheaper configuration is adopted only if order accuracy and policy violations are no worse than the current model on the held-out set, and cost per correct confirmed order falls.
* RAG answers cite an approved, current source in 100% of audited cases, and never state a price, stock level or promotion that tools did not return.

**Risks and rollback**

* *Risk:* a cheaper model fails on rare, high-stakes turns. *Response:* route those to the stronger model, and watch policy violations by call type.
* *Rollback:* the model choice is configuration (`MARICO_AGENT_MODEL`), so it can return to the previous model at once.

### E7: Optional multi-agent design, and large-scale rollout (about 8–12 weeks to full volume)

**Objective.** Reach 5 lakh connected calls a day safely. Adopt a multi-agent design only if a benchmark shows it beats the single agent. Design: `E_ai_ml_strategy.md` F.

**Required work**

* Load-test each step at 1.5× its peak, using the `B_architecture.md` §2.2 profile (40% of traffic in two hours).
* Ramp the share of target volume: **1% → 5% → 25% → 50% → 100%** (5,000 → 500,000 connected calls a day).
* Capacity agreements for model, speech and telephony that cover the next step.
* Optionally, benchmark a multi-agent design against the single agent on the same evaluation set.

**Data and infrastructure prerequisites**

* E3 complete. Any E4–E6 changes either proven or switched off.
* Cost-per-call budget set from E3's measured values.

**Exit criteria (each ramp step)**

* Service-level objectives hold for 7 consecutive days: p95 time to first audio, error rate, order-acknowledgement time and escalation backlog.
* The 1.5× load test passes with no data errors.
* Cost per call stays within budget.
* Multi-agent, if tested, is adopted only if it improves task success or order accuracy with no worse latency, cost or policy violations.

**Risks and rollback**

* *Risk:* a provider's capacity fails at peak. *Response:* pacing drops the dial rate before calls fail; a second speech vendor takes over.
* *Rollback:* step back to the previous ramp level; the kill switch stops dialling within one minute.

---

## Work that runs through every stage

| Theme | What it requires |
|---|---|
| **Regional languages** | Each language needs tested speech-to-text and text-to-speech, native-speaker-reviewed templates for the opening, read-back and confirmation (refused today with `READBACK_LANGUAGE_UNSUPPORTED`), classifier lexicons, and number handling. Order: Tamil (15% of the synthetic retailers), then Gujarati, Marathi and Telugu (10% each), then the rest. Bulbul does not list Assamese, so it needs another tested voice or a human callback (AD-04). Exit per language: E1-level accuracy on at least 200 native-speaker turns, sign-off on every fixed text, and a shadow period with zero confirmation errors. |
| **Security** | Secrets in a secrets manager (no key in code, as today); encryption in transit and at rest; role-based access; audit trails; regular reviews with no open high-severity finding. |
| **Privacy** | Data minimisation; consent before recording; retention limits for transcripts and audio; personal data kept out of logs (as today) and out of model training unless consented. DPDP Act obligations to be confirmed with legal. |
| **Do-not-call** | Checked at list build, at dial time and at call start; a request during a call suppresses the number at once and cancels pending callbacks (built). No model, bandit or scheduler can override it. Target: zero violations. |
| **Escalation** | Live transfer for HIGH-severity complaints and requests for a person; a callback within a service level for the rest; staffing sized from the measured escalation rate (`D_business_impact.md` §7). |
| **Load testing** | Every stage that changes the call path repeats the 1.5× peak test before it ships. |
| **Reliability** | Idempotency at every boundary; retries with limits; failover for speech and telephony; one trace ID per call; alerts on error rates and latency. |

---

## Current limitations and where they are resolved

| Limitation (today) | Impact | Resolved in |
|---|---|---|
| Live mode run on six test calls only | Behaviour, latency and cost are seen on a handful of calls; accuracy and cost at volume are unknown | E1 |
| SIMULATED speech-to-text returns the script's next line; it does not listen | The browser demo proves the audio path and the agent logic, not recognition | E1 (live Sarvam), E3 |
| SIMULATED text-to-speech plays a chime, not a voice | Voice quality is unverified, Hinglish pronunciation included | E1, E3 |
| Turn-based browser voice, not telephony | No phone calls, no barge-in, no streaming | E3 |
| 12.63 model requests per call; about 2.5 sequential requests per turn | High model cost and per-turn latency | E1 (measure), E3 (pre-compute context), E6 (optimise) |
| Recommendations are rules, not a learned model | Ranking cannot improve from outcomes | E4, if a model beats the rules |
| Read-back and confirmation only in English, Hindi and Hinglish | Retailers who speak only a regional language cannot confirm an order (about 70% of the synthetic retailers prefer one) | Cross-cutting: regional languages |
| The calling window is shown, with an open or closed badge, but does not gate a demo call | The demo can start a call at any hour. Do-not-call is always enforced | E2 (scheduler) |
| No campaign scheduler; callbacks are recorded, not scheduled | People must act on every callback | E2 |
| SQLite, a single process, at most 8 active calls, sessions lost on restart | Cannot scale; a restart ends calls | E2 (PostgreSQL), E3 (durable sessions) |
| Mock OMS only; the console shows the order record but never delivers it | No real distributor receives orders | E3 |
| No upsell beyond the validated rules (Parachute trade-up, quantity suggestion) | Order-value uplift comes only from recommendations and the validated cross-sell rules | E5 |
| Inventory is a dated snapshot (2026-11-20), not live | Stock is re-checked at confirmation against the snapshot only | E3 (distributor stock feed) |
| Confirmation needs an explicit phrase ("Haan, confirm"); a bare "haan" is not enough | Safer, but adds a turn | E3 pilot (measure the drop-off) |
| Callback-time and language detection are lexicon-based | Unusual phrasings are left uninterpreted or detected wrongly | E1, regional languages |
