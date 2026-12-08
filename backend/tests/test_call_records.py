"""Call records (schema v5): contact status, do-not-call, callbacks, complaints, escalations, insights.

The database triggers are tested directly (raw SQL), so they hold even if the
service layer were bypassed.
"""

from __future__ import annotations

import sqlite3

import pytest
from order_helpers import FakeClock, confirm_new_order, counts, draft_with, readback, request_for

from app.data.loader import load_workbook_into_database, rebuild_database
from app.data.repository import connect
from app.domain.calls import (
    CallbackReason,
    CallChannel,
    CallOutcome,
    ComplaintCategory,
    ConsentStatus,
    EscalationReason,
    IdentityStatus,
    InsightType,
)
from app.domain.orders import OrderStatus
from app.services.call_records import CallMetrics, CallRecords, contactable_due_retailer_ids
from app.services.order_management import OrderService

WORKBOOK_DNC = {"R001", "R025", "R082"}
STAMP = "2026-12-08T10:00:00.000Z"


@pytest.fixture
def db(scratch_db):
    connection = connect(scratch_db)
    yield connection
    connection.close()


@pytest.fixture
def records(db):
    return CallRecords(db, clock=FakeClock())


@pytest.fixture
def orders(db, scratch_settings):
    return OrderService(db, scratch_settings, clock=FakeClock())


def start(records: CallRecords, retailer_id: str = "R039") -> str:
    call_id, status = records.start_call(retailer_id, channel=CallChannel.TEXT_SIMULATION, llm_provider="scripted",
                                         llm_model=None, starting_language="Hindi")
    assert status.allowed
    return call_id


# ---------------------------------------------------------------------- contact status


def test_workbook_flag_and_suppression_both_block_contact(records):
    for retailer_id in WORKBOOK_DNC:
        status = records.contact_status(retailer_id)
        assert not status.allowed and status.workbook_do_not_call and status.suppression_id is None
    assert records.contact_status("R039").allowed
    records.record_do_not_call("R039", None, corroborated_by_rule=True)
    status = records.contact_status("R039")
    assert not status.allowed and not status.workbook_do_not_call and status.suppression_id.startswith("DNC-")
    assert records.contactable(["R001", "R039", "R002"]) == ("R002",)


def test_a_retailer_that_must_not_be_called_gets_only_a_blocked_record(records, db):
    call_id, status = records.start_call("R001", channel=CallChannel.TEXT_SIMULATION, llm_provider="scripted",
                                         llm_model=None, starting_language="Hindi")
    assert not status.allowed
    row = db.execute("SELECT * FROM call_sessions WHERE call_id = ?", (call_id,)).fetchone()
    assert (row["status"], row["blocked_reason"], row["outcome"], row["identity_status"]) == (
        "BLOCKED", "DO_NOT_CALL", "BLOCKED_DO_NOT_CALL", "NOT_ATTEMPTED")


@pytest.mark.parametrize("suppress", [False, True])
def test_the_database_refuses_a_live_call_to_a_do_not_call_retailer(db, records, suppress):
    retailer_id = "R039" if suppress else "R001"
    if suppress:
        records.record_do_not_call("R039", None, corroborated_by_rule=True)
    with pytest.raises(sqlite3.IntegrityError, match="do-not-call"):
        db.execute("INSERT INTO call_sessions (call_id, retailer_id, channel, status, identity_status, consent_status, "
                   "llm_provider, started_at) VALUES ('CALL-X', ?, 'TEXT_SIMULATION', 'IN_PROGRESS', 'PENDING', "
                   "'NOT_ASKED', 'scripted', ?)", (retailer_id, STAMP))


def test_due_list_never_contains_a_retailer_that_must_not_be_called(db, records, scratch_settings):
    due = contactable_due_retailer_ids(db, scratch_settings)
    assert due and not WORKBOOK_DNC & set(due)
    target = due[0]
    records.record_do_not_call(target, None, corroborated_by_rule=True)
    assert target not in contactable_due_retailer_ids(db, scratch_settings)


# ---------------------------------------------------------------------- do-not-call


def test_do_not_call_survives_a_workbook_reload_and_blocks_a_rebuild(scratch_db, scratch_settings):
    connection = connect(scratch_db)
    try:
        suppression_id = CallRecords(connection).record_do_not_call("R039", None, corroborated_by_rule=True).suppression_id
    finally:
        connection.close()
    load_workbook_into_database(scratch_settings.workbook_path, scratch_db)   # the workbook says Do_Not_Call = No
    with pytest.raises(RuntimeError, match="call record tables hold rows"):
        rebuild_database(scratch_settings.workbook_path, scratch_db)
    connection = connect(scratch_db)
    try:
        status = CallRecords(connection).contact_status("R039")
        assert not status.workbook_do_not_call and status.suppression_id == suppression_id and not status.allowed
    finally:
        connection.close()


