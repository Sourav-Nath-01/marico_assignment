"""Persistent call records of the AI agent (schema v5, ``schema_calls.sql``).

The only module that writes the call tables. The agent's tools call these
methods; they never run SQL themselves. Every write is one ``BEGIN IMMEDIATE``
transaction; the database triggers enforce the same rules again (do-not-call
precedence, append-only records, finished calls immutable), so a bug here
fails closed instead of corrupting the records.

Do-not-call
-----------
The effective do-not-call status of a retailer is the workbook ``Do_Not_Call``
flag OR a suppression stored here. A suppression is created when a retailer asks
not to be called; reloading the workbook cannot remove it (the loader never
writes these tables). Recording one also, in the same transaction:

* cancels the retailer's pending callback requests (trigger);
* cancels the retailer's *unconfirmed* orders through ``OrderService.cancel``
  (nothing was reserved for them). Confirmed orders are never cancelled
  automatically; they stay as they are for a person to review.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from app.config import Settings
from app.data.repository import get_preferences, get_retailer, transaction
from app.domain.calls import (
    CallbackInterpretation,
    CallbackReason,
    CallbackRecord,
    CallChannel,
    CallOutcome,
    CallSummaryView,
    ComplaintCategory,
    ComplaintRecord,
    ConsentStatus,
    ContactStatus,
    EscalationReason,
    IdentityStatus,
    InsightType,
    SuppressionResult,
    interpret_callback_time,
)
from app.domain.errors import UnknownRetailerError
from app.domain.orders import format_timestamp, utc_now
from app.services.order_management import Clock, OrderService

MAX_SUMMARY_CHARS = 500


def new_record_id(prefix: str) -> str:
    return f"{prefix}-{secrets.token_hex(6).upper()}"


def _short(text: str, name: str, limit: int = MAX_SUMMARY_CHARS) -> str:
    text = " ".join(text.split())
    if not text:
        raise ValueError(f"{name} must not be empty")
    if len(text) > limit:
        raise ValueError(f"{name} must be at most {limit} characters")
    return text


class CallMetrics:
    """Running counters for one call (cost and latency monitoring; no text)."""

    __slots__ = ("llm_requests", "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
                 "tool_calls", "tool_errors")

    def __init__(self) -> None:
        for name in self.__slots__:
            setattr(self, name, 0)

    def as_dict(self) -> dict[str, int]:
        return {name: getattr(self, name) for name in self.__slots__}


class CallRecords:
    """Reads and writes the call tables for one database connection."""

    def __init__(self, conn: sqlite3.Connection, *, clock: Clock = utc_now) -> None:
        self._conn = conn
        self._clock = clock

    def _now(self) -> datetime:
        return self._clock()

    # ------------------------------------------------------------------ contact status

    def contact_status(self, retailer_id: str) -> ContactStatus:
        if get_retailer(self._conn, retailer_id) is None:
            raise UnknownRetailerError(f"unknown retailer {retailer_id!r}")
        preferences = get_preferences(self._conn, retailer_id)
        row = self._conn.execute("SELECT suppression_id FROM contact_suppressions WHERE retailer_id = ?",
                                 (retailer_id,)).fetchone()
        return ContactStatus(
            retailer_id=retailer_id,
            workbook_do_not_call=True if preferences is None else preferences.do_not_call,  # fail closed
            suppression_id=row["suppression_id"] if row else None,
        )

    def contactable(self, retailer_ids: Iterable[str]) -> tuple[str, ...]:
        """``retailer_ids`` without any retailer that must not be called (keeps the order)."""
        return tuple(r for r in retailer_ids if self.contact_status(r).allowed)

    # ------------------------------------------------------------------ call sessions

    def start_call(self, retailer_id: str, *, channel: CallChannel, llm_provider: str, llm_model: str | None,
                   starting_language: str) -> tuple[str, ContactStatus]:
        """Record a call attempt. A retailer that must not be called gets a BLOCKED record and nothing else."""
        call_id = new_record_id("CALL")
        stamp = format_timestamp(self._now())
        with transaction(self._conn):
            status = self.contact_status(retailer_id)
            if status.allowed:
                self._conn.execute(
                    "INSERT INTO call_sessions (call_id, retailer_id, channel, status, identity_status, consent_status, "
                    "starting_language, llm_provider, llm_model, started_at) "
                    "VALUES (?, ?, ?, 'IN_PROGRESS', 'PENDING', 'NOT_ASKED', ?, ?, ?, ?)",
                    (call_id, retailer_id, channel.value, starting_language, llm_provider, llm_model, stamp),
                )
            else:
                self._conn.execute(
                    "INSERT INTO call_sessions (call_id, retailer_id, channel, status, blocked_reason, outcome, "
                    "final_state, identity_status, consent_status, llm_provider, llm_model, started_at, ended_at) "
                    "VALUES (?, ?, ?, 'BLOCKED', 'DO_NOT_CALL', 'BLOCKED_DO_NOT_CALL', 'DO_NOT_CALL', "
                    "'NOT_ATTEMPTED', 'NOT_ASKED', ?, ?, ?, ?)",
                    (call_id, retailer_id, channel.value, llm_provider, llm_model, stamp, stamp),
                )
        return call_id, status

    def update_call(self, call_id: str, *, identity_status: IdentityStatus, consent_status: ConsentStatus,
                    final_language: str, order_ids: Iterable[str], metrics: CallMetrics) -> None:
        """Refresh the running fields of an in-progress call (a finished call cannot change)."""
        with transaction(self._conn):
            self._conn.execute(
                "UPDATE call_sessions SET identity_status = ?, consent_status = ?, final_language = ?, "
                "order_ids_json = ?, llm_requests = ?, input_tokens = ?, output_tokens = ?, cache_read_tokens = ?, "
                "cache_write_tokens = ?, tool_calls = ?, tool_errors = ? WHERE call_id = ? AND status = 'IN_PROGRESS'",
                (identity_status.value, consent_status.value, final_language, json.dumps(sorted(set(order_ids))),
                 *metrics.as_dict().values(), call_id),
            )

    def end_call(self, call_id: str, *, outcome: CallOutcome, final_state: str, identity_status: IdentityStatus,
                 consent_status: ConsentStatus, final_language: str, order_ids: Iterable[str],
                 metrics: CallMetrics) -> None:
        with transaction(self._conn):
            updated = self._conn.execute(
                "UPDATE call_sessions SET status = 'ENDED', outcome = ?, final_state = ?, identity_status = ?, "
                "consent_status = ?, final_language = ?, order_ids_json = ?, llm_requests = ?, input_tokens = ?, "
                "output_tokens = ?, cache_read_tokens = ?, cache_write_tokens = ?, tool_calls = ?, tool_errors = ?, "
                "ended_at = ? WHERE call_id = ? AND status = 'IN_PROGRESS'",
                (outcome.value, final_state, identity_status.value, consent_status.value, final_language,
                 json.dumps(sorted(set(order_ids))), *metrics.as_dict().values(), format_timestamp(self._now()),
                 call_id),
            ).rowcount
            if updated != 1:
                raise ValueError(f"call {call_id} is not in progress")

    # ------------------------------------------------------------------ do-not-call

    def record_do_not_call(self, retailer_id: str, call_id: str | None, *, corroborated_by_rule: bool,
                           order_service: OrderService | None = None) -> SuppressionResult:
        """Suppress all further contact. Idempotent: a second request returns the existing suppression."""
        stamp = format_timestamp(self._now())
        with transaction(self._conn):
            existing = self._conn.execute("SELECT suppression_id FROM contact_suppressions WHERE retailer_id = ?",
                                          (retailer_id,)).fetchone()
            if existing is not None:
                return SuppressionResult(suppression_id=existing["suppression_id"], retailer_id=retailer_id,
                                         created=False)
            if get_retailer(self._conn, retailer_id) is None:
                raise UnknownRetailerError(f"unknown retailer {retailer_id!r}")
            pending = tuple(r["callback_id"] for r in self._conn.execute(
                "SELECT callback_id FROM callback_requests WHERE retailer_id = ? AND status = "
                "'PENDING_HUMAN_SCHEDULING' ORDER BY callback_id", (retailer_id,)))
            open_orders = tuple(r["order_id"] for r in self._conn.execute(
                "SELECT order_id FROM orders WHERE retailer_id = ? AND status IN ('DRAFT', 'AWAITING_CONFIRMATION') "
                "ORDER BY order_id", (retailer_id,)))
            suppression_id = new_record_id("DNC")
            self._conn.execute(
                "INSERT INTO contact_suppressions (suppression_id, retailer_id, source, call_id, corroborated_by_rule, "
                "created_at) VALUES (?, ?, 'RETAILER_REQUEST_ON_CALL', ?, ?, ?)",
                (suppression_id, retailer_id, call_id, int(corroborated_by_rule), stamp),
            )   # the AFTER INSERT trigger cancels the pending callbacks
        cancelled_orders: list[str] = []
        if order_service is not None:
            for order_id in open_orders:   # unconfirmed only: nothing reserved, nothing released
                result = order_service.cancel(order_id, reason="retailer asked not to be called again")
                if result.code.value == "CANCELLED":
                    cancelled_orders.append(order_id)
        return SuppressionResult(suppression_id=suppression_id, retailer_id=retailer_id, created=True,
                                 cancelled_callback_ids=pending, cancelled_order_ids=tuple(cancelled_orders))

    # ------------------------------------------------------------------ callbacks, complaints, escalations

    def _calling_window_check(self, retailer_id: str, reading: CallbackInterpretation) -> bool | None:
        preferences = get_preferences(self._conn, retailer_id)
        if preferences is None or reading.status != "INTERPRETED":
            return None
        start, end = preferences.calling_window_start, preferences.calling_window_end
        if reading.earliest_local and reading.latest_local:
            return reading.earliest_local < end and reading.latest_local > start
        if reading.earliest_local:
            return reading.earliest_local < end
        if reading.latest_local:
            return reading.latest_local > start
        return None

    def request_callback(self, retailer_id: str, call_id: str, *, reason: CallbackReason,
                         requested_time_text: str, escalation_id: str | None = None) -> CallbackRecord:
        """Store a callback request for a person to schedule (nothing is scheduled automatically)."""
        requested = _short(requested_time_text, "requested_time_text", 200)
        reading = interpret_callback_time(requested)
        within = self._calling_window_check(retailer_id, reading)
        note = reading.note
        if within is False:
            preferences = get_preferences(self._conn, retailer_id)
            note += (f"; outside the retailer's usual calling window "
                     f"{preferences.calling_window_start:%H:%M}-{preferences.calling_window_end:%H:%M}")
        reading = reading.model_copy(update={"note": note})
        callback_id = new_record_id("CBK")
        with transaction(self._conn):
            self._conn.execute(
                "INSERT INTO callback_requests (callback_id, retailer_id, call_id, reason, requested_time_text, "
                "interpretation_status, interpreted_day, interpreted_earliest_local, interpreted_latest_local, "
                "interpretation_note, escalation_id, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING_HUMAN_SCHEDULING', ?)",
                (callback_id, retailer_id, call_id, reason.value, requested, reading.status, reading.day,
                 f"{reading.earliest_local:%H:%M}" if reading.earliest_local else None,
                 f"{reading.latest_local:%H:%M}" if reading.latest_local else None,
                 reading.note, escalation_id, format_timestamp(self._now())),
            )
        return CallbackRecord(callback_id=callback_id, retailer_id=retailer_id, call_id=call_id, reason=reason,
                              requested_time_text=requested, interpretation=reading, within_calling_window=within,
                              status="PENDING_HUMAN_SCHEDULING")

    def escalate(self, retailer_id: str, call_id: str, *, reason: EscalationReason, summary: str,
                 priority: str = "NORMAL") -> str:
        if reason is EscalationReason.COMPLAINT:
            raise ValueError("a complaint escalation is created by record_complaint")
        escalation_id = new_record_id("ESC")
        with transaction(self._conn):
            self._conn.execute(
                "INSERT INTO escalations (escalation_id, retailer_id, call_id, reason, summary, priority, status, "
                "created_at) VALUES (?, ?, ?, ?, ?, ?, 'OPEN', ?)",
                (escalation_id, retailer_id, call_id, reason.value, _short(summary, "summary"), priority,
                 format_timestamp(self._now())),
            )
        return escalation_id

    def record_complaint(self, retailer_id: str, call_id: str, *, category: ComplaintCategory, summary: str,
                         retailer_reference: str | None = None) -> ComplaintRecord:
        """Store the complaint and its escalation to a person, atomically."""
        summary = _short(summary, "summary")
        reference = _short(retailer_reference, "retailer_reference", 100) if retailer_reference else None
        complaint_id, escalation_id = new_record_id("CMP"), new_record_id("ESC")
        stamp = format_timestamp(self._now())
        with transaction(self._conn):
            self._conn.execute(
                "INSERT INTO complaints (complaint_id, retailer_id, call_id, category, summary, retailer_reference, "
                "status, created_at) VALUES (?, ?, ?, ?, ?, ?, 'OPEN', ?)",
                (complaint_id, retailer_id, call_id, category.value, summary, reference, stamp),
            )
            self._conn.execute(
                "INSERT INTO escalations (escalation_id, retailer_id, call_id, reason, complaint_id, summary, "
                "priority, status, created_at) VALUES (?, ?, ?, 'COMPLAINT', ?, ?, 'HIGH', 'OPEN', ?)",
                (escalation_id, retailer_id, call_id, complaint_id, f"Complaint ({category.value}): {summary}"[:500],
                 stamp),
            )
        return ComplaintRecord(complaint_id=complaint_id, escalation_id=escalation_id, category=category)

    def record_market_insight(self, retailer_id: str, call_id: str, *, insight_type: InsightType,
                              summary: str) -> str:
        insight_id = new_record_id("INS")
        with transaction(self._conn):
            self._conn.execute(
                "INSERT INTO market_insights (insight_id, retailer_id, call_id, insight_type, summary, basis, "
                "created_at) VALUES (?, ?, ?, ?, ?, 'RETAILER_STATEMENT_UNVERIFIED', ?)",
                (insight_id, retailer_id, call_id, insight_type.value, _short(summary, "summary"),
                 format_timestamp(self._now())),
            )
        return insight_id

    # ------------------------------------------------------------------ reading

    def call_summary(self, call_id: str) -> CallSummaryView:
        row = self._conn.execute("SELECT * FROM call_sessions WHERE call_id = ?", (call_id,)).fetchone()
        if row is None:
            raise LookupError(f"unknown call {call_id!r}")

        def ids(table: str, column: str) -> tuple[str, ...]:
            return tuple(r[0] for r in self._conn.execute(
                f"SELECT {column} FROM {table} WHERE call_id = ? ORDER BY created_at, {column}", (call_id,)))

        return CallSummaryView(
            call_id=call_id, retailer_id=row["retailer_id"], status=row["status"], outcome=row["outcome"],
            identity_status=row["identity_status"], consent_status=row["consent_status"],
            order_ids=tuple(json.loads(row["order_ids_json"])),
            suppression_ids=ids("contact_suppressions", "suppression_id"),
            callback_ids=ids("callback_requests", "callback_id"),
            complaint_ids=ids("complaints", "complaint_id"),
            escalation_ids=ids("escalations", "escalation_id"),
            insight_ids=ids("market_insights", "insight_id"),
        )

    def record_details(self, call_id: str) -> dict[str, list[dict[str, Any]]]:
        """Every row this call wrote, by table, as plain dicts (read-only; for audits, demos and tests)."""
        if self._conn.execute("SELECT 1 FROM call_sessions WHERE call_id = ?", (call_id,)).fetchone() is None:
            raise LookupError(f"unknown call {call_id!r}")
        tables = {"call_sessions": "started_at", "contact_suppressions": "created_at",
                  "callback_requests": "created_at", "complaints": "created_at", "escalations": "created_at",
                  "market_insights": "created_at"}
        return {table: [dict(r) for r in self._conn.execute(
                    f"SELECT * FROM {table} WHERE call_id = ? ORDER BY {order}", (call_id,))]
                for table, order in tables.items()}


def contactable_due_retailer_ids(conn: sqlite3.Connection, settings: Settings) -> tuple[str, ...]:
    """Phase 2's due list minus every retailer that must not be called (do-not-call takes precedence)."""
    from app.services.retailer_intelligence import due_retailer_ids

    return CallRecords(conn).contactable(due_retailer_ids(conn, settings))
