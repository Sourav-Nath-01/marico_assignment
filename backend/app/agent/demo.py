"""Text simulation of one sales call, in the terminal.

    python -m app.agent.demo                          # R039 Anand Stores
    python -m app.agent.demo --retailer-id R001       # a do-not-call retailer: blocked before any conversation
    python -m app.agent.demo --replay CS12            # replay a scenario (SIMULATED, free)
    python -m app.agent.demo --provider anthropic     # type the retailer's side yourself (REAL LLM, paid)

Providers
---------
``auto`` (default)  the live Anthropic API when ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN is set,
                    otherwise a SIMULATED replay (and the setup instructions are shown).
``anthropic``       live, interactive: you type what the retailer says. Start a line with
                    ``[unclear]`` to mark it as a low-confidence transcript; ``/quit`` ends the call.
``scripted``        a SIMULATED replay of a scenario for this retailer (``--replay`` to choose one).

After every turn the demo shows the call state, identity and permission status,
the reply language, each tool call and its result code, the order and the
confirmation status. The confirmation token is never shown. By default the call
runs on a temporary copy of the database; ``--persist`` writes to the working
database instead.
"""

from __future__ import annotations

import argparse
import shutil
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

from app.agent.orchestrator import CallAgent, CallStart, TurnResult
from app.agent.provider import LLMProvider
from app.agent.scenarios import SCENARIOS, SCENARIOS_BY_ID, SIMULATED, Scenario, Turn, evaluate, run_scenario
from app.agent.settings import SETUP_INSTRUCTIONS, credential_source, get_agent_settings
from app.config import Settings, get_settings
from app.data.loader import load_workbook_into_database, schema_matches
from app.data.repository import connect, get_retailer

LOW_CONFIDENCE_MARK = "[unclear]"
LOW_CONFIDENCE_VALUE = 0.3
STOPPING_ERRORS = frozenset({"NOT_CONFIGURED", "AUTHENTICATION", "PERMISSION"})


def _indent(text: str, prefix: str = "            ") -> str:
    return text.replace("\n", "\n" + prefix)


def show_start(agent: CallAgent, start: CallStart) -> None:
    if start.blocked:
        print(f"CALL BLOCKED: {start.retailer_id} must not be called "
              f"({', '.join(start.block_reasons)}). No conversation took place and no model was asked.")
        return
    print(f"AGENT     : {_indent(start.opening_line or '')}")
    session = agent.session
    print(f"            [state {session.state.value} | identity {session.identity_status.value} | permission "
          f"{session.consent_status.value} | language {session.current_language}]")


def show_turn(agent: CallAgent, said: str, result: TurnResult, *, confidence: float | None = None) -> None:
    marker = f"  (transcript confidence {confidence})" if confidence is not None else ""
    print(f"RETAILER  : {said}{marker}")
    for audit in result.tool_calls:
        flag = "" if audit.ok else "  [refused/failed]"
        duplicate = " (duplicate, not re-run)" if audit.duplicate else ""
        print(f"  tool    : {audit.name} -> {audit.code}{duplicate}{flag}")
    for event in result.guard_events:
        print(f"  guard   : {event}")
    if result.provider_error:
        print(f"  provider: {result.provider_error} (the backend answered instead)")
    print(f"AGENT     : {_indent(result.reply)}")
    session = agent.session
    print(f"            [state {result.state.value} | identity {result.identity_status} | permission "
          f"{result.consent_status} | language {result.language}]")
    if result.order:
        order = result.order
        lines = "; ".join(f"{l['sku_id']} {l['product']} x {l['quantity_units']} @ INR {l['unit_billing_price_inr']}"
                          for l in order["lines"]) or "no lines"
        print(f"  order   : {order['order_id']} {order['status']} (cart v{order['cart_version']}): {lines}; "
              f"total INR {order['total_value_inr']}; stock reserved: {order['inventory_reserved']}; "
              f"distributor: {order['distributor_integration']}")
    if session.pending_confirmation is not None:
        print(f"  confirm : read-back given on turn {session.pending_confirmation.readback_turn}; waiting for an "
              f"explicit yes or no (the token stays in the backend)")
    if result.ended:
        print(f"  ended   : outcome {result.outcome}")


