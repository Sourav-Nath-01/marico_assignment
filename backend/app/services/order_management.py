"""Order management engine: cart, read-back, confirmation, atomic reservation, outbox.

Every public method is one SQLite transaction. Writes use ``BEGIN IMMEDIATE``
(the write lock is taken before anything is read), so concurrent callers on
separate connections are serialised and wait up to the connection's busy
timeout instead of interleaving.

Rules
-----
* The distributor is always ``retailers.distributor_id``. A caller may *claim* a
  distributor only to have it checked (``DistributorMismatchError``).
* Prices are always ``products.distributor_billing_price_inr`` (via
  ``app.domain.pricing.estimate_line``). No MRP, discounts, taxes, schemes or
  delivery charges.
* Quantities are positive whole sellable units, at least the SKU's MOQ, never
  adjusted to fit stock: a shortfall is reported with the units available to
  reserve and the cart is left unchanged until the retailer decides.
* Stock checks while drafting are provisional. Everything is checked again
  inside the confirmation transaction; only that check can reserve stock.
* The snapshot (``distributor_inventory``) is never modified. Available to
  reserve = snapshot units - units reserved by confirmed orders.
* Business outcomes are result codes (``ResultCode``); exceptions are raised
  only for unknown identifiers (retailer, SKU, order), malformed requests and
  broken invariants.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any

from pydantic import SecretStr

from app.config import Settings
from app.data.repository import get_inventory, get_preferences, get_product, get_retailer, transaction
from app.domain.errors import (
    DataIntegrityError,
    DistributorMismatchError,
    InvalidQuantityError,
    InventoryRecordMissingError,
    UnknownOrderError,
    UnknownRetailerError,
    UnknownSkuError,
)
from app.domain.inventory import StockOutcome, classify_stock
from app.domain.models import Product, Retailer
from app.domain.orders import (
    OPEN_STATUSES,
    OUTBOX_TO_INTEGRATION,
    RECORDED_CONFIRMATION_CODES,
    ConfirmationDecision,
    ConfirmationRequest,
    ConfirmationResult,
    IntegrationStatus,
    LineIssue,
    OperationResult,
    OrderLineView,
    OrderStatus,
    OrderView,
    OutboxEventView,
    PriceRefresh,
    ReadbackLine,
    ReadbackResult,
    ReadbackSummary,
    ReservableStock,
    ResultCode,
    canonical_json,
    format_timestamp,
    parse_timestamp,
    require_transition,
    sha256_hex,
    utc_now,
)
from app.domain.pricing import estimate_line
from app.domain.quantity import SACHET_SELLING_UNIT, classify_unit, require_sellable_units

Clock = Callable[[], datetime]


def _new_id(prefix: str) -> str:
    return f"{prefix}-{secrets.token_hex(6).upper()}"


def reservable_stock(conn: sqlite3.Connection, distributor_id: str, sku_id: str) -> ReservableStock:
    """Snapshot units minus units reserved by confirmed orders, for one distributor-SKU."""
    record = get_inventory(conn, distributor_id, sku_id)
    if record is None:
        raise InventoryRecordMissingError(f"distributor {distributor_id} has no inventory record for {sku_id!r}")
    reserved = conn.execute(
        "SELECT COALESCE(SUM(quantity_units), 0) FROM inventory_reservations WHERE distributor_id = ? AND sku_id = ?",
        (distributor_id, sku_id),
    ).fetchone()[0]
    return ReservableStock(
        distributor_id=distributor_id,
        sku_id=sku_id,
        snapshot_date=record.snapshot_date,
        snapshot_available_units=record.snapshot_available_units,
        reserved_units=reserved,
        available_to_reserve_units=max(0, record.snapshot_available_units - reserved),
    )


def unit_issue(product: Product, unit: str | None) -> LineIssue | None:
    """``unit`` must denote the SKU's own selling unit; anything else must be normalised first."""
    if unit is None:
        return None
    kind = classify_unit(unit)
    if kind == "sellable" or unit.casefold() == product.selling_unit.casefold():
        return None
    if kind == "sachet" and product.selling_unit == SACHET_SELLING_UNIT:
        return None
    return LineIssue(
        code=ResultCode.INCOMPATIBLE_UNIT, sku_id=product.sku_id,
        message=(f"{unit!r} is not the selling unit of {product.sku_id} ({product.selling_unit}). Quantities are "
                 f"whole sellable units; convert with app.domain.quantity.normalize_quantity first - box, carton "
                 f"and case quantities always need clarification with the retailer."),
    )