def test_a_suppression_cannot_be_changed_or_deleted(db, records):
    records.record_do_not_call("R039", None, corroborated_by_rule=False)
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("UPDATE contact_suppressions SET retailer_id = 'R002'")
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("DELETE FROM contact_suppressions")
    assert db.execute("SELECT COUNT(*) FROM contact_suppressions").fetchone()[0] == 1


def test_do_not_call_is_idempotent(records):
    first = records.record_do_not_call("R039", None, corroborated_by_rule=True)
    second = records.record_do_not_call("R039", None, corroborated_by_rule=True)
    assert first.created and not second.created and first.suppression_id == second.suppression_id


def test_do_not_call_cancels_callbacks_and_unconfirmed_orders_but_keeps_confirmed_ones(db, records, orders):
    confirmed = confirm_new_order(orders, "R039", {"P001": 5}).order.order_id
    draft = draft_with(orders, "R039", {"P010": 2})
    call_id = start(records)
    callback = records.request_callback("R039", call_id, reason=CallbackReason.RETAILER_BUSY,
                                        requested_time_text="after 5 PM")
    before = counts(db)["inventory_reservations"]
    result = records.record_do_not_call("R039", call_id, corroborated_by_rule=True, order_service=orders)
    assert result.cancelled_callback_ids == (callback.callback_id,) and result.cancelled_order_ids == (draft,)
    assert db.execute("SELECT status FROM callback_requests").fetchone()[0] == "CANCELLED_DO_NOT_CALL"
    assert orders.get_order(draft).order_status is OrderStatus.CANCELLED
    assert orders.get_order(confirmed).order_status is OrderStatus.CONFIRMED
    assert counts(db)["inventory_reservations"] == before        # nothing released


def test_after_do_not_call_no_callback_order_or_confirmation_is_accepted(db, records, orders):
    order_id = draft_with(orders, "R039", {"P001": 5})
    rb = readback(orders, order_id)
    call_id = start(records)
    records.record_do_not_call("R039", call_id, corroborated_by_rule=True)    # no order service: order stays open
    with pytest.raises(sqlite3.IntegrityError, match="do-not-call"):
        records.request_callback("R039", call_id, reason=CallbackReason.OTHER, requested_time_text="tomorrow")
    with pytest.raises(sqlite3.IntegrityError, match="do-not-call"):
        orders.create_draft("R039")
    with pytest.raises(sqlite3.IntegrityError, match="do-not-call"):
        orders.confirm(request_for(rb))
    assert orders.get_order(order_id).order_status is OrderStatus.AWAITING_CONFIRMATION
    assert counts(db)["inventory_reservations"] == 0


# ---------------------------------------------------------------------- callbacks, complaints, escalations, insights


def test_callback_keeps_the_raw_words_and_is_never_scheduled(db, records):
    call_id = start(records)
    record = records.request_callback("R039", call_id, reason=CallbackReason.RETAILER_BUSY,
                                      requested_time_text="call me after 5 PM")
    assert record.scheduled is False and record.status == "PENDING_HUMAN_SCHEDULING"
    assert record.within_calling_window is False                  # R039's window is 12:00-14:00
    row = db.execute("SELECT * FROM callback_requests").fetchone()
    assert (row["requested_time_text"], row["interpretation_status"], row["interpreted_earliest_local"]) == (
        "call me after 5 PM", "INTERPRETED", "17:00")
    assert "outside the retailer's usual calling window 12:00-14:00" in row["interpretation_note"]


def test_an_uninterpretable_callback_time_is_stored_as_said(db, records):
    call_id = start(records)
    record = records.request_callback("R039", call_id, reason=CallbackReason.RETAILER_BUSY,
                                      requested_time_text="later, when the rush is over")
    assert record.interpretation.status == "NOT_INTERPRETED" and record.within_calling_window is None
    assert db.execute("SELECT interpreted_earliest_local FROM callback_requests").fetchone()[0] is None


def test_complaint_and_its_high_priority_escalation_are_created_together(db, records):
    call_id = start(records)
    complaint = records.record_complaint("R039", call_id, category=ComplaintCategory.WRONG_QUANTITY,
                                         summary="Last order: 12 received instead of 20.", retailer_reference=None)
    row = db.execute("SELECT reason, priority, complaint_id FROM escalations").fetchone()
    assert tuple(row) == ("COMPLAINT", "HIGH", complaint.complaint_id)
    with pytest.raises(ValueError, match="record_complaint"):
        records.escalate("R039", call_id, reason=EscalationReason.COMPLAINT, summary="x")
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO escalations (escalation_id, retailer_id, call_id, reason, summary, priority, status, "
                   "created_at) VALUES ('ESC-X', 'R039', ?, 'COMPLAINT', 's', 'HIGH', 'OPEN', ?)", (call_id, STAMP))


