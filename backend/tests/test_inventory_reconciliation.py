"""Inventory refresh vs confirmed reservations: fail closed, all or nothing, guarded in the database too.

D004 snapshot used throughout: P002 19 units, P006 144, P001 110. R039 and R038
are D004 retailers. "Reserved" always means units held by confirmed orders.
"""

from __future__ import annotations

import dataclasses
import json
import shutil
import sqlite3
import threading
from datetime import date

import openpyxl
import pytest
from order_helpers import (
    confirm_new_order,
    draft_with,
    readback,
    request_for,
    reserved_units,
)
from order_helpers import dump as dump_orders

from app.config import PROJECT_ROOT
from app.data import loader
from app.data.loader import (
    Dataset,
    InventoryReconciliationError,
    LoadSummary,
    ReservationConflict,
    load_dataset,
    load_workbook_into_database,
    parse_workbook,
    read_workbook,
    sha256_file,
)
from app.data.repository import connect
from app.domain.models import InventoryRecord, Product, stock_status_for_units
from app.domain.orders import OrderStatus, ResultCode
from app.services.oms import MockDistributorOms, process_outbox
from app.services.order_management import OrderService, reservable_stock

WORKBOOK = PROJECT_ROOT / "Marico_Synthetic_Data.xlsx"
SOURCE = {"source_file": WORKBOOK.name, "source_sha256": sha256_file(WORKBOOK)}
NEW_SNAPSHOT_DATE = date(2026, 11, 27)
GUARD = "cannot drop below the units reserved by confirmed orders"
DELETE_GUARD = "inventory snapshot rows with confirmed reservations cannot be deleted"


@pytest.fixture(scope="module")
def dataset() -> Dataset:
    return parse_workbook(read_workbook(WORKBOOK))


def refreshed(dataset: Dataset, changes: dict[tuple[str, str], int | None], *,
              snapshot_date: date | None = None) -> Dataset:
    """``dataset`` with new snapshot units per (distributor, SKU); None drops the row from the snapshot."""
    inventory, seen = [], set()
    for record in dataset.inventory:
        data = record.model_dump()
        key = (record.distributor_id, record.sku_id)
        if key in changes:
            seen.add(key)
            if changes[key] is None:
                continue
            data.update(snapshot_available_units=changes[key], stock_status=stock_status_for_units(changes[key]))
        if snapshot_date is not None:
            data["snapshot_date"] = snapshot_date
        inventory.append(InventoryRecord(**data))
    assert seen == set(changes), "every change must name an existing inventory row"
    return dataclasses.replace(dataset, inventory=tuple(inventory))


def repriced(dataset: Dataset, sku_id: str, billing_price_inr: int) -> Dataset:
    products = tuple(Product(**{**p.model_dump(), "distributor_billing_price_inr": billing_price_inr})
                     if p.sku_id == sku_id else p for p in dataset.products)
    return dataclasses.replace(dataset, products=products)


def load(conn: sqlite3.Connection, dataset: Dataset) -> LoadSummary:
    return load_dataset(conn, dataset, **SOURCE)


def snapshot(conn: sqlite3.Connection, distributor_id: str, sku_id: str) -> tuple:
    row = conn.execute("SELECT snapshot_available_units, stock_status, snapshot_date FROM distributor_inventory "
                       "WHERE distributor_id = ? AND sku_id = ?", (distributor_id, sku_id)).fetchone()
    return tuple(row) if row else None


def reserve(service: OrderService, lines: dict[str, int], retailer_id: str = "R039"):
    return confirm_new_order(service, retailer_id, lines).order


# --- accepted refreshes --------------------------------------------------------------------------


def test_snapshot_increase_above_reservations_is_accepted(service, order_conn, dataset):
    order = reserve(service, {"P002": 15})
    orders_before = dump_orders(order_conn)
    summary = load(order_conn, refreshed(dataset, {("D004", "P002"): 25}))
    assert summary.changed and summary.tables["distributor_inventory"].updated == 1
    assert snapshot(order_conn, "D004", "P002")[:2] == (25, "Available")
    stock = reservable_stock(order_conn, "D004", "P002")
    assert (stock.snapshot_available_units, stock.reserved_units, stock.available_to_reserve_units) == (25, 15, 10)
    assert dump_orders(order_conn) == orders_before
    view = service.get_order(order.order_id)
    assert view.order_status is OrderStatus.CONFIRMED and view.inventory_reserved


