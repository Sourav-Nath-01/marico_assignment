"""Helpers shared by the order-management tests."""

from __future__ import annotations

import itertools
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.domain.orders import ConfirmationDecision, ConfirmationRequest, ConfirmationResult, ReadbackResult, ResultCode
from app.services.order_management import OrderService

ORDER_TABLES = ("orders", "order_lines", "confirmation_challenges", "inventory_reservations",
                "confirmation_idempotency", "oms_outbox", "order_events")
_keys = itertools.count(1)


class FakeClock:
    """A controllable UTC clock."""

    def __init__(self, start: datetime = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


def new_key(prefix: str = "test-key") -> str:
    return f"{prefix}-{next(_keys):06d}"


def draft_with(service: OrderService, retailer_id: str, lines: dict[str, int]) -> str:
    """Create a draft and add ``lines``; every step must succeed."""
    created = service.create_draft(retailer_id)
    assert created.code is ResultCode.DRAFT_CREATED, created.message
    order_id = created.order.order_id
    for sku_id, units in lines.items():
        added = service.add_item(order_id, sku_id, units)
        assert added.code is ResultCode.LINE_ADDED, added.message
    return order_id


def readback(service: OrderService, order_id: str) -> ReadbackResult:
    result = service.prepare_readback(order_id)
    assert result.code is ResultCode.READBACK_READY, result.message
    return result


def request_for(rb: ReadbackResult, *, decision: ConfirmationDecision = ConfirmationDecision.CONFIRM,
                key: str | None = None, **overrides: object) -> ConfirmationRequest:
    data = {
        "order_id": rb.order.order_id,
        "retailer_id": rb.order.retailer_id,
        "cart_version": rb.order.cart_version,
        "decision": decision,
        "confirmation_token": rb.confirmation_token.get_secret_value(),
        "idempotency_key": key or new_key(),
    }
    data.update(overrides)
    return ConfirmationRequest(**data)


def confirm_new_order(service: OrderService, retailer_id: str, lines: dict[str, int]) -> ConfirmationResult:
    order_id = draft_with(service, retailer_id, lines)
    result = service.confirm(request_for(readback(service, order_id)))
    assert result.code is ResultCode.CONFIRMED, result.message
    return result


def counts(conn: sqlite3.Connection) -> dict[str, int]:
    return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ORDER_TABLES}


def dump(conn: sqlite3.Connection, tables: tuple[str, ...] = ORDER_TABLES) -> dict[str, list[tuple]]:
    return {t: sorted(tuple(r) for r in conn.execute(f"SELECT * FROM {t}")) for t in tables}


def reserved_units(conn: sqlite3.Connection, distributor_id: str, sku_id: str) -> int:
    return conn.execute(
        "SELECT COALESCE(SUM(quantity_units), 0) FROM inventory_reservations WHERE distributor_id = ? AND sku_id = ?",
        (distributor_id, sku_id)).fetchone()[0]


def snapshot_rows(path: Path | str) -> list[tuple]:
    raw = sqlite3.connect(path)
    try:
        return raw.execute("SELECT * FROM distributor_inventory ORDER BY distributor_id, sku_id").fetchall()
    finally:
        raw.close()
