# Deliverable A: Working prototype and demo guide

## What is real and what is simulated

| Part | Status |
|---|---|
| Business logic, order engine, call records, API, console | Real code, tested |
| Model replies in the demos | **Scripted.** The real agent loop, tools, guards and engines run on every turn, but each model response is read from a script. |
| Speech-to-text in the demos | **Scripted transcription.** Your recording is checked as real audio (format, length, silence) and then discarded. The "transcript" is the script's next line. What you say does not matter. |
| Text-to-speech in the demos | **A two-note chime.** No voice is synthesised. |
| Live Anthropic and Sarvam providers | **Run with real credentials on 2026-12-10**: six calls in Chrome with a real microphone, 35 voice turns, three confirmed orders, every provider request answered (`../voice_architecture.md` §9c). Also tested against fakes, at the API level with the real SDK and adapters and once in a browser. A LIVE call never falls back to scripted providers; without credentials it is refused. Six calls are a small sample, not a measurement of accuracy or cost. |
| Languages | Voice: Hindi, English and Hinglish. Order read-back and confirmation: English, Hindi and Hinglish. Every other dataset language is refused for read-back and confirmation (`READBACK_LANGUAGE_UNSUPPORTED`), never silently replaced. |

Everything below runs with **no credentials and no paid requests**.

---

## 1. Setup, in order

You need:

* Python 3.12;
* Node.js 20 or later, which includes `npm`;
* a current Chrome, Edge or Firefox, for the console and microphone.

Chrome or Chromium is needed only for the optional automated browser run (`npm run e2e`), which takes its path from `CHROME_PATH`.

Run each step from the repository root unless it says otherwise.

```bash
# 1. Python environment and backend package
python3.12 -m venv .venv
.venv/bin/python -m pip install -e "backend[dev]"

# 2. Create and load the database from the workbook (must be done before step 4)
cd backend && ../.venv/bin/python -m app.data.loader && cd ..

# 3. Optional check: the 24 dataset validation checks (writes nothing)
cd backend && ../.venv/bin/python -m app.data.validator --check-only && cd ..

# 4. Terminal 1: the API on http://127.0.0.1:8000
cd backend && ../.venv/bin/python -m app.api.server

# 5. Terminal 2: the console on http://127.0.0.1:5173
cd frontend && npm install && npm run dev
```

Then open **http://127.0.0.1:5173** and allow microphone access when asked. The microphone works on `localhost` without HTTPS.

**If you skip step 2**, the API refuses to start, exits with status 2 and tells you what to run:

```
Cannot start the demo API: database /…/backend/var/marico.db not found. Create it first, from backend/: ../.venv/bin/python -m app.data.loader
```

A database with the wrong schema gets the same treatment, pointing to `python -m app.data.migrate --check`.

If your shell exports `PYTHONPATH` (for example, ROS 2), prefix each Python command with `env -u PYTHONPATH`.

**Single-process alternative.** After step 3, run `cd frontend && npm install && npm run build`. Then start only the API (step 4) and open http://127.0.0.1:8000/.

The input workbook and the challenge brief are only read, never modified.

---

## 2. What works in the browser

