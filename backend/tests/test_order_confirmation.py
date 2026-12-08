"""Read-back, confirmation challenges, decisions, review, cancellation and expiry."""

from __future__ import annotations

import pytest
from order_helpers import counts, draft_with, dump, new_key, readback, request_for
from pydantic import ValidationError

from app.domain.errors import InvalidTransitionError
from app.domain.orders import (
    ALLOWED_TRANSITIONS,
    ConfirmationDecision,
    ConfirmationRequest,
    IntegrationStatus,
    OrderStatus,
    ResultCode,
    require_transition,
    sha256_hex,
)

RETAILER = "R039"  # Anand Stores, distributor D004
CONFIRM, DECLINE, UNCLEAR = ConfirmationDecision.CONFIRM, ConfirmationDecision.DECLINE, ConfirmationDecision.UNCLEAR


def _challenges(conn, order_id):
    return [tuple(r) for r in conn.execute(
        "SELECT status, cart_version FROM confirmation_challenges WHERE order_id = ? ORDER BY created_at, rowid",
        (order_id,))]


# --- read-back ----------------------------------------------------------------------------


def test_readback_is_canonical_and_built_from_stored_data(service, order_conn):
    order_id = draft_with(service, RETAILER, {"P001": 10, "P006": 5})
    rb = readback(service, order_id)
    assert rb.readback_text == rb.summary.text()
    assert rb.readback_text.splitlines() == [
        f"Order {order_id} for Anand Stores (R039), supplied by your distributor D004:",
        "1. Parachute Coconut Oil 500 ml (P001): 10 pieces at INR 176 each = INR 1760",
        "2. Saffola Gold 1 litre (P006): 5 1-litre packs at INR 168 each = INR 840",
        "Total: INR 2600 at the distributor billing price. No discounts, taxes, schemes or delivery charges "
        "are included.",
        "Stock was checked against the distributor's inventory snapshot of 2026-11-20 and is reserved only "
        "when you confirm.",
        "Do you confirm this order?",
    ]
    stored = order_conn.execute(
        "SELECT summary_json, summary_sha256, retailer_id, cart_version, status FROM confirmation_challenges "
        "WHERE challenge_id = ?", (rb.challenge_id,)).fetchone()
    assert stored["summary_json"] == rb.summary.canonical_json()
    assert stored["summary_sha256"] == sha256_hex(stored["summary_json"]) == rb.summary.sha256()
    assert (stored["retailer_id"], stored["cart_version"], stored["status"]) == (RETAILER, 2, "ACTIVE")
    assert rb.order.order_status is OrderStatus.AWAITING_CONFIRMATION


def test_only_the_token_hash_is_stored_and_the_token_never_leaks(service, order_conn):
    rb = readback(service, draft_with(service, RETAILER, {"P001": 1}))
    token = rb.confirmation_token.get_secret_value()
    assert len(token) >= 40
    everything = repr(dump(order_conn))
    assert token not in everything and sha256_hex(token) in everything
    assert token not in rb.model_dump_json() and token not in repr(rb)


def test_tokens_are_unpredictable(service):
    order_id = draft_with(service, RETAILER, {"P001": 1})
    tokens = {readback(service, order_id).confirmation_token.get_secret_value() for _ in range(20)}
    assert len(tokens) == 20


def test_empty_cart_cannot_be_read_back(service):
    order_id = service.create_draft(RETAILER).order.order_id
    assert service.prepare_readback(order_id).code is ResultCode.EMPTY_CART


def test_readback_revalidates_stock(service, order_conn):
    order_id = draft_with(service, RETAILER, {"P002": 15})
    other = draft_with(service, "R040", {"P002": 10})
    assert service.confirm(request_for(readback(service, other))).code is ResultCode.CONFIRMED
    result = service.prepare_readback(order_id)
    assert result.code is ResultCode.VALIDATION_FAILED and result.confirmation_token is None
    assert result.issues[0].stock.available_to_reserve_units == 9
    assert _challenges(order_conn, order_id) == []


