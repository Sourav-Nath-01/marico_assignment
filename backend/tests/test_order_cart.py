"""Cart operations: drafts, lines, quantities, MOQ, units, provisional stock, versions, JSON output."""

from __future__ import annotations

import json

import pytest
from order_helpers import counts, draft_with, readback, request_for

from app.domain.errors import DistributorMismatchError, UnknownOrderError, UnknownRetailerError, UnknownSkuError
from app.domain.orders import IntegrationStatus, OrderStatus, ResultCode

# R039 = Anand Stores (Patna), mapped to D004. D004 snapshot: P001 110, P002 19, P006 144, P013 0.
RETAILER, DISTRIBUTOR = "R039", "D004"


# --- drafts ---------------------------------------------------------------------------


def test_draft_uses_the_mapped_distributor(service, order_conn):
    result = service.create_draft(RETAILER)
    order = result.order
    assert result.code is ResultCode.DRAFT_CREATED and result.ok
    assert (order.retailer_id, order.distributor_id) == (RETAILER, DISTRIBUTOR)
    assert order.distributor_id == order_conn.execute(
        "SELECT distributor_id FROM retailers WHERE retailer_id = ?", (RETAILER,)).fetchone()[0]
    assert (order.order_status, order.cart_version, order.lines, order.total_value_inr) == (OrderStatus.DRAFT, 0, (), 0)
    assert order.integration_status is IntegrationStatus.NOT_APPLICABLE and not order.inventory_reserved
    assert order.confirmed_at is None


def test_claimed_distributor_is_only_checked_never_used(service, order_conn):
    assert service.create_draft(RETAILER, claimed_distributor_id=DISTRIBUTOR).order.distributor_id == DISTRIBUTOR
    before = counts(order_conn)
    with pytest.raises(DistributorMismatchError, match="mapped to distributor D004"):
        service.create_draft(RETAILER, claimed_distributor_id="D001")
    assert counts(order_conn) == before


def test_unknown_retailer_is_refused(service, order_conn):
    with pytest.raises(UnknownRetailerError):
        service.create_draft("R999")
    assert counts(order_conn)["orders"] == 0


@pytest.mark.parametrize("retailer_id", ["R001", "R025", "R082"])
def test_do_not_call_retailers_get_no_order(service, order_conn, retailer_id):
    result = service.create_draft(retailer_id)
    assert result.code is ResultCode.RETAILER_DO_NOT_CALL and not result.ok and result.order is None
    assert counts(order_conn)["orders"] == 0


# --- adding lines -----------------------------------------------------------------------


def test_line_is_priced_at_the_billing_price_never_mrp(service, order_conn):
    order_id = service.create_draft(RETAILER).order.order_id
    result = service.add_item(order_id, "P001", 10)
    billing, mrp = order_conn.execute(
        "SELECT distributor_billing_price_inr, mrp_inr FROM products WHERE sku_id = 'P001'").fetchone()
    (line,) = result.order.lines
    assert result.code is ResultCode.LINE_ADDED
    assert (line.unit_billing_price_inr, line.line_total_inr) == (billing, 10 * billing) == (176, 1760)
    assert mrp == 220 and line.unit_billing_price_inr != mrp
    assert (result.order.total_value_inr, result.order.cart_version) == (1760, 1)


def test_duplicate_sku_line_is_refused(service):
    order_id = draft_with(service, RETAILER, {"P001": 10})
    result = service.add_item(order_id, "P001", 5)
    assert result.code is ResultCode.DUPLICATE_SKU_LINE
    assert [(l.sku_id, l.quantity_units) for l in result.order.lines] == [("P001", 10)]
    assert result.order.cart_version == 1


def test_unknown_sku_is_refused(service, order_conn):
    order_id = draft_with(service, RETAILER, {"P001": 10})
    before = counts(order_conn)
    with pytest.raises(UnknownSkuError):
        service.add_item(order_id, "P999", 1)
    assert counts(order_conn) == before