def show_record(agent: CallAgent, call_id: str) -> None:
    summary = agent.records.call_summary(call_id)
    details = agent.records.record_details(call_id)
    session_row = details["call_sessions"][0]
    print("\n=== Call record (what is stored; no transcript is kept) ===")
    print(f"call {summary.call_id}: status {summary.status}, outcome {summary.outcome}, identity "
          f"{summary.identity_status}, permission {summary.consent_status}, language "
          f"{session_row['starting_language']} -> {session_row['final_language']}")
    for order_id in summary.order_ids:
        order = agent.orders.get_order(order_id)
        print(f"order {order.order_id}: {order.order_status.value}, total INR {order.total_value_inr}, stock "
              f"reserved {order.inventory_reserved}, distributor integration {order.integration_status.value}")
    for table, label, fields in (
            ("callback_requests", "callback", ("reason", "requested_time_text", "interpretation_note", "status")),
            ("complaints", "complaint", ("category", "summary", "status")),
            ("escalations", "escalation", ("reason", "priority", "complaint_id")),
            ("contact_suppressions", "do-not-call", ("source", "corroborated_by_rule")),
            ("market_insights", "insight", ("insight_type", "basis", "summary"))):
        for row in details[table]:
            print(f"{label}: " + ", ".join(f"{f}={row[f]}" for f in fields))
    print(f"LLM requests {session_row['llm_requests']} (input tokens {session_row['input_tokens']}, output tokens "
          f"{session_row['output_tokens']}, cache read {session_row['cache_read_tokens']}); tool calls "
          f"{session_row['tool_calls']}, tool errors {session_row['tool_errors']}")
    if agent.session is not None and agent.session.served_models:
        print(f"models that answered (this run, not stored): {agent.session.served_models}; responses served by "
              f"a refusal fallback: {agent.session.fallback_responses} "
              f"(fallbacks {'on' if agent.agent_settings.refusal_fallbacks else 'off'})")


def _database(settings: Settings, persist: bool, workdir: Path) -> tuple[Path, str]:
    source = settings.database_path
    if persist:
        return source, f"the working database {source}"
    usable = False
    if source.exists():
        probe = connect(source)
        try:
            usable = schema_matches(probe)
        finally:
            probe.close()
    copy = workdir / "demo.db"
    if usable:
        shutil.copyfile(source, copy)
        return copy, "a temporary copy of the working database (it is not changed)"
    load_workbook_into_database(settings.workbook_path, copy)
    return copy, "a temporary database loaded from the workbook"


def _default_replay(retailer_id: str) -> Scenario | None:
    return next((s for s in SCENARIOS if s.retailer_id == retailer_id), None)


def replay(scenario: Scenario, conn, settings: Settings) -> int:  # noqa: ANN001
    print(f"Mode: SIMULATED replay of {scenario.scenario_id} \"{scenario.title}\" - scripted model responses; "
          f"no LLM was called.\nSetup: {scenario.setup}\n")

    def on_turn(agent: CallAgent, turn: Turn, result: TurnResult) -> None:
        show_turn(agent, turn.says, result, confidence=turn.confidence)

    run = run_scenario(scenario, conn, settings, mode=SIMULATED, on_start=show_start, on_turn=on_turn)
    show_record(run.agent, run.start.call_id)
    result = evaluate(run)
    passed = sum(c.passed is True for c in result.checks)
    print(f"\nScenario checks: {passed}/{len(result.checks)} passed [SIMULATED]")
    for item in result.checks:
        if item.passed is False:
            print(f"  FAILED: {item.description}")
    return 0 if result.passed else 1


