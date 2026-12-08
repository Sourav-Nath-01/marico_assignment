"""The restricted tool registry: the only way the model's requests reach the business engines.

Every call goes through :meth:`ToolRegistry.execute`:

1. the name must be in the allowlist (``app.agent.tools.TOOL_SPECS``) - anything else is
   refused and never executed;
2. the tool must be allowed in the call's current state (backend state machine);
3. the arguments are validated by the tool's strict Pydantic model;
4. order changes are refused on a turn whose transcript confidence is low;
5. an identical mutating call already executed in the same retailer turn is not
   executed again (its earlier result is returned, marked as a duplicate);
6. the handler calls the existing Phase 1-3 services (retailer intelligence, SKU
   resolver, quantity normaliser, ``reservable_stock``, ``OrderService``) or
   ``CallRecords``. Handlers contain no SQL and no business rule of their own
   beyond the conversation gates;
7. the result is returned as JSON-safe data. The confirmation token never appears in it.

Retailer and distributor IDs always come from the session (the retailer master
mapping), never from the model.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError

from app.agent.conversation_state import ConversationState, InvalidStateTransition, check_transition
from app.agent.guards import (
    Decision,
    classify_identity_reply,
    classify_permission_reply,
    combine_confirmation,
    mentions_do_not_call,
    read_confirmation,
)
from app.agent.readback import READBACK_LANGUAGES, follow_up_question, render_readback
from app.agent.session import CallSession, PendingConfirmation, ToolAudit
from app.agent.tools import TOOLS_BY_NAME, Args, ToolSpec
from app.config import Settings
from app.domain.alternatives import find_pack_alternatives
from app.domain.calls import (
    CallbackReason,
    ComplaintCategory,
    ConsentStatus,
    EscalationReason,
    IdentityStatus,
    InsightType,
)
from app.domain.context import HISTORY_NOTE
from app.domain.cross_sell import evaluate_cross_sell
from app.domain.errors import DomainError, InventoryRecordMissingError, UnknownSkuError
from app.domain.inventory import classify_stock, snapshot_disclosure
from app.domain.models import stock_status_for_units
from app.domain.orders import (
    ConfirmationDecision,
    ConfirmationRequest,
    OrderStatus,
    OrderView,
    ResultCode,
)
from app.domain.pricing import PRICING_NOTE
from app.domain.quantity import normalize_quantity
from app.domain.sku_resolver import SkuResolver
from app.services.call_records import CallRecords
from app.services.order_management import OrderService, reservable_stock
from app.services.retailer_intelligence import load_catalogue, load_retailer_context, recommend_for_retailer

log = logging.getLogger("app.agent.tools")
S = ConversationState


@dataclass
class ToolOutcome:
    name: str
    ok: bool
    code: str
    content: dict[str, Any]
    duplicate: bool = False

    def as_tool_result(self, tool_use_id: str) -> dict[str, Any]:
        return {"type": "tool_result", "tool_use_id": tool_use_id,
                "content": json.dumps(self.content, ensure_ascii=False, default=str), "is_error": not self.ok}


class ToolRefusal(Exception):
    """A handler's controlled refusal: returned to the model as an error result."""

    def __init__(self, code: str, message: str, **detail: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail


@dataclass
class TurnLedger:
    """What ran in the current retailer turn (for duplicate suppression and the audit)."""

    executed: dict[tuple[str, str], ToolOutcome] = field(default_factory=dict)
    confirmation_codes: list[str] = field(default_factory=list)


def order_view_data(view: OrderView | None) -> dict[str, Any] | None:
    if view is None:
        return None
    return {
        "order_id": view.order_id,
        "status": view.order_status.value,
        "cart_version": view.cart_version,
        "lines": [{"sku_id": l.sku_id, "product": f"{l.product_name} {l.pack_size}", "quantity_units":
                   l.quantity_units, "selling_unit": l.selling_unit, "unit_billing_price_inr":
                   l.unit_billing_price_inr, "line_total_inr": l.line_total_inr} for l in view.lines],
        "total_value_inr": view.total_value_inr,
        "inventory_reserved": view.inventory_reserved,
        "distributor_integration": view.integration_status.value,
    }


def _amounts(data: Any, found: set[int]) -> None:
    """Collect every rupee figure of a tool result (the only amounts the agent may say)."""
    if isinstance(data, dict):
        for key, value in data.items():
            if isinstance(value, int) and not isinstance(value, bool) and any(
                    k in key for k in ("inr", "price", "value", "total")):
                found.add(value)
            else:
                _amounts(value, found)
    elif isinstance(data, (list, tuple)):
        for item in data:
            _amounts(item, found)


class ToolRegistry:
    def __init__(self, conn: sqlite3.Connection, settings: Settings, orders: OrderService, records: CallRecords,
                 *, low_confidence_threshold: float) -> None:
        self._conn = conn
        self._settings = settings
        self._orders = orders
        self._records = records
        self._catalogue = load_catalogue(conn)
        self._resolver = SkuResolver(self._catalogue)
        self._low_confidence_threshold = low_confidence_threshold
        self._handlers: dict[str, Callable[[CallSession, Any], dict[str, Any]]] = {
            name: getattr(self, f"_tool_{name}") for name in TOOLS_BY_NAME
        }

    # ------------------------------------------------------------------ pipeline

    def execute(self, session: CallSession, name: Any, raw_input: Any, ledger: TurnLedger) -> ToolOutcome:
        started = time.monotonic()
        outcome = self._execute(session, name, raw_input, ledger)
        return self._audited(session, name, outcome, started)

    def reject(self, session: CallSession, name: Any, code: str, message: str) -> ToolOutcome:
        """Answer a tool_use block without executing it (a truncated response, too many calls at once)."""
        outcome = self._error(str(name)[:64], code, f"{message}; nothing was executed")
        return self._audited(session, name, outcome, time.monotonic())

    def _audited(self, session: CallSession, name: Any, outcome: ToolOutcome, started: float) -> ToolOutcome:
        duration = int((time.monotonic() - started) * 1000)
        outcome.content.setdefault("call_state", session.state.value)
        _amounts(outcome.content, session.known_amounts)
        tool_name = name if isinstance(name, str) and name in TOOLS_BY_NAME else "<not allowlisted>"
        session.audit.append(ToolAudit(turn=session.turn, name=tool_name, code=outcome.code, ok=outcome.ok,
                                       duration_ms=duration, duplicate=outcome.duplicate,
                                       state_after=session.state.value))
        session.metrics.tool_calls += 1
        if not outcome.ok:
            session.metrics.tool_errors += 1
        log.info("tool call_id=%s turn=%d name=%s code=%s ok=%s duplicate=%s duration_ms=%d state=%s",
                 session.call_id, session.turn, tool_name, outcome.code, outcome.ok, outcome.duplicate, duration,
                 session.state.value)
        return outcome

    def _execute(self, session: CallSession, name: Any, raw_input: Any, ledger: TurnLedger) -> ToolOutcome:
        spec: ToolSpec | None = TOOLS_BY_NAME.get(name) if isinstance(name, str) else None
        if spec is None:
            return self._error(str(name)[:64], "UNKNOWN_TOOL", "this tool does not exist; nothing was executed")
        if session.state not in spec.allowed_states:
            allowed = [n for n, s in TOOLS_BY_NAME.items() if session.state in s.allowed_states]
            return self._error(spec.name, "TOOL_NOT_ALLOWED_IN_STATE",
                               f"{spec.name} is not available in call state {session.state.value}; "
                               f"nothing was executed", allowed_tools=allowed)
        try:
            args = spec.args_model.model_validate(raw_input if raw_input is not None else {})
        except ValidationError as exc:
            problems = [f"{'.'.join(str(p) for p in e['loc']) or 'input'}: {e['msg']}" for e in exc.errors()[:5]]
            return self._error(spec.name, "INVALID_ARGUMENTS", "the arguments were rejected; nothing was executed",
                               problems=problems)
        if spec.blocked_on_low_confidence and session.low_confidence_turn:
            return self._error(spec.name, "LOW_TRANSCRIPT_CONFIDENCE",
                               "the retailer's last words were not heard clearly; ask them to repeat before "
                               "changing or confirming the order. Nothing was executed.")
        key = (spec.name, args.model_dump_json())
        if spec.mutating and key in ledger.executed:
            earlier = ledger.executed[key]
            content = {**earlier.content, "duplicate_call": True,
                       "note": "an identical call was already executed in this turn; it was not repeated"}
            return ToolOutcome(spec.name, earlier.ok, earlier.code, content, duplicate=True)
        try:
            data = self._handlers[spec.name](session, args)
            outcome = ToolOutcome(spec.name, bool(data.pop("ok", True)), str(data.get("code", "OK")), data)
        except ToolRefusal as exc:
            outcome = self._error(spec.name, exc.code, exc.message, **exc.detail)
        except UnknownSkuError as exc:
            outcome = self._error(spec.name, "UNKNOWN_SKU", str(exc))
        except InventoryRecordMissingError as exc:
            outcome = self._error(spec.name, "NO_INVENTORY_RECORD", str(exc))
        except InvalidStateTransition as exc:
            outcome = self._error(spec.name, "STATE_TRANSITION_REFUSED", str(exc))
        except DomainError as exc:
            outcome = self._error(spec.name, type(exc).__name__.upper(), str(exc))
        except sqlite3.IntegrityError as exc:
            log.warning("tool %s refused by a database constraint: %s", spec.name, exc)
            outcome = self._error(spec.name, "REFUSED_BY_DATABASE", "the database refused the change; nothing "
                                  "was changed")
        except Exception as exc:   # noqa: BLE001 - a tool failure must not end the call
            log.exception("tool %s failed with %s", spec.name, type(exc).__name__)
            outcome = self._error(spec.name, "INTERNAL_ERROR", "the tool failed; nothing further was done")
        if spec.mutating:
            ledger.executed[key] = outcome
        return outcome

    @staticmethod
    def _error(name: str, code: str, message: str, **detail: Any) -> ToolOutcome:
        return ToolOutcome(name, False, code, {"code": code, "message": message, **detail})

    # ------------------------------------------------------------------ helpers

    @staticmethod
    def _move(session: CallSession, target: ConversationState) -> None:
        session.transition(target)

    @staticmethod
    def _require_identity(session: CallSession) -> None:
        if not session.identity_verified:
            raise ToolRefusal("IDENTITY_NOT_CONFIRMED", "this is only for the confirmed retailer or their authorised "
                              "representative; nothing was recorded")

    def _active_order(self, session: CallSession) -> str:
        if session.active_order_id is None:
            raise ToolRefusal("NO_ACTIVE_ORDER", "there is no draft order in this call; add an item first")
        return session.active_order_id

    def _sync_after_cart_change(self, session: CallSession, view: OrderView | None) -> None:
        """A cart change closes any read-back (the engine returns the order to DRAFT)."""
        if view is None:
            return
        if view.order_status is OrderStatus.DRAFT:
            session.pending_confirmation = None
            if session.state is S.AWAITING_CONFIRMATION:
                self._move(session, S.ORDER_IN_PROGRESS)

    def _order_result(self, result: Any) -> dict[str, Any]:
        issues = []
        for issue in result.issues:
            item: dict[str, Any] = {"code": issue.code.value, "sku_id": issue.sku_id, "message": issue.message}
            if issue.stock is not None:
                item["available_to_reserve_units"] = issue.stock.available_to_reserve_units
            issues.append(item)
        return {"ok": result.code.value in {c.value for c in (
                    ResultCode.LINE_ADDED, ResultCode.LINE_UPDATED, ResultCode.LINE_REMOVED, ResultCode.NO_CHANGE,
                    ResultCode.CANCELLED)},
                "code": result.code.value, "message": result.message, "issues": issues,
                "order": order_view_data(result.order)}

    def _product_label(self, sku_id: str) -> str:
        return self._catalogue.require(sku_id).display_name

    # ------------------------------------------------------------------ identity and consent

    def _tool_verify_retailer(self, session: CallSession, args: Any) -> dict[str, Any]:
        outcome = IdentityStatus(args.outcome)
        if outcome in (IdentityStatus.CONFIRMED_RETAILER, IdentityStatus.AUTHORISED_REPRESENTATIVE):
            decision, why = classify_identity_reply(session.latest_utterance, session.retailer_name)
            if decision is not Decision.CONFIRM:
                raise ToolRefusal("IDENTITY_NOT_CLEAR", "the latest reply does not clearly confirm who is speaking; "
                                  "ask again, politely, without sharing any retailer details", rule=why)
            check_transition(session.state, S.CONSENT_PENDING)
            session.identity_status, session.identity_turn = outcome, session.turn
            self._move(session, S.CONSENT_PENDING)
            return {"code": "IDENTITY_CONFIRMED", "identity": outcome.value,
                    "next": "In this reply, ask whether they have a minute to talk about their order. Record their "
                            "answer with record_conversation_permission in the next turn."}
        if outcome is IdentityStatus.WRONG_PARTY:
            check_transition(session.state, S.CLOSED)
            session.identity_status, session.end_reason = outcome, "WRONG_PARTY"
            self._move(session, S.CLOSED)
            return {"code": "WRONG_PARTY_CALL_CLOSED",
                    "next": "Apologise for the trouble and say goodbye. Share nothing about the retailer."}
        session.identity_status = outcome
        return {"code": "RETAILER_UNAVAILABLE",
                "next": "Offer to call back at a better time (request_callback with their words) or end politely. "
                        "Share nothing about the retailer's orders or history."}

    def _tool_record_conversation_permission(self, session: CallSession, args: Any) -> dict[str, Any]:
        if args.decision == "DECLINED":
            check_transition(session.state, S.SALES_DECLINED)
            session.consent_status = ConsentStatus.DECLINED
            self._move(session, S.SALES_DECLINED)
            return {"code": "PERMISSION_DECLINED",
                    "next": "Do not sell. Offer a callback at a better time; if they accept, record it with "
                            "request_callback; otherwise thank them and end the call."}
        if session.identity_turn is None or session.turn <= session.identity_turn:
            raise ToolRefusal("PERMISSION_NOT_ASKED_YET", "ask for permission to talk in your reply first; record "
                              "the retailer's answer in the next turn")
        decision, why = classify_permission_reply(session.latest_utterance)
        if decision is not Decision.CONFIRM:
            raise ToolRefusal("PERMISSION_NOT_CLEAR", "the latest reply is not a clear yes to talking now; if they "
                              "are busy, record DECLINED and offer a callback", rule=why)
        check_transition(session.state, S.ACTIVE)
        session.consent_status = ConsentStatus.GRANTED
        self._move(session, S.ACTIVE)
        return {"code": "PERMISSION_GRANTED",
                "next": "You may now use get_retailer_context and get_recommendations to personalise briefly."}

    # ------------------------------------------------------------------ retailer intelligence

    def _tool_get_retailer_context(self, session: CallSession, args: Any) -> dict[str, Any]:
        context = load_retailer_context(self._conn, session.retailer_id, self._settings)
        prefs = context.preferences
        history = sorted(context.purchase_history.records, key=lambda r: r.last_order_date, reverse=True)
        return {
            "code": "OK",
            "retailer": {"name": context.retailer.retailer_name, "city": context.retailer.city,
                         "outlet_type": context.retailer.outlet_type, "segment": context.retailer.retailer_segment},
            "preferred_language": prefs.preferred_language,
            "preferred_brands": list(prefs.preferred_brands),
            "purchase_frequency_days": prefs.purchase_frequency_days,
            "typical_order_value_inr": prefs.typical_order_value_inr,
            "purchase_history": [
                {"sku_id": r.sku_id, "product": self._product_label(r.sku_id),
                 "last_order_date": r.last_order_date.isoformat(),
                 "days_since_last_order": r.age_days(context.business_date),
                 "last_order_quantity_units": r.last_order_quantity_units,
                 "average_monthly_quantity_units": r.average_monthly_quantity_units}
                for r in history],
            "history_note": HISTORY_NOTE,
        }

    def _tool_get_recommendations(self, session: CallSession, args: Any) -> dict[str, Any]:
        response = recommend_for_retailer(self._conn, session.retailer_id, self._settings)
        suggestions = [
            {"rank": s.rank, "sku_id": s.sku_id, "product": s.display_name,
             "suggested_quantity_units": s.suggested_quantity_units,
             "snapshot_units_at_distributor": s.available_in_snapshot_units,
             "stock_band": s.snapshot_stock_status.value, "unit_billing_price_inr": s.unit_billing_price_inr,
             "estimated_line_value_inr": s.estimated_line_value_inr, "reason": s.explanation,
             "declined_in_this_call": s.sku_id in session.declined_offer_skus}
            for s in response.suggestions]
        return {
            "code": response.status.value, "message": response.message, "suggestions": suggestions,
            "out_of_stock_alternatives": [
                {"sku_id": a.original_sku_id, "product": a.original_display_name, "status": a.status.value,
                 "options": [o.sku_id for o in a.options if o.sku_id not in session.declined_offer_skus]}
                for a in response.out_of_stock_alternatives],
            "note": "Never repeat a suggestion marked declined_in_this_call. Check stock with check_inventory "
                    "before adding to the order. " + snapshot_disclosure(
                        response.distributor_id, response.snapshot_date, response.business_date),
        }

    def _tool_resolve_product(self, session: CallSession, args: Any) -> dict[str, Any]:
        resolution = self._resolver.resolve(args.product_text)
        return {
            "code": resolution.status.value,
            "matched_sku_id": resolution.matched_sku_id,
            "candidates": [{"sku_id": c.sku_id, "product": c.display_name} for c in resolution.candidates],
            "suggestions_not_confirmed": [{"sku_id": c.sku_id, "product": c.display_name}
                                          for c in resolution.suggestions],
            "clarification_required": resolution.clarification_required,
            "clarify": resolution.clarify,
            "message": resolution.reason,
        }

    def _tool_normalize_quantity(self, session: CallSession, args: Any) -> dict[str, Any]:
        products = [self._catalogue.require(sku_id) for sku_id in dict.fromkeys(args.sku_ids)]
        result = normalize_quantity(args.quantity_text, products)
        return {
            "code": result.status.value, "sku_id": result.sku_id, "sellable_units": result.sellable_units,
            "selling_unit": result.selling_unit,
            "options": [{"sku_id": o.sku_id, "product": o.display_name, "sellable_units": o.sellable_units}
                        for o in result.options],
            "clarification_required": result.clarification_required,
            "retailer_confirmation_required": result.retailer_confirmation_required,
            "message": result.reason,
        }

    def _tool_check_inventory(self, session: CallSession, args: Any) -> dict[str, Any]:
        product = self._catalogue.require(args.sku_id)
        stock = reservable_stock(self._conn, session.distributor_id, product.sku_id)
        available = stock.available_to_reserve_units
        outcome = classify_stock(args.requested_units, available).value if args.requested_units else None
        return {
            "code": "OK", "sku_id": product.sku_id, "product": product.display_name,
            "distributor_id": session.distributor_id,
            "available_to_reserve_units": available,
            "stock_band": stock_status_for_units(available).value,
            "requested_units": args.requested_units, "outcome": outcome, "moq_units": product.moq_units,
            "note": snapshot_disclosure(session.distributor_id, stock.snapshot_date, self._settings.business_date)
                    + " Units already reserved by confirmed orders are excluded. The order engine re-checks "
                      "at confirmation.",
        }

    def _tool_get_product_price(self, session: CallSession, args: Any) -> dict[str, Any]:
        product = self._catalogue.require(args.sku_id)
        return {
            "code": "OK", "sku_id": product.sku_id, "product": product.display_name,
            "pack_size": product.pack_size, "selling_unit": product.selling_unit, "moq_units": product.moq_units,
            "distributor_billing_price_inr": product.distributor_billing_price_inr,
            "mrp_reference_only_inr": product.mrp_inr,
            "note": PRICING_NOTE + " No discount, scheme or offer exists in the catalogue.",
        }

    def _tool_get_alternatives(self, session: CallSession, args: Any) -> dict[str, Any]:
        product = self._catalogue.require(args.sku_id)
        context = load_retailer_context(self._conn, session.retailer_id, self._settings)
        found = find_pack_alternatives(product, self._catalogue, context.distributor_stock,
                                       context.purchase_history.sku_ids)
        options = [{"sku_id": o.sku_id, "product": o.display_name,
                    "available_to_reserve_units": reservable_stock(
                        self._conn, session.distributor_id, o.sku_id).available_to_reserve_units,
                    "unit_billing_price_inr": o.unit_billing_price_inr,
                    "retailer_bought_before": o.retailer_has_purchase_history}
                   for o in found.options if o.sku_id not in session.declined_offer_skus]
        return {"code": found.status.value if options else "NO_ALTERNATIVE", "for_sku_id": product.sku_id,
                "options": options, "message": found.reason,
                "note": "Offer at most one, only with the retailer's agreement; they must state a new quantity."}

    def _tool_evaluate_cross_sell(self, session: CallSession, args: Any) -> dict[str, Any]:
        if session.cross_sell_declined:
            return {"code": "DECLINED_IN_THIS_CALL",
                    "message": "the retailer already declined the cross-sell suggestion in this call; do not offer it "
                               "or anything similar again"}
        context = load_retailer_context(self._conn, session.retailer_id, self._settings)
        assessment = evaluate_cross_sell(context, self._catalogue)
        offer = assessment.offer
        return {
            "code": assessment.status.value,
            "target": assessment.target_name,
            "options": [{"sku_id": o.sku_id, "product": o.display_name,
                         "snapshot_units_at_distributor": o.available_in_snapshot_units,
                         "unit_billing_price_inr": o.unit_billing_price_inr} for o in offer.options] if offer else [],
            "clarification_required": offer.clarification_required if offer else False,
            "evidence": [e.display_name for e in assessment.evidence],
            "message": assessment.reason,
            "note": "Suggest at most once, briefly, with the evidence as the reason. If declined, record it with "
                    "record_offer_response and do not repeat it.",
        }

    def _tool_record_offer_response(self, session: CallSession, args: Any) -> dict[str, Any]:
        for sku_id in args.sku_ids:
            self._catalogue.require(sku_id)
        if args.response == "DECLINED":
            session.declined_offer_skus.update(args.sku_ids)
            if args.offer == "CROSS_SELL":
                session.cross_sell_declined = True
            return {"code": "DECLINE_RECORDED",
                    "next": "Acknowledge politely and move on; do not suggest these again in this call."}
        return {"code": "ACCEPTANCE_NOTED", "next": "Agree the pack and quantity, then add the item."}

    # ------------------------------------------------------------------ order

    def _tool_add_order_item(self, session: CallSession, args: Any) -> dict[str, Any]:
        self._catalogue.require(args.sku_id)
        if session.active_order_id is None:
            check_transition(session.state, S.ORDER_IN_PROGRESS)
            created = self._orders.create_draft(session.retailer_id)
            if created.code is not ResultCode.DRAFT_CREATED:
                raise ToolRefusal(created.code.value, created.message)
            session.active_order_id = created.order.order_id
            session.order_ids.append(created.order.order_id)
            self._move(session, S.ORDER_IN_PROGRESS)
        result = self._orders.add_item(session.active_order_id, args.sku_id, args.quantity_units)
        self._sync_after_cart_change(session, result.order)
        return self._order_result(result)

    def _tool_update_order_item(self, session: CallSession, args: Any) -> dict[str, Any]:
        result = self._orders.update_quantity(self._active_order(session), args.sku_id, args.quantity_units)
        self._sync_after_cart_change(session, result.order)
        return self._order_result(result)

    def _tool_remove_order_item(self, session: CallSession, args: Any) -> dict[str, Any]:
        result = self._orders.remove_item(self._active_order(session), args.sku_id)
        self._sync_after_cart_change(session, result.order)
        return self._order_result(result)

    def _tool_get_order_summary(self, session: CallSession, args: Any) -> dict[str, Any]:
        order_id = session.active_order_id or (session.confirmed_order_ids[-1] if session.confirmed_order_ids
                                               else None)
        if order_id is None:
            return {"code": "NO_ORDER", "order": None, "message": "no order has been started in this call"}
        return {"code": "OK", "order": order_view_data(self._orders.get_order(order_id))}

    def _tool_prepare_order_readback(self, session: CallSession, args: Any) -> dict[str, Any]:
        order_id = self._active_order(session)
        check_transition(session.state, S.AWAITING_CONFIRMATION)
        language = session.current_language
        if language not in READBACK_LANGUAGES:
            # never silently read the order back in another language
            raise ToolRefusal("READBACK_LANGUAGE_UNSUPPORTED",
                              f"the order can be read back only in {', '.join(READBACK_LANGUAGES)} (reviewed "
                              f"templates); the conversation is in {language}. Ask the retailer which of these "
                              f"they want for the read-back and record it with set_conversation_language, or "
                              f"offer a callback from a person who speaks {language}. Nothing was read back.")
        result = self._orders.prepare_readback(order_id)
        session.pending_confirmation = None   # any earlier read-back was superseded by the engine
        if result.code is not ResultCode.READBACK_READY:
            if result.order is not None and result.order.order_status not in (OrderStatus.DRAFT,
                                                                              OrderStatus.AWAITING_CONFIRMATION):
                session.active_order_id = None   # e.g. sent to human review
                self._move(session, S.ACTIVE)
            elif session.state is S.AWAITING_CONFIRMATION:
                self._move(session, S.ORDER_IN_PROGRESS)
            return {"ok": False, "code": result.code.value, "message": result.message,
                    "issues": [{"code": i.code.value, "sku_id": i.sku_id, "message": i.message}
                               for i in result.issues], "order": order_view_data(result.order)}
        summary = result.summary
        text = render_readback(summary, language)
        session.pending_confirmation = PendingConfirmation(
            order_id=order_id, cart_version=result.order.cart_version, challenge_id=result.challenge_id,
            token=result.confirmation_token, expires_at=result.expires_at, readback_turn=session.turn,
            summary=summary, readback_text=text, readback_language=language)
        self._move(session, S.AWAITING_CONFIRMATION)
        return {
            "code": result.code.value,
            "readback_language": language,
            "readback_text": text,
            "lines": [{"sku_id": l.sku_id, "product": f"{l.product_name} {l.pack_size}", "quantity_units":
                       l.quantity_units, "selling_unit": l.selling_unit, "unit_billing_price_inr":
                       l.unit_billing_price_inr, "line_total_inr": l.line_total_inr} for l in summary.lines],
            "total_value_inr": summary.total_value_inr,
            "cart_version": summary.cart_version,
            "valid_until": result.expires_at,
            "price_refreshes": [r.model_dump() for r in result.price_refreshes],
            "next": "The backend reads readback_text to the retailer word for word, right after your reply; it "
                    "ends with the confirmation question. Do not restate the order or any figure yourself: write "
                    "at most one short sentence without numbers (or nothing but readback_text), and stop. Record "
                    "their answer in the next turn.",
        }

    def _tool_record_confirmation_decision(self, session: CallSession, args: Any) -> dict[str, Any]:
        pending = session.pending_confirmation
        if pending is None:
            raise ToolRefusal("NO_PENDING_READBACK", "there is no read-back awaiting an answer; prepare one first")
        if session.turn <= pending.readback_turn:
            raise ToolRefusal("RETAILER_HAS_NOT_ANSWERED", "the retailer has not answered the read-back yet; wait "
                              "for their reply in the next turn")
        if not pending.delivered:
            raise ToolRefusal("READBACK_NOT_DELIVERED", "the read-back did not reach the retailer; prepare and read "
                              "it again")
        reading = read_confirmation(session.latest_utterance)
        rule, why = reading.decision, reading.reason
        model = Decision(args.decision)
        decided = combine_confirmation(model, rule)
        # The Phase 3 contract knows CONFIRM / DECLINE / UNCLEAR. A change request closes the
        # read-back exactly like a decline (challenge closed, token void, order back to DRAFT);
        # the change itself then goes through the normal cart tools and a fresh read-back.
        sent = {Decision.CONFIRM: ConfirmationDecision.CONFIRM, Decision.DECLINE: ConfirmationDecision.DECLINE,
                Decision.MODIFY: ConfirmationDecision.DECLINE}.get(decided, ConfirmationDecision.UNCLEAR)
        request = ConfirmationRequest(
            order_id=pending.order_id, retailer_id=session.retailer_id, cart_version=pending.cart_version,
            decision=sent, confirmation_token=pending.token.get_secret_value(),
            idempotency_key=f"{session.call_id}:{pending.challenge_id}:t{session.turn}",
        )
        result = self._orders.confirm(request)
        code = result.code
        guard = {"model_decision": model.value, "rule_decision": rule.value, "rule_reason": why,
                 "decision": decided.value, "decision_sent_to_order_engine": sent.value}
        data: dict[str, Any] = {"code": code.value, "message": result.message, "guard": guard,
                                "order": order_view_data(result.order),
                                "issues": [{"code": i.code.value, "sku_id": i.sku_id, "message": i.message}
                                           for i in result.issues]}
        if result.confirmed or code is ResultCode.ALREADY_CONFIRMED:
            session.pending_confirmation, session.active_order_id = None, None
            if pending.order_id not in session.confirmed_order_ids:
                session.confirmed_order_ids.append(pending.order_id)
            self._move(session, S.ACTIVE)
            data["next"] = ("Tell the retailer the order is confirmed and the stock is reserved; it is queued for "
                            "the distributor's system, which has not acknowledged it yet. No delivery date is known.")
            return data
        if code is ResultCode.UNCLEAR:
            language = session.current_language if session.current_language in READBACK_LANGUAGES \
                else pending.readback_language
            session.follow_up_turn = session.turn
            data["ok"] = True
            data["follow_up_question"] = follow_up_question(language)
            data["next"] = ("The order is NOT confirmed; the read-back stays valid. Reply with exactly "
                            "follow_up_question (it asks for an explicit \"yes, confirm\") and nothing that "
                            "pressures them.")
            return data
        session.pending_confirmation = None
        if code is ResultCode.DECLINED and decided is Decision.MODIFY:
            data["ok"] = True
            data["code"] = "CHANGE_REQUESTED"
            data["message"] = ("the retailer asked for a change: the read-back and its confirmation token are "
                               "void and the order is a DRAFT again; nothing was confirmed or reserved")
            self._move(session, S.ORDER_IN_PROGRESS)
            data["next"] = ("Make the requested change with update_order_item / remove_order_item / add_order_item "
                            "(the usual checks apply), then prepare_order_readback again for a fresh read-back. "
                            "If the change is not clear, ask one question about it first.")
            return data
        if code is ResultCode.DECLINED:
            data["ok"] = True
            self._move(session, S.ORDER_IN_PROGRESS)
            data["next"] = ("The read-back is void and nothing was confirmed. If they said what to change, make that "
                            "change and prepare a fresh read-back; if they do not want the order, offer to cancel "
                            "it (cancel_draft_order). Do not push.")
            return data
        if code is ResultCode.NEEDS_REVIEW:
            session.active_order_id = None
            self._move(session, S.ACTIVE)
            data["ok"] = False
            data["next"] = "The order was sent to a person for review and is NOT confirmed. Tell the retailer."
            return data
        self._move(session, S.ORDER_IN_PROGRESS)
        data["ok"] = False
        data["next"] = "The order is NOT confirmed. Explain briefly, agree any change, then prepare a fresh read-back."
        return data

    def _tool_cancel_draft_order(self, session: CallSession, args: Any) -> dict[str, Any]:
        check_transition(session.state, S.ACTIVE)
        result = self._orders.cancel(self._active_order(session), reason=f"retailer request ({args.reason})")
        session.pending_confirmation, session.active_order_id = None, None
        self._move(session, S.ACTIVE)
        return self._order_result(result)

    # ------------------------------------------------------------------ exceptions and records

    def _stop_selling(self, session: CallSession) -> None:
        session.pending_confirmation = None   # the token is dropped: nothing can be confirmed in this call

    def _tool_request_callback(self, session: CallSession, args: Any) -> dict[str, Any]:
        target = session.state if session.state in (S.ESCALATED, S.CALLBACK_REQUESTED) else S.CALLBACK_REQUESTED
        check_transition(session.state, target)
        record = self._records.request_callback(session.retailer_id, session.call_id,
                                                reason=CallbackReason(args.reason),
                                                requested_time_text=args.requested_time_text)
        session.callback_ids.append(record.callback_id)
        self._stop_selling(session)
        self._move(session, target)
        return {"code": "CALLBACK_RECORDED", "callback_id": record.callback_id, "status": record.status,
                "scheduled": False, "understood_as": record.interpretation.window_text(),
                "interpretation_note": record.interpretation.note,
                "within_usual_calling_window": record.within_calling_window,
                "next": "Tell the retailer a colleague will arrange the call back around the time they asked; do "
                        "not promise an exact time. Then thank them and end the call."}

    def _tool_record_complaint(self, session: CallSession, args: Any) -> dict[str, Any]:
        self._require_identity(session)
        check_transition(session.state, S.ESCALATED)
        record = self._records.record_complaint(session.retailer_id, session.call_id,
                                                category=ComplaintCategory(args.category), summary=args.summary,
                                                retailer_reference=args.retailer_reference)
        session.complaint_ids.append(record.complaint_id)
        session.escalation_ids.append(record.escalation_id)
        self._stop_selling(session)
        self._move(session, S.ESCALATED)
        return {"code": "COMPLAINT_RECORDED_AND_ESCALATED", "complaint_id": record.complaint_id,
                "escalation_id": record.escalation_id,
                "next": "Apologise for the trouble, say a person from Marico will follow up on it, and do not "
                        "continue selling. Ask if there is anything else, then end the call."}

    def _tool_escalate_to_human(self, session: CallSession, args: Any) -> dict[str, Any]:
        self._require_identity(session)
        reason = EscalationReason(args.reason)
        stops = reason is not EscalationReason.COMMERCIAL_REQUEST
        if stops:
            check_transition(session.state, S.ESCALATED)
        escalation_id = self._records.escalate(session.retailer_id, session.call_id, reason=reason,
                                               summary=args.summary)
        session.escalation_ids.append(escalation_id)
        data: dict[str, Any] = {"code": "ESCALATED", "escalation_id": escalation_id}
        if args.callback_time_text:
            record = self._records.request_callback(session.retailer_id, session.call_id,
                                                    reason=CallbackReason.HUMAN_REQUESTED,
                                                    requested_time_text=args.callback_time_text,
                                                    escalation_id=escalation_id)
            session.callback_ids.append(record.callback_id)
            data.update(callback_id=record.callback_id, scheduled=False,
                        understood_as=record.interpretation.window_text())
        if stops:
            self._stop_selling(session)
            self._move(session, S.ESCALATED)
            data["next"] = ("Tell the retailer a Marico sales representative will contact them; do not promise an "
                            "exact time. Do not continue selling.")
        else:
            data["next"] = ("Tell the retailer you cannot offer that yourself and that the request has been passed "
                            "to a sales representative. Nothing has been promised. You may continue only if they wish.")
        return data

    def _tool_record_do_not_call(self, session: CallSession, args: Any) -> dict[str, Any]:
        check_transition(session.state, S.DO_NOT_CALL)
        result = self._records.record_do_not_call(session.retailer_id, session.call_id,
                                                  corroborated_by_rule=mentions_do_not_call(session.latest_utterance),
                                                  order_service=self._orders)
        session.suppression_id = result.suppression_id
        session.pending_confirmation, session.active_order_id = None, None
        self._move(session, S.DO_NOT_CALL)
        return {"code": "DO_NOT_CALL_RECORDED", "suppression_id": result.suppression_id,
                "cancelled_unconfirmed_orders": list(result.cancelled_order_ids),
                "cancelled_callbacks": list(result.cancelled_callback_ids),
                "next": "Apologise for the disturbance, confirm they will not be called again, and say goodbye."}

    def _tool_record_market_insight(self, session: CallSession, args: Any) -> dict[str, Any]:
        self._require_identity(session)
        insight_id = self._records.record_market_insight(session.retailer_id, session.call_id,
                                                         insight_type=InsightType(args.insight_type),
                                                         summary=args.summary)
        session.insight_ids.append(insight_id)
        return {"code": "INSIGHT_RECORDED", "insight_id": insight_id,
                "next": "Thank them for the information; do not push an order."}

    def _tool_set_conversation_language(self, session: CallSession, args: Any) -> dict[str, Any]:
        previous = session.current_language
        session.switch_language(args.language, args.reason)
        return {"code": "LANGUAGE_SET", "previous_language": previous, "reply_language": session.current_language,
                "next": "Continue the same conversation and order in the new language."}

    def _tool_end_call(self, session: CallSession, args: Any) -> dict[str, Any]:
        check_transition(session.state, S.CLOSED)
        session.end_reason = args.reason
        self._move(session, S.CLOSED)
        return {"code": "CALL_ENDING", "next": "Say a brief goodbye in this reply. Do not call any more tools."}
