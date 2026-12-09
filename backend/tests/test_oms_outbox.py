"""Transactional outbox and the mock OMS consumer: delivery, duplicates, failures, retries."""

from __future__ import annotations

import json

import pytest
from order_helpers import confirm_new_order, counts, draft_with, readback, request_for

from app.data.repository import connect
from app.domain.orders import ConfirmationDecision, IntegrationStatus, OrderStatus, sha256_hex
from app.services.oms import MockDistributorOms, OmsAcknowledgementLostError, process_outbox


def _outbox(conn, order_id):
    return conn.execute("SELECT * FROM oms_outbox WHERE order_id = ?", (order_id,)).fetchone()


def test_outbox_event_is_written_with_the_confirmation(service, order_conn):
    result = confirm_new_order(service, "R039", {"P001": 10, "P006": 5})
    order = result.order
    row = _outbox(order_conn, order.order_id)
    payload = json.loads(row["payload_json"])
    assert (row["status"], row["attempts"], row["event_type"]) == ("PENDING", 0, "ORDER_CONFIRMED")
    assert row["payload_sha256"] == sha256_hex(row["payload_json"])
    assert row["created_at"] == order.confirmed_at          # same transaction, same moment
    assert payload["event_id"] == row["event_id"]
    assert (payload["order_id"], payload["retailer_id"], payload["distributor_id"]) == (order.order_id, "R039", "D004")
    assert (payload["order_status"], payload["confirmed_at"]) == ("CONFIRMED", order.confirmed_at)
    assert payload["lines"] == [
        {"sku_id": "P001", "product_name": "Parachute Coconut Oil", "pack_size": "500 ml", "quantity_units": 10,
         "unit_billing_price_inr": 176, "line_total_inr": 1760},
        {"sku_id": "P006", "product_name": "Saffola Gold", "pack_size": "1 litre", "quantity_units": 5,
         "unit_billing_price_inr": 168, "line_total_inr": 840},
    ]
    assert (payload["total_value_inr"], payload["currency"], payload["price_basis"]) == (
        2600, "INR", "Distributor_Billing_Price_INR")
    assert order.integration_status is IntegrationStatus.PENDING_SUBMISSION   # queued, not delivered


def test_unconfirmed_orders_never_reach_the_outbox(service, order_conn):
    draft_with(service, "R039", {"P001": 1})
    readback(service, draft_with(service, "R040", {"P001": 1}))
    declined = readback(service, draft_with(service, "R031", {"P001": 1}))
    service.confirm(request_for(declined, decision=ConfirmationDecision.DECLINE))
    cancelled = draft_with(service, "R032", {"P001": 1})
    service.cancel(cancelled, reason="no order today")
    assert counts(order_conn)["oms_outbox"] == 0
    assert process_outbox(order_conn, MockDistributorOms()).deliveries == ()


def test_delivery_is_acknowledged_and_separate_from_the_order_status(service, order_conn):
    order = confirm_new_order(service, "R039", {"P001": 10}).order
    oms = MockDistributorOms()
    run = process_outbox(order_conn, oms)
    (delivery,) = run.deliveries
    assert (delivery.result, delivery.attempts, delivery.external_reference) == ("ACKNOWLEDGED", 1,
                                                                               "MOCK-OMS-ACK-000001")
    current = service.get_order(order.order_id)
    assert current.order_status is OrderStatus.CONFIRMED                       # unchanged by delivery
    assert current.integration_status is IntegrationStatus.ACKNOWLEDGED_BY_MOCK_OMS
    assert oms.orders[order.order_id]["total_value_inr"] == 1760
    row = _outbox(order_conn, order.order_id)
    assert (row["status"], row["acknowledged_at"] is not None) == ("ACKNOWLEDGED", True)


def test_acknowledged_events_are_not_processed_again(service, order_conn):
    order = confirm_new_order(service, "R039", {"P001": 10}).order
    oms = MockDistributorOms()
    process_outbox(order_conn, oms)
    assert process_outbox(order_conn, oms).deliveries == ()
    assert (oms.submissions, len(oms.orders)) == (1, 1)
    payload = json.loads(_outbox(order_conn, order.order_id)["payload_json"])
    assert oms.submit(payload) == "MOCK-OMS-ACK-000001" and len(oms.orders) == 1  # receiver dedupes too