# --- decisions ------------------------------------------------------------------------------


def test_confirm(service, order_conn):
    order_id = draft_with(service, RETAILER, {"P001": 10, "P006": 5})
    rb = readback(service, order_id)
    result = service.confirm(request_for(rb))
    assert result.code is ResultCode.CONFIRMED and result.confirmed and not result.requires_fresh_readback
    order = result.order
    assert order.order_status is OrderStatus.CONFIRMED and order.inventory_reserved
    assert order.integration_status is IntegrationStatus.PENDING_SUBMISSION
    assert "not yet delivered" in result.message
    assert _challenges(order_conn, order_id) == [("CONSUMED", 2)]
    assert counts(order_conn) == {"orders": 1, "order_lines": 2, "confirmation_challenges": 1,
                                  "inventory_reservations": 2, "confirmation_idempotency": 1, "oms_outbox": 1,
                                  "order_events": 5}


def test_decline_returns_to_draft_and_reserves_nothing(service, order_conn):
    order_id = draft_with(service, RETAILER, {"P001": 10})
    rb = readback(service, order_id)
    result = service.confirm(request_for(rb, decision=DECLINE))
    assert result.code is ResultCode.DECLINED and result.requires_fresh_readback
    assert result.order.order_status is OrderStatus.DRAFT
    assert counts(order_conn)["inventory_reservations"] == 0
    assert _challenges(order_conn, order_id) == [("DECLINED", 1)]
    again = service.confirm(request_for(rb))  # the declined read-back cannot be confirmed later
    assert again.code is ResultCode.CHALLENGE_NOT_ACTIVE and again.order.order_status is OrderStatus.DRAFT


def test_unclear_leaves_the_order_unconfirmed(service, order_conn):
    order_id = draft_with(service, RETAILER, {"P001": 10})
    rb = readback(service, order_id)
    unclear = service.confirm(request_for(rb, decision=UNCLEAR))
    assert unclear.code is ResultCode.UNCLEAR and not unclear.confirmed
    assert unclear.order.order_status is OrderStatus.AWAITING_CONFIRMATION
    assert counts(order_conn)["inventory_reservations"] == 0
    assert _challenges(order_conn, order_id) == [("ACTIVE", 1)]
    assert service.confirm(request_for(rb)).code is ResultCode.CONFIRMED  # asked again: explicit CONFIRM


@pytest.mark.parametrize("decision", ["yes", "confirm", "Confirm", "haan", "ok", "", None, 1, True])
def test_only_an_exact_typed_decision_is_accepted(service, decision):
    rb = readback(service, draft_with(service, RETAILER, {"P001": 1}))
    with pytest.raises(ValidationError):
        request_for(rb, decision=decision)
    with pytest.raises(ValidationError):
        service.confirm({**request_for(rb).model_dump(), "decision": decision})


@pytest.mark.parametrize("field, value", [("cart_version", "1"), ("cart_version", 0), ("order_id", ""),
                                          ("idempotency_key", "short"), ("idempotency_key", "has space ok"),
                                          ("extra_field", "x")])
def test_malformed_requests_are_rejected(service, field, value):
    rb = readback(service, draft_with(service, RETAILER, {"P001": 1}))
    with pytest.raises(ValidationError):
        ConfirmationRequest(**{**request_for(rb).model_dump(), field: value})


# --- token checks -------------------------------------------------------------------------


@pytest.mark.parametrize("token", [None, ""])
def test_missing_token(service, order_conn, token):
    rb = readback(service, draft_with(service, RETAILER, {"P001": 10}))
    before = dump(order_conn)
    result = service.confirm(request_for(rb, confirmation_token=token))
    assert result.code is ResultCode.TOKEN_MISSING and dump(order_conn) == before


def test_wrong_token(service, order_conn):
    rb = readback(service, draft_with(service, RETAILER, {"P001": 10}))
    before = dump(order_conn)
    result = service.confirm(request_for(rb, confirmation_token="not-the-token"))
    assert result.code is ResultCode.INVALID_TOKEN and dump(order_conn) == before
    assert service.confirm(request_for(rb)).code is ResultCode.CONFIRMED  # the real token still works


