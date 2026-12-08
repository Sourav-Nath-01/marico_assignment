"""The call orchestrator: one text-first sales call from opening line to call record.

Turn loop (manual and inspectable, no SDK tool runner)::

    retailer text -> sanitise -> language check -> append <retailer_utterance> + <call_state>
      -> provider.complete()  -- tool_use --> registry.execute() for each block (allowlist, state,
             ^                                 validation, duplicates) -> tool_result per tool_use_id
             +---------------------------------+          (at most max_tool_rounds model calls)
      -> final text -> output guards (confirmation claim, delivery/discount promise, unverified rupee
         amount: one corrective round, then a deterministic safe reply; read-back figures: the
         canonical read-back is appended if any quantity or the total is missing) -> reply

The history is append-only: assistant content goes back exactly as received
(thinking blocks and signatures included), ``system`` and ``tools`` never change
within a call, and per-turn state is a new message. Provider failures keep the
state: the retailer hears a deterministic "please repeat", and after repeated
failures the call ends in a controlled way (with an escalation to a person when
the retailer was verified).

Startup fails closed: the database must be exactly the current schema (every
table, index and trigger), or :class:`AgentStartupError` is raised before any
call can start.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass, field
from typing import Any

from app.agent import responses
from app.agent.conversation_state import TERMINAL_STATES, ConversationState
from app.agent.guards import (
    Decision,
    amounts_in,
    claims_order_confirmed,
    promises_delivery,
    promises_discount,
    read_confirmation,
    sanitise_utterance,
    unverified_amounts,
)
from app.agent.language import language_switch
from app.agent.readback import READBACK_LANGUAGES, follow_up_question
from app.agent.prompts import render_system_prompt
from app.agent.provider import (
    LLMProvider,
    ProviderError,
    ProviderErrorCode,
    ProviderRequest,
    ProviderResponse,
    echo_content,
    validate_response,
)
from app.agent.session import CallSession, ToolAudit
from app.agent.settings import AgentSettings
from app.agent.tool_registry import ToolRegistry, TurnLedger, order_view_data
from app.agent.tools import api_tool_definitions, tools_allowed_in
from app.config import Settings
from app.data.loader import operational_schema_problem
from app.data.repository import get_preferences, get_retailer
from app.domain.calls import CallChannel, CallOutcome, ConsentStatus, EscalationReason, IdentityStatus
from app.domain.errors import UnknownRetailerError
from app.domain.orders import OrderView, utc_now
from app.services.call_records import CallRecords
from app.services.order_management import Clock, OrderService

log = logging.getLogger("app.agent")
S = ConversationState


class AgentStartupError(RuntimeError):
    """The agent refuses to run (fail closed), e.g. on an unexpected database schema."""


@dataclass(frozen=True)
class CallStart:
    call_id: str
    retailer_id: str
    blocked: bool
    opening_line: str | None
    state: ConversationState
    language: str | None
    block_reasons: tuple[str, ...] = ()


@dataclass
class TurnResult:
    reply: str
    state: ConversationState
    language: str
    identity_status: str
    consent_status: str
    tool_calls: list[ToolAudit] = field(default_factory=list)
    order: dict[str, Any] | None = None
    guard_events: list[str] = field(default_factory=list)
    provider_error: str | None = None
    ended: bool = False
    outcome: str | None = None


def require_operational_schema(conn: sqlite3.Connection) -> None:
    """Fail closed unless the database is exactly the current schema (tables, indexes, every trigger)."""
    problem = operational_schema_problem(conn)
    if problem is not None:
        raise AgentStartupError(f"{problem}. The agent will not start; check the database with "
                                f"python -m app.data.migrate --check")


class CallAgent:
    """Runs one call at a time on one database connection."""

    def __init__(self, conn: sqlite3.Connection, settings: Settings, provider: LLMProvider, *,
                 agent_settings: AgentSettings | None = None, clock: Clock = utc_now,
                 channel: CallChannel = CallChannel.TEXT_SIMULATION) -> None:
        require_operational_schema(conn)
        self._conn = conn
        self._settings = settings
        self._provider = provider
        self._agent = agent_settings or AgentSettings()
        self._channel = channel
        self.orders = OrderService(conn, settings, clock=clock)
        self.records = CallRecords(conn, clock=clock)
        self.registry = ToolRegistry(conn, settings, self.orders, self.records,
                                     low_confidence_threshold=self._agent.low_confidence_threshold)
        self.session: CallSession | None = None

    @property
    def agent_settings(self) -> AgentSettings:
        return self._agent

    # ------------------------------------------------------------------ start

    def start_call(self, retailer_id: str) -> CallStart:
        """Open a call. A retailer that must not be called is blocked before any conversation."""
        if self.session is not None and self.session.state not in TERMINAL_STATES:
            raise RuntimeError(f"call {self.session.call_id} is still in progress; end it first")
        retailer = get_retailer(self._conn, retailer_id)
        if retailer is None:
            raise UnknownRetailerError(f"unknown retailer {retailer_id!r}")
        preferences = get_preferences(self._conn, retailer_id)
        opening, language = responses.greeting(retailer.retailer_name, retailer.preferred_language)
        call_id, contact = self.records.start_call(retailer_id, channel=self._channel,
                                                   llm_provider=self._provider.name,
                                                   llm_model=self._provider.model, starting_language=language)
        if not contact.allowed:
            log.info("call blocked call_id=%s retailer=%s reasons=%s", call_id, retailer_id, contact.sources)
            self.session = None
            return CallStart(call_id=call_id, retailer_id=retailer_id, blocked=True, opening_line=None,
                             state=S.DO_NOT_CALL, language=None, block_reasons=contact.sources)
        window = (f"{preferences.calling_window_start:%H:%M}-{preferences.calling_window_end:%H:%M}"
                  if preferences else "unknown")
        session = CallSession(
            call_id=call_id, retailer_id=retailer_id, retailer_name=retailer.retailer_name,
            distributor_id=retailer.distributor_id, preferred_language=retailer.preferred_language,
            current_language=language, calling_window=window,
            system_prompt=render_system_prompt(
                retailer_name=retailer.retailer_name, retailer_id=retailer_id,
                preferred_language=retailer.preferred_language,
                snapshot_date=self._settings.snapshot_date.isoformat(),
                business_date=self._settings.business_date.isoformat()),
            tools=api_tool_definitions(),
        )
        session.messages.append({"role": "user", "content": [{"type": "text", "text": (
            "<operator_note>The call has connected. The opening line below has been spoken to the person who "
            "answered. Wait for their reply.</operator_note>")}]})
        session.messages.append({"role": "assistant", "content": [{"type": "text", "text": opening}]})
        session.transition(S.IDENTITY_PENDING)
        self.session = session
        self._save_progress()
        log.info("call started call_id=%s retailer=%s language=%s provider=%s", call_id, retailer_id, language,
                 self._provider.name)
        return CallStart(call_id=call_id, retailer_id=retailer_id, blocked=False, opening_line=opening,
                         state=session.state, language=language)

    # ------------------------------------------------------------------ a retailer turn

    def handle_turn(self, utterance: str, *, transcript_confidence: float | None = None) -> TurnResult:
        session = self._require_session()
        if session.state in TERMINAL_STATES:
            return self._result(responses.text("call_ended", session.current_language), [], [], None)
        session.turn += 1
        text = sanitise_utterance(utterance, max_chars=self._agent.max_utterance_chars)
        session.latest_utterance = text
        session.latest_confidence = transcript_confidence
        session.low_confidence_turn = (transcript_confidence is not None
                                       and transcript_confidence < self._agent.low_confidence_threshold)
        session.known_amounts |= amounts_in(text)        # the retailer's own figures may be repeated back
        if switched := language_switch(session.current_language, text):
            session.switch_language(switched, "RETAILER_SWITCHED")

        user_content: list[dict[str, Any]] = [{"type": "text", "text": f"<retailer_utterance>{text}"
                                                                       f"</retailer_utterance>"}]
        note = self._state_note(session)
        if self._agent.state_note_mode == "system_message":
            session.messages.append({"role": "user", "content": user_content})
            session.messages.append({"role": "system", "content": note})
        else:
            session.messages.append({"role": "user", "content": [*user_content, {"type": "text", "text": note}]})

        ledger = TurnLedger()
        audit_start = len(session.audit)
        guard_events: list[str] = []
        provider_error: str | None = None
        reply = self._run_model_loop(session, ledger, guard_events)
        if isinstance(reply, ProviderError):
            provider_error = reply.code.value
            reply = self._provider_failure(session, reply, guard_events)
        else:
            session.consecutive_provider_failures = 0    # only a delivered model reply ends a failure streak

        if session.state in TERMINAL_STATES:
            self._finish(session)
        else:
            self._save_progress()
        return self._result(reply, session.audit[audit_start:], guard_events, provider_error)

    def _run_model_loop(self, session: CallSession, ledger: TurnLedger,
                        guard_events: list[str]) -> str | ProviderError:
        corrections = 0
        for _ in range(self._agent.max_tool_rounds):
            try:
                response = self._provider.complete(ProviderRequest(
                    system=session.system_prompt, messages=session.messages, tools=session.tools,
                    max_tokens=self._agent.max_tokens))
                validate_response(response)
            except ProviderError as exc:
                return exc
            self._count_usage(session, response)
            content = echo_content(response.content)

            if response.stop_reason == "refusal":
                log.warning("model refusal call_id=%s category=%s", session.call_id, response.refusal_category)
                return ProviderError(ProviderErrorCode.MODEL_REFUSAL,
                                     f"the model declined to answer ({response.refusal_category})",
                                     request_id=response.request_id)

            tool_uses = [b for b in content if b.get("type") == "tool_use"]
            if tool_uses:
                session.messages.append({"role": "assistant", "content": content})
                results = []
                for index, block in enumerate(tool_uses):
                    if response.stop_reason == "max_tokens":
                        outcome = self.registry.reject(session, block.get("name"), "TRUNCATED_TOOL_CALL",
                                                       "the response was cut off before the call was complete")
                    elif index >= self._agent.max_tools_per_response:
                        outcome = self.registry.reject(session, block.get("name"), "TOO_MANY_TOOL_CALLS",
                                                       f"at most {self._agent.max_tools_per_response} tool calls "
                                                       f"are executed per response")
                    else:
                        outcome = self.registry.execute(session, block.get("name"), block.get("input"), ledger)
                    results.append(outcome.as_tool_result(block["id"]))
                session.messages.append({"role": "user", "content": results})
                continue

            if response.stop_reason == "pause_turn":
                if content:
                    session.messages.append({"role": "assistant", "content": content})
                continue

            if response.stop_reason == "max_tokens":
                # a reply cut off mid-way is never spoken: ask once for a shorter one
                guard_events.append("REPLY_TRUNCATED")
                if not any(b.get("type") == "text" and b["text"].strip() for b in content):
                    content = [*content, {"type": "text", "text": "[reply cut off]"}]   # keep the turns alternating
                session.messages.append({"role": "assistant", "content": content})
                session.messages.append({"role": "user", "content": [{"type": "text", "text": (
                    "<operator_note>Your last reply was cut off and NOT delivered. Reply again, in at most two "
                    "short sentences.</operator_note>")}]})
                continue

            candidate = "\n".join(b["text"].strip() for b in content
                                  if b.get("type") == "text" and b["text"].strip())
            if not candidate:
                guard_events.append(f"EMPTY_REPLY ({response.stop_reason})")
                return ProviderError(ProviderErrorCode.MALFORMED_RESPONSE, "the model returned no reply text")
            session.messages.append({"role": "assistant", "content": content})

            problems = self._output_problems(session, candidate)
            if problems and corrections == 0:
                corrections += 1
                guard_events.append("REPLY_WITHHELD: " + "; ".join(problems))
                session.messages.append({"role": "user", "content": [{"type": "text", "text": (
                    "<operator_note>Your last reply was NOT delivered to the retailer: " + "; ".join(problems)
                    + ". Write the reply again without that, using only facts from tool results of this call."
                    "</operator_note>")}]})
                continue
            if problems:
                guard_events.append("REPLY_REPLACED: " + "; ".join(problems))
                candidate = self._safe_reply(session, problems)
                session.messages.append({"role": "user", "content": [{"type": "text", "text": (
                    "<operator_note>Your reply was again not delivered. The backend spoke the next message "
                    "instead.</operator_note>")}]})
                session.messages.append({"role": "assistant", "content": [{"type": "text", "text": candidate}]})
            reply = self._complete_readback(session, candidate, guard_events)
            return self._ensure_follow_up(session, reply, guard_events)

        guard_events.append("MAX_TOOL_ROUNDS")
        fallback = responses.text("repeat_please", session.current_language)
        self._append_backend_reply(session, fallback)
        return fallback

    # ------------------------------------------------------------------ guards

    def _output_problems(self, session: CallSession, reply: str) -> list[str]:
        problems = []
        confirmed_now = any(a.turn == session.turn and a.name == "record_confirmation_decision"
                            and a.code in ("CONFIRMED", "ALREADY_CONFIRMED") for a in session.audit)
        claim_backed = confirmed_now or (session.confirmed_order_ids and session.active_order_id is None)
        if claims_order_confirmed(reply) and not claim_backed:
            problems.append("it says the order is confirmed, but the order engine has not confirmed the order "
                            "being discussed")
        if promises_delivery(reply):
            problems.append("it promises a delivery date or dispatch, which is not known")
        if promises_discount(reply):
            problems.append("it offers a discount, scheme or free goods, which do not exist")
        if unknown := unverified_amounts(reply, session.known_amounts):
            problems.append(f"it states rupee amounts that no tool returned: {sorted(unknown)}")
        return problems

    def _safe_reply(self, session: CallSession, problems: list[str]) -> str:
        keys = [key for key, marker in (("not_confirmed", "confirmed"), ("no_delivery_promise", "delivery"),
                                        ("no_discount", "discount")) if any(marker in p for p in problems)]
        reply = responses.clarification(keys, session.current_language) if keys else ""
        if any("rupee" in p for p in problems):
            reply = f"{reply} {responses.text('check_figure', session.current_language)}".strip()
        return reply

    def _complete_readback(self, session: CallSession, reply: str, guard_events: list[str]) -> str:
        """The retailer always hears the canonical localized read-back (app.agent.readback), never the
        model's own rendering of the order: figures are not translated or recalculated by the model."""
        pending = session.pending_confirmation
        if pending is None or pending.readback_turn != session.turn or pending.delivered:
            return reply
        canonical = pending.readback_text
        rest = reply.replace(canonical, "").strip() if canonical in reply else reply
        if any(ch.isdigit() for ch in rest):
            # the model restated order figures in its own words: that text is not spoken
            guard_events.append("READBACK_REPLACED_BY_CANONICAL: the reply restated order figures")
            reply = canonical
            self._backend_spoke(session, "Your reply restated order figures in your own words and was NOT "
                                         "delivered. The backend read the canonical read-back instead.", canonical)
        elif canonical not in reply:
            guard_events.append("READBACK_SPOKEN_BY_BACKEND")
            reply = f"{reply}\n{canonical}"
            self._backend_spoke(session, "Right after your reply, the backend read the canonical read-back.",
                                canonical)
        pending.delivered = True
        return reply

    def _ensure_follow_up(self, session: CallSession, reply: str, guard_events: list[str]) -> str:
        """After an answer to the read-back that is not an explicit confirmation, the reply ends with
        the explicit follow-up question (\"please say 'Yes, confirm'\")."""
        pending = session.pending_confirmation
        if (session.state is not S.AWAITING_CONFIRMATION or pending is None or not pending.delivered
                or pending.readback_turn >= session.turn):
            return reply
        if session.follow_up_turn != session.turn:
            recorded = any(a.turn == session.turn and a.name == "record_confirmation_decision" for a in session.audit)
            reading = read_confirmation(session.latest_utterance)
            if (recorded or session.low_confidence_turn or reading.decision is not Decision.UNCLEAR
                    or reading.kind == "question"):
                return reply
        language = session.current_language if session.current_language in READBACK_LANGUAGES \
            else pending.readback_language
        question = follow_up_question(language)
        if question in reply:
            return reply
        guard_events.append("CONFIRMATION_FOLLOW_UP_ADDED")
        self._backend_spoke(session, "Right after your reply, the backend asked for an explicit confirmation.",
                            question)
        return f"{reply}\n{question}"

    @staticmethod
    def _backend_spoke(session: CallSession, note: str, text: str) -> None:
        """Record in the history that the backend spoke ``text`` right after the model's reply."""
        session.messages.append({"role": "user", "content": [{"type": "text", "text": (
            f"<operator_note>{note} The next message is exactly what was spoken.</operator_note>")}]})
        session.messages.append({"role": "assistant", "content": [{"type": "text", "text": text}]})

    # ------------------------------------------------------------------ failures and the end of a call

    def _provider_failure(self, session: CallSession, error: ProviderError, guard_events: list[str]) -> str:
        session.consecutive_provider_failures += 1
        log.warning("provider failure call_id=%s code=%s request_id=%s consecutive=%d", session.call_id,
                    error.code.value, error.request_id, session.consecutive_provider_failures)
        guard_events.append(f"PROVIDER_FAILURE: {error.code.value}")
        if session.state in TERMINAL_STATES:
            # a tool already closed the call (goodbye not yet written): say a fixed goodbye
            reply = responses.text("do_not_call_goodbye" if session.state is S.DO_NOT_CALL else "goodbye",
                                   session.current_language)
            self._append_backend_reply(session, reply)
            return reply
        if session.consecutive_provider_failures < self._agent.max_consecutive_provider_failures:
            reply = responses.text("repeat_please", session.current_language)
            self._append_backend_reply(session, reply)
            return reply
        verified = session.identity_verified and session.consent_status is ConsentStatus.GRANTED
        if verified:
            escalation_id = self.records.escalate(
                session.retailer_id, session.call_id, reason=EscalationReason.AGENT_SERVICE_FAILURE,
                summary=f"The AI agent could not continue the call ({error.code.value}); please follow up.")
            session.escalation_ids.append(escalation_id)
        session.pending_confirmation = None
        session.closed_by_system = True
        session.end_reason = "SERVICE_FAILURE"
        session.transition(S.CLOSED)
        key = ("service_failure_end_unverified" if not verified else
               "service_failure_end_after_order" if session.confirmed_order_ids else "service_failure_end")
        reply = responses.text(key, session.current_language)
        self._append_backend_reply(session, reply)
        return reply

    def _append_backend_reply(self, session: CallSession, reply: str) -> None:
        """Keep the history alternating after a reply the backend produced itself."""
        last = session.messages[-1]["role"] if session.messages else None
        if last == "assistant":
            session.messages.append({"role": "user", "content": [{"type": "text", "text": (
                "<operator_note>The backend replied to the retailer itself.</operator_note>")}]})
        session.messages.append({"role": "assistant", "content": [{"type": "text", "text": reply}]})

    def end_call(self) -> None:
        """End the call from outside (e.g. the line dropped or the demo quit)."""
        session = self._require_session()
        if session.state not in TERMINAL_STATES:
            session.closed_by_system = True
            session.end_reason = session.end_reason or "ENDED_EXTERNALLY"
            session.transition(S.CLOSED)
        if self.records.call_summary(session.call_id).status == "IN_PROGRESS":
            self._finish(session)

    def _finish(self, session: CallSession) -> None:
        if session.active_order_id is not None:
            view = self.orders.get_order(session.active_order_id)
            if view.order_status.value in ("DRAFT", "AWAITING_CONFIRMATION"):
                self.orders.cancel(session.active_order_id, reason="call ended before the order was confirmed")
            session.active_order_id = None
        session.pending_confirmation = None
        if session.state is S.DO_NOT_CALL:
            session.transition(S.CLOSED)
        self.records.end_call(session.call_id, outcome=self.outcome(session), final_state=session.state.value,
                              identity_status=session.identity_status, consent_status=session.consent_status,
                              final_language=session.current_language, order_ids=session.order_ids,
                              metrics=session.metrics)
        log.info("call ended call_id=%s outcome=%s turns=%d tool_calls=%d llm_requests=%d fallback_responses=%d "
                 "served_models=%s", session.call_id, self.outcome(session).value, session.turn,
                 session.metrics.tool_calls, session.metrics.llm_requests, session.fallback_responses,
                 json.dumps(session.served_models, sort_keys=True))

    @staticmethod
    def outcome(session: CallSession) -> CallOutcome:
        if session.suppression_id:
            return CallOutcome.DO_NOT_CALL_REQUESTED
        if session.identity_status is IdentityStatus.WRONG_PARTY:
            return CallOutcome.WRONG_PARTY
        if session.complaint_ids or any(a.name == "escalate_to_human" and a.ok and not a.duplicate
                                        and a.state_after == S.ESCALATED.value for a in session.audit):
            return CallOutcome.ESCALATED
        if session.confirmed_order_ids:
            return CallOutcome.ORDER_CONFIRMED
        if session.callback_ids:
            return CallOutcome.CALLBACK_REQUESTED
        if session.consent_status is ConsentStatus.DECLINED:
            return CallOutcome.PERMISSION_DECLINED
        if session.identity_status is IdentityStatus.RETAILER_UNAVAILABLE:
            return CallOutcome.RETAILER_UNAVAILABLE
        if session.closed_by_system:
            return CallOutcome.ENDED_WITHOUT_CLOSING
        return CallOutcome.NO_ORDER

    # ------------------------------------------------------------------ helpers

    def _require_session(self) -> CallSession:
        if self.session is None:
            raise RuntimeError("no call in progress (it was blocked or never started)")
        return self.session

    def _count_usage(self, session: CallSession, response: ProviderResponse) -> None:
        if response.model:
            session.served_models[response.model] = session.served_models.get(response.model, 0) + 1
        if response.served_by_fallback:
            session.fallback_responses += 1
        metrics = session.metrics
        metrics.llm_requests += 1
        metrics.input_tokens += response.usage.input_tokens
        metrics.output_tokens += response.usage.output_tokens
        metrics.cache_read_tokens += response.usage.cache_read_input_tokens
        metrics.cache_write_tokens += response.usage.cache_creation_input_tokens

    def _save_progress(self) -> None:
        session = self._require_session()
        self.records.update_call(session.call_id, identity_status=session.identity_status,
                                 consent_status=session.consent_status, final_language=session.current_language,
                                 order_ids=session.order_ids, metrics=session.metrics)

    def _current_order(self, session: CallSession) -> OrderView | None:
        order_id = session.active_order_id or (session.confirmed_order_ids[-1] if session.confirmed_order_ids
                                               else None)
        return self.orders.get_order(order_id) if order_id else None

    def _state_note(self, session: CallSession) -> str:
        lines = [f"turn: {session.turn}", f"state: {session.state.value}",
                 f"identity: {session.identity_status.value}; permission: {session.consent_status.value}"]
        language = f"reply_language: {session.current_language}"
        if session.language_history and session.language_history[-1][0] == session.turn:
            _, before, after, _ = session.language_history[-1]
            language += f" (the retailer switched from {before} to {after}; keep the same conversation and order)"
        lines.append(language)
        if session.low_confidence_turn:
            lines.append("transcript_confidence: LOW - the retailer's words may be misheard. Ask them to repeat; "
                         "do not change or confirm the order this turn.")
        if session.identity_verified and session.consent_status is ConsentStatus.GRANTED:
            order = self._current_order(session)
            if order is not None:
                lines.append(f"order: {order.order_id} {order.order_status.value}, cart version "
                             f"{order.cart_version}, {len(order.lines)} line(s), total INR {order.total_value_inr}")
            if session.pending_confirmation is not None:
                lines.append(f"read_back: given on turn {session.pending_confirmation.readback_turn} in "
                             f"{session.pending_confirmation.readback_language}; the retailer's latest words answer "
                             f"it - record them with record_confirmation_decision (CONFIRM only for an explicit "
                             f"instruction to place the order; a bare ok / theek hai / haan / yes is UNCLEAR)")
            if session.confirmed_order_ids:
                lines.append(f"confirmed_in_this_call: {', '.join(session.confirmed_order_ids)}")
            if session.declined_offer_skus:
                lines.append(f"declined_suggestions: {', '.join(sorted(session.declined_offer_skus))} "
                             f"(never suggest again)")
        lines.append(f"tools_available_now: {', '.join(tools_allowed_in(session.state))}")
        return "<call_state>\n" + "\n".join(lines) + "\n</call_state>"

    def _result(self, reply: str, audit: list[ToolAudit], guard_events: list[str],
                provider_error: str | None) -> TurnResult:
        session = self._require_session()
        ended = session.state in TERMINAL_STATES
        order = self._current_order(session)
        if order is None and session.order_ids:
            order = self.orders.get_order(session.order_ids[-1])
        return TurnResult(
            reply=reply, state=session.state, language=session.current_language,
            identity_status=session.identity_status.value, consent_status=session.consent_status.value,
            tool_calls=list(audit), order=order_view_data(order), guard_events=guard_events,
            provider_error=provider_error, ended=ended, outcome=self.outcome(session).value if ended else None)


def tool_names(result: TurnResult) -> list[str]:
    return [a.name for a in result.tool_calls]


def dump_history(session: CallSession) -> str:
    """The model-facing history as JSON (for debugging; never contains the confirmation token)."""
    return json.dumps(session.messages, ensure_ascii=False, indent=1)
