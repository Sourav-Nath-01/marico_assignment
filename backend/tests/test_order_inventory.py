"""Atomic reservation against the snapshot: exact stock, competition, no partial orders, concurrency."""

from __future__ import annotations

import threading

import pytest
from order_helpers import (
    confirm_new_order,
    counts,
    draft_with,
    dump,
    readback,
    request_for,
    reserved_units,
    snapshot_rows,
)

from app.data.repository import connect
from app.domain.orders import OrderStatus, ResultCode
from app.services.order_management import OrderService

# D004 snapshot (2026-11-20): P001 110, P002 19, P006 144. D004 serves R031-R040 (none is do-not-call).
D004_RETAILERS = [f"R0{n}" for n in range(31, 41)]


def test_confirmation_reserves_without_touching_the_snapshot(service, order_conn, scratch_db):
    snapshot = snapshot_rows(scratch_db)
    confirm_new_order(service, "R039", {"P001": 10, "P006": 5})
    assert snapshot_rows(scratch_db) == snapshot                       # distributor_inventory unchanged
    stock = service.stock_for_order(service.create_draft("R040").order.order_id, "P001")
    assert (stock.snapshot_available_units, stock.reserved_units, stock.available_to_reserve_units) == (110, 10, 100)
    rows = [tuple(r) for r in order_conn.execute(
        "SELECT distributor_id, sku_id, quantity_units, snapshot_date FROM inventory_reservations ORDER BY sku_id")]
    assert rows == [("D004", "P001", 10, "2026-11-20"), ("D004", "P006", 5, "2026-11-20")]


def test_exact_snapshot_quantity_can_be_reserved(service, order_conn):
    confirm_new_order(service, "R039", {"P002": 19})
    assert reserved_units(order_conn, "D004", "P002") == 19
    order_id = service.create_draft("R040").order.order_id
    refused = service.add_item(order_id, "P002", 1)
    assert refused.code is ResultCode.INSUFFICIENT_STOCK
    assert refused.issues[0].stock.available_to_reserve_units == 0


def test_order_equal_to_the_remaining_stock_is_confirmed(service, order_conn):
    confirm_new_order(service, "R039", {"P002": 10})
    confirm_new_order(service, "R040", {"P002": 9})
    assert reserved_units(order_conn, "D004", "P002") == 19


def test_order_above_the_remaining_stock_is_refused(service):
    confirm_new_order(service, "R039", {"P002": 10})
    order_id = service.create_draft("R040").order.order_id
    refused = service.add_item(order_id, "P002", 10)
    assert refused.code is ResultCode.INSUFFICIENT_STOCK
    stock = refused.issues[0].stock
    assert (stock.snapshot_available_units, stock.reserved_units, stock.available_to_reserve_units) == (19, 10, 9)


def test_two_orders_competing_for_the_same_stock(service, order_conn):
    first = draft_with(service, "R039", {"P002": 15})
    second = draft_with(service, "R040", {"P002": 15})
    first_rb, second_rb = readback(service, first), readback(service, second)  # both pass the provisional check
    assert service.confirm(request_for(first_rb)).code is ResultCode.CONFIRMED
    lost = service.confirm(request_for(second_rb))
    issue = lost.issues[0]
    assert lost.code is ResultCode.STOCK_CHANGED and lost.requires_fresh_readback
    assert (issue.sku_id, issue.requested_units, issue.stock.available_to_reserve_units) == ("P002", 15, 4)
    assert lost.order.order_status is OrderStatus.DRAFT and not lost.order.inventory_reserved
    assert reserved_units(order_conn, "D004", "P002") == 15
    assert service.confirm(request_for(second_rb)).code is ResultCode.CHALLENGE_NOT_ACTIVE  # old token unusable
    # The retailer accepts the 4 units that remain: a new cart version and a fresh read-back.
    assert service.update_quantity(second, "P002", 4).code is ResultCode.LINE_UPDATED
    assert service.confirm(request_for(readback(service, second))).code is ResultCode.CONFIRMED
    assert reserved_units(order_conn, "D004", "P002") == 19


def test_multi_sku_order_with_one_short_line_reserves_nothing(service, order_conn):
    big = draft_with(service, "R039", {"P001": 5, "P006": 3, "P002": 15})
    big_rb = readback(service, big)
    confirm_new_order(service, "R040", {"P002": 10})                    # takes P002 down to 9
    before = dump(order_conn, ("inventory_reservations", "oms_outbox"))
    result = service.confirm(request_for(big_rb))
    assert result.code is ResultCode.STOCK_CHANGED
    assert [i.sku_id for i in result.issues] == ["P002"]
    assert dump(order_conn, ("inventory_reservations", "oms_outbox")) == before   # no partial reservation
    assert order_conn.execute("SELECT COUNT(*) FROM inventory_reservations WHERE order_id = ?",
                              (big,)).fetchone()[0] == 0
    assert service.get_order(big).order_status is OrderStatus.DRAFT