def test_unchanged_snapshot_reimport_is_accepted(service, order_conn, scratch_db, dataset, dump):
    reserve(service, {"P002": 15, "P006": 5})
    before = dump(scratch_db)
    summary = load(order_conn, dataset)
    inventory = summary.tables["distributor_inventory"]
    assert not summary.changed and inventory.unchanged == inventory.total == len(dataset.inventory)
    assert dump(scratch_db) == before                                         # metadata included
    assert not load_workbook_into_database(WORKBOOK, scratch_db).changed      # the real entry point too
    assert dump(scratch_db) == before


def test_decrease_to_exactly_the_reserved_units_is_accepted(service, order_conn, dataset):
    reserve(service, {"P002": 15})
    orders_before = dump_orders(order_conn)
    summary = load(order_conn, refreshed(dataset, {("D004", "P002"): 15}))
    assert summary.tables["distributor_inventory"].updated == 1
    assert snapshot(order_conn, "D004", "P002")[:2] == (15, "Low stock")
    stock = reservable_stock(order_conn, "D004", "P002")
    assert (stock.reserved_units, stock.available_to_reserve_units) == (15, 0)
    assert dump_orders(order_conn) == orders_before


def test_confirmation_after_a_lowered_snapshot_sees_the_new_stock(service, order_conn, dataset):
    """Reload first, confirmation second: the confirmation re-checks stock and reserves nothing."""
    pending = request_for(readback(service, draft_with(service, "R039", {"P002": 15})))   # read back at 19
    load(order_conn, refreshed(dataset, {("D004", "P002"): 12}))
    result = service.confirm(pending)
    assert result.code is ResultCode.STOCK_CHANGED
    assert reserved_units(order_conn, "D004", "P002") == 0 and snapshot(order_conn, "D004", "P002")[0] == 12


# --- rejected refreshes ----------------------------------------------------------------------------


def test_decrease_below_reservations_is_rejected_with_a_structured_error(service, order_conn, scratch_db,
                                                                         dataset, dump):
    reserve(service, {"P002": 15})
    before, previous = dump(scratch_db), snapshot(order_conn, "D004", "P002")
    with pytest.raises(InventoryReconciliationError) as caught:
        load(order_conn, refreshed(dataset, {("D004", "P002"): 12}, snapshot_date=NEW_SNAPSHOT_DATE))
    error = caught.value
    assert error.conflicts == (ReservationConflict(
        distributor_id="D004", sku_id="P002",
        previous_snapshot_units=19, previous_snapshot_date=previous[2],
        proposed_snapshot_units=12, proposed_snapshot_date="2026-11-27",
        reserved_units=15),)
    assert previous[0] == 19 and error.conflicts[0].shortfall_units == 3
    payload = json.loads(json.dumps(error.as_dict()))                         # JSON-serialisable
    assert {k: payload[k] for k in ("error", "policy", "changes_applied", "orders_cancelled",
                                    "reservations_released")} == {
        "error": "INVENTORY_RECONCILIATION_CONFLICT", "policy": "fail_closed", "changes_applied": False,
        "orders_cancelled": 0, "reservations_released": 0}
    assert payload["conflicts"] == [{
        "distributor_id": "D004", "sku_id": "P002",
        "previous_snapshot_units": 19, "previous_snapshot_date": previous[2],
        "proposed_snapshot_units": 12, "proposed_snapshot_date": "2026-11-27",
        "reserved_units": 15, "shortfall_units": 3}]
    assert "D004/P002: 15 units reserved, snapshot 19 -> 12" in str(error)
    assert not order_conn.in_transaction
    assert dump(scratch_db) == before                                         # every table, metadata included


