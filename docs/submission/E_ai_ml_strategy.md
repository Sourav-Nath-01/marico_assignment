# Deliverable E, part 2: AI and machine-learning strategy

> **Nothing in sections A–G is implemented.** It is future work, attached to roadmap stages E4–E7 (`E_production_roadmap.md`). The prototype uses an LLM for conversation and tool calling, and **deterministic rules** for every business decision. No model has been trained or fine-tuned, and the repository contains no model weights or checkpoints (§1a).

## 1. What the prototype uses today, and why nothing is trained yet

| Decision | Today | Learned alternative proposed here |
|---|---|---|
| When to call | Rule: due when days since the last order ≥ purchase frequency (`business_logic.md` §4) | B: demand forecast |
| What to recommend | Rule: rank overdue SKUs by pressure, exclude out-of-stock and non-history SKUs | A: LightGBM ranker |
| How much | Rule: `min(max(ceil(avg monthly × cycle / 30), MOQ), stock)` | B: forecast, still capped by MOQ and stock |
| When to cross-sell | Rule: dataset tag, explicit rule, validated against history and stock | C: contextual bandit over validated offers |
| How to talk | LLM (`claude-opus-5-5`) with 25 tools, a state machine and output guards | D: model choice and, only if justified, fine-tuning; E: RAG for product knowledge |
| How the work is split | One agent; deterministic services do the specialist work | F: optional multi-agent design |

### 1a. Models and parameters in the prototype (checked against the source, 2026-12-09)

| Component | What it is | Code | Configured by |
|---|---|---|---|
| Conversation and tool calling | Hosted LLM: Anthropic Messages API, `claude-opus-5-5` by default, effort `low`, prompt caching on, 25 tools (19 strict) | `backend/app/agent/anthropic_provider.py` | `MARICO_AGENT_MODEL` (checked against the `claude-…` ID pattern), `MARICO_AGENT_EFFORT`, `MARICO_AGENT_MAX_TOKENS`, `…_TIMEOUT_SECONDS`, `…_MAX_RETRIES`, `…_MAX_TOOL_ROUNDS`, `…_PROMPT_CACHING` |
| Speech-to-text | Hosted model: Sarvam Saaras `saaras:v4` (REST, one utterance ≤ 30 s) | `backend/app/voice/sarvam.py` | `SARVAM_STT_MODEL` (pattern `saaras:vN`), `SARVAM_TIMEOUT_SECONDS`, `SARVAM_MAX_RETRIES` |
| Text-to-speech | Hosted model: Sarvam Bulbul `bulbul:v3`, speaker `shubh` | `backend/app/voice/sarvam.py` | `SARVAM_TTS_MODEL`, `SARVAM_TTS_SPEAKER`, `SARVAM_TTS_PACE`, `SARVAM_TTS_SAMPLE_RATE` |
| Product matching | Alias table plus `difflib` string similarity (cutoff 0.8); ambiguous or unknown → ask, never guess | `backend/app/domain/sku_resolver.py`, `sku_aliases.json` | fixed in code |
| Due-ness, ranking, quantity, cross-sell | Deterministic formulas and rules (`business_logic.md`); at most 3 primary suggestions; a 30-day month | `backend/app/domain/` | fixed in code |
| Low transcript confidence | Order changes refused below 0.6 | `backend/app/agent/` | `MARICO_AGENT_LOW_CONFIDENCE`, bounded to 0.3–0.95 |
| SIMULATED stand-ins | Scripted model, scripted transcript (the script's next line), chime | `scripted_provider.py`, `app/voice/scripted.py` | SIMULATED mode only; refused in LIVE calls |

**No trained artefacts.** There are no weights or checkpoints (`*.pkl`, `*.pt`, `*.onnx`, `*.joblib`, `*.safetensors`, `*.ckpt`, `*.h5`) in the repository. The backend's dependencies are `anthropic`, `openpyxl`, `pydantic`, `fastapi`, `uvicorn`, `python-multipart` and `httpx`, none of them an ML library. The only learned models involved are the three hosted ones above, reached over HTTPS in LIVE mode.

**What is configurable and what is not.**
* *Configurable* (`backend/app/settings.py`, every variable validated at startup, listed empty in `.env.example`): provider models, timeouts, retries, token and loop limits, the low-confidence threshold within bounds, and audio limits.
* *Fixed in code, on purpose*: the matching cutoff, the suggestion count, the 30-day month and the ranking formulas. These are tested business behaviour, so changing one is a reviewed code change, not a deployment setting.
* *Not configurable at all*: do-not-call, stock checks, the read-back and explicit confirmation, and the voice-language restrictions. No model score or setting can switch them off.

**Why nothing is trained now.**

* The workbook has 100 synthetic retailers and 20 SKUs.
* Purchase history is a **summary** per retailer and SKU (last order date, last quantity, average per month), not a dated order ledger. There is no time series to forecast and no record of which offers were shown and refused.
* There are no outcomes: no call has been made, so there are no labels.
* Any model trained on it would learn the generator of the synthetic data, not retailer behaviour, and its scores would look better than they are.

The rules are therefore both the production logic and the **baseline** every model below must beat.

**One rule for every model.** A model can rank, score or choose. It never bypasses the deterministic checks that follow it: do-not-call, eligibility, stock, MOQ, price, pack and policy. Its output goes through the same validation the rules' output goes through today.

---

## A. LightGBM next-best-product ranking

**Decision.** Which products to suggest on this call, and in what order.

**Data needed.**

* Dated invoice lines per outlet and SKU from distributors: at least 12 months for several thousand outlets, so that seasonality and repeat behaviour appear.
* Exposure logs from E2–E3: every product suggested, its rank, its score and the outcome.
* The catalogue, prices, margin bands and distributor stock by date.

**Features** (computed as of the call date, never later).

| Group | Examples |
|---|---|
| Frequency | orders of the SKU in the last 30 / 90 / 365 days |
| Recency | days since the SKU was last ordered; that gap ÷ the outlet's cycle (the rules' "pressure") |
| Quantity | last quantity, average quantity, trend |
| Preferences | brand and category share in the outlet's orders; preferred pack size |
| Seasonality | month, week of month, festival-period flags |
| Price and margin | current price, recent price change, margin band |
| Availability | distributor stock and days of cover for the SKU |
| Offer outcomes | times offered, times accepted, days since last offered |
| Outlet | type, segment, city tier, language |
| Peers | the SKU's penetration among similar outlets |