def test_failed_confirmation_leaves_no_trace_except_its_record(service, order_conn):
    order_id = draft_with(service, "R039", {"P002": 15})
    rb = readback(service, order_id)
    confirm_new_order(service, "R040", {"P002": 10})
    before = counts(order_conn)
    service.confirm(request_for(rb))
    after = counts(order_conn)
    assert after["inventory_reservations"] == before["inventory_reservations"]
    assert after["oms_outbox"] == before["oms_outbox"]
    assert (after["confirmation_idempotency"], after["order_events"]) == (before["confirmation_idempotency"] + 1,
                                                                            before["order_events"] + 1)


# --- concurrency: separate connections, one per thread ------------------------------------------------


def _race(scratch_db, settings, clock, requests):
    """Confirm every request at the same moment, each on its own connection."""
    barrier = threading.Barrier(len(requests))
    results, errors = [None] * len(requests), []

    def worker(index, request):
        conn = connect(scratch_db, busy_timeout_ms=30_000)
        try:
            barrier.wait()
            results[index] = OrderService(conn, settings, clock=clock).confirm(request)
        except BaseException as exc:  # surfaced below
            errors.append(exc)
        finally:
            conn.close()

    threads = [threading.Thread(target=worker, args=(i, r)) for i, r in enumerate(requests)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not errors, errors
    return results


@pytest.mark.parametrize("contenders, units, expected_winners", [(2, 15, 1), (8, 12, 1), (6, 5, 3)])
def test_concurrent_confirmations_never_oversell(service, order_conn, scratch_db, scratch_settings, clock,
                                                 contenders, units, expected_winners):
    requests = [request_for(readback(service, draft_with(service, D004_RETAILERS[i], {"P002": units})))
                for i in range(contenders)]
    results = _race(scratch_db, scratch_settings, clock, requests)
    codes = sorted(r.code.value for r in results)
    assert codes.count("CONFIRMED") == expected_winners
    assert codes.count("STOCK_CHANGED") == contenders - expected_winners
    assert reserved_units(order_conn, "D004", "P002") == expected_winners * units <= 19
    assert counts(order_conn)["oms_outbox"] == expected_winners
    for result in results:
        reserved = order_conn.execute("SELECT COUNT(*) FROM inventory_reservations WHERE order_id = ?",
                                      (result.order.order_id,)).fetchone()[0]
        assert reserved == (1 if result.code is ResultCode.CONFIRMED else 0)


def test_concurrent_confirmations_of_different_stock_all_succeed(service, order_conn, scratch_db,
                                                                  scratch_settings, clock):
    requests = [request_for(readback(service, draft_with(service, retailer, {"P001": 10})))
                for retailer in D004_RETAILERS[:5]]
    results = _race(scratch_db, scratch_settings, clock, requests)
    assert all(r.code is ResultCode.CONFIRMED for r in results)
    assert reserved_units(order_conn, "D004", "P001") == 50


def test_the_same_readback_confirmed_concurrently_creates_one_order(service, order_conn, scratch_db,
                                                                    scratch_settings, clock):
    rb = readback(service, draft_with(service, "R039", {"P001": 10}))
    results = _race(scratch_db, scratch_settings, clock, [request_for(rb) for _ in range(4)])  # 4 different keys
    assert sorted(r.code.value for r in results) == ["ALREADY_CONFIRMED"] * 3 + ["CONFIRMED"]
    assert (reserved_units(order_conn, "D004", "P001"), counts(order_conn)["oms_outbox"]) == (10, 1)


def test_the_same_request_sent_concurrently_is_applied_once(service, order_conn, scratch_db,
                                                            scratch_settings, clock):
    request = request_for(readback(service, draft_with(service, "R039", {"P001": 10})))
    results = _race(scratch_db, scratch_settings, clock, [request] * 4)
    assert all(r.code is ResultCode.CONFIRMED for r in results)
    assert sorted(r.replayed for r in results) == [False, True, True, True]
    assert {r.model_copy(update={"replayed": False}) for r in results} == {results[0].model_copy(
        update={"replayed": False})}
    assert counts(order_conn)["inventory_reservations"] == 1 and counts(order_conn)["oms_outbox"] == 1