def test_one_conflicting_sku_rolls_back_the_entire_import(service, order_conn, scratch_db, dataset, dump):
    reserve(service, {"P002": 15, "P006": 5})
    before = dump(scratch_db)
    valid_changes = {("D004", "P001"): 120, ("D004", "P006"): 100, ("D001", "P011"): 116}
    refresh = repriced(refreshed(dataset, {**valid_changes, ("D004", "P002"): 12}), "P009", 150)
    with pytest.raises(InventoryReconciliationError) as caught:
        load(order_conn, refresh)
    assert [(c.distributor_id, c.sku_id) for c in caught.value.conflicts] == [("D004", "P002")]
    assert dump(scratch_db) == before                 # not one of the valid changes (or the price) was applied
    # Control: without the conflicting SKU the same refresh applies, so the rollback discarded real changes.
    summary = load(order_conn, repriced(refreshed(dataset, valid_changes), "P009", 150))
    assert summary.tables["distributor_inventory"].updated == 3 and summary.tables["products"].updated == 1
    assert snapshot(order_conn, "D004", "P002")[0] == 19


def test_removing_a_reserved_inventory_row_is_rejected(service, order_conn, scratch_db, dataset, dump):
    reserve(service, {"P002": 15})
    before = dump(scratch_db)
    with pytest.raises(InventoryReconciliationError, match="15 units reserved, snapshot 19 -> row removed") as caught:
        load(order_conn, refreshed(dataset, {("D004", "P002"): None}))
    conflict = caught.value.conflicts[0]
    assert (conflict.proposed_snapshot_units, conflict.proposed_snapshot_date, conflict.shortfall_units) == (
        None, None, 15)
    assert dump(scratch_db) == before


def test_several_conflicts_are_all_reported(service, order_conn, scratch_db, dataset, dump):
    reserve(service, {"P002": 15, "P006": 5})
    before = dump(scratch_db)
    with pytest.raises(InventoryReconciliationError) as caught:
        load(order_conn, refreshed(dataset, {("D004", "P002"): 0, ("D004", "P006"): 4}))
    assert [(c.sku_id, c.proposed_snapshot_units, c.reserved_units) for c in caught.value.conflicts] == [
        ("P002", 0, 15), ("P006", 4, 5)]
    assert dump(scratch_db) == before


def test_confirmed_orders_and_reservations_survive_a_rejected_import(service, order_conn, dataset, clock):
    first = reserve(service, {"P002": 15})
    second = reserve(service, {"P001": 10}, retailer_id="R038")
    views_before = [service.get_order(o.order_id) for o in (first, second)]
    orders_before = dump_orders(order_conn)
    with pytest.raises(InventoryReconciliationError):
        load(order_conn, refreshed(dataset, {("D004", "P002"): 12}))
    assert dump_orders(order_conn) == orders_before         # orders, lines, reservations, outbox, events
    assert [service.get_order(o.order_id) for o in (first, second)] == views_before
    assert all(v.order_status is OrderStatus.CONFIRMED and v.inventory_reserved for v in views_before)
    assert reserved_units(order_conn, "D004", "P002") == 15 and reserved_units(order_conn, "D004", "P001") == 10
    # Nothing was cancelled or released, and the orders still flow on to the distributor OMS.
    assert process_outbox(order_conn, MockDistributorOms(), clock=clock).acknowledged == 2
    # A corrected snapshot is accepted afterwards.
    assert load(order_conn, refreshed(dataset, {("D004", "P002"): 15})).changed


# --- the database guard: direct SQL cannot bypass the rule ---------------------------------------