def test_a_failed_escalation_insert_leaves_no_orphan_complaint(db, records, monkeypatch):
    call_id = start(records)
    existing = records.escalate("R039", call_id, reason=EscalationReason.HUMAN_REQUESTED, summary="Wants a person.")
    ids = iter(["CMP-NEW000000001", existing])          # the escalation ID collides: its INSERT fails
    monkeypatch.setattr("app.services.call_records.new_record_id", lambda prefix: next(ids))
    with pytest.raises(sqlite3.IntegrityError):
        records.record_complaint("R039", call_id, category=ComplaintCategory.OTHER, summary="Damaged pack.")
    assert db.execute("SELECT COUNT(*) FROM complaints").fetchone()[0] == 0
    assert db.execute("SELECT COUNT(*) FROM escalations").fetchone()[0] == 1


@pytest.mark.parametrize("statement", [
    "UPDATE complaints SET status = 'CLOSED'",
    "DELETE FROM complaints",
    "UPDATE escalations SET priority = 'NORMAL'",
    "DELETE FROM escalations",
    "UPDATE market_insights SET summary = 'changed'",
    "DELETE FROM market_insights",
    "DELETE FROM callback_requests",
    "UPDATE callback_requests SET status = 'PENDING_HUMAN_SCHEDULING', requested_time_text = 'changed'",
])
def test_records_are_append_only(db, records, statement):
    call_id = start(records)
    records.record_complaint("R039", call_id, category=ComplaintCategory.SERVICE, summary="Rude delivery staff.")
    records.record_market_insight("R039", call_id, insight_type=InsightType.COMPETITOR_ACTIVITY,
                                  summary="Competitor scheme reported.")
    records.request_callback("R039", call_id, reason=CallbackReason.RETAILER_BUSY, requested_time_text="after 5 PM")
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(statement)


def test_insight_is_marked_as_an_unverified_retailer_statement(db, records):
    call_id = start(records)
    records.record_market_insight("R039", call_id, insight_type=InsightType.DEMAND_SIGNAL, summary="Fully stocked.")
    assert db.execute("SELECT basis FROM market_insights").fetchone()[0] == "RETAILER_STATEMENT_UNVERIFIED"


def test_summaries_are_short_and_non_empty(records):
    call_id = start(records)
    for summary in ("", "   ", "x" * 501):
        with pytest.raises(ValueError):
            records.record_market_insight("R039", call_id, insight_type=InsightType.OTHER, summary=summary)


# ---------------------------------------------------------------------- call sessions


def test_a_finished_call_cannot_change_or_be_deleted(db, records):
    call_id = start(records)
    metrics = CallMetrics()
    metrics.llm_requests, metrics.tool_calls = 3, 4
    records.end_call(call_id, outcome=CallOutcome.NO_ORDER, final_state="CLOSED",
                     identity_status=IdentityStatus.CONFIRMED_RETAILER, consent_status=ConsentStatus.GRANTED,
                     final_language="Hinglish", order_ids=[], metrics=metrics)
    with pytest.raises(ValueError, match="not in progress"):
        records.end_call(call_id, outcome=CallOutcome.ORDER_CONFIRMED, final_state="CLOSED",
                         identity_status=IdentityStatus.CONFIRMED_RETAILER, consent_status=ConsentStatus.GRANTED,
                         final_language="English", order_ids=[], metrics=metrics)
    records.update_call(call_id, identity_status=IdentityStatus.WRONG_PARTY, consent_status=ConsentStatus.DECLINED,
                        final_language="English", order_ids=[], metrics=CallMetrics())   # ignored: not in progress
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("UPDATE call_sessions SET outcome = 'ORDER_CONFIRMED'")
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("DELETE FROM call_sessions")
    row = db.execute("SELECT outcome, identity_status, llm_requests, tool_calls FROM call_sessions").fetchone()
    assert tuple(row) == ("NO_ORDER", "CONFIRMED_RETAILER", 3, 4)


def test_call_records_hold_no_transcript(db, records):
    columns = {r["name"] for table in ("call_sessions", "callback_requests", "complaints", "escalations",
                                       "market_insights", "contact_suppressions")
               for r in db.execute(f"PRAGMA table_info({table})")}
    assert not {"transcript", "messages", "utterance", "conversation", "prompt", "reply"} & columns
    call_id = start(records)
    details = records.record_details(call_id)
    assert set(details) == {"call_sessions", "contact_suppressions", "callback_requests", "complaints",
                            "escalations", "market_insights"}
    with pytest.raises(LookupError):
        records.record_details("CALL-NOPE")


def test_orders_tables_are_unchanged_by_call_records(db, records, orders):
    confirm_new_order(orders, "R002", {"P001": 3})
    before = counts(db)
    call_id = start(records)
    records.request_callback("R039", call_id, reason=CallbackReason.OTHER, requested_time_text="kal subah")
    records.record_market_insight("R039", call_id, insight_type=InsightType.OTHER, summary="Note.")
    assert counts(db) == before
