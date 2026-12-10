# Marico GT telecalling agent

AI sales agent for Marico's General Trade retailers (candidate build challenge).

**Current status: Phase 1 (data foundation), Phase 2 (retailer intelligence and
recommendation engine, see `docs/business_logic.md`), Phase 3 (order management
engine, see `docs/order_management.md`), Phase 4 (conversational agent, see
`docs/conversation_design.md`) and Phase 5 (demo API, browser console and turn-based
voice, see `docs/voice_architecture.md` and `docs/demo_guide.md`).** The challenge
deliverables A–E are indexed in **`docs/submission/README.md`**. Telephony, a
dialler, real distributor integration and campaign execution are not built; confirmed
orders go to a mock OMS only.

The demos run **SIMULATED**: scripted model, speech-to-text and text-to-speech responses
through the real backend, with no credentials and no paid requests. **LIVE mode has also
been run with real credentials** (2026-12-10): six calls in Chrome with a real microphone.
Sarvam Saaras transcribed the retailer, Claude (`claude-opus-5-5`) answered through the
tools, and Sarvam Bulbul spoke the replies. Three orders were confirmed and every provider
request succeeded. Six calls are a small sample: `docs/voice_architecture.md` §9a-9c says
what was verified and what was not.

No model has been trained, fine-tuned or loaded from weights. There are no checkpoints
in this repository. Recommendations come from deterministic, documented formulas; the
only learned models used are the hosted providers above (`docs/submission/E_ai_ml_strategy.md`).

## Layout

```
Marico_Synthetic_Data.xlsx               source dataset (read-only input, never modified)
Marico_Candidate_Challenge (002).docx    challenge brief (read-only input)
backend/
  pyproject.toml
  app/config.py                          settings (paths, snapshot and business dates)
  app/settings.py                        every setting, validated at once; `python -m app.settings`
  app/domain/models.py                   immutable domain models + pack-size parsing + order value
  app/data/schema.sql                    SQLite reference-data schema (STRICT tables, keys, constraints)
  app/data/schema_orders.sql             order tables + integrity triggers
  app/data/schema_calls.sql              call records + do-not-call triggers (schema v5 = the three files)
  app/data/migrate.py                    in-place, non-destructive v2 / v3 / v4 -> v5 migration
  app/data/migrations/                   frozen v2 schema, v2 -> v3, v3 -> v4 and v4 -> v5 scripts
  app/data/loader.py                     workbook -> SQLite (strict, transactional, idempotent)
  app/data/repository.py                 connections, transactions, read queries
  app/data/validator.py                  validation checks + audit report generation
  app/domain/context.py                  retailer context (current / historical / snapshot)
  app/domain/replenishment_due.py        retailer-level due logic
  app/domain/sku_resolver.py             SKU resolution (+ sku_aliases.json)
  app/domain/quantity.py                 quantity normalisation and exact volume conversion
  app/domain/quantity_proposal.py        contract for the future language layer's quantity readings
  app/domain/inventory.py                stock checks at the mapped distributor
  app/domain/pricing.py                  billing-price line estimates
  app/domain/recommendations.py          replenishment ranking and suggestions
  app/domain/alternatives.py             same-product pack alternatives
  app/domain/cross_sell.py               cross-sell tag rules, validated against history
  app/domain/orders.py                   order statuses, transitions, result codes, views, confirmation contract
  app/domain/calls.py                    call-record models (outcomes, callbacks, complaints, escalations, insights)
  app/services/retailer_intelligence.py  loads data, calls the pure domain logic
  app/services/order_management.py       cart, read-back, confirmation, atomic reservation, outbox
  app/services/oms.py                    mock distributor OMS + outbox consumer
  app/services/order_demo.py             end-to-end order demo on a throwaway database copy
  app/services/call_records.py           call sessions, do-not-call suppressions, callbacks, complaints, escalations
  app/agent/                             Phase 4 conversational agent:
    orchestrator.py                      CallAgent: call lifecycle, manual tool loop, output guards, failures
    conversation_state.py, session.py    state machine (enforced in code) and trusted per-call state
    tools.py, tool_registry.py           25 tool schemas (19 strict); the only path from the model to the engines
    guards.py, language.py, responses.py deterministic classifiers, output guards, language detection, fixed texts
    provider.py, anthropic_provider.py,  LLMProvider protocol, Claude Messages API provider, scripted provider
    scripted_provider.py, settings.py    + validated agent settings and credential checks
    prompts/system_prompt.md             system prompt
    scenarios.py, demo.py                scenario library and runner (SIMULATED / REAL LLM); terminal demo
  app/api/                               Phase 5 demo API (FastAPI):
    app.py, server.py, settings.py       routes (no SQL), `python -m app.api.server`, API settings
    calls.py, state.py, schemas.py       call sessions, audio-turn flow, the console's state view, request models
    demos.py                             the featured demo calls (Phase 5 D01 / D02, Phase 6 callback demo D03)
  app/voice/                             speech: Sarvam Saaras / Bulbul adapters, scripted stand-ins,
                                         audio validation, voice settings
  tests/                                 pytest suite
  var/marico.db                          generated database (git-ignored)
frontend/                                React + Vite + TypeScript console (src/), browser e2e scripts (scripts/:
                                         e2e.mjs SIMULATED; e2e_live_fake.mjs LIVE path against fakes)
.env.example                             every setting, no credentials
docs/
  architecture_decisions.md
  business_logic.md                      Phase 2 formulas, rules, assumptions, limitations
  order_management.md                    Phase 3 lifecycle, tables, confirmation, reservation, outbox
  conversation_design.md                 Phase 4 agent: states, consent, tools, safety, API configuration
  voice_architecture.md                  Phase 5 voice path, languages, limits, failures, modes, telephony gap
  demo_guide.md                          how to run the featured demo calls in the console
  submission/                            challenge deliverables A-E: index, prototype and demo, architecture
                                         and 5 lakh scale plan, business impact, production roadmap,
                                         AI/ML strategy (proposed only); calculations/ recomputes every estimate
  screenshots/                           console screenshots from the browser end-to-end run
  data_audit.md / data_audit.json        generated by the validator
```