def interactive(retailer_id: str, conn, settings: Settings, provider: LLMProvider) -> int:  # noqa: ANN001
    print(f"Mode: REAL LLM - {provider.name} model {provider.model}. Each turn is a paid API request.\n"
          f"Type what the retailer says. Start a line with {LOW_CONFIDENCE_MARK} for a low-confidence transcript; "
          f"/quit ends the call.\n")
    agent = CallAgent(conn, settings, provider, agent_settings=get_agent_settings())
    start = agent.start_call(retailer_id)
    show_start(agent, start)
    if start.blocked:
        show_record(agent, start.call_id)
        return 0
    while True:
        try:
            line = input("RETAILER> ").strip()
        except (EOFError, KeyboardInterrupt):
            line = "/quit"
            print()
        if not line:
            continue
        if line == "/quit":
            agent.end_call()
            print("  ended   : call ended from the demo")
            break
        confidence = None
        if line.lower().startswith(LOW_CONFIDENCE_MARK):
            line, confidence = line[len(LOW_CONFIDENCE_MARK):].strip(), LOW_CONFIDENCE_VALUE
        result = agent.handle_turn(line, transcript_confidence=confidence)
        show_turn(agent, line, result, confidence=confidence)
        if result.provider_error in STOPPING_ERRORS:
            print("\nThe API could not be used (credentials or access).\n")
            print(SETUP_INSTRUCTIONS)
        if result.ended:
            break
    show_record(agent, start.call_id)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--retailer-id", default="R039", help="retailer to call (default R039 Anand Stores)")
    parser.add_argument("--provider", choices=("auto", "anthropic", "scripted"), default="auto")
    parser.add_argument("--replay", help="scenario ID to replay in SIMULATED mode, e.g. CS01, CS12, T19")
    parser.add_argument("--persist", action="store_true", help="write to the working database (default: a copy)")
    args = parser.parse_args(argv)

    settings = get_settings()
    retailer_id = args.retailer_id.strip().upper()
    scenario = None
    if args.replay:
        scenario = SCENARIOS_BY_ID.get(args.replay.strip().upper())
        if scenario is None:
            parser.error(f"unknown scenario {args.replay!r}; choose from {', '.join(SCENARIOS_BY_ID)}")
        retailer_id = scenario.retailer_id

    provider_choice = args.provider
    if args.replay:
        provider_choice = "scripted"
    elif provider_choice == "auto":
        provider_choice = "anthropic" if credential_source() else "scripted"
        if provider_choice == "scripted":
            print("No Anthropic credential is configured in the environment, so this run is a SIMULATED replay.\n")
            print(SETUP_INSTRUCTIONS + "\n")

    with tempfile.TemporaryDirectory(prefix="marico-demo-") as tmp:
        path, where = _database(settings, args.persist, Path(tmp))
        conn = connect(path)
        try:
            retailer = get_retailer(conn, retailer_id)
            if retailer is None:
                parser.error(f"unknown retailer {retailer_id!r}")
            print("=== Marico AI sales agent - text simulation (Phase 4) ===")
            print(f"Retailer: {retailer.retailer_id} {retailer.retailer_name} ({retailer.city}), preferred language "
                  f"{retailer.preferred_language}, distributor {retailer.distributor_id}")
            print(f"Database: {where}\n")
            if provider_choice == "anthropic":
                from app.agent.anthropic_provider import AnthropicProvider

                return interactive(retailer_id, conn, settings, AnthropicProvider(get_agent_settings()))
            if scenario is None:
                scenario = _default_replay(retailer_id)
            if scenario is None:
                agent = CallAgent(conn, settings, _NoProvider())
                start = agent.start_call(retailer_id)
                show_start(agent, start)
                if not start.blocked:
                    agent.end_call()
                    print(f"\nNo scripted scenario exists for {retailer_id}. Use --replay with one of "
                          f"{', '.join(SCENARIOS_BY_ID)}, or --provider anthropic for a live conversation.")
                show_record(agent, start.call_id)
                return 0
            return replay(scenario, conn, settings)
        finally:
            conn.close()


class _NoProvider:
    """Used when no model may be asked: blocked calls, or showing the opening line only."""

    name = "none"
    model = None

    def complete(self, request):  # noqa: ANN001, ANN201
        raise AssertionError("no model request is made in this mode")


if __name__ == "__main__":
    sys.exit(main())
