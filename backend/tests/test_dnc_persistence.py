"""A do-not-call request persists independently of the Excel reference data.

End to end: the retailer asks for no further calls during a (scripted) call -> the backend
records a suppression -> the original workbook is loaded again through the loader's own
entry point -> the suppression is still active -> another call is attempted and blocked
before any conversation, with zero LLM requests.
"""

from __future__ import annotations

import hashlib

import pytest

from app.agent.orchestrator import CallAgent
from app.agent.provider import ProviderRequest, ProviderResponse
from app.agent.scenarios import SCENARIOS_BY_ID, run_scenario
from app.data import loader
from app.data.repository import connect
from app.services.call_records import contactable_due_retailer_ids


class CountingProvider:
    """Fails the test if the agent ever asks a model anything."""

    name = "counting"
    model = "none"

    def __init__(self) -> None:
        self.requests = 0

    def complete(self, request: ProviderRequest) -> ProviderResponse:
        self.requests += 1
        raise AssertionError("a blocked retailer must never reach the model")


def sha256(path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_do_not_call_survives_a_reload_of_the_original_workbook_and_blocks_the_next_call(
        scratch_db, scratch_settings, monkeypatch, capsys):
    workbook = scratch_settings.workbook_path
    workbook_hash = sha256(workbook)

    # 1-2. the retailer asks for no further calls; the backend records the suppression
    connection = connect(scratch_db)
    try:
        assert not connection.execute("SELECT do_not_call FROM retailer_preferences WHERE retailer_id = 'R039'").fetchone()[0]
        run = run_scenario(SCENARIOS_BY_ID["CS16"], connection, scratch_settings)
        assert run.summary().outcome == "DO_NOT_CALL_REQUESTED"
        before = [dict(r) for r in connection.execute("SELECT * FROM contact_suppressions")]
        assert [(r["retailer_id"], r["corroborated_by_rule"]) for r in before] == [("R039", 1)]
        due_before = contactable_due_retailer_ids(connection, scratch_settings)
    finally:
        connection.close()

    # 3. run the original workbook loader again (its command-line entry point, on this database)
    monkeypatch.setenv("MARICO_WORKBOOK_PATH", str(workbook))
    monkeypatch.setenv("MARICO_DATABASE_PATH", str(scratch_db))
    assert loader.main([]) == 0
    assert f"into {scratch_db}" in capsys.readouterr().out
    assert sha256(workbook) == workbook_hash                       # the workbook itself is untouched

    connection = connect(scratch_db)
    try:
        # 4. the suppression is still active; the reloaded workbook still says "not do-not-call"
        after = [dict(r) for r in connection.execute("SELECT * FROM contact_suppressions")]
        assert after == before
        assert not connection.execute("SELECT do_not_call FROM retailer_preferences WHERE retailer_id = 'R039'").fetchone()[0]
        agent = CallAgent(connection, scratch_settings, provider := CountingProvider())
        status = agent.records.contact_status("R039")
        assert not status.workbook_do_not_call and status.suppression_id == before[0]["suppression_id"]
        assert not status.allowed
        assert "R039" not in contactable_due_retailer_ids(connection, scratch_settings)
        assert set(contactable_due_retailer_ids(connection, scratch_settings)) == set(due_before)

        # 5-6. another simulated call is blocked before any conversation: zero LLM requests
        start = agent.start_call("R039")
        assert start.blocked and start.opening_line is None and start.block_reasons
        assert provider.requests == 0 and agent.session is None
        with pytest.raises(RuntimeError, match="no call in progress"):
            agent.handle_turn("Haan ji, Anand Stores bol raha hoon")
        assert provider.requests == 0
        record = dict(connection.execute("SELECT * FROM call_sessions WHERE call_id = ?",
                                         (start.call_id,)).fetchone())
        assert (record["status"], record["outcome"], record["blocked_reason"], record["llm_requests"],
                record["identity_status"]) == ("BLOCKED", "BLOCKED_DO_NOT_CALL", "DO_NOT_CALL", 0, "NOT_ATTEMPTED")

        # the database itself refuses a live call for the retailer, even through direct SQL
        with pytest.raises(Exception, match="do-not-call|DO_NOT_CALL|not contactable|suppress"):
            connection.execute(
                "INSERT INTO call_sessions (call_id, retailer_id, channel, status, identity_status, consent_status,"
                " llm_provider, started_at) VALUES ('CALL-X1', 'R039', 'TEXT_SIMULATION', 'IN_PROGRESS',"
                " 'PENDING', 'NOT_ASKED', 'test', '2026-11-20T10:00:00.000Z')")
    finally:
        connection.close()


def test_the_scenario_runner_blocks_a_suppressed_retailer_with_zero_llm_requests(scratch_db, scratch_settings):
    connection = connect(scratch_db)
    try:
        run_scenario(SCENARIOS_BY_ID["CS16"], connection, scratch_settings)
        loader.load_workbook_into_database(scratch_settings.workbook_path, scratch_db)
        again = run_scenario(SCENARIOS_BY_ID["CS01"], connection, scratch_settings)
        assert again.start.blocked and again.provider.requests == [] and again.results == []
        assert again.summary().outcome == "BLOCKED_DO_NOT_CALL"
    finally:
        connection.close()