def test_expired_token(service, order_conn, clock, scratch_settings):
    order_id = draft_with(service, RETAILER, {"P001": 10})
    rb = readback(service, order_id)
    clock.advance(scratch_settings.confirmation_ttl_seconds)
    result = service.confirm(request_for(rb))
    assert result.code is ResultCode.CHALLENGE_EXPIRED and result.requires_fresh_readback
    assert result.order.order_status is OrderStatus.DRAFT
    assert counts(order_conn)["inventory_reservations"] == 0
    assert _challenges(order_conn, order_id) == [("EXPIRED", 1)]
    assert service.confirm(request_for(readback(service, order_id))).code is ResultCode.CONFIRMED


def test_token_valid_until_just_before_expiry(service, clock, scratch_settings):
    rb = readback(service, draft_with(service, RETAILER, {"P001": 10}))
    clock.advance(scratch_settings.confirmation_ttl_seconds - 1)
    assert service.confirm(request_for(rb)).code is ResultCode.CONFIRMED


def test_reused_token(service, order_conn):
    rb = readback(service, draft_with(service, RETAILER, {"P001": 10}))
    assert service.confirm(request_for(rb)).code is ResultCode.CONFIRMED
    before = dump(order_conn)
    reused = service.confirm(request_for(rb))  # new idempotency key, consumed token
    assert reused.code is ResultCode.ALREADY_CONFIRMED and dump(order_conn) == before


def test_cart_change_invalidates_the_readback(service, order_conn):
    order_id = draft_with(service, RETAILER, {"P001": 10})
    rb = readback(service, order_id)
    changed = service.add_item(order_id, "P006", 2)
    assert changed.order.order_status is OrderStatus.DRAFT and changed.order.cart_version == 2
    result = service.confirm(request_for(rb))
    assert result.code is ResultCode.CHALLENGE_NOT_ACTIVE and result.requires_fresh_readback
    assert "cart changed" in result.message
    assert counts(order_conn)["inventory_reservations"] == 0


def test_unchanged_quantity_keeps_the_readback_valid(service):
    order_id = draft_with(service, RETAILER, {"P001": 10})
    rb = readback(service, order_id)
    assert service.update_quantity(order_id, "P001", 10).code is ResultCode.NO_CHANGE
    assert service.confirm(request_for(rb)).code is ResultCode.CONFIRMED


def test_new_readback_invalidates_the_previous_token(service, order_conn):
    order_id = draft_with(service, RETAILER, {"P001": 10})
    first, second = readback(service, order_id), readback(service, order_id)
    assert service.confirm(request_for(first)).code is ResultCode.CHALLENGE_NOT_ACTIVE
    assert _challenges(order_conn, order_id) == [("INVALIDATED", 1), ("ACTIVE", 1)]
    assert service.confirm(request_for(second)).code is ResultCode.CONFIRMED


def test_another_retailers_token_is_rejected(service, order_conn):
    mine = readback(service, draft_with(service, RETAILER, {"P001": 10}))
    theirs = readback(service, draft_with(service, "R040", {"P001": 10}))
    before = dump(order_conn)
    swapped = request_for(mine, confirmation_token=theirs.confirmation_token.get_secret_value())
    assert service.confirm(swapped).code is ResultCode.INVALID_TOKEN
    assert service.confirm(request_for(mine, retailer_id="R040")).code is ResultCode.INVALID_TOKEN
    assert dump(order_conn) == before


def test_another_cart_versions_token_is_rejected(service, order_conn):
    order_id = draft_with(service, RETAILER, {"P001": 10})
    old = readback(service, order_id)                      # cart version 1
    service.update_quantity(order_id, "P001", 12)
    new = readback(service, order_id)                      # cart version 2
    assert service.confirm(request_for(old, cart_version=2)).code is ResultCode.CHALLENGE_NOT_ACTIVE
    mismatch = service.confirm(request_for(new, cart_version=1))
    assert mismatch.code is ResultCode.CART_VERSION_MISMATCH
    assert counts(order_conn)["inventory_reservations"] == 0
    assert service.confirm(request_for(new)).order.lines[0].quantity_units == 12


