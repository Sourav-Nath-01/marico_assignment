"""Idempotent confirmation: replays, conflicts, consumed tokens, retries after success and restarts."""

from __future__ import annotations

from order_helpers import confirm_new_order, counts, draft_with, dump, new_key, readback, request_for

from app.data.repository import connect
from app.domain.orders import ConfirmationDecision, ResultCode
from app.services.order_management import OrderService

RETAILER = "R039"


def test_same_key_and_same_request_replays_the_result(service, order_conn):
    rb = readback(service, draft_with(service, RETAILER, {"P001": 10}))
    request = request_for(rb, key="call-0001-confirm")
    first = service.confirm(request)
    state = dump(order_conn)
    second = service.confirm(request)
    assert first.code is second.code is ResultCode.CONFIRMED
    assert (first.replayed, second.replayed) == (False, True)
    assert second.model_copy(update={"replayed": False}) == first   # byte-for-byte the same response
    assert dump(order_conn) == state       # no second order, reservation, event, outbox or idempotency row


def test_retry_after_success_from_a_new_connection_replays(service, order_conn, scratch_db, scratch_settings, clock):
    rb = readback(service, draft_with(service, RETAILER, {"P001": 10}))
    request = request_for(rb, key="call-0002-confirm")
    first = service.confirm(request)        # suppose the caller never received this response
    state = dump(order_conn)
    other = connect(scratch_db)
    try:
        retried = OrderService(other, scratch_settings, clock=clock).confirm(request)
    finally:
        other.close()
    assert retried.replayed and retried.order == first.order and dump(order_conn) == state


def test_same_key_with_a_different_request_is_a_conflict(service, order_conn):
    rb = readback(service, draft_with(service, RETAILER, {"P001": 10}))
    service.confirm(request_for(rb, key="call-0003-confirm"))
    state = dump(order_conn)
    for changed in (request_for(rb, key="call-0003-confirm", decision=ConfirmationDecision.DECLINE),
                    request_for(rb, key="call-0003-confirm", confirmation_token="another-token"),
                    request_for(rb, key="call-0003-confirm", cart_version=7)):
        result = service.confirm(changed)
        assert result.code is ResultCode.IDEMPOTENCY_CONFLICT and not result.replayed
    assert dump(order_conn) == state


def test_same_key_reused_for_another_order_is_a_conflict(service, order_conn):
    first = readback(service, draft_with(service, RETAILER, {"P001": 10}))
    second = readback(service, draft_with(service, "R040", {"P001": 10}))
    service.confirm(request_for(first, key="shared-key-0001"))
    result = service.confirm(request_for(second, key="shared-key-0001"))
    assert result.code is ResultCode.IDEMPOTENCY_CONFLICT
    assert service.get_order(second.order.order_id).order_status.value == "AWAITING_CONFIRMATION"


def test_different_key_with_a_consumed_token_creates_nothing(service, order_conn):
    rb = readback(service, draft_with(service, RETAILER, {"P001": 10}))
    service.confirm(request_for(rb, key="call-0004-confirm"))
    state = dump(order_conn)
    result = service.confirm(request_for(rb, key="call-0004-retry-with-new-key"))
    assert result.code is ResultCode.ALREADY_CONFIRMED and dump(order_conn) == state


def test_unclear_is_recorded_once(service, order_conn):
    rb = readback(service, draft_with(service, RETAILER, {"P001": 10}))
    request = request_for(rb, decision=ConfirmationDecision.UNCLEAR, key="call-0005-unclear")
    service.confirm(request)
    state = dump(order_conn)
    assert service.confirm(request).replayed and dump(order_conn) == state   # no second UNCLEAR event


def test_stock_changed_outcome_is_replayed_not_recomputed(service, order_conn):
    rb = readback(service, draft_with(service, RETAILER, {"P002": 15}))
    confirm_new_order(service, "R040", {"P002": 10})
    request = request_for(rb, key="call-0006-confirm")
    first = service.confirm(request)
    state = dump(order_conn)
    second = service.confirm(request)
    assert first.code is second.code is ResultCode.STOCK_CHANGED
    assert second.replayed and second.issues == first.issues and dump(order_conn) == state


def test_unrecorded_rejections_do_not_bind_the_key(service, order_conn):
    """A rejected request (wrong token) changes nothing, so its key binds nothing."""
    rb = readback(service, draft_with(service, RETAILER, {"P001": 10}))
    before = counts(order_conn)
    assert service.confirm(request_for(rb, key="call-0007", confirmation_token="typo")).code is ResultCode.INVALID_TOKEN
    assert counts(order_conn) == before
    assert service.confirm(request_for(rb, key=new_key())).code is ResultCode.CONFIRMED