**Labels.**

* *Positive:* the SKU was ordered on the call, or within an attribution window after it (for example 7 days).
* *Negative:* the SKU was suggested and not ordered within the window.
* Candidates that were never shown are not clean negatives. They are sampled with care, and training weights each example by the inverse of its logged exposure probability.

**Training.** LightGBM with the `lambdarank` objective, one group per call. The split is **temporal**: train on months 1 to t, tune on month t + 1, test on month t + 2. A random split would leak the future.

**Cold start.**

* New outlet: segment and peer features, falling back to the rules.
* New SKU: attribute features, plus a small exploration share.

**Baseline.** The current rule-based ranking, scored on the same test period.

**Metrics.**

* Offline: Recall@K, NDCG@K and Precision@K for K = 3 and 5.
* Online: incremental conversion and order value per call against control.
* Guardrails: stock-outs caused, returns, complaints.

**Output and deployment.**

1. The ranker returns scores for each candidate.
2. Deterministic validation removes anything that fails stock, MOQ, price, pack or policy.
3. The quantity still comes from the rule (or forecast B), capped by stock.
4. The agent speaks the validated top items, with reasons taken from the data, as now.

Deployment runs in **shadow** first (the model scores, the rules decide), then as an **A/B test** on a random share of outlets. The rules remain the default until the model beats them offline and online (gate in `E_production_roadmap.md` E4).

---

## B. Demand forecasting (7- and 30-day horizons)

**Decision.** How much each outlet is likely to need of each SKU, and when it is due. It feeds call timing, the quantity suggestion and distributor stock planning.

**Data needed.** At least 12 months, preferably 24, of dated orders per outlet and SKU, with prices, promotions and stock-out flags.

The current data is **not sufficient**. It holds one summary row per retailer and SKU, so there is no history to learn from or to test against.

**Model.**

* A global LightGBM model with a Poisson or Tweedie objective, over outlet × SKU series.
* Classical intermittent-demand methods (Croston-type) for sparse series.
* Optionally, reconciliation so that outlet forecasts add up to distributor totals.

**Features.** Lags and rolling means; days since the last order; cycle length; calendar and festival flags; price and promotion; outlet attributes.

**Stock-outs.** Sales during a stock-out understate demand. Those periods are flagged and treated as censored, not as low demand.

**Baseline.**

* A seasonal naive forecast.
* The frequency rule the prototype uses: average monthly units × horizon ÷ 30.

