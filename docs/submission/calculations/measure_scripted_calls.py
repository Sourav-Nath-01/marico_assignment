"""Measure the prototype's per-call workload from its scripted (SIMULATED) scenarios.

Run from backend/ (no credentials, no network, no paid request):

    env -u PYTHONPATH PYTHONPATH=. ../.venv/bin/python ../docs/submission/calculations/measure_scripted_calls.py

Each scenario runs on a temporary copy of backend/var/marico.db (the working database is only
copied, never written). Writes measured_inputs.json next to this file.

What these numbers are: the model requests, characters, turns, tool calls and database rows that
the *scripted* calls produce through the real orchestrator, tools and engines. They are not live
model measurements: a live model may batch or add tool rounds, and real token counts depend on
the tokenizer. estimates.py converts them with stated assumptions.

It also checks the preconditions for prompt-cache hits within a call: every request repeats the
previous one exactly at its start, and appends fewer than the 20 lookback positions. That makes
hits possible; it does not measure a hit rate, which only live `usage` fields can.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import statistics
import tempfile
from datetime import date
from pathlib import Path

from app.agent.scenarios import run_scenario
from app.api.demos import ALL_SCENARIOS
from app.config import get_settings
from app.data.repository import connect

OUT = Path(__file__).with_name("measured_inputs.json")
REFERENCE_TABLES = {"dataset_metadata", "distributors", "products", "retailers", "retailer_preferences",
                    "purchase_history", "distributor_inventory", "call_scenarios"}


def row_counts(conn: sqlite3.Connection) -> dict[str, int]:
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    return {t: conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in tables if t not in REFERENCE_TABLES}


def blocks(message: dict) -> list[dict]:
    content = message["content"]
    return [{"type": "text", "text": content}] if isinstance(content, str) else list(content)


def generated_chars(message: dict) -> int:
    """Characters the model itself generated: reply text, plus each tool call's name and JSON input.
    Thinking blocks are scripted placeholders here; thinking is an assumption in estimates.py."""
    total = 0
    for block in blocks(message):
        if block["type"] == "text":
            total += len(block["text"])
        elif block["type"] == "tool_use":
            total += len(block["name"]) + len(json.dumps(block["input"], ensure_ascii=False))
    return total


def positions(messages: list[dict]) -> int:
    """Cache-lookback positions: one per block, except that a run of consecutive tool_use blocks,
    or of consecutive tool_result blocks, counts once (the Claude API's 20-position lookback rule)."""
    count, previous = 0, None
    for message in messages:
        for block in blocks(message):
            kind = block["type"]
            if not (kind == previous and kind in ("tool_use", "tool_result")):
                count += 1
            previous = kind
        previous = None
    return count


def prefix_report(requests: list[dict]) -> tuple[int, int, int]:
    """For each request after the first: is the previous request repeated exactly at its start
    (same system, same tools, previous messages unchanged), and how many positions were appended?
    These are the preconditions for a prompt-cache hit on the previous request's prefix."""
    pairs = broken = max_appended = 0
    for before, after in zip(requests, requests[1:]):
        pairs += 1
        same = (before["system"] == after["system"] and before["tools"] == after["tools"]
                and after["messages"][:len(before["messages"])] == before["messages"])
        broken += not same
        max_appended = max(max_appended, positions(after["messages"]) - positions(before["messages"]))
    return pairs, broken, max_appended


def stats(values: list[float]) -> dict[str, float]:
    return {"mean": round(statistics.mean(values), 2), "min": min(values), "max": max(values)}


def main() -> None:
    settings = get_settings()
    calls, system_chars, tools_chars = [], None, None
    with tempfile.TemporaryDirectory(prefix="marico-measure-") as tmp:
        for scenario in ALL_SCENARIOS:
            copy = Path(tmp) / f"{scenario.scenario_id}.db"
            shutil.copyfile(settings.database_path, copy)
            conn = connect(copy)
            try:
                before = row_counts(conn)
                run = run_scenario(scenario, conn, settings)
                after = row_counts(conn)
            finally:
                conn.close()
            requests = run.provider.requests
            if not requests:                       # blocked do-not-call call: no model request at all
                continue
            system_chars = len(requests[0]["system"])
            tools_chars = len(json.dumps(requests[0]["tools"], ensure_ascii=False))
            last = requests[-1]["messages"]
            pairs, broken, max_appended = prefix_report(requests)
            calls.append({
                "scenario_id": scenario.scenario_id,
                "retailer_turns": len(scenario.turns),
                "model_requests": len(requests),
                "tool_calls": len(run.audits()),
                "input_chars_per_request": [system_chars + tools_chars
                                            + len(json.dumps(r["messages"], ensure_ascii=False)) for r in requests],
                "model_output_chars": sum(len(json.dumps(m["content"], ensure_ascii=False))
                                          for m in last if m["role"] == "assistant"),
                "model_generated_chars": sum(generated_chars(m) for m in last if m["role"] == "assistant"),
                "prefix_pairs": pairs,
                "prefix_breaks": broken,
                "max_positions_appended": max_appended,
                "agent_spoken_chars": len(run.start.opening_line or "") + sum(len(r.reply or "") for r in run.results),
                "db_rows_written": sum(after[t] - before.get(t, 0) for t in after),
            })
    per_request = [x for c in calls for x in c["input_chars_per_request"]]
    summary = {
        "measured_on": date.today().isoformat(),
        "mode": "SIMULATED: scripted model responses through the real orchestrator, tools and engines",
        "calls_with_model_requests": len(calls),
        "system_prompt_chars_last_call": system_chars,
        "tool_definitions_chars": tools_chars,
        "input_chars_per_request": stats(per_request),
        "input_chars_per_call": stats([sum(c["input_chars_per_request"]) for c in calls]),
        **{key: stats([c[key] for c in calls]) for key in ("retailer_turns", "model_requests", "tool_calls",
                                                           "model_output_chars", "model_generated_chars",
                                                           "agent_spoken_chars", "db_rows_written")},
        "model_output_chars_note": "JSON of the assistant content blocks, wrappers and scripted thinking "
                                   "placeholders included; model_generated_chars counts text and tool calls only",
        "cache_prefix_check": {
            "request_pairs": sum(c["prefix_pairs"] for c in calls),
            "pairs_where_the_previous_request_is_not_repeated_exactly": sum(c["prefix_breaks"] for c in calls),
            "max_lookback_positions_appended_between_requests": max(c["max_positions_appended"] for c in calls),
            "lookback_limit": 20,
        },
    }
    OUT.write_text(json.dumps({"summary": summary, "calls": calls}, indent=1, ensure_ascii=False) + "\n")
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()