@pytest.mark.parametrize("quantity", [0, -3, 1.5, "10", True, None])
def test_invalid_quantities_are_refused(service, quantity):
    order_id = service.create_draft(RETAILER).order.order_id
    result = service.add_item(order_id, "P001", quantity)
    assert result.code is ResultCode.INVALID_QUANTITY and not result.ok
    assert result.order.lines == () and result.order.cart_version == 0


def test_quantity_below_moq_is_refused(service, order_conn):
    order_conn.execute("UPDATE products SET moq_units = 6 WHERE sku_id = 'P001'")  # every source MOQ is 1
    order_id = service.create_draft(RETAILER).order.order_id
    refused = service.add_item(order_id, "P001", 5)
    assert refused.code is ResultCode.BELOW_MOQ
    assert (refused.issues[0].requested_units, refused.issues[0].moq_units) == (5, 6)
    assert service.add_item(order_id, "P001", 6).code is ResultCode.LINE_ADDED
    assert service.update_quantity(order_id, "P001", 4).code is ResultCode.BELOW_MOQ
    assert service.get_order(order_id).lines[0].quantity_units == 6


@pytest.mark.parametrize("unit", ["box", "cartons", "case", "dozen", "litre", "ml", "kg"])
def test_units_other_than_the_selling_unit_are_refused(service, unit):
    order_id = service.create_draft(RETAILER).order.order_id
    result = service.add_item(order_id, "P001", 2, unit=unit)
    assert result.code is ResultCode.INCOMPATIBLE_UNIT
    assert "clarification" in result.issues[0].message and result.order.lines == ()


# P011 (the only sachet SKU) is out of stock at D004, so the sachet case uses R002 (D001: 115 units).
@pytest.mark.parametrize("retailer_id, sku_id, unit", [
    (RETAILER, "P001", "pieces"), (RETAILER, "P001", "piece"), (RETAILER, "P001", "pcs"),
    (RETAILER, "P006", "1-litre pack"), ("R002", "P011", "sachets"),
])
def test_the_selling_unit_is_accepted(service, retailer_id, sku_id, unit):
    order_id = service.create_draft(retailer_id).order.order_id
    assert service.add_item(order_id, sku_id, 2, unit=unit).code is ResultCode.LINE_ADDED


def test_sachets_of_a_non_sachet_sku_are_refused(service):
    order_id = service.create_draft(RETAILER).order.order_id
    assert service.add_item(order_id, "P001", 2, unit="sachets").code is ResultCode.INCOMPATIBLE_UNIT


# --- stock (provisional while drafting) ---------------------------------------------------------


def test_quantity_above_stock_is_never_silently_reduced(service):
    order_id = service.create_draft(RETAILER).order.order_id
    refused = service.add_item(order_id, "P002", 25)            # snapshot 19
    issue = refused.issues[0]
    assert refused.code is ResultCode.INSUFFICIENT_STOCK and refused.order.lines == ()
    assert (issue.requested_units, issue.stock.available_to_reserve_units) == (25, 19)
    assert issue.stock.is_live_inventory is False and issue.stock.is_reserved is False
    assert "ask the retailer whether to take 19" in issue.message
    # Only after the retailer agrees does the agent add the available quantity.
    assert service.add_item(order_id, "P002", 19).order.lines[0].quantity_units == 19


def test_out_of_stock_sku_is_refused(service):
    order_id = service.create_draft(RETAILER).order.order_id
    result = service.add_item(order_id, "P013", 1)              # D004 snapshot 0
    assert result.code is ResultCode.INSUFFICIENT_STOCK
    assert result.issues[0].stock.available_to_reserve_units == 0
    assert "no units of P013" in result.issues[0].message


def test_draft_stock_checks_reserve_nothing(service, order_conn):
    first = draft_with(service, RETAILER, {"P002": 19})
    second = draft_with(service, "R040", {"P002": 19})          # also accepted: drafts hold nothing
    assert counts(order_conn)["inventory_reservations"] == 0
    assert service.stock_for_order(first, "P002").available_to_reserve_units == 19
    assert service.get_order(second).inventory_reserved is False


# --- changing lines ----------------------------------------------------------------------