DIRECT_SQL_VIOLATIONS = {
    "update below reserved": ("UPDATE distributor_inventory SET snapshot_available_units = 12, "
                              "stock_status = 'Low stock' WHERE distributor_id = 'D004' AND sku_id = 'P002'", GUARD),
    "update to zero": ("UPDATE distributor_inventory SET snapshot_available_units = 0, "
                       "stock_status = 'Out of stock' WHERE distributor_id = 'D004' AND sku_id = 'P002'", GUARD),
    "insert or replace": ("INSERT OR REPLACE INTO distributor_inventory VALUES "
                          "('D004', 'P002', 12, 'Low stock', '2026-11-27')", GUARD),
    "replace into": ("REPLACE INTO distributor_inventory SELECT distributor_id, sku_id, 12, 'Low stock', "
                     "snapshot_date FROM distributor_inventory WHERE distributor_id = 'D004' AND sku_id = 'P002'",
                     GUARD),
    "upsert": ("INSERT INTO distributor_inventory VALUES ('D004', 'P002', 12, 'Low stock', '2026-11-27') "
               "ON CONFLICT (distributor_id, sku_id) DO UPDATE SET "
               "snapshot_available_units = excluded.snapshot_available_units, stock_status = excluded.stock_status",
               GUARD),
    "update or replace onto the reserved key": ("UPDATE OR REPLACE distributor_inventory SET sku_id = 'P002' "
                                                "WHERE distributor_id = 'D004' AND sku_id = 'P013'", GUARD),
    "re-key the reserved row": ("UPDATE distributor_inventory SET sku_id = 'P009' "
                                "WHERE distributor_id = 'D004' AND sku_id = 'P002'", GUARD),
    "delete the reserved row": ("DELETE FROM distributor_inventory WHERE distributor_id = 'D004' AND sku_id = 'P002'",
                                DELETE_GUARD),
    "delete every row": ("DELETE FROM distributor_inventory", DELETE_GUARD),
}


def _open(path, kind: str) -> sqlite3.Connection:
    """``repository``: the application's connection (foreign keys on). ``raw``: plain sqlite3, foreign keys off."""
    if kind == "repository":
        return connect(path)
    raw = sqlite3.connect(path, isolation_level=None)
    assert raw.execute("PRAGMA foreign_keys").fetchone()[0] == 0
    return raw


@pytest.mark.parametrize("kind", ["repository", "raw"])
@pytest.mark.parametrize("label", list(DIRECT_SQL_VIOLATIONS))
def test_direct_sql_cannot_leave_reservations_uncovered(service, scratch_db, dump, kind, label):
    reserve(service, {"P002": 15})
    statement, message = DIRECT_SQL_VIOLATIONS[label]
    before = dump(scratch_db)
    connection = _open(scratch_db, kind)
    try:
        with pytest.raises(sqlite3.IntegrityError, match=message):
            connection.execute(statement)
    finally:
        connection.close()
    assert dump(scratch_db) == before


@pytest.mark.parametrize("kind", ["repository", "raw"])
def test_direct_sql_within_the_reserved_units_still_works(service, scratch_db, kind):
    reserve(service, {"P002": 15})
    connection = _open(scratch_db, kind)
    try:
        for units, status in ((15, "Low stock"), (40, "Available")):
            connection.execute("UPDATE distributor_inventory SET snapshot_available_units = ?, stock_status = ? "
                               "WHERE distributor_id = 'D004' AND sku_id = 'P002'", (units, status))
            assert snapshot(connection, "D004", "P002")[:2] == (units, status)
        connection.execute("INSERT OR REPLACE INTO distributor_inventory VALUES "
                           "('D004', 'P002', 30, 'Available', '2026-11-27')")
        assert snapshot(connection, "D004", "P002") == (30, "Available", "2026-11-27")
        connection.execute("UPDATE distributor_inventory SET snapshot_available_units = 3, stock_status = 'Low stock' "
                           "WHERE distributor_id = 'D004' AND sku_id = 'P001'")             # unreserved SKU
        assert snapshot(connection, "D004", "P001")[0] == 3
    finally:
        connection.close()


# --- idempotency and concurrency --------------------------------------------------------------------


def test_loader_stays_idempotent_with_confirmed_orders_present(service, order_conn, scratch_db, dump):
    reserve(service, {"P002": 15})
    reserve(service, {"P001": 10, "P006": 5}, retailer_id="R038")
    before, file_hash = dump(scratch_db), sha256_file(scratch_db)
    for _ in range(3):
        summary = load_workbook_into_database(WORKBOOK, scratch_db)
        assert not summary.changed
        assert all(t.unchanged == t.total for t in summary.tables.values())
    assert dump(scratch_db) == before and sha256_file(scratch_db) == file_hash   # not a byte written