class OrderService:
    """Order operations on one connection. Use one service (and connection) per thread."""

    def __init__(self, conn: sqlite3.Connection, settings: Settings, *, clock: Clock = utc_now) -> None:
        self._conn = conn
        self._settings = settings
        self._clock = clock

    # ------------------------------------------------------------------ helpers

    def _now(self) -> datetime:
        moment = self._clock()
        if moment.tzinfo is None:
            raise ValueError("the clock must return timezone-aware datetimes")
        return moment

    @contextmanager
    def _read(self) -> Iterator[None]:
        """A consistent read-only snapshot across several SELECTs."""
        self._conn.execute("BEGIN")
        try:
            yield
        finally:
            if self._conn.in_transaction:
                self._conn.execute("COMMIT")

    def _order_row(self, order_id: str) -> sqlite3.Row:
        row = self._conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if row is None:
            raise UnknownOrderError(f"no order with ID {order_id!r}")
        return row

    def _retailer(self, retailer_id: str) -> tuple[Retailer, bool]:
        retailer = get_retailer(self._conn, retailer_id)
        if retailer is None:
            raise UnknownRetailerError(f"no retailer with ID {retailer_id!r}")
        preferences = get_preferences(self._conn, retailer_id)
        if preferences is None:
            raise DataIntegrityError(f"retailer {retailer_id} has no preferences record")
        return retailer, preferences.do_not_call

    def _product(self, sku_id: str) -> Product:
        product = get_product(self._conn, sku_id)
        if product is None:
            raise UnknownSkuError(f"SKU {sku_id!r} is not in the product catalogue")
        return product

    def _line_rows(self, order_id: str) -> list[sqlite3.Row]:
        return self._conn.execute(
            "SELECT * FROM order_lines WHERE order_id = ? ORDER BY created_at, sku_id", (order_id,)
        ).fetchall()

    def _line_issues(self, product: Product, quantity: object, distributor_id: str,
                     unit: str | None = None) -> list[LineIssue]:
        """Quantity, unit, MOQ and (provisional) stock checks for one line."""
        try:
            units = require_sellable_units(quantity, name="quantity_units")
        except InvalidQuantityError as exc:
            return [LineIssue(code=ResultCode.INVALID_QUANTITY, sku_id=product.sku_id, message=str(exc))]
        issues = [issue] if (issue := unit_issue(product, unit)) else []
        if units < product.moq_units:
            issues.append(LineIssue(
                code=ResultCode.BELOW_MOQ, sku_id=product.sku_id, requested_units=units, moq_units=product.moq_units,
                message=f"{units} is below the minimum order quantity of {product.moq_units} for {product.sku_id}",
            ))
        stock = reservable_stock(self._conn, distributor_id, product.sku_id)
        if units > stock.available_to_reserve_units:
            issues.append(self._stock_issue(ResultCode.INSUFFICIENT_STOCK, product.sku_id, units, stock))
        return issues

    @staticmethod
    def _stock_issue(code: ResultCode, sku_id: str, units: int, stock: ReservableStock) -> LineIssue:
        outcome = classify_stock(units, stock.available_to_reserve_units)
        if outcome is StockOutcome.OUT_OF_STOCK:
            detail = f"no units of {sku_id} are available to reserve"
            ask = "ask the retailer whether to choose another product or leave it out"
        else:
            detail = (f"only {stock.available_to_reserve_units} units of {sku_id} are available to reserve, "
                      f"{units - stock.available_to_reserve_units} short of the {units} requested")
            ask = f"ask the retailer whether to take {stock.available_to_reserve_units} or another option"
        return LineIssue(
            code=code, sku_id=sku_id, requested_units=units, stock=stock,
            message=(f"{detail} (snapshot {stock.snapshot_available_units} units of {stock.snapshot_date}, "
                     f"{stock.reserved_units} already reserved by confirmed orders). The quantity was not "
                     f"changed; {ask}"),
        )

    def _event(self, order_id: str, event_type: str, from_status: str | None, to_status: str,
               cart_version: int, now: datetime, **detail: Any) -> None:
        self._conn.execute(
            "INSERT INTO order_events (order_id, event_type, from_status, to_status, cart_version, detail_json, "
            "created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (order_id, event_type, from_status, to_status, cart_version, canonical_json(detail),
             format_timestamp(now)),
        )

    def _close_active_challenge(self, order_id: str, status: str, reason: str, now: datetime) -> str | None:
        row = self._conn.execute(
            "SELECT challenge_id FROM confirmation_challenges WHERE order_id = ? AND status = 'ACTIVE'", (order_id,)
        ).fetchone()
        if row is None:
            return None
        self._conn.execute(
            "UPDATE confirmation_challenges SET status = ?, closed_at = ?, closed_reason = ? "
            "WHERE challenge_id = ? AND status = 'ACTIVE'",
            (status, format_timestamp(now), reason, row["challenge_id"]),
        )
        return row["challenge_id"]

    def _set_status(self, order: sqlite3.Row, target: OrderStatus, now: datetime, *,
                    reason: str | None = None, confirmed: bool = False) -> None:
        require_transition(OrderStatus(order["status"]), target)
        stamp = format_timestamp(now)
        closed = target in (OrderStatus.CANCELLED, OrderStatus.EXPIRED, OrderStatus.NEEDS_REVIEW)
        self._conn.execute(
            "UPDATE orders SET status = ?, updated_at = ?, confirmed_at = ?, closed_at = ?, status_reason = ? "
            "WHERE order_id = ?",
            (target.value, stamp, stamp if confirmed else None, stamp if closed else None, reason,
             order["order_id"]),
        )

    def _after_cart_change(self, order: sqlite3.Row, event_type: str, now: datetime, **detail: Any) -> None:
        """Bump the cart version, recompute the total, invalidate any read-back, return to DRAFT."""
        require_transition(OrderStatus(order["status"]), OrderStatus.DRAFT)
        version = order["cart_version"] + 1
        total = self._conn.execute(
            "SELECT COALESCE(SUM(line_total_inr), 0) FROM order_lines WHERE order_id = ?", (order["order_id"],)
        ).fetchone()[0]
        invalidated = self._close_active_challenge(
            order["order_id"], "INVALIDATED", f"cart changed (now version {version})", now)
        self._conn.execute(
            "UPDATE orders SET cart_version = ?, total_value_inr = ?, status = 'DRAFT', updated_at = ? "
            "WHERE order_id = ?",
            (version, total, format_timestamp(now), order["order_id"]),
        )
        if invalidated:
            detail["invalidated_challenge_id"] = invalidated
        self._event(order["order_id"], event_type, order["status"], OrderStatus.DRAFT, version, now, **detail)

    def _view(self, order_id: str, *, integration: IntegrationStatus | None = None) -> OrderView:
        order = self._order_row(order_id)
        lines = self._conn.execute(
            "SELECT l.*, p.product_name, p.pack_size, p.selling_unit FROM order_lines l "
            "JOIN products p USING (sku_id) WHERE l.order_id = ? ORDER BY l.created_at, l.sku_id", (order_id,)
        ).fetchall()
        reserved = self._conn.execute(
            "SELECT COUNT(*) FROM inventory_reservations WHERE order_id = ?", (order_id,)
        ).fetchone()[0]
        if integration is None:
            outbox = self._conn.execute(
                "SELECT status FROM oms_outbox WHERE order_id = ? AND event_type = 'ORDER_CONFIRMED'", (order_id,)
            ).fetchone()
            integration = OUTBOX_TO_INTEGRATION[outbox["status"]] if outbox else IntegrationStatus.NOT_APPLICABLE
        try:
            return OrderView(
                order_id=order["order_id"],
                retailer_id=order["retailer_id"],
                distributor_id=order["distributor_id"],
                order_status=OrderStatus(order["status"]),
                integration_status=integration,
                cart_version=order["cart_version"],
                lines=tuple(OrderLineView(
                    sku_id=r["sku_id"], product_name=r["product_name"], pack_size=r["pack_size"],
                    selling_unit=r["selling_unit"], quantity_units=r["quantity_units"],
                    unit_billing_price_inr=r["unit_billing_price_inr"], line_total_inr=r["line_total_inr"],
                ) for r in lines),
                total_value_inr=order["total_value_inr"],
                created_at=order["created_at"],
                confirmed_at=order["confirmed_at"],
                inventory_reserved=reserved > 0 and reserved == len(lines),
                status_reason=order["status_reason"],
            )
        except ValueError as exc:
            raise DataIntegrityError(f"order {order_id} is inconsistent: {exc}") from exc

    def _not_open(self, order: sqlite3.Row) -> OperationResult:
        return OperationResult(
            code=ResultCode.ORDER_NOT_OPEN, order=self._view(order["order_id"]),
            message=f"order {order['order_id']} is {order['status']}; only DRAFT or AWAITING_CONFIRMATION "
                    f"orders can change",
        )

    def _review_reason(self, order: sqlite3.Row, retailer: Retailer, do_not_call: bool) -> str | None:
        if do_not_call:
            return f"retailer {retailer.retailer_id} is now marked do-not-call"
        if retailer.distributor_id != order["distributor_id"]:
            return (f"retailer {retailer.retailer_id} is now mapped to distributor {retailer.distributor_id}, "
                    f"not {order['distributor_id']}")
        return None

    def _send_to_review(self, order: sqlite3.Row, reason: str, now: datetime) -> None:
        self._close_active_challenge(order["order_id"], "INVALIDATED", f"sent to review: {reason}", now)
        self._set_status(order, OrderStatus.NEEDS_REVIEW, now, reason=reason)
        self._event(order["order_id"], "SENT_TO_REVIEW", order["status"], OrderStatus.NEEDS_REVIEW,
                    order["cart_version"], now, reason=reason)

    # ------------------------------------------------------------------ reads

    def get_order(self, order_id: str) -> OrderView:
        with self._read():
            return self._view(order_id)

    def get_outbox_event(self, order_id: str) -> OutboxEventView | None:
        """The ORDER_CONFIRMED outbox event of ``order_id`` (the structured record for the OMS), or None."""
        with self._read():
            self._order_row(order_id)
            row = self._conn.execute(
                "SELECT event_id, event_type, status, attempts, payload_json, payload_sha256 FROM oms_outbox "
                "WHERE order_id = ? AND event_type = 'ORDER_CONFIRMED'", (order_id,)).fetchone()
        if row is None:
            return None
        return OutboxEventView(event_id=row["event_id"], event_type=row["event_type"], delivery_status=row["status"],
                               attempts=row["attempts"], payload_sha256=row["payload_sha256"],
                               payload=json.loads(row["payload_json"]))

    def stock_for_order(self, order_id: str, sku_id: str) -> ReservableStock:
        """Units of ``sku_id`` available to reserve at the order's (mapped) distributor. Provisional."""
        with self._read():
            order = self._order_row(order_id)
            self._product(sku_id)
            return reservable_stock(self._conn, order["distributor_id"], sku_id)

    # ------------------------------------------------------------------ cart

    def create_draft(self, retailer_id: str, *, claimed_distributor_id: str | None = None) -> OperationResult:
        """Open an empty DRAFT for ``retailer_id`` at its mapped distributor."""
        now = self._now()
        with transaction(self._conn):
            retailer, do_not_call = self._retailer(retailer_id)
            if claimed_distributor_id is not None and claimed_distributor_id != retailer.distributor_id:
                raise DistributorMismatchError(
                    f"retailer {retailer_id} is mapped to distributor {retailer.distributor_id}, "
                    f"not {claimed_distributor_id}; orders always use the mapped distributor"
                )
            if do_not_call:
                return OperationResult(
                    code=ResultCode.RETAILER_DO_NOT_CALL, order=None,
                    message=f"retailer {retailer_id} is marked do-not-call; no order can be taken",
                )
            order_id, stamp = _new_id("ORD"), format_timestamp(now)
            self._conn.execute(
                "INSERT INTO orders (order_id, retailer_id, distributor_id, status, cart_version, total_value_inr, "
                "created_at, updated_at) VALUES (?, ?, ?, 'DRAFT', 0, 0, ?, ?)",
                (order_id, retailer_id, retailer.distributor_id, stamp, stamp),
            )
            self._event(order_id, "ORDER_CREATED", None, OrderStatus.DRAFT, 0, now,
                        distributor_id=retailer.distributor_id, distributor_source="Retailer_Master")
            view = self._view(order_id)
        return OperationResult(code=ResultCode.DRAFT_CREATED, order=view,
                               message=f"draft {order_id} created for {retailer_id} at {retailer.distributor_id}")

    def add_item(self, order_id: str, sku_id: str, quantity_units: int, *, unit: str | None = None) -> OperationResult:
        """Add a new line. A SKU already in the cart is refused (use update_quantity)."""
        now = self._now()
        with transaction(self._conn):
            order = self._order_row(order_id)
            product = self._product(sku_id)
            if order["status"] not in OPEN_STATUSES:
                return self._not_open(order)
            existing = self._conn.execute(
                "SELECT quantity_units FROM order_lines WHERE order_id = ? AND sku_id = ?", (order_id, sku_id)
            ).fetchone()
            if existing is not None:
                return OperationResult(
                    code=ResultCode.DUPLICATE_SKU_LINE, order=self._view(order_id),
                    issues=(LineIssue(code=ResultCode.DUPLICATE_SKU_LINE, sku_id=sku_id,
                                      requested_units=quantity_units if isinstance(quantity_units, int) else None,
                                      message=f"{sku_id} is already in the order "
                                              f"({existing['quantity_units']} units); use update_quantity"),),
                    message=f"{sku_id} is already in the order; one line per SKU",
                )
            issues = self._line_issues(product, quantity_units, order["distributor_id"], unit)
            if issues:
                return OperationResult(code=issues[0].code, order=self._view(order_id), issues=tuple(issues),
                                       message="line not added: " + "; ".join(i.message for i in issues))
            line = estimate_line(product, quantity_units)
            stamp = format_timestamp(now)
            self._conn.execute(
                "INSERT INTO order_lines (order_id, sku_id, quantity_units, unit_billing_price_inr, line_total_inr, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (order_id, sku_id, line.quantity_units, line.unit_billing_price_inr, line.line_value_inr,
                 stamp, stamp),
            )
            self._after_cart_change(order, "LINE_ADDED", now, sku_id=sku_id, quantity_units=line.quantity_units,
                                    unit_billing_price_inr=line.unit_billing_price_inr)
            view = self._view(order_id)
        return OperationResult(code=ResultCode.LINE_ADDED, order=view,
                               message=f"added {line.quantity_units} x {sku_id}; cart version {view.cart_version}")

    def _change_quantity(self, order_id: str, sku_id: str, new_quantity: Callable[[int], object],
                         unit: str | None) -> OperationResult:
        now = self._now()
        with transaction(self._conn):
            order = self._order_row(order_id)
            product = self._product(sku_id)
            if order["status"] not in OPEN_STATUSES:
                return self._not_open(order)
            line = self._conn.execute(
                "SELECT * FROM order_lines WHERE order_id = ? AND sku_id = ?", (order_id, sku_id)
            ).fetchone()
            if line is None:
                return OperationResult(code=ResultCode.LINE_NOT_FOUND, order=self._view(order_id),
                                       message=f"{sku_id} is not in order {order_id}; use add_item")
            current = line["quantity_units"]
            target = new_quantity(current)
            whole = isinstance(target, int) and not isinstance(target, bool)
            if whole and target == current and unit is None:
                return OperationResult(code=ResultCode.NO_CHANGE, order=self._view(order_id),
                                       message=f"{sku_id} is already {current} units; cart version unchanged")
            if whole and target < 1:
                issue = LineIssue(code=ResultCode.INVALID_QUANTITY, sku_id=sku_id, requested_units=target,
                                  message=f"{sku_id} cannot go to {target} units; use remove_item to delete the line")
                return OperationResult(code=ResultCode.INVALID_QUANTITY, order=self._view(order_id),
                                       issues=(issue,), message=f"quantity not changed: {issue.message}")
            issues = self._line_issues(product, target, order["distributor_id"], unit)
            if issues:
                return OperationResult(code=issues[0].code, order=self._view(order_id), issues=tuple(issues),
                                       message="quantity not changed: " + "; ".join(i.message for i in issues))
            if target == current:
                return OperationResult(code=ResultCode.NO_CHANGE, order=self._view(order_id),
                                       message=f"{sku_id} is already {current} units; cart version unchanged")
            priced = estimate_line(product, target)
            self._conn.execute(
                "UPDATE order_lines SET quantity_units = ?, unit_billing_price_inr = ?, line_total_inr = ?, "
                "updated_at = ? WHERE order_id = ? AND sku_id = ?",
                (priced.quantity_units, priced.unit_billing_price_inr, priced.line_value_inr,
                 format_timestamp(now), order_id, sku_id),
            )
            self._after_cart_change(order, "LINE_UPDATED", now, sku_id=sku_id, from_units=current,
                                    to_units=priced.quantity_units)
            view = self._view(order_id)
        return OperationResult(code=ResultCode.LINE_UPDATED, order=view,
                               message=f"{sku_id}: {current} -> {priced.quantity_units} units; "
                                       f"cart version {view.cart_version}")

    def update_quantity(self, order_id: str, sku_id: str, quantity_units: int, *,
                        unit: str | None = None) -> OperationResult:
        """Set the line's quantity to exactly ``quantity_units``."""
        return self._change_quantity(order_id, sku_id, lambda _current: quantity_units, unit)

    def increase_quantity(self, order_id: str, sku_id: str, by_units: int) -> OperationResult:
        if not _positive_delta(by_units):
            return self._invalid_delta(order_id, sku_id, by_units)
        return self._change_quantity(order_id, sku_id, lambda current: current + by_units, None)

    def decrease_quantity(self, order_id: str, sku_id: str, by_units: int) -> OperationResult:
        """Lower the quantity; reaching zero is refused (INVALID_QUANTITY) - use remove_item."""
        if not _positive_delta(by_units):
            return self._invalid_delta(order_id, sku_id, by_units)
        return self._change_quantity(order_id, sku_id, lambda current: current - by_units, None)

    def _invalid_delta(self, order_id: str, sku_id: str, by_units: object) -> OperationResult:
        with self._read():
            self._order_row(order_id)
            self._product(sku_id)
            view = self._view(order_id)
        issue = LineIssue(code=ResultCode.INVALID_QUANTITY, sku_id=sku_id,
                          message=f"the change must be a whole number of sellable units of at least 1, "
                                  f"got {by_units!r}")
        return OperationResult(code=ResultCode.INVALID_QUANTITY, order=view, issues=(issue,),
                               message=f"quantity not changed: {issue.message}")

    def remove_item(self, order_id: str, sku_id: str) -> OperationResult:
        now = self._now()
        with transaction(self._conn):
            order = self._order_row(order_id)
            self._product(sku_id)
            if order["status"] not in OPEN_STATUSES:
                return self._not_open(order)
            line = self._conn.execute(
                "SELECT quantity_units FROM order_lines WHERE order_id = ? AND sku_id = ?", (order_id, sku_id)
            ).fetchone()
            if line is None:
                return OperationResult(code=ResultCode.LINE_NOT_FOUND, order=self._view(order_id),
                                       message=f"{sku_id} is not in order {order_id}")
            self._conn.execute("DELETE FROM order_lines WHERE order_id = ? AND sku_id = ?", (order_id, sku_id))
            self._after_cart_change(order, "LINE_REMOVED", now, sku_id=sku_id,
                                    removed_units=line["quantity_units"])
            view = self._view(order_id)
        return OperationResult(code=ResultCode.LINE_REMOVED, order=view,
                               message=f"removed {sku_id}; cart version {view.cart_version}")

    # ------------------------------------------------------------------ read-back

    def _summary(self, order: sqlite3.Row, retailer: Retailer) -> ReadbackSummary:
        rows = self._conn.execute(
            "SELECT l.*, p.product_name, p.pack_size, p.selling_unit FROM order_lines l JOIN products p "
            "USING (sku_id) WHERE l.order_id = ? ORDER BY l.created_at, l.sku_id", (order["order_id"],)
        ).fetchall()
        snapshot_dates = {reservable_stock(self._conn, order["distributor_id"], r["sku_id"]).snapshot_date
                          for r in rows}
        if len(snapshot_dates) != 1:
            raise DataIntegrityError(f"order lines span several snapshot dates: {sorted(snapshot_dates)}")
        return ReadbackSummary(
            order_id=order["order_id"], retailer_id=retailer.retailer_id, retailer_name=retailer.retailer_name,
            distributor_id=order["distributor_id"], cart_version=order["cart_version"],
            lines=tuple(ReadbackLine(
                sku_id=r["sku_id"], product_name=r["product_name"], pack_size=r["pack_size"],
                selling_unit=r["selling_unit"], quantity_units=r["quantity_units"],
                unit_billing_price_inr=r["unit_billing_price_inr"], line_total_inr=r["line_total_inr"],
            ) for r in rows),
            total_value_inr=order["total_value_inr"],
            stock_snapshot_date=snapshot_dates.pop(),
        )

    def prepare_readback(self, order_id: str) -> ReadbackResult:
        """Validate the whole cart and issue a confirmation challenge for the exact content read back.

        Any earlier challenge of the order is invalidated first. Line prices are
        refreshed to the current billing price (a content change: the cart
        version increases and the refresh is reported) before the summary is built.
        """
        now = self._now()
        with transaction(self._conn):
            order = self._order_row(order_id)
            if order["status"] not in OPEN_STATUSES:
                return ReadbackResult(code=ResultCode.ORDER_NOT_OPEN, order=self._view(order_id),
                                      message=f"order {order_id} is {order['status']}; no read-back possible")
            superseded = self._close_active_challenge(order_id, "INVALIDATED", "superseded by a new read-back", now)
            if superseded:
                self._conn.execute("UPDATE orders SET status = 'DRAFT', updated_at = ? WHERE order_id = ?",
                                   (format_timestamp(now), order_id))
                self._event(order_id, "CONFIRMATION_INVALIDATED", order["status"], OrderStatus.DRAFT,
                            order["cart_version"], now, challenge_id=superseded, reason="new read-back requested")
                order = self._order_row(order_id)

            retailer, do_not_call = self._retailer(order["retailer_id"])
            if reason := self._review_reason(order, retailer, do_not_call):
                self._send_to_review(order, reason, now)
                return ReadbackResult(code=ResultCode.NEEDS_REVIEW, order=self._view(order_id),
                                      message=f"order sent to human review: {reason}")
            lines = self._line_rows(order_id)
            if not lines:
                return ReadbackResult(code=ResultCode.EMPTY_CART, order=self._view(order_id),
                                      message="the order has no lines; nothing to read back")
            issues: list[LineIssue] = []
            refreshes: list[PriceRefresh] = []
            for line in lines:
                product = self._product(line["sku_id"])
                issues += self._line_issues(product, line["quantity_units"], order["distributor_id"])
                if line["unit_billing_price_inr"] != product.distributor_billing_price_inr:
                    refreshes.append(PriceRefresh(sku_id=product.sku_id,
                                                  previous_unit_price_inr=line["unit_billing_price_inr"],
                                                  current_unit_price_inr=product.distributor_billing_price_inr))
            if issues:
                return ReadbackResult(
                    code=ResultCode.VALIDATION_FAILED, order=self._view(order_id), issues=tuple(issues),
                    message="the order cannot be read back for confirmation: "
                            + "; ".join(i.message for i in issues),
                )
            if refreshes:
                for refresh in refreshes:
                    priced = estimate_line(self._product(refresh.sku_id), self._conn.execute(
                        "SELECT quantity_units FROM order_lines WHERE order_id = ? AND sku_id = ?",
                        (order_id, refresh.sku_id)).fetchone()[0])
                    self._conn.execute(
                        "UPDATE order_lines SET unit_billing_price_inr = ?, line_total_inr = ?, updated_at = ? "
                        "WHERE order_id = ? AND sku_id = ?",
                        (priced.unit_billing_price_inr, priced.line_value_inr, format_timestamp(now),
                         order_id, refresh.sku_id),
                    )
                self._after_cart_change(order, "PRICES_REFRESHED", now,
                                        refreshes=[r.model_dump() for r in refreshes])
                order = self._order_row(order_id)

            summary = self._summary(order, retailer)
            token = secrets.token_urlsafe(32)
            challenge_id = _new_id("CHL")
            expires = now + timedelta(seconds=self._settings.confirmation_ttl_seconds)
            self._conn.execute(
                "INSERT INTO confirmation_challenges (challenge_id, order_id, retailer_id, cart_version, "
                "token_sha256, summary_sha256, summary_json, status, created_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'ACTIVE', ?, ?)",
                (challenge_id, order_id, order["retailer_id"], order["cart_version"], sha256_hex(token),
                 summary.sha256(), summary.canonical_json(), format_timestamp(now), format_timestamp(expires)),
            )
            self._set_status(order, OrderStatus.AWAITING_CONFIRMATION, now)
            self._event(order_id, "READBACK_PREPARED", order["status"], OrderStatus.AWAITING_CONFIRMATION,
                        order["cart_version"], now, challenge_id=challenge_id, summary_sha256=summary.sha256(),
                        expires_at=format_timestamp(expires))
            view = self._view(order_id)
        return ReadbackResult(
            code=ResultCode.READBACK_READY, order=view, summary=summary, readback_text=summary.text(),
            challenge_id=challenge_id, confirmation_token=SecretStr(token), expires_at=format_timestamp(expires),
            price_refreshes=tuple(refreshes),
            message=f"read back cart version {view.cart_version}; the token expires at {format_timestamp(expires)}",
        )

    # ------------------------------------------------------------------ confirmation

    def confirm(self, request: ConfirmationRequest | dict[str, Any]) -> ConfirmationResult:
        """Apply the retailer's decision on a read-back. ``CONFIRM`` reserves stock atomically.

        Inside one ``BEGIN IMMEDIATE`` transaction: idempotency lookup; load and
        validate the order state; verify the challenge (token hash, order,
        retailer, status, expiry); verify the cart version; then for CONFIRM
        re-check every line's quantity, MOQ and stock net of reservations and
        every price against the read-back; insert all reservations; set
        CONFIRMED; consume the challenge; record the idempotency key; queue the
        outbox event; commit. If any line fails, nothing is reserved, the order
        returns to DRAFT and the challenge is invalidated.
        """
        if not isinstance(request, ConfirmationRequest):
            request = ConfirmationRequest.model_validate(request)  # raises pydantic.ValidationError
        fingerprint = request.fingerprint()
        now = self._now()

        def result(code: ResultCode, message: str, *, fresh: bool, order: OrderView | None = None,
                   issues: tuple[LineIssue, ...] = ()) -> ConfirmationResult:
            return ConfirmationResult(code=code, order=order, issues=issues, message=message,
                                      requires_fresh_readback=fresh, idempotency_key=request.idempotency_key)

        def recorded(outcome: ConfirmationResult) -> ConfirmationResult:
            if outcome.code not in RECORDED_CONFIRMATION_CODES:
                raise RuntimeError(f"{outcome.code} is not a recorded confirmation outcome")
            self._conn.execute(
                "INSERT INTO confirmation_idempotency (idempotency_key, order_id, request_sha256, result_code, "
                "response_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (request.idempotency_key, request.order_id, fingerprint, outcome.code.value,
                 outcome.model_dump_json(exclude_computed_fields=True), format_timestamp(now)),
            )
            return outcome

        with transaction(self._conn):                                        # 1. BEGIN IMMEDIATE
            previous = self._conn.execute(
                "SELECT request_sha256, response_json FROM confirmation_idempotency WHERE idempotency_key = ?",
                (request.idempotency_key,),
            ).fetchone()
            if previous is not None:
                if previous["request_sha256"] != fingerprint:
                    return result(ResultCode.IDEMPOTENCY_CONFLICT, fresh=False,
                                  message="this idempotency key was already used for a different request; "
                                          "nothing was done")
                stored = ConfirmationResult.model_validate_json(previous["response_json"])
                return stored.model_copy(update={"replayed": True})

            order = self._order_row(request.order_id)                      # 2. load and validate state
            if not request.confirmation_token:
                return result(ResultCode.TOKEN_MISSING, fresh=False, order=self._view(request.order_id),
                              message="no confirmation token was supplied; nothing was done")
            challenge = self._conn.execute(                                 # 3. verify the challenge
                "SELECT * FROM confirmation_challenges WHERE token_sha256 = ?",
                (sha256_hex(request.confirmation_token),),
            ).fetchone()
            if (challenge is None or challenge["order_id"] != request.order_id
                    or challenge["retailer_id"] != request.retailer_id
                    or order["retailer_id"] != request.retailer_id):
                return result(ResultCode.INVALID_TOKEN, fresh=False, order=self._view(request.order_id),
                              message="the confirmation token is not valid for this order and retailer; "
                                      "nothing was done")
            if challenge["status"] == "CONSUMED":
                return result(ResultCode.ALREADY_CONFIRMED, fresh=False, order=self._view(request.order_id),
                              message="this read-back was already confirmed; no new order or reservation was made")
            if challenge["status"] != "ACTIVE":
                return result(ResultCode.CHALLENGE_NOT_ACTIVE, fresh=True, order=self._view(request.order_id),
                              message=f"this read-back is {challenge['status']} ({challenge['closed_reason']}); "
                                      f"prepare a fresh read-back")
            if order["status"] != OrderStatus.AWAITING_CONFIRMATION:
                raise DataIntegrityError(
                    f"order {order['order_id']} is {order['status']} but has an active challenge")
            if now >= parse_timestamp(challenge["expires_at"]):
                self._close_active_challenge(order["order_id"], "EXPIRED", "token expired", now)
                self._set_status(order, OrderStatus.DRAFT, now)
                self._event(order["order_id"], "CONFIRMATION_EXPIRED", order["status"], OrderStatus.DRAFT,
                            order["cart_version"], now, challenge_id=challenge["challenge_id"])
                return recorded(result(ResultCode.CHALLENGE_EXPIRED, fresh=True, order=self._view(order["order_id"]),
                                       message=f"the confirmation token expired at {challenge['expires_at']}; "
                                               f"prepare a fresh read-back"))
            if not (request.cart_version == challenge["cart_version"] == order["cart_version"]):  # 4. version
                if order["cart_version"] != challenge["cart_version"]:
                    raise DataIntegrityError(f"order {order['order_id']} changed under an active challenge")
                return result(ResultCode.CART_VERSION_MISMATCH, fresh=False, order=self._view(request.order_id),
                              message=f"request is for cart version {request.cart_version}, the read-back was "
                                      f"cart version {challenge['cart_version']}; nothing was done")

            if request.decision is ConfirmationDecision.DECLINE:
                self._close_active_challenge(order["order_id"], "DECLINED", "retailer declined the read-back", now)
                self._set_status(order, OrderStatus.DRAFT, now)
                self._event(order["order_id"], "DECLINED", order["status"], OrderStatus.DRAFT,
                            order["cart_version"], now, challenge_id=challenge["challenge_id"])
                return recorded(result(ResultCode.DECLINED, fresh=True, order=self._view(order["order_id"]),
                                       message="the retailer declined; the order is a DRAFT again and nothing "
                                               "was reserved"))
            if request.decision is ConfirmationDecision.UNCLEAR:
                self._event(order["order_id"], "CONFIRMATION_UNCLEAR", order["status"], order["status"],
                            order["cart_version"], now, challenge_id=challenge["challenge_id"])
                return recorded(result(ResultCode.UNCLEAR, fresh=False, order=self._view(order["order_id"]),
                                       message="the answer was unclear; the order is NOT confirmed. Ask again; "
                                               "the read-back stays valid until it expires"))

            # CONFIRM
            retailer, do_not_call = self._retailer(order["retailer_id"])
            if reason := self._review_reason(order, retailer, do_not_call):
                self._send_to_review(order, reason, now)
                return recorded(result(ResultCode.NEEDS_REVIEW, fresh=False, order=self._view(order["order_id"]),
                                       message=f"not confirmed; sent to human review: {reason}"))

            readback = ReadbackSummary.model_validate_json(challenge["summary_json"])
            if readback.sha256() != challenge["summary_sha256"]:
                raise DataIntegrityError(f"stored read-back of challenge {challenge['challenge_id']} was altered")
            lines = self._line_rows(order["order_id"])
            read_back_lines = {line.sku_id: line for line in readback.lines}
            if ({r["sku_id"]: r["quantity_units"] for r in lines}
                    != {s: line.quantity_units for s, line in read_back_lines.items()}):
                raise DataIntegrityError(f"order {order['order_id']} lines differ from the read-back of the "
                                         f"same cart version")

            stock_issues: list[LineIssue] = []                              # 5. stock, quantity, MOQ
            price_issues: list[LineIssue] = []                              # 6. prices vs read-back
            stocks: dict[str, ReservableStock] = {}
            for line in lines:
                product = self._product(line["sku_id"])
                for issue in self._line_issues(product, line["quantity_units"], order["distributor_id"]):
                    if issue.code is ResultCode.INSUFFICIENT_STOCK and issue.stock is not None:
                        issue = self._stock_issue(ResultCode.STOCK_CHANGED, product.sku_id,
                                                  line["quantity_units"], issue.stock)
                    stock_issues.append(issue)
                stocks[product.sku_id] = reservable_stock(self._conn, order["distributor_id"], product.sku_id)
                quoted = read_back_lines[product.sku_id].unit_billing_price_inr
                if product.distributor_billing_price_inr != quoted or line["unit_billing_price_inr"] != quoted:
                    price_issues.append(LineIssue(
                        code=ResultCode.PRICE_CHANGED, sku_id=product.sku_id,
                        readback_unit_price_inr=quoted,
                        current_unit_price_inr=product.distributor_billing_price_inr,
                        message=f"the billing price of {product.sku_id} is now INR "
                                f"{product.distributor_billing_price_inr}, read back as INR {quoted}",
                    ))
            if stock_issues or price_issues:
                code = ResultCode.STOCK_CHANGED if stock_issues else ResultCode.PRICE_CHANGED
                self._close_active_challenge(order["order_id"], "INVALIDATED",
                                             f"{code.value.lower()} at confirmation", now)
                self._set_status(order, OrderStatus.DRAFT, now)
                issues = tuple(stock_issues + price_issues)
                self._event(order["order_id"], code.value, order["status"], OrderStatus.DRAFT,
                            order["cart_version"], now, challenge_id=challenge["challenge_id"],
                            issues=[i.model_dump(mode="json", exclude_none=True) for i in issues])
                return recorded(result(code, fresh=True, order=self._view(order["order_id"]), issues=issues,
                                       message="not confirmed and nothing reserved: " + "; ".join(
                                           i.message for i in issues) + ". Agree a change with the retailer, "
                                           "then prepare a fresh read-back."))

            stamp = format_timestamp(now)
            for line in lines:                                              # 7. insert all reservations
                self._conn.execute(
                    "INSERT INTO inventory_reservations (reservation_id, order_id, sku_id, distributor_id, "
                    "quantity_units, snapshot_date, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (_new_id("RSV"), order["order_id"], line["sku_id"], order["distributor_id"],
                     line["quantity_units"], stocks[line["sku_id"]].snapshot_date.isoformat(), stamp),
                )
            self._set_status(order, OrderStatus.CONFIRMED, now, confirmed=True)   # 8. CONFIRMED
            self._conn.execute(                                             # 9. consume the challenge
                "UPDATE confirmation_challenges SET status = 'CONSUMED', closed_at = ?, closed_reason = ? "
                "WHERE challenge_id = ? AND status = 'ACTIVE'",
                (stamp, f"confirmed (idempotency key {request.idempotency_key})", challenge["challenge_id"]),
            )
            view = self._view(order["order_id"], integration=IntegrationStatus.PENDING_SUBMISSION)
            outcome = recorded(result(                                      # 10. idempotency record
                ResultCode.CONFIRMED, fresh=False, order=view,
                message=f"order {view.order_id} confirmed; {sum(l.quantity_units for l in view.lines)} units "
                        f"reserved against the {readback.stock_snapshot_date} snapshot of {view.distributor_id}; "
                        f"queued for the OMS (not yet delivered)",
            ))
            event_id = _new_id("EVT")                                       # 11. outbox event
            payload = canonical_json(outbox_payload(view, event_id, readback.stock_snapshot_date.isoformat()))
            self._conn.execute(
                "INSERT INTO oms_outbox (event_id, order_id, event_type, payload_json, payload_sha256, status, "
                "attempts, created_at) VALUES (?, ?, 'ORDER_CONFIRMED', ?, ?, 'PENDING', 0, ?)",
                (event_id, view.order_id, payload, sha256_hex(payload), stamp),
            )
            self._event(view.order_id, "CONFIRMED", order["status"], OrderStatus.CONFIRMED, view.cart_version, now,
                        challenge_id=challenge["challenge_id"], outbox_event_id=event_id,
                        idempotency_key=request.idempotency_key)
            if self._view(view.order_id) != view:
                raise DataIntegrityError(f"order {view.order_id} view changed while confirming")
        return outcome                                                      # 12. committed

    # ------------------------------------------------------------------ cancel / expire

    def cancel(self, order_id: str, *, reason: str) -> OperationResult:
        """Cancel an unconfirmed order. A confirmed order is never cancelled automatically."""
        if not reason or not reason.strip():
            raise ValueError("a cancellation reason is required")
        now = self._now()
        with transaction(self._conn):
            order = self._order_row(order_id)
            status = OrderStatus(order["status"])
            if status in OPEN_STATUSES:
                challenge = self._close_active_challenge(order_id, "INVALIDATED", "order cancelled", now)
                self._set_status(order, OrderStatus.CANCELLED, now, reason=reason)
                self._event(order_id, "CANCELLED", status, OrderStatus.CANCELLED, order["cart_version"], now,
                            reason=reason, invalidated_challenge_id=challenge)
                return OperationResult(code=ResultCode.CANCELLED, order=self._view(order_id),
                                       message=f"order {order_id} cancelled; nothing was reserved")
            if status in (OrderStatus.CONFIRMED, OrderStatus.NEEDS_REVIEW):
                self._event(order_id, "CANCELLATION_REVIEW_REQUESTED", status, status, order["cart_version"], now,
                            reason=reason)
                return OperationResult(
                    code=ResultCode.HUMAN_REVIEW_REQUIRED, order=self._view(order_id),
                    message=(f"order {order_id} is {status}: it is not cancelled and no reserved stock is released "
                             f"automatically. The request was recorded for an authorised person to review."),
                )
            return OperationResult(code=ResultCode.ALREADY_CLOSED, order=self._view(order_id),
                                   message=f"order {order_id} is already {status}")

    def expire_order(self, order_id: str, *, reason: str = "unconfirmed order expired") -> OperationResult:
        """Expire one unconfirmed order (closes it and any active read-back)."""
        now = self._now()
        with transaction(self._conn):
            order = self._order_row(order_id)
            if order["status"] not in OPEN_STATUSES:
                return OperationResult(code=ResultCode.ALREADY_CLOSED, order=self._view(order_id),
                                       message=f"order {order_id} is {order['status']}; only unconfirmed orders "
                                               f"expire")
            self._expire(order, reason, now)
            view = self._view(order_id)
        return OperationResult(code=ResultCode.EXPIRED, order=view, message=f"order {order_id} expired: {reason}")

    def _expire(self, order: sqlite3.Row, reason: str, now: datetime) -> None:
        challenge = self._close_active_challenge(order["order_id"], "EXPIRED", "order expired", now)
        self._set_status(order, OrderStatus.EXPIRED, now, reason=reason)
        self._event(order["order_id"], "EXPIRED", order["status"], OrderStatus.EXPIRED, order["cart_version"], now,
                    reason=reason, invalidated_challenge_id=challenge)

    def expire_stale_orders(self) -> tuple[str, ...]:
        """Expire every unconfirmed order idle for at least ``settings.draft_order_ttl_seconds``."""
        now = self._now()
        cutoff = format_timestamp(now - timedelta(seconds=self._settings.draft_order_ttl_seconds))
        with transaction(self._conn):
            stale = self._conn.execute(
                "SELECT * FROM orders WHERE status IN ('DRAFT', 'AWAITING_CONFIRMATION') AND updated_at <= ? "
                "ORDER BY updated_at, order_id", (cutoff,)
            ).fetchall()
            for order in stale:
                self._expire(order, f"no activity for {self._settings.draft_order_ttl_seconds} seconds", now)
        return tuple(order["order_id"] for order in stale)


def _positive_delta(by_units: object) -> bool:
    return isinstance(by_units, int) and not isinstance(by_units, bool) and by_units >= 1


def outbox_payload(view: OrderView, event_id: str, snapshot_date: str) -> dict[str, Any]:
    """The ORDER_CONFIRMED message for the OMS, built from the confirmed order."""
    return {
        "event_id": event_id,
        "event_type": "ORDER_CONFIRMED",
        "order_id": view.order_id,
        "retailer_id": view.retailer_id,
        "distributor_id": view.distributor_id,
        "order_status": view.order_status.value,
        "confirmed_at": view.confirmed_at,
        "lines": [
            {"sku_id": line.sku_id, "product_name": line.product_name, "pack_size": line.pack_size,
             "quantity_units": line.quantity_units, "unit_billing_price_inr": line.unit_billing_price_inr,
             "line_total_inr": line.line_total_inr}
            for line in view.lines
        ],
        "total_value_inr": view.total_value_inr,
        "currency": "INR",
        "price_basis": view.price_basis,
        "stock_basis": view.stock_basis,
        "stock_snapshot_date": snapshot_date,
    }