def test_update_quantity_bumps_the_version_only_on_a_real_change(service):
    order_id = draft_with(service, RETAILER, {"P001": 10})
    same = service.update_quantity(order_id, "P001", 10)
    assert same.code is ResultCode.NO_CHANGE and same.order.cart_version == 1
    changed = service.update_quantity(order_id, "P001", 12)
    assert changed.code is ResultCode.LINE_UPDATED and changed.order.cart_version == 2
    assert changed.order.total_value_inr == 12 * 176


def test_increase_and_decrease_quantity(service):
    order_id = draft_with(service, RETAILER, {"P001": 10})
    assert service.increase_quantity(order_id, "P001", 5).order.lines[0].quantity_units == 15
    assert service.decrease_quantity(order_id, "P001", 3).order.lines[0].quantity_units == 12
    to_zero = service.decrease_quantity(order_id, "P001", 12)
    assert to_zero.code is ResultCode.INVALID_QUANTITY and "remove_item" in to_zero.message
    for bad in (0, -2, 1.5, "3"):
        assert service.increase_quantity(order_id, "P001", bad).code is ResultCode.INVALID_QUANTITY
        assert service.decrease_quantity(order_id, "P001", bad).code is ResultCode.INVALID_QUANTITY
    too_many = service.increase_quantity(order_id, "P001", 99)   # 111 > 110 in the snapshot
    assert too_many.code is ResultCode.INSUFFICIENT_STOCK
    final = service.get_order(order_id)
    assert (final.lines[0].quantity_units, final.cart_version) == (12, 3)


def test_missing_lines_are_reported(service):
    order_id = draft_with(service, RETAILER, {"P001": 10})
    assert service.update_quantity(order_id, "P006", 2).code is ResultCode.LINE_NOT_FOUND
    assert service.increase_quantity(order_id, "P006", 2).code is ResultCode.LINE_NOT_FOUND
    assert service.remove_item(order_id, "P006").code is ResultCode.LINE_NOT_FOUND
    assert service.get_order(order_id).cart_version == 1


def test_remove_item_recomputes_the_total(service):
    order_id = draft_with(service, RETAILER, {"P001": 10, "P006": 5})
    result = service.remove_item(order_id, "P001")
    assert result.code is ResultCode.LINE_REMOVED
    assert [l.sku_id for l in result.order.lines] == ["P006"]
    assert (result.order.total_value_inr, result.order.cart_version) == (5 * 168, 3)


def test_cart_version_counts_content_changes_only(service):
    order_id = service.create_draft(RETAILER).order.order_id
    steps = [
        (service.add_item, (order_id, "P001", 10), 1),
        (service.add_item, (order_id, "P001", 3), 1),          # duplicate: refused
        (service.add_item, (order_id, "P002", 50), 1),         # insufficient stock: refused
        (service.update_quantity, (order_id, "P001", 10), 1),  # no change
        (service.add_item, (order_id, "P006", 2), 2),
        (service.update_quantity, (order_id, "P006", 3), 3),
        (service.remove_item, (order_id, "P006"), 4),
    ]
    for operation, args, expected_version in steps:
        assert operation(*args).order.cart_version == expected_version, (operation.__name__, args)


def test_unknown_order_is_refused(service):
    with pytest.raises(UnknownOrderError):
        service.get_order("ORD-DOESNOTEXIST")
    with pytest.raises(UnknownOrderError):
        service.add_item("ORD-DOESNOTEXIST", "P001", 1)


def test_every_change_is_recorded_as_an_event(service, order_conn):
    order_id = draft_with(service, RETAILER, {"P001": 10})
    service.update_quantity(order_id, "P001", 11)
    service.add_item(order_id, "P006", 1)
    service.remove_item(order_id, "P006")
    service.add_item(order_id, "P002", 99)  # refused: no event
    events = [tuple(r) for r in order_conn.execute(
        "SELECT event_type, from_status, to_status, cart_version FROM order_events WHERE order_id = ? "
        "ORDER BY event_seq", (order_id,))]
    assert events == [
        ("ORDER_CREATED", None, "DRAFT", 0), ("LINE_ADDED", "DRAFT", "DRAFT", 1),
        ("LINE_UPDATED", "DRAFT", "DRAFT", 2), ("LINE_ADDED", "DRAFT", "DRAFT", 3),
        ("LINE_REMOVED", "DRAFT", "DRAFT", 4),
    ]