def test_failure_is_recorded_and_retried_without_losing_the_order(service, order_conn):
    order = confirm_new_order(service, "R039", {"P001": 10}).order
    oms = MockDistributorOms(fail_next=2)
    for attempt in (1, 2):
        (delivery,) = process_outbox(order_conn, oms).deliveries
        assert (delivery.result, delivery.attempts) == ("FAILED", attempt)
        assert "OmsUnavailableError" in delivery.error
        current = service.get_order(order.order_id)
        assert current.integration_status is IntegrationStatus.SUBMISSION_FAILED_WILL_RETRY
        assert current.order_status is OrderStatus.CONFIRMED and current.inventory_reserved
    (delivery,) = process_outbox(order_conn, oms).deliveries
    assert (delivery.result, delivery.attempts) == ("ACKNOWLEDGED", 3)
    assert len(oms.orders) == 1 and counts(order_conn)["orders"] == 1
    assert "OmsUnavailableError" in _outbox(order_conn, order.order_id)["last_error"]   # history kept


def test_lost_acknowledgement_retry_creates_no_duplicate_order(service, order_conn):
    order = confirm_new_order(service, "R039", {"P001": 10}).order
    oms = MockDistributorOms(lose_ack_next=1)
    (first,) = process_outbox(order_conn, oms).deliveries
    assert first.result == "FAILED" and OmsAcknowledgementLostError.__name__ in first.error
    assert list(oms.orders) == [order.order_id]                                # the OMS did receive it
    (second,) = process_outbox(order_conn, oms).deliveries
    assert (second.result, second.external_reference) == ("ACKNOWLEDGED", "MOCK-OMS-ACK-000001")
    assert (oms.submissions, len(oms.orders)) == (2, 1)                        # retried, not duplicated


def test_exhausted_events_stay_in_the_outbox(service, order_conn):
    order = confirm_new_order(service, "R039", {"P001": 10}).order
    oms = MockDistributorOms(fail_next=10)
    for _ in range(3):
        run = process_outbox(order_conn, oms, max_attempts=3)
    assert run.exhausted_event_ids == (_outbox(order_conn, order.order_id)["event_id"],)
    assert process_outbox(order_conn, oms, max_attempts=3).deliveries == ()   # stops trying, keeps the row
    assert oms.submissions == 3
    assert service.get_order(order.order_id).order_status is OrderStatus.CONFIRMED
    assert process_outbox(order_conn, MockDistributorOms(), max_attempts=4).acknowledged == 1  # operator retry


def test_tampered_payload_is_not_sent(service, order_conn):
    order = confirm_new_order(service, "R039", {"P001": 10}).order
    order_conn.execute("UPDATE oms_outbox SET payload_json = json_set(payload_json, '$.total_value_inr', 1) "
                       "WHERE order_id = ?", (order.order_id,))
    oms = MockDistributorOms()
    (delivery,) = process_outbox(order_conn, oms).deliveries
    assert delivery.result == "FAILED" and "SHA-256" in delivery.error and oms.submissions == 0


def test_concurrent_consumers_record_one_acknowledgement(service, order_conn, scratch_db):
    order = confirm_new_order(service, "R039", {"P001": 10}).order
    shared = MockDistributorOms()
    second_conn = connect(scratch_db)

    class RacingOms(MockDistributorOms):
        """While consumer A is sending, consumer B delivers the same event and records the ack first."""

        def submit(self, payload):
            process_outbox(second_conn, shared)
            return shared.submit(payload)

    try:
        (delivery,) = process_outbox(order_conn, RacingOms()).deliveries
    finally:
        second_conn.close()
    assert delivery.result == "ALREADY_ACKNOWLEDGED"
    assert (len(shared.orders), shared.submissions) == (1, 2)
    row = _outbox(order_conn, order.order_id)
    assert (row["status"], row["attempts"]) == ("ACKNOWLEDGED", 1)


def test_consumer_rejects_bad_limits(order_conn):
    with pytest.raises(ValueError):
        process_outbox(order_conn, MockDistributorOms(), max_attempts=0)


def test_outbox_event_view_is_the_stored_record_and_tracks_delivery(service, order_conn):
    draft = draft_with(service, "R039", {"P001": 1})
    assert service.get_outbox_event(draft) is None                             # nothing before confirmation
    order = confirm_new_order(service, "R039", {"P001": 10}).order
    event = service.get_outbox_event(order.order_id)
    row = _outbox(order_conn, order.order_id)
    assert (event.event_id, event.event_type, event.delivery_status, event.attempts) == (
        row["event_id"], "ORDER_CONFIRMED", "PENDING", 0)
    assert event.payload == json.loads(row["payload_json"]) and event.payload_sha256 == row["payload_sha256"]
    process_outbox(order_conn, MockDistributorOms())
    delivered = service.get_outbox_event(order.order_id)
    assert (delivered.delivery_status, delivered.attempts) == ("ACKNOWLEDGED", 1)
    assert delivered.payload == event.payload                                  # delivery never edits the record