**Metrics.** WAPE and bias per horizon, by segment and by SKU class. A model is adopted only if it beats both baselines on a later, held-out period.

**Deployment.**

* Shadow forecasts first, compared with outcomes.
* Then, for a test group, the forecast replaces the frequency term in the quantity rule. The MOQ and stock caps are unchanged.

---

## C. Contextual bandits for offers

**Decision.** Which already-validated offer, if any, to make on a call: a cross-sell, a pack trade-up, a quantity suggestion, or none.

**Candidate selection.** The arms are only offers the rules have validated for this outlet today: in stock, not already in the history, allowed by policy. The bandit cannot create an offer, a price or a discount.

**Context.** Outlet features (as in A), the call state, time and day, and past responses to offers.

**Logging.** For every decision:

* the arms available;
* the arm chosen;
* the probability with which it was chosen;
* the outcome: accepted, ordered within the window, returned.

**Reward.** Incremental contribution: margin × incremental units, net of returns, measured over an attribution window. Revenue alone would reward pushing high-price items that come back.

**Exploration.** Thompson sampling or ε-greedy, with the exploration share capped (for example at 10%), and a cap on offers per retailer per period.

**Off-policy evaluation.** Before any new policy reaches a retailer, it is scored on the logged data with inverse-propensity and doubly-robust estimators.

**Guardrails.** The bandit never overrides do-not-call, pricing, inventory or policy. It runs after eligibility and before speech, and the output guards still apply.

**Gate.** `E_production_roadmap.md` E5: the off-policy estimate is above the current policy, and a live test shows higher incremental contribution with no rise in opt-outs or complaints.

---

## D. LLM fine-tuning

**When it is justified.** Only when a measured, persistent failure survives the cheaper options, and fine-tuning is expected to fix it. Examples:

* systematic errors resolving regional or code-mixed product names;
* a smaller model that must match a larger one on a narrow task, for cost or latency.

Fine-tuning a conversational model also depends on what the chosen provider and model offer. Narrow sub-tasks, such as utterance-to-SKU resolution or intent classification, can often be met with a small dedicated classifier instead.

**Options, in the order to try them.**

| Option | Fixes | Cost and risk |
|---|---|---|
| Prompting | instructions, tone, ordering of steps | cheapest; tested in minutes |
| Model selection and routing | cost and latency by call type | an evaluation run per model (`D_business_impact.md` §6) |
| Tool design | wrong or missing facts; too many tool rounds | code change, testable deterministically |
| Retrieval (E) | missing product, policy or promotion knowledge | content operations; needs freshness controls |
| Fine-tuning | persistent behaviour or vocabulary failures | needs labelled data, retraining with each change, and a new evaluation; risk of forgetting other behaviour |

**Data needed.** Consented real conversations, with:

* corrected transcripts;
* intent labels;
* product-resolution labels (utterance to SKU);
* objection types;
* language and code-mixing labels;
* compliance labels: disclosure given, do-not-call handled, confirmation explicit.

**Evaluation.** A held-out set, split by time and by outlet, that no training run has seen. It measures:

* conversation quality;
* order accuracy (lines, quantities and totals against the confirmed record);
* policy violations, with a target of zero;
* latency and cost per call.

A fine-tuned model is adopted only if it is better on the target failure and no worse on everything else.

**Not on synthetic data.** The 31 scripted conversations were written to test the code. A model tuned on them would learn the scripts, not retailers.

---

## E. Retrieval-augmented generation (RAG)

**Boundary.** Structured facts come from **tools only**: price, stock, quantity, purchase history, eligibility and order state. Retrieval never supplies a number the agent quotes, and the existing output guard (no rupee amount without a tool source) stays in force.

**Scope.** Unstructured, approved content:

* product information: usage, ingredients, pack details;
* FAQs;
* policies: returns, credit, delivery terms as published;
* promotion terms: the approved scheme text, with its validity dates.

**Process.**

* **Approval.** Each document has an owner and an approval step before indexing.
* **Indexing.** Metadata for region, language, product, validity dates and version.
* **Versioning.** Each answer records the document versions it used, in the call record.
* **Freshness.** Content expires on its end date and is re-indexed when it changes. Retrieval filters by region and date.

**Evaluation.**

* Retrieval recall on a question set.
* Answer faithfulness to the retrieved text.
* Zero stale or unapproved answers in audits.

**Status.** Not built. The workbook contains no such documents.

---

## F. Multi-agent design (optional)

**Proposed shape.**