@pytest.mark.parametrize("round_", range(6))
def test_reload_racing_a_confirmation_never_leaves_reservations_uncovered(
        service, order_conn, scratch_db, scratch_settings, clock, dataset, round_):
    """A lowering reload (19 -> 12) and a confirmation of 15, each on its own connection, at the same moment."""
    request = request_for(readback(service, draft_with(service, "R039", {"P002": 15})))
    lowered = refreshed(dataset, {("D004", "P002"): 12})
    barrier, outcome, errors = threading.Barrier(2), {}, []

    def confirm():
        conn = connect(scratch_db, busy_timeout_ms=30_000)
        try:
            barrier.wait()
            outcome["confirm"] = OrderService(conn, scratch_settings, clock=clock).confirm(request)
        except BaseException as exc:  # surfaced below
            errors.append(exc)
        finally:
            conn.close()

    def reload():
        conn = connect(scratch_db, busy_timeout_ms=30_000)
        try:
            barrier.wait()
            try:
                outcome["reload"] = load(conn, lowered)
            except InventoryReconciliationError as exc:
                outcome["reload"] = exc
        except BaseException as exc:  # surfaced below
            errors.append(exc)
        finally:
            conn.close()

    threads = [threading.Thread(target=confirm), threading.Thread(target=reload)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not errors, errors
    units, reserved = snapshot(order_conn, "D004", "P002")[0], reserved_units(order_conn, "D004", "P002")
    if outcome["confirm"].code is ResultCode.CONFIRMED:          # confirmation first: the reload is refused
        assert isinstance(outcome["reload"], InventoryReconciliationError)
        assert (units, reserved) == (19, 15)
    else:                                                         # reload first: the confirmation sees 12
        assert outcome["confirm"].code is ResultCode.STOCK_CHANGED
        assert isinstance(outcome["reload"], LoadSummary) and outcome["reload"].changed
        assert (units, reserved) == (12, 0)
    assert reserved <= units


# --- CLI -------------------------------------------------------------------------------------------


def test_loader_cli_reports_the_conflict_as_json_and_exits_3(service, scratch_db, tmp_path, monkeypatch,
                                                            capsys, dump):
    reserve(service, {"P002": 15})
    original_hash = sha256_file(WORKBOOK)
    workbook = tmp_path / "refreshed_snapshot.xlsx"                # a modified COPY; the source is never touched
    shutil.copyfile(WORKBOOK, workbook)
    book = openpyxl.load_workbook(workbook)
    sheet = book["Distributor_Inventory"]
    header = [cell.value for cell in sheet[1]]
    col = {name: header.index(name) for name in ("Distributor_ID", "SKU_ID", "Available_Stock_Units", "Stock_Status")}
    edited = 0
    for row in sheet.iter_rows(min_row=2):
        if (row[col["Distributor_ID"]].value, row[col["SKU_ID"]].value) == ("D004", "P002"):
            row[col["Available_Stock_Units"]].value, row[col["Stock_Status"]].value = 12, "Low stock"
            edited += 1
    assert edited == 1
    book.save(workbook)
    before = dump(scratch_db)

    monkeypatch.setenv("MARICO_WORKBOOK_PATH", str(workbook))
    monkeypatch.setenv("MARICO_DATABASE_PATH", str(scratch_db))
    assert loader.main([]) == 3
    out = capsys.readouterr().out
    assert out.startswith("ERROR: inventory update rejected: 1 distributor-SKU(s)")
    payload = json.loads(out[out.index("{"):])
    assert payload["error"] == "INVENTORY_RECONCILIATION_CONFLICT" and payload["changes_applied"] is False
    assert [(c["distributor_id"], c["sku_id"], c["previous_snapshot_units"], c["proposed_snapshot_units"],
             c["reserved_units"]) for c in payload["conflicts"]] == [("D004", "P002", 19, 12, 15)]
    assert dump(scratch_db) == before
    assert sha256_file(WORKBOOK) == original_hash