## Setup

Requires Python 3.12, and Node.js 20 or later for the console.

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -e "backend[dev]"
(cd frontend && npm install)
(cd backend && ../.venv/bin/python -m app.data.loader)   # create and load the database before starting the API
```

> If your shell exports `PYTHONPATH` (e.g. ROS 2 `setup.bash`), foreign packages leak
> into the venv. Prefix the commands below with `env -u PYTHONPATH`.

To build and install a wheel instead. A clean Python 3.12 install was verified at version
0.1.0 (Phase 4); it has **not** been re-verified for 0.5.0 after Phase 5.

```bash
.venv/bin/python -m pip wheel --no-deps -w dist backend   # fetches setuptools into an isolated build env
python3.12 -m venv /path/to/env && /path/to/env/bin/python -m pip install dist/marico_gt_agent-0.5.0-py3-none-any.whl
```

The installed package needs `MARICO_WORKBOOK_PATH`, `MARICO_DATABASE_PATH` and
`MARICO_DOCS_DIR` when run outside the repository.

## Commands (run from `backend/`)

```bash
../.venv/bin/python -m app.data.loader      # load / re-sync the reference data (idempotent; never writes orders)
../.venv/bin/python -m app.data.migrate     # upgrade a v2, v3 or v4 database to v5 in place (backup first; no-op at v5)
../.venv/bin/python -m app.data.loader --rebuild  # databases without order data (e.g. v1): backup, rebuild, verify
../.venv/bin/python -m app.services.order_demo    # end-to-end order capture on a copy of the database
../.venv/bin/python -m app.agent.demo       # agent demo for R039 (SIMULATED replay without credentials)
../.venv/bin/python -m app.agent.demo --retailer-id R001   # do-not-call retailer: blocked before any conversation
../.venv/bin/python -m app.agent.scenarios  # all agent scenarios, SIMULATED (no API calls)
../.venv/bin/python -m app.data.validator   # run checks, regenerate docs/data_audit.*
../.venv/bin/python -m pytest               # full test suite (no paid requests; live tests are skipped)
../.venv/bin/python -m app.api.server       # Phase 5 demo API on http://127.0.0.1:8000
```

## Phase 5: console and turn-based voice

```bash
cd backend  && ../.venv/bin/python -m app.api.server     # API, http://127.0.0.1:8000
cd frontend && npm run dev                                # console, http://127.0.0.1:5173
```

Load the database first (Setup above); without it the API exits with status 2 and prints
the loader command. Open http://127.0.0.1:5173 and pick one of the 13
featured demo calls. To run a single process
instead, run `npm run build` in `frontend/`; the API then also serves the console at
http://127.0.0.1:8000/. `docs/demo_guide.md` walks through every demo. Frontend checks:
`npm run build` (type-check and bundle), `npm test` (unit tests), and `npm run e2e`.
The last uses Chrome or Chromium (from `CHROME_PATH`) with a fake microphone to play all 13
demos in SIMULATED mode and save the screenshots listed in `docs/demo_guide.md` §4. Both
servers must be running. The screenshots were refreshed on 2026-12-09 from the current
console.

**Voice is turn-based**, which is not telephony. The retailer presses *Speak*, says one
utterance (at most 30 s) and presses *Stop & send*. The audio is transcribed, the Phase 4
agent replies through the same tools and engines as the text channel, and the reply is
played back. Text input works at every turn, including after any audio error.
`docs/voice_architecture.md` §11 lists what production telephony would add: PSTN/SIP,
streaming speech, voice-activity detection, full duplex and DND registry scrubbing.

| Mode | Model | Speech-to-text | Text-to-speech | Needs |
|---|---|---|---|---|
| **SIMULATED** (default) | scripted responses | the script's next line; the recording is validated, not transcribed | a chime, no voice | nothing |
| **LIVE** (paid) | Anthropic (`MARICO_AGENT_MODEL`) | Sarvam Saaras v4 | Sarvam Bulbul v3 | `MARICO_LIVE_MODE=1`, `ant auth login` or `ANTHROPIC_API_KEY`, `SARVAM_API_KEY` |

Every provider is labelled SIMULATED or LIVE in the API and the console. A scripted
transcript is marked "not recognised" and the chime "not speech". The server and
`/health` report whether each credential is present, never its value.

A LIVE call never falls back to scripted providers:
* without an Anthropic credential it is refused (`LLM_NOT_CONFIGURED`), and SIMULATED is
  offered instead;
* a speech-to-text failure is reported as an error, with text offered.

Copy `.env.example` for the full list of settings. The live provider tests
(`tests/test_live_providers.py`) run only with `MARICO_RUN_LIVE_TESTS=1` and keys set.

**Voice languages: Hindi, English and Hinglish** (Hindi speech transcribed in Latin
script; replies use the Hindi voice). *Auto* detection is accepted only when it detects
Hindi or English. Any other language is explained to the retailer, who is offered Hindi,
English or Hinglish, or a callback. It is never passed on silently.

The text agent detects the dataset's other languages (Tamil, Telugu, Kannada, Malayalam,
Marathi, Gujarati, Bengali, Assamese, Odia) and can switch its reply language. But its fixed
texts fall back to English, and the **order read-back and confirmation are refused** for
those languages (`READBACK_LANGUAGE_UNSUPPORTED`). A retailer who speaks only one of them
cannot confirm an order. None of this has been observed with a live model. Voice support
for these languages is **not claimed**.

**Known limitations.**
* LIVE mode has been run against the real providers on six calls only
  (`docs/voice_architecture.md` §9c); nothing is measured at volume.
* Sarvam returns no transcript confidence, so the low-confidence guard works only under
  *Auto* detection (language probability) or for empty transcripts. In all other cases
  the domain checks (SKU resolution, quantity, stock, read-back and confirmation) are
  the guard.
* Hinglish pronunciation is unverified.
* SIMULATED speech-to-text does not listen to the microphone.
* Sessions live in one server process and are lost on restart.

API: `GET /health`, `GET /api/retailers`, `POST /api/calls/start`,
`POST /api/calls/{id}/turn/text`, `POST /api/calls/{id}/turn/audio` (multipart `audio`,
optional `language`), `POST /api/calls/{id}/end`, `GET /api/calls/{id}/state`, plus
`/api/demo/scenarios`, `/api/voice/languages` and `/api/metrics/latency`. Interactive
documentation is at http://127.0.0.1:8000/docs.

The demo and the scenario runner work on a temporary copy of the database (`--persist`
makes the demo write to the working database).

### Live Claude conversations (optional, paid)

The agent authenticates its **own** API requests through the Anthropic SDK. This is
separate from Claude Code's login, which the application never uses. Sign in with the
Anthropic CLI (`ant auth login`), or set `ANTHROPIC_API_KEY` from the Claude Console.
`ant auth status` shows which credential is active (no request, no secret printed). An
exported `ANTHROPIC_API_KEY` takes precedence over the CLI sign-in; unset it to use the
sign-in. The application only checks whether a credential is present; it never prints or
logs one. Then:

```bash
../.venv/bin/python -m app.agent.demo --provider anthropic          # you type the retailer's side
../.venv/bin/python -m app.agent.scenarios --provider anthropic --only CS01
```

`--provider auto` (the demo default) uses the live API only when `ANTHROPIC_API_KEY` or
`ANTHROPIC_AUTH_TOKEN` is set; after `ant auth login`, pass `--provider anthropic`.
Live runs are labelled **REAL LLM**; scripted runs are labelled **SIMULATED**.
Server-side refusal fallbacks are **off** by default; `MARICO_AGENT_REFUSAL_FALLBACKS=1`
opts in, and each response then logs the requested and served model and whether a
fallback was used (`docs/conversation_design.md` §12).

## Configuration (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `MARICO_BUSINESS_DATE` | `2026-11-20` | Simulated "today". Inventory stays a 2026-11-20 snapshot. |
| `MARICO_SNAPSHOT_DATE` | `2026-11-20` | Snapshot date the data is validated against |
| `MARICO_WORKBOOK_PATH` | `./Marico_Synthetic_Data.xlsx` | Source workbook |
| `MARICO_DATABASE_PATH` | `backend/var/marico.db` | SQLite database |
| `MARICO_DOCS_DIR` | `./docs` | Where the audit report is written |
| `MARICO_CONFIRMATION_TTL_SECONDS` | `300` | How long a read-back confirmation token is valid |
| `MARICO_DRAFT_ORDER_TTL_SECONDS` | `86400` | Idle time after which an unconfirmed order may be expired |
| `MARICO_AGENT_MODEL` | `claude-opus-5-5` | Model for the conversational agent |
| `MARICO_AGENT_EFFORT` | `low` | `output_config.effort` |
| `MARICO_AGENT_*` | | Token, timeout, retry, loop-limit, caching and confidence settings: `docs/conversation_design.md` §12 |
| `MARICO_LIVE_MODE` | `0` | `1` offers LIVE calls in the demo API (paid providers) |
| `MARICO_API_HOST` / `MARICO_API_PORT` | `127.0.0.1` / `8000` | Demo API address |
| `MARICO_API_PERSIST` | `0` | `1`: LIVE calls write to the working database instead of a temporary copy |
| `MARICO_API_MAX_ACTIVE_CALLS` / `MARICO_API_IDLE_TIMEOUT_SECONDS` | `8` / `1800` | Concurrent calls; idle time before a call is ended |
| `MARICO_API_CORS_ORIGINS` | local console origins | Comma-separated `http(s)://` origins |
| `SARVAM_API_KEY` | | Sarvam key for LIVE speech (presence is reported, never the value) |
| `SARVAM_*`, `MARICO_VOICE_*` | | Speech models, voice, timeouts, retries and recording limits: `.env.example` |