| Panel | What you can do and see |
|---|---|
| **A** Retailers | 13 featured demo calls; search across the 100 retailers; the selected retailer's language, distributor, do-not-call status, and calling window with an *open now* / *closed now* badge in IST. The badge is information only: a demo call can start at any hour, and the console says so when the window is closed. Do-not-call is always enforced. |
| **B** Call | Start and end a call; **Speak / Stop & send** (one utterance, at most 30 s) or **Send as text**; mix voice and text freely; stop playback to interrupt |
| **C** Transcript | Each turn with its channel. Voice turns are labelled SIMULATED, with language and confidence |
| **D** Intelligence | *Context* (history, due status); *Recs* (ranked suggestions, with the reasoning on hover); *SKU & stock* (resolution, quantity and stock checks, alternatives); *Tools* (every tool call with its result code) |
| **E** Order | Lines, billing prices, totals, order status and integration status. Once confirmed, the **structured order record**: the `ORDER_CONFIRMED` JSON payload exactly as stored in the outbox, with its SHA-256, shown as *pending, not delivered*. The console never sends it to an OMS. |
| **F** Exceptions | Callbacks (the retailer's words, the interpreted time, the status), complaints, escalations, do-not-call blocks and requests, market insights |

---

## 3. Recommended demo path (about 12 minutes)

For each demo:

1. Click the demo in **Demo calls**, then **Start simulated call**.
2. Advance each turn with **Send as text**, or with **Speak** then **Stop & send**.

| Step | Demo | What to observe | Why it matters |
|---|---|---|---|
| 1 | **#1 Normal Hindi ordering** (D01, R039) | The opening discloses that this is an AI and asks for the retailer by name. Identity, then permission, come *before* any history is mentioned. Then the agent quotes R039's records: Saffola Oats 1 kg, last ordered on 7 October (14 pieces), and Saffola Peanut Butter 340 g, on 8 October (17 pieces). These are the two most overdue SKUs: 44 and 43 days on an 11-day cycle. The retailer asks for Parachute 500 ml × 20 (its last order was 16 pieces on 26 October; it averages 17 a month). The engine checks the quantity against MOQ and stock before it enters the cart. The Hindi read-back reads "20 पीस, ₹176 प्रति पीस = ₹3520". The order is confirmed, and *Order* shows the stored record as *pending, not delivered*. | Consent and identity gates are enforced in code. The dates and quantities come from the tool result: the demo's check fails if any quoted figure differs from the data. Prices come from the engine. Confirmation needs an explicit "Haan, confirm". |
| 2 | **#11 Recommendation from purchase history** (T06, R039) | In *Recs*, P010 Saffola Oats 1 kg is first at **7 units**. Hover to see the reasoning: last ordered 44 days ago on an 11-day cycle (pressure 4.00); 17 units a month, so one cycle is ceil(17 × 11 / 30) = 7. The agent offers exactly that. In *Tools*, `record_offer_response` returns `ACCEPTANCE_NOTED`, and only then does `add_order_item` run. The order is confirmed: P010 × 7, ₹1,960. | **What to recommend and how much** come from deterministic rules on purchase history and stock, not from the model. Nothing enters the cart until the retailer accepts. |
| 3 | **#12 Cross-sell accepted** (T11, R063) | The retailer orders Parachute 500 ml × 12. In *Tools*, `evaluate_cross_sell` returns `OPPORTUNITY`: R063 buys other Saffola products but has no Saffola Oats in its history, and Oats are in stock. The agent offers both packs without choosing one. The retailer picks 1 kg × 5. The read-back shows two lines; total ₹3,512 (₹2,112 + ₹1,400). | **When to cross-sell.** The dataset tag is treated as a hint and accepted only after it is validated against history and stock. 17 of the 100 retailers qualify. The cross-sell line raised this order's value by 66%. |
| 4 | **#4 Ambiguous Parachute SKU** (CS12) or **#6 Out of stock** (CS03) | *SKU & stock* shows `AMBIGUOUS` with its candidates, and one clarifying question is asked. Or: the engine refuses the unavailable SKU and offers one in-stock alternative. | The agent never guesses a SKU and never sells stock the snapshot does not have. |
| 5 | **#13 Declines today, agrees to a callback** (D03, R039) | The recommendation is offered and declined (`DECLINE_RECORDED`); the agent says no order was created. The agent asks when to call back and the retailer says "kal dopahar 1 baje". `request_callback` then returns `CALLBACK_RECORDED`, on the turn the retailer agreed. The agent reads the time back and says the exact time is not yet fixed. *Exceptions* shows the retailer's words, the interpreted earliest time (13:00) and `PENDING_HUMAN_SCHEDULING`. 13:00 is inside R039's calling window (shown in panel A), and the agent's reply says so. *Order* stays empty. | "Not now" ends the selling, but a callback inside the retailer's calling window (12:00–14:00) is captured for a person. No time is promised and no order is created. A do-not-call request would cancel the callback (`tests/test_callback_scenario.py`). |
| 6 | **#10 Do-not-call** (T05, R001) | The call is blocked at start, with no opening line. The console states that no speech or model request was made. | Compliance comes first: the check runs before any provider is called. Tests count zero requests. |
| 7 | **#8 Complaint** (CS06) | The complaint is recorded with a HIGH escalation and selling stops. The outcome is *Escalated*. | **When to escalate**: complaints and requests for a person always reach a human. |

`docs/demo_guide.md` §4 describes all 13 featured demos. The other 18 scripted scenarios are under **More scripted scenarios**: the 13 workbook Call_Scenarios not featured above, and 5 Phase 4 test cases. Between them, the two lists cover all 19 workbook Call_Scenarios.

---

## 4. Surprise scenarios

| Surprise scenario | Where it is shown |
|---|---|
| Retailer switches from Hindi to English mid-call | Demo #3 (CS05): the cart is kept and the read-back is in English |
| Ordered product is out of stock | Demo #6 (CS03) |
| Retailer has a complaint | Demo #8 (CS06) |
| Retailer changes the quantity after the read-back | Demo #7 (CS04): the old read-back is voided and a fresh one is given |
| Quantity in boxes or cartons, not pieces | CS07 under *More scripted scenarios*: the agent asks for pieces and never converts |
| **Refuses an order but agrees to a callback** | Demo #13 (D03) |
| Do-not-call retailer | Demo #10 (T05) |

---

## 5. How the demos are verified

From `backend/`, with `env -u PYTHONPATH` if needed:

```bash
../.venv/bin/python -m pytest tests/test_callback_scenario.py tests/test_api_demos.py tests/test_api.py
../.venv/bin/python -m pytest          # full suite; no paid requests; live-provider tests are skipped
```

* `tests/test_api_demos.py` plays every scripted scenario through the API three ways: by text, fully by voice, and mixed. It checks that each run matches the Phase 4 scenario runner, apart from generated order IDs.
* A browser run (`frontend/scripts/e2e.mjs`, 2026-12-09) played **all 13 demos** in Chrome, SIMULATED, on the current console:
  * a fake microphone recorded the voice turns, which were uploaded as WAV;
  * every demo reached its expected outcome, with no console errors;
  * replies played as the labelled chime.
* `docs/screenshots/` holds the screenshots from that run, listed in `docs/demo_guide.md` §4: the dashboard, a confirmed order, the structured order record with *PENDING* outbox status, a recommendation, a cross-sell, two callbacks, do-not-call and the other demos.
* The LIVE code path was run once in a browser against local fake providers (`frontend/scripts/e2e_live_fake.mjs`):
  * Five microphone recordings reached the speech-to-text endpoint.
  * The model was called through the real SDK.
  * Six reply WAVs were played.
  * The order was confirmed.
  * The fakes return script lines and a tone, so this run shows wiring, not recognition or speech (`docs/voice_architecture.md` §9a).

---

## 6. Not demonstrated

* Live mode beyond six test calls (`docs/voice_architecture.md` §9c). Recognition accuracy, voice quality, Hinglish pronunciation, and latency and cost at volume are not measured. The surprise scenarios were rehearsed SIMULATED; in LIVE mode only the complaint, the ambiguous product and the quantity change came up.
* Phone calls (this is browser turn-based voice) or barge-in during real speech.
* Regional-language order confirmation.
* A real distributor OMS, or delivery of any kind from the console. The structured order record is written to the outbox and displayed, but never sent. The mock delivery path (outage, retry, lost acknowledgement, deduplication) runs in `python -m app.services.order_demo`.
* Enforcement of the calling window when a call starts. The window is displayed with an open or closed badge; a production scheduler would dial only inside it.

See `E_production_roadmap.md` for the work needed for each of these, and `E_ai_ml_strategy.md` for the machine-learning work, none of which is built.