* An orchestrator that owns the conversation.
* Specialist agents: recommendation, inventory, order and support.
* All of them share one tool layer.
* **Only the order service mutates order state**, through the existing confirmation contract: read-back, explicit confirmation, one transaction.

**Costs and risks against the current design.**

| Concern | Effect |
|---|---|
| Latency | Each hand-off adds model round trips. The prototype already makes about 2.5 sequential requests per turn, against a 1.5 s voice budget. |
| Cost | Requests and repeated context multiply with each agent. |
| Coordination failures | Agents may contradict each other, or lose what the retailer has already heard. |
| Duplicate tool execution | Two agents may call the same tool. Mutating tools need one owner and idempotency keys (the order path has them). |
| Observability | One trace has to follow the call across agents. |
| Testing | Behaviour depends on agent interactions; end-to-end evaluation becomes the only reliable test. |
| Hand-offs | State and conversational context must transfer exactly. |

**Current design.** One agent drives the conversation. The specialist work is done by deterministic services: due-ness, recommendations, stock, orders and call records. They are cheaper, faster and testable without a model, and the code is already split by responsibility.

**Recommendation.** Do not adopt a multi-agent design for the live call unless a benchmark on the same evaluation set shows better task success or order accuracy, at equal or better latency, cost and policy compliance (`E_production_roadmap.md` E7). Back-office work, such as complaint triage or summarising market insights, is a better first place to try it, because it has no live latency budget.

---

## G. Model artefacts and registry (design only)

When the first trained model (A or B) passes its offline gate, it needs a controlled way into the service. **This section is not implemented, on purpose**: a loader with no model behind it would be dead code that looks like ML.

**Artefact.** Each version is an immutable folder in an artefact store (object storage or a model registry), never in git:

```
models/next_best_product/1.3.0/
  model.txt            LightGBM text dump (or ONNX for portable inference)
  manifest.json
```

**Manifest** (one per version):
* name, semantic version, creation time and owner;
* training-code commit and the training data snapshot: source, date range, row counts and a hash of the extract;
* feature list with a feature-schema version, and the label definition and attribution window;
* metrics on the held-out, later test period, **beside the rule baseline's** on the same period;
* framework and version, and the SHA-256 of every file;
* intended use, known limitations and the approval record (who approved it, and when).

**Loading** (one function per model type, added with the first model):
1. The deployment names the version to use (for example `MARICO_RANKER_VERSION=1.3.0`), plus a switch that turns model use off.
2. At startup the service fetches that version and checks every file's SHA-256 against the manifest. It also checks that the manifest's feature-schema version equals the one the code computes, and that the framework version is compatible.
3. Any failure means the model is not used. The service logs the reason, emits a metric and runs on the rules. It does not refuse to take calls, because the rules are a complete, tested policy.

**At run time.** The model returns scores only. Its output passes through the same deterministic validation the rules' output does today: do-not-call, eligibility, stock, MOQ, price and pack. Each decision is logged with the model version, so outcomes can be attributed. Shadow mode scores every call and logs the difference from the rules, without acting on it.

**Rollback.** Older versions stay in the store. Rolling back changes one setting, and turning the switch off returns to the rules immediately.

**Tests to add with the first model:**
* a manifest-schema test;
* a checksum mismatch is refused;
* a feature-schema mismatch is refused;
* a missing artefact falls back to the rules;
* the rules still decide when the model is switched off.

---

## Summary

| Strategy | Status | Minimum data before work starts | Gate to production |
|---|---|---|---|
| A. LightGBM ranking | Proposed | ≥ 12 months of invoice lines; E2–E3 exposure logs | Beats the rules offline (Recall@K, NDCG@K) and in an A/B test |
| B. Demand forecasting | Proposed | 12–24 months of dated orders, stock-out flags | Lower WAPE than seasonal and frequency baselines on a later period |
| C. Contextual bandits | Proposed | E4 logs with propensities; SKU margins | Off-policy gain, then a live gain; guardrails hold in 100% of audits |
| D. Fine-tuning | Proposed, only if justified | Consented, labelled real conversations | Better on the target failure, no worse elsewhere, on a held-out set |
| E. RAG | Proposed | Approved, owned, dated documents | Cited, current sources; never a source of prices or stock |
| F. Multi-agent | Optional | The E1 evaluation set | Beats the single agent on success, accuracy, latency, cost and policy |
| G. Artefact registry | Design only; build with the first model | A model that has passed its offline gate | Checksums, schema check and rule fallback tested before first use |