def test_cancelled_orders_token_is_dead(service):
    order_id = draft_with(service, RETAILER, {"P001": 10})
    rb = readback(service, order_id)
    assert service.cancel(order_id, reason="retailer hung up").code is ResultCode.CANCELLED
    assert service.confirm(request_for(rb)).code is ResultCode.CHALLENGE_NOT_ACTIVE


# --- changes between read-back and confirmation -------------------------------------------------


def test_price_change_after_readback_blocks_confirmation(service, order_conn):
    order_id = draft_with(service, RETAILER, {"P001": 10})
    rb = readback(service, order_id)
    order_conn.execute("UPDATE products SET distributor_billing_price_inr = 180 WHERE sku_id = 'P001'")
    result = service.confirm(request_for(rb))
    issue = result.issues[0]
    assert result.code is ResultCode.PRICE_CHANGED and result.requires_fresh_readback
    assert (issue.readback_unit_price_inr, issue.current_unit_price_inr) == (176, 180)
    assert result.order.order_status is OrderStatus.DRAFT and counts(order_conn)["inventory_reservations"] == 0
    fresh = readback(service, order_id)                     # the new price is read back, never applied silently
    assert [(r.previous_unit_price_inr, r.current_unit_price_inr) for r in fresh.price_refreshes] == [(176, 180)]
    assert "at INR 180 each = INR 1800" in fresh.readback_text and fresh.order.cart_version == 2
    assert service.confirm(request_for(fresh)).order.total_value_inr == 1800


def test_do_not_call_flag_set_after_readback_sends_order_to_review(service, order_conn):
    order_id = draft_with(service, RETAILER, {"P001": 10})
    rb = readback(service, order_id)
    order_conn.execute("UPDATE retailer_preferences SET do_not_call = 1 WHERE retailer_id = ?", (RETAILER,))
    result = service.confirm(request_for(rb))
    assert result.code is ResultCode.NEEDS_REVIEW
    assert result.order.order_status is OrderStatus.NEEDS_REVIEW and "do-not-call" in result.order.status_reason
    assert counts(order_conn)["inventory_reservations"] == 0 and counts(order_conn)["oms_outbox"] == 0


def test_distributor_remapping_after_readback_sends_order_to_review(service, order_conn):
    order_id = draft_with(service, RETAILER, {"P001": 10})
    rb = readback(service, order_id)
    order_conn.execute("UPDATE retailers SET distributor_id = 'D005' WHERE retailer_id = ?", (RETAILER,))
    result = service.confirm(request_for(rb))
    assert result.code is ResultCode.NEEDS_REVIEW and "D005" in result.order.status_reason
    assert result.order.distributor_id == "D004" and counts(order_conn)["inventory_reservations"] == 0


# --- cancellation and expiry ------------------------------------------------------------------------


def test_cancel_unconfirmed_orders(service, order_conn):
    draft = draft_with(service, RETAILER, {"P001": 1})
    awaiting = draft_with(service, "R040", {"P001": 1})
    readback(service, awaiting)
    for order_id in (draft, awaiting):
        result = service.cancel(order_id, reason="retailer does not want to order")
        assert result.code is ResultCode.CANCELLED and result.order.order_status is OrderStatus.CANCELLED
    assert service.cancel(draft, reason="again").code is ResultCode.ALREADY_CLOSED
    assert service.add_item(draft, "P006", 1).code is ResultCode.ORDER_NOT_OPEN
    with pytest.raises(ValueError):
        service.cancel(draft, reason=" ")


