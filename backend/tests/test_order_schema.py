"""Database-level guarantees of schema v3: they hold even if application code is wrong."""

from __future__ import annotations

import sqlite3

import pytest
from order_helpers import confirm_new_order, draft_with, readback

TS = "2026-12-08T10:00:00.000Z"


@pytest.fixture
def confirmed(service):
    return confirm_new_order(service, "R039", {"P002": 10}).order   # D004 P002 snapshot 19


def _reserve(conn, order_id, sku_id, distributor_id, units, rid="RSV-RAW"):
    conn.execute("INSERT INTO inventory_reservations VALUES (?, ?, ?, ?, ?, '2026-11-20', ?)",
                 (rid, order_id, sku_id, distributor_id, units, TS))


def test_reservations_can_never_exceed_the_snapshot(service, order_conn, confirmed):
    order_id = draft_with(service, "R040", {"P002": 9})
    readback(service, order_id)
    with pytest.raises(sqlite3.IntegrityError, match="exceeds the snapshot"):
        order_conn.execute("UPDATE order_lines SET quantity_units = 10, line_total_inr = 840 "
                           "WHERE order_id = ?", (order_id,))
        _reserve(order_conn, order_id, "P002", "D004", 10)          # 10 + 10 reserved > 19
    order_conn.execute("UPDATE order_lines SET quantity_units = 9, line_total_inr = 756 WHERE order_id = ?",
                       (order_id,))
    _reserve(order_conn, order_id, "P002", "D004", 9)              # exactly 19: allowed


def test_reservation_must_match_its_line_and_distributor(service, order_conn):
    order_id = draft_with(service, "R039", {"P001": 5})
    with pytest.raises(sqlite3.IntegrityError, match="quantity differs"):
        _reserve(order_conn, order_id, "P001", "D004", 4)
    with pytest.raises(sqlite3.IntegrityError, match="not the order distributor"):
        _reserve(order_conn, order_id, "P001", "D001", 5)


@pytest.mark.parametrize("statement", [
    "UPDATE inventory_reservations SET quantity_units = 1",
    "DELETE FROM inventory_reservations",
])
def test_reservations_are_never_changed_or_released(order_conn, confirmed, statement):
    with pytest.raises(sqlite3.IntegrityError, match="authorised review workflow"):
        order_conn.execute(statement)


@pytest.mark.parametrize("statement", [
    "UPDATE orders SET status = 'CANCELLED', closed_at = '2026-12-08T11:00:00.000Z', confirmed_at = NULL",
    "UPDATE orders SET total_value_inr = 1",
    "UPDATE order_lines SET quantity_units = 1, line_total_inr = 84",
    "DELETE FROM order_lines",
    "INSERT INTO order_lines VALUES ('{order}', 'P001', 1, 176, 176, '" + TS + "', '" + TS + "')",
    "DELETE FROM orders",
])
def test_confirmed_orders_are_immutable(order_conn, confirmed, statement):
    with pytest.raises(sqlite3.IntegrityError):
        order_conn.execute(statement.format(order=confirmed.order_id))


def test_only_confirmed_orders_can_enter_the_outbox(service, order_conn):
    order_id = draft_with(service, "R039", {"P001": 1})
    with pytest.raises(sqlite3.IntegrityError, match="only a confirmed order"):
        order_conn.execute("INSERT INTO oms_outbox (event_id, order_id, event_type, payload_json, payload_sha256, "
                           "status, attempts, created_at) VALUES ('EVT-RAW', ?, 'ORDER_CONFIRMED', '{}', ?, "
                           "'PENDING', 0, ?)", (order_id, "0" * 64, TS))


def test_one_outbox_event_per_confirmed_order(order_conn, confirmed):
    with pytest.raises(sqlite3.IntegrityError):
        order_conn.execute("INSERT INTO oms_outbox (event_id, order_id, event_type, payload_json, payload_sha256, "
                           "status, attempts, created_at) VALUES ('EVT-RAW', ?, 'ORDER_CONFIRMED', '{}', ?, "
                           "'PENDING', 0, ?)", (confirmed.order_id, "0" * 64, TS))


def test_at_most_one_active_challenge_per_order(service, order_conn):
    rb = readback(service, draft_with(service, "R039", {"P001": 1}))
    with pytest.raises(sqlite3.IntegrityError):
        order_conn.execute(
            "INSERT INTO confirmation_challenges (challenge_id, order_id, retailer_id, cart_version, token_sha256, "
            "summary_sha256, summary_json, status, created_at, expires_at) "
            "VALUES ('CHL-RAW', ?, 'R039', 1, ?, ?, '{}', 'ACTIVE', ?, '2026-12-08T10:05:00.000Z')",
            (rb.order.order_id, "a" * 64, "b" * 64, TS))


@pytest.mark.parametrize("statement", [
    # timestamps must be canonical UTC with milliseconds
    "INSERT INTO orders (order_id, retailer_id, distributor_id, status, cart_version, total_value_inr, created_at, "
    "updated_at) VALUES ('ORD-X', 'R039', 'D004', 'DRAFT', 0, 0, '2026-12-08 10:00:00', '2026-12-08 10:00:00')",
    # unknown status
    "INSERT INTO orders (order_id, retailer_id, distributor_id, status, cart_version, total_value_inr, created_at, "
    f"updated_at) VALUES ('ORD-X', 'R039', 'D004', 'SHIPPED', 0, 0, '{TS}', '{TS}')",
    # CONFIRMED requires confirmed_at
    "INSERT INTO orders (order_id, retailer_id, distributor_id, status, cart_version, total_value_inr, created_at, "
    f"updated_at) VALUES ('ORD-X', 'R039', 'D004', 'CONFIRMED', 1, 10, '{TS}', '{TS}')",
    # unknown retailer
    "INSERT INTO orders (order_id, retailer_id, distributor_id, status, cart_version, total_value_inr, created_at, "
    f"updated_at) VALUES ('ORD-X', 'R999', 'D004', 'DRAFT', 0, 0, '{TS}', '{TS}')",
])
def test_order_row_constraints(order_conn, statement):
    with pytest.raises(sqlite3.IntegrityError):
        order_conn.execute(statement)


def test_line_total_must_equal_quantity_times_price(service, order_conn):
    order_id = service.create_draft("R039").order.order_id
    with pytest.raises(sqlite3.IntegrityError):
        order_conn.execute("INSERT INTO order_lines VALUES (?, 'P001', 2, 176, 350, ?, ?)", (order_id, TS, TS))
    with pytest.raises(sqlite3.IntegrityError):
        order_conn.execute("INSERT INTO order_lines VALUES (?, 'P001', 0, 176, 0, ?, ?)", (order_id, TS, TS))