# --- confirmed orders are frozen -------------------------------------------------------------


def test_confirmed_order_cannot_be_modified(service, order_conn):
    order_id = draft_with(service, RETAILER, {"P001": 10})
    service.confirm(request_for(readback(service, order_id)))
    before = counts(order_conn), service.get_order(order_id)
    for result in (service.add_item(order_id, "P006", 1), service.update_quantity(order_id, "P001", 5),
                   service.increase_quantity(order_id, "P001", 1), service.remove_item(order_id, "P001"),
                   service.prepare_readback(order_id)):
        assert result.code is ResultCode.ORDER_NOT_OPEN
    assert (counts(order_conn), service.get_order(order_id)) == before


# --- structured output (Part 11) ---------------------------------------------------------


def test_order_json_is_built_from_stored_data(service, order_conn):
    order_id = draft_with(service, RETAILER, {"P001": 10, "P006": 5})
    service.confirm(request_for(readback(service, order_id)))
    data = json.loads(service.get_order(order_id).model_dump_json())
    required = {"order_id", "retailer_id", "distributor_id", "order_status", "integration_status", "lines",
                "total_value_inr", "confirmed_at", "inventory_reserved"}
    assert required <= data.keys()
    assert (data["order_id"], data["retailer_id"], data["distributor_id"]) == (order_id, RETAILER, DISTRIBUTOR)
    assert (data["order_status"], data["integration_status"]) == ("CONFIRMED", "PENDING_SUBMISSION")
    assert data["inventory_reserved"] is True and data["confirmed_at"].endswith("Z")
    for line in data["lines"]:
        name, pack, price = order_conn.execute(
            "SELECT product_name, pack_size, distributor_billing_price_inr FROM products WHERE sku_id = ?",
            (line["sku_id"],)).fetchone()
        assert {"sku_id", "product_name", "pack_size", "quantity_units", "unit_billing_price_inr",
                "line_total_inr"} <= line.keys()
        assert (line["product_name"], line["pack_size"], line["unit_billing_price_inr"]) == (name, pack, price)
        assert line["line_total_inr"] == line["quantity_units"] * price
    assert data["total_value_inr"] == sum(l["line_total_inr"] for l in data["lines"]) == 10 * 176 + 5 * 168


# --- settings and output-model invariants ---------------------------------------------------


def test_order_ttls_are_configurable_and_validated(settings, monkeypatch):
    import dataclasses

    from app.config import get_settings

    assert (settings.confirmation_ttl_seconds, settings.draft_order_ttl_seconds) == (300, 86400)
    for bad in (0, -5, 1.5, True):
        with pytest.raises(ValueError):
            dataclasses.replace(settings, confirmation_ttl_seconds=bad)
    monkeypatch.setenv("MARICO_CONFIRMATION_TTL_SECONDS", "120")
    monkeypatch.setenv("MARICO_DRAFT_ORDER_TTL_SECONDS", "3600")
    assert (get_settings().confirmation_ttl_seconds, get_settings().draft_order_ttl_seconds) == (120, 3600)
    monkeypatch.setenv("MARICO_CONFIRMATION_TTL_SECONDS", "five minutes")
    with pytest.raises(ValueError, match="MARICO_CONFIRMATION_TTL_SECONDS"):
        get_settings()


def test_order_view_rejects_inconsistent_states(service):
    from pydantic import ValidationError

    order_id = draft_with(service, RETAILER, {"P001": 10})
    service.confirm(request_for(readback(service, order_id)))
    order = service.get_order(order_id)
    view = order.model_dump(exclude_computed_fields=True)
    assert type(order).model_validate(view) == order          # control: the real view is valid
    for change in ({"inventory_reserved": False}, {"confirmed_at": None}, {"total_value_inr": 1},
                   {"integration_status": "NOT_APPLICABLE"}, {"order_status": "DRAFT"},
                   {"lines": view["lines"] * 2}):
        with pytest.raises(ValidationError) as caught:
            type(order).model_validate({**view, **change})
        assert "extra_forbidden" not in str(caught.value), change