def test_cancelling_a_confirmed_order_requires_human_review(service, order_conn):
    order_id = draft_with(service, RETAILER, {"P001": 10})
    service.confirm(request_for(readback(service, order_id)))
    reservations = dump(order_conn, ("inventory_reservations",))
    result = service.cancel(order_id, reason="retailer called back to cancel")
    assert result.code is ResultCode.HUMAN_REVIEW_REQUIRED and not result.ok
    assert result.order.order_status is OrderStatus.CONFIRMED and result.order.inventory_reserved
    assert dump(order_conn, ("inventory_reservations",)) == reservations      # nothing released
    last = order_conn.execute("SELECT event_type, to_status FROM order_events WHERE order_id = ? "
                              "ORDER BY event_seq DESC LIMIT 1", (order_id,)).fetchone()
    assert tuple(last) == ("CANCELLATION_REVIEW_REQUESTED", "CONFIRMED")


def test_expire_unconfirmed_orders(service, clock, scratch_settings):
    stale = draft_with(service, RETAILER, {"P001": 1})
    stale_awaiting = draft_with(service, "R040", {"P001": 1})
    rb = readback(service, stale_awaiting)
    confirmed = draft_with(service, "R031", {"P001": 1})
    service.confirm(request_for(readback(service, confirmed)))
    clock.advance(scratch_settings.draft_order_ttl_seconds)
    fresh = draft_with(service, "R032", {"P001": 1})
    assert set(service.expire_stale_orders()) == {stale, stale_awaiting}
    assert service.get_order(stale).order_status is OrderStatus.EXPIRED
    assert service.get_order(fresh).order_status is OrderStatus.DRAFT
    assert service.get_order(confirmed).order_status is OrderStatus.CONFIRMED
    assert service.confirm(request_for(rb)).code is ResultCode.CHALLENGE_NOT_ACTIVE
    assert service.expire_order(confirmed).code is ResultCode.ALREADY_CLOSED
    assert service.expire_order(fresh).code is ResultCode.EXPIRED


# --- state machine ----------------------------------------------------------------------------------


def test_state_machine_closed_states_are_terminal():
    for closed in (OrderStatus.CONFIRMED, OrderStatus.CANCELLED, OrderStatus.EXPIRED, OrderStatus.NEEDS_REVIEW):
        assert ALLOWED_TRANSITIONS[closed] == frozenset()
        with pytest.raises(InvalidTransitionError):
            require_transition(closed, OrderStatus.DRAFT)
    with pytest.raises(InvalidTransitionError):
        require_transition(OrderStatus.DRAFT, OrderStatus.CONFIRMED)  # confirmation needs a read-back first
    require_transition(OrderStatus.AWAITING_CONFIRMATION, OrderStatus.CONFIRMED)


def test_events_trace_the_full_lifecycle(service, order_conn):
    order_id = draft_with(service, RETAILER, {"P001": 10})
    rb = readback(service, order_id)
    service.confirm(request_for(rb, decision=UNCLEAR))
    service.confirm(request_for(rb, decision=DECLINE))
    service.update_quantity(order_id, "P001", 8)
    service.confirm(request_for(readback(service, order_id), key=new_key("final")))
    events = [tuple(r) for r in order_conn.execute(
        "SELECT event_type, from_status, to_status FROM order_events WHERE order_id = ? ORDER BY event_seq",
        (order_id,))]
    assert events == [
        ("ORDER_CREATED", None, "DRAFT"), ("LINE_ADDED", "DRAFT", "DRAFT"),
        ("READBACK_PREPARED", "DRAFT", "AWAITING_CONFIRMATION"),
        ("CONFIRMATION_UNCLEAR", "AWAITING_CONFIRMATION", "AWAITING_CONFIRMATION"),
        ("DECLINED", "AWAITING_CONFIRMATION", "DRAFT"), ("LINE_UPDATED", "DRAFT", "DRAFT"),
        ("READBACK_PREPARED", "DRAFT", "AWAITING_CONFIRMATION"), ("CONFIRMED", "AWAITING_CONFIRMATION", "CONFIRMED"),
    ]