Every value is validated at startup. An invalid value (an unknown model ID pattern, an
out-of-range timeout, a non-0/1 flag) stops the server with a message that names the
variable, and all problems are listed at once. `python -m app.settings` (from `backend/`)
checks the configuration and prints every setting and whether each credential is present,
never a key. Safety rules are not settings: do-not-call, stock checks, the read-back and
explicit confirmation, and the voice-language restrictions cannot be switched off by
configuration. (The calling window is shown but not enforced in the demo console; a
production scheduler would enforce it.)

`docs/data_audit.*` are generated with the default dates; a test checks they are current.

## Inventory refresh vs confirmed orders

Loading a workbook whose inventory would leave any distributor-SKU with fewer units than
confirmed orders have reserved (or would remove a reserved row) is **rejected as a whole**:
nothing is written, no order is cancelled and no reservation is released. The loader
prints the conflicts as JSON and exits with code **3**:

| Exit code | `python -m app.data.loader` |
|---|---|
| 0 | loaded (or nothing to change) |
| 2 | database schema is older or different: migrate (v2 / v3 / v4) or rebuild (v1) |
| 3 | inventory refresh conflicts with confirmed reservations (`INVENTORY_RECONCILIATION_CONFLICT`) |

Database triggers (added in schema v4) enforce the same rule for direct SQL. Details:
`docs/order_management.md` §2a.

## Do-not-call records vs workbook reloads

A do-not-call request made during a call is stored in `contact_suppressions` (schema v5),
separately from the workbook. The loader never touches call records, so reloading the
workbook, even one whose `Do_Not_Call` flag says "No", cannot erase a suppression; the
controlled rebuild refuses to run while any call record exists. Triggers stop new calls,
callbacks and orders for a suppressed retailer.
