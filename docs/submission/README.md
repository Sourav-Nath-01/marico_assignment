# Submission index: Marico GT AI telecalling agent

This index maps each deliverable in the challenge brief (§5, A–E) to where it is answered.

**Status (2026-12-10).** The prototype runs end to end in the browser in two modes:

* **SIMULATED**, used by every demo and needing no credentials. The model replies are **scripted**, while the real agent loop, tools, guards and engines run on every turn. Speech-to-text returns the script's next line (the recording is validated as audio but not transcribed), and text-to-speech plays a **chime**.
* **LIVE**: Claude `claude-opus-5-5` with Sarvam Saaras and Bulbul. It was run with real credentials on 2026-12-10: six calls with a real microphone, 35 voice turns, three confirmed orders, and every provider request answered (`../voice_architecture.md` §9c). That is a small sample: recognition accuracy, Hinglish pronunciation, and latency and cost at volume are not measured.

## Deliverables

| Brief | Deliverable | Where |
|---|---|---|
| **A** | Working prototype: an end-to-end retailer interaction | [`A_prototype_and_demo.md`](A_prototype_and_demo.md): §1 setup in order; §2 what works in the browser; §3 recommended demo path (recommendation, cross-sell, callback, do-not-call, complaint); §4 surprise scenarios; §6 not demonstrated. Full demo table: [`../demo_guide.md`](../demo_guide.md) §4 |
| **B** | Product and technology architecture | [`B_architecture.md`](B_architecture.md) Part 1: the stack, call, intelligence, order and integration flows as built, and measurements. Deeper detail: [`../voice_architecture.md`](../voice_architecture.md) (voice interface, speech-to-text, text-to-speech), [`../conversation_design.md`](../conversation_design.md) (language model, conversation logic), [`../business_logic.md`](../business_logic.md) (recommendation engine), [`../order_management.md`](../order_management.md) (data integration, outbox) |
| **B** | Roadmap to scale to 5 lakh outlets called in a day | [`B_architecture.md`](B_architecture.md) Part 2: §2.1 assumptions; §2.2 capacity calculations (concurrency, dial rate, channels, speech, model, events, database, latency) and their reconciliation with earlier figures; §2.3–2.5 proposed architecture, components, retries; Part 3 implemented versus proposed. Rollout: [`E_production_roadmap.md`](E_production_roadmap.md) E7 |
| **C** | Business logic | The five questions below, answered in [`../business_logic.md`](../business_logic.md), [`../conversation_design.md`](../conversation_design.md) and [`../architecture_decisions.md`](../architecture_decisions.md) |
| **D** | Business impact assessment | [`D_business_impact.md`](D_business_impact.md): §1 inputs, verified prices and model IDs; §2 the three scenarios; §3 reach and engagement; §4 orders, order value, incremental revenue and assortment penetration; §5 tokens and cost per call and per order, including the Opus bill at 5 lakh calls a day; §6 cost-optimisation strategy; §7 productivity and manual effort; §8 net contribution and break-even; §9 operational efficiency; §10 sensitivities. Every figure is recomputed by [`calculations/estimates.py`](calculations/estimates.py) |
| **E** | Future roadmap | [`E_production_roadmap.md`](E_production_roadmap.md): stages E1–E7, each with objective, work, prerequisites, exit criteria, risks and rollback; work that runs through every stage; current limitations. [`E_ai_ml_strategy.md`](E_ai_ml_strategy.md): LightGBM ranking, demand forecasting, contextual bandits, fine-tuning, RAG and multi-agent design, all proposed, none built |

## Presentations

| Requested | File |
|---|---|
| Solution presentation, at most 5 slides: architecture, technology stack and key integrations | [`presentation/Marico_GT_AI_Agent_Solution_Presentation.pdf`](presentation/Marico_GT_AI_Agent_Solution_Presentation.pdf) (5 slides; editable [`.pptx`](presentation/Marico_GT_AI_Agent_Solution_Presentation.pptx)) |
| Scalability approach, 2–3 slides: from a pilot to 5 lakh retailers across geographies and languages | [`presentation/Marico_GT_AI_Agent_Scalability_Approach.pdf`](presentation/Marico_GT_AI_Agent_Scalability_Approach.pdf) (3 slides; editable [`.pptx`](presentation/Marico_GT_AI_Agent_Scalability_Approach.pptx)) |

Every figure on the slides comes from this folder (B §2, D §5, E) or the live run in `../voice_architecture.md` §9c. Speaker notes are in the `.pptx` files.

## Deliverable C: How the agent decides

| Question | Answer in one line | Detail |
|---|---|---|
| **When to call** | A retailer is due when its latest recorded purchase is at least its purchase frequency old. Do-not-call blocks before any speech or request. A requested callback may override due-ness, but never compliance. The console shows whether the calling window is open; enforcing it at call start is proposed, not built. | `business_logic.md` §3–4; `architecture_decisions.md` AD-02 (incl. callback priority); `conversation_design.md` §3 |
| **What to recommend** | Rule-based, not machine learning. The retailer's own SKUs that are in stock at the mapped distributor. Exclusions are listed with a reason; the rest are ranked by pressure (days since last order ÷ purchase cycle), and the top three are offered. | `business_logic.md` §5 |
| **How much** | One replenishment cycle: `ceil(average monthly units × frequency ÷ 30)`, raised to the MOQ and capped at snapshot stock. Every quantity is validated before it reaches the cart. | `business_logic.md` §5, §7 |
| **When to cross-sell** | Only when the dataset's tag passes an explicit rule: evidence in the purchase history, the target absent from it, and the target in stock. Only after identity and permission, at most once per call, never repeated after a decline, and added only on the retailer's acceptance. | `business_logic.md` §9; `conversation_design.md` §4 |
| **When to escalate** | Always for a complaint (HIGH severity; selling stops) or a request for a person, which is never obstructed. Discount, scheme or credit requests are refused and may be passed to a person. Callbacks are recorded for a person to schedule. Do-not-call takes precedence over everything. | `conversation_design.md` §8; `architecture_decisions.md` AD-10 |

## Checking the work

* **Tests.** From `backend/`: `../.venv/bin/python -m pytest`. Live-provider tests are skipped without keys, and no paid requests are made.
* **Data validation.** `../.venv/bin/python -m app.data.validator --check-only`.
* **Frontend.** From `frontend/`: `npm test` and `npm run build`.
* **Estimates.** From the repository root: `python3 docs/submission/calculations/estimates.py` prints every capacity and cost figure in B and D. `calculations/measure_scripted_calls.py` regenerates the per-call measurements it reads.
* **Inputs.** `Marico_Synthetic_Data.xlsx` and the challenge brief are only read, never modified. The data audit is in [`../data_audit.md`](../data_audit.md).
