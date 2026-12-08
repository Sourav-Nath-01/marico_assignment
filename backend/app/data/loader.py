"""Load Marico_Synthetic_Data.xlsx into SQLite.

Properties
----------
* **Read-only source** - the workbook is opened read-only and its SHA-256 is
  compared before and after reading; it is never written.
* **Strict parsing** - sheet names and headers must match exactly; values are
  type-checked (no silent coercion of text to numbers or guessing of units).
* **Transactional** - the whole load runs in one ``BEGIN IMMEDIATE`` transaction
  and ends with ``PRAGMA foreign_key_check``; any error rolls everything back.
* **Idempotent** - rows are upserted by primary key, rows that disappeared from
  the source are deleted, and unchanged rows are not rewritten. Re-running on
  the same workbook reports 0 inserted / 0 updated / 0 deleted. (Upsert rather
  than delete-and-reload keeps rows that the order tables reference.)
* **Reference tables only** - the loader never writes the order tables of
  schema_orders.sql or the call records of schema_calls.sql (do-not-call
  suppressions, callbacks, complaints, escalations), so a reload cannot erase
  them. A reload that would delete a product, retailer or
  inventory row still referenced by an order fails its foreign-key check and is
  rolled back, so orders are never lost or orphaned.
* **Confirmed reservations are protected (fail closed)** - inside the load
  transaction, before any row is written, the units reserved by confirmed orders
  are summed per distributor-SKU (a read of ``inventory_reservations``). If the
  new snapshot would give any reserved distributor-SKU fewer units than are
  reserved, or would remove its row, the whole load is rejected with an
  ``InventoryReconciliationError`` listing every conflict; the previous snapshot,
  all orders and all reservations stay exactly as they were. Nothing is
  cancelled or released automatically. Triggers enforce the same rule for any
  other writer (schema v4).

Usage: ``python -m app.data.loader``. An older database (v2, v3 or v4) is upgraded in
place by ``python -m app.data.migrate`` (non-destructive). ``python -m
app.data.loader --rebuild`` (backup, rebuild, verify, replace) is only for
databases without order data, e.g. the Phase 1 v1 schema.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import tempfile
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time, timezone
from enum import Enum
from pathlib import Path
from typing import Any

import openpyxl
from pydantic import BaseModel, ValidationError

from app.config import get_settings
from app.data.repository import connect, get_metadata, transaction
from app.domain.models import (
    CallScenario,
    InventoryRecord,
    Product,
    PurchaseHistoryRecord,
    Retailer,
    RetailerPreferences,
    parse_pack_size,
)

# v2: stock bands, 24-hour windows; v3: order tables; v4: inventory refresh guard; v5: AI agent call records
SCHEMA_VERSION = 5
SCHEMA_PATH = Path(__file__).with_name("schema.sql")                 # reference data (unchanged since v2)
ORDERS_SCHEMA_PATH = Path(__file__).with_name("schema_orders.sql")   # order management (v3, v4)
CALLS_SCHEMA_PATH = Path(__file__).with_name("schema_calls.sql")     # AI agent call records (v5)
SCHEMA_PATHS = (SCHEMA_PATH, ORDERS_SCHEMA_PATH, CALLS_SCHEMA_PATH)
SCHEMA_FILES_LABEL = " + ".join(path.name for path in SCHEMA_PATHS)

# Exact headers expected in each data sheet, in order.
SOURCE_SHEETS: dict[str, tuple[str, ...]] = {
    "Retailer_Master": (
        "Retailer_ID", "Retailer_Name", "City", "State", "Preferred_Language", "Outlet_Type",
        "Retailer_Segment", "Distributor_ID", "Synthetic_Contact_ID", "Estimated_Monthly_Sales_INR",
    ),
    "Product_Master": (
        "SKU_ID", "Brand", "Product_Name", "Pack_Size", "Category", "MRP_INR",
        "Distributor_Billing_Price_INR", "Selling_Unit", "MOQ_Units",
    ),
    "Purchase_History": (
        "Transaction_ID", "Retailer_ID", "SKU_ID", "Order_Date", "Last_Order_Quantity_Units",
        "Previous_Order_Quantity_Units", "Average_Monthly_Quantity_Units", "Days_Since_Last_Order",
    ),
    "Distributor_Inventory": (
        "Distributor_ID", "SKU_ID", "Available_Stock_Units", "Stock_Status", "Last_Updated",
    ),
    "Retailer_Preferences": (
        "Retailer_ID", "Preferred_Calling_Window", "Preferred_Language", "Preferred_Brands",
        "Purchase_Frequency_Days", "Typical_Order_Value_INR", "Cross_Sell_Opportunity",
        "Do_Not_Call_Flag",
    ),
    "Call_Scenarios": (
        "Scenario_ID", "Scenario_Name", "Retailer_Statement_or_Setup", "Expected_Agent_Behaviour",
        "Pass_Criteria",
    ),
}
README_SHEET = "README"

# Source column -> database column(s), per table. Documentation of the parse
# functions below (kept in sync by tests/test_database.py).
COLUMN_MAPPING: dict[str, tuple[str, tuple[tuple[str, tuple[str, ...]], ...]]] = {
    "retailers": ("Retailer_Master", (
        ("Retailer_ID", ("retailer_id",)), ("Retailer_Name", ("retailer_name",)), ("City", ("city",)),
        ("State", ("state",)), ("Preferred_Language", ("preferred_language",)),
        ("Outlet_Type", ("outlet_type",)), ("Retailer_Segment", ("retailer_segment",)),
        ("Distributor_ID", ("distributor_id",)), ("Synthetic_Contact_ID", ("synthetic_contact_id",)),
        ("Estimated_Monthly_Sales_INR", ("estimated_monthly_sales_inr",)),
    )),
    "products": ("Product_Master", (
        ("SKU_ID", ("sku_id",)), ("Brand", ("brand",)), ("Product_Name", ("product_name",)),
        ("Pack_Size", ("pack_size", "pack_quantity", "pack_unit")), ("Category", ("category",)),
        ("MRP_INR", ("mrp_inr",)), ("Distributor_Billing_Price_INR", ("distributor_billing_price_inr",)),
        ("Selling_Unit", ("selling_unit",)), ("MOQ_Units", ("moq_units",)),
    )),
    "purchase_history": ("Purchase_History", (
        ("Transaction_ID", ("history_record_id",)), ("Retailer_ID", ("retailer_id",)),
        ("SKU_ID", ("sku_id",)), ("Order_Date", ("last_order_date",)),
        ("Last_Order_Quantity_Units", ("last_order_quantity_units",)),
        ("Previous_Order_Quantity_Units", ("previous_order_quantity_units",)),
        ("Average_Monthly_Quantity_Units", ("average_monthly_quantity_units",)),
        ("Days_Since_Last_Order", ("days_since_last_order_at_snapshot",)),
    )),
    "distributor_inventory": ("Distributor_Inventory", (
        ("Distributor_ID", ("distributor_id",)), ("SKU_ID", ("sku_id",)),
        ("Available_Stock_Units", ("snapshot_available_units",)), ("Stock_Status", ("stock_status",)),
        ("Last_Updated", ("snapshot_date",)),
    )),
    "retailer_preferences": ("Retailer_Preferences", (
        ("Retailer_ID", ("retailer_id",)),
        ("Preferred_Calling_Window", ("calling_window_start", "calling_window_end")),
        ("Preferred_Language", ("preferred_language",)), ("Preferred_Brands", ("preferred_brands",)),
        ("Purchase_Frequency_Days", ("purchase_frequency_days",)),
        ("Typical_Order_Value_INR", ("typical_order_value_inr",)),
        ("Cross_Sell_Opportunity", ("cross_sell_tag",)), ("Do_Not_Call_Flag", ("do_not_call",)),
    )),
    "call_scenarios": ("Call_Scenarios", (
        ("Scenario_ID", ("scenario_id",)), ("Scenario_Name", ("scenario_name",)),
        ("Retailer_Statement_or_Setup", ("retailer_statement_or_setup",)),
        ("Expected_Agent_Behaviour", ("expected_agent_behaviour",)), ("Pass_Criteria", ("pass_criteria",)),
    )),
}


class WorkbookFormatError(ValueError):
    """The workbook does not have the expected structure or values."""


# --------------------------------------------------------------------------
# Reading the workbook
# --------------------------------------------------------------------------


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _trim_trailing_none(values: Sequence[Any]) -> tuple[Any, ...]:
    values = list(values)
    while values and values[-1] is None:
        values.pop()
    return tuple(values)


def read_workbook(path: Path) -> dict[str, list[dict[str, Any]]]:
    """Return raw cell values of every data sheet as ``{sheet: [ {header: value} ]}``.

    Each row dict also carries ``"__row__"`` (the Excel row number) for error messages.
    """
    workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        missing = [name for name in SOURCE_SHEETS if name not in workbook.sheetnames]
        if missing:
            raise WorkbookFormatError(f"missing sheets: {missing}")
        result: dict[str, list[dict[str, Any]]] = {}
        for sheet_name, expected in SOURCE_SHEETS.items():
            rows = workbook[sheet_name].iter_rows(values_only=True)
            header = _trim_trailing_none(next(rows, ()))
            if header != expected:
                raise WorkbookFormatError(
                    f"{sheet_name}: header {header} does not match expected {expected}"
                )
            records = []
            for row_number, row in enumerate(rows, start=2):
                values = _trim_trailing_none(row)
                if not values:
                    continue  # fully blank row
                if len(values) > len(expected):
                    raise WorkbookFormatError(f"{sheet_name} row {row_number}: data beyond the header columns")
                values = values + (None,) * (len(expected) - len(values))
                record = dict(zip(expected, values))
                record["__row__"] = row_number
                records.append(record)
            result[sheet_name] = records
        return result
    finally:
        workbook.close()


def read_readme(path: Path) -> dict[str, str]:
    """README sheet as ``{label: text}`` (used by the audit to compare claims with data)."""
    workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        if README_SHEET not in workbook.sheetnames:
            return {}
        readme: dict[str, str] = {}
        for row in workbook[README_SHEET].iter_rows(values_only=True):
            label, *rest = list(row) + [None]
            if label is not None:
                readme[str(label)] = "" if rest[0] is None else str(rest[0])
        return readme
    finally:
        workbook.close()


# --------------------------------------------------------------------------
# Strict value conversion
# --------------------------------------------------------------------------


def _int(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError(f"expected a whole number, got {value!r}")
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    raise ValueError(f"expected a whole number, got {value!r}")


def _text(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError(f"expected text, got {value!r}")
    return value


def _date(value: Any) -> date:
    if isinstance(value, datetime):
        if value.time() != time(0, 0):
            raise ValueError(f"expected a date without time, got {value!r}")
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return date.fromisoformat(value)
    raise ValueError(f"expected an ISO date (YYYY-MM-DD), got {value!r}")


def _yes_no(value: Any) -> bool:
    if value == "Yes":
        return True
    if value == "No":
        return False
    raise ValueError(f"expected 'Yes' or 'No', got {value!r}")


def _calling_window(value: Any) -> tuple[time, time]:
    match = re.fullmatch(r"(\d{2}):(\d{2})-(\d{2}):(\d{2})", _text(value))
    if not match:
        raise ValueError(f"expected a calling window like '15:00-17:00', got {value!r}")
    h1, m1, h2, m2 = (int(x) for x in match.groups())
    return time(h1, m1), time(h2, m2)


def _brands(value: Any) -> tuple[str, ...]:
    brands = tuple(part.strip() for part in _text(value).split(","))
    if not brands or any(not b for b in brands):
        raise ValueError(f"expected a comma-separated brand list, got {value!r}")
    return brands


# --------------------------------------------------------------------------
# Parsing raw rows into domain models
# --------------------------------------------------------------------------


def _retailer(r: dict[str, Any]) -> Retailer:
    return Retailer(
        retailer_id=_text(r["Retailer_ID"]),
        retailer_name=_text(r["Retailer_Name"]),
        city=_text(r["City"]),
        state=_text(r["State"]),
        preferred_language=_text(r["Preferred_Language"]),
        outlet_type=_text(r["Outlet_Type"]),
        retailer_segment=_text(r["Retailer_Segment"]),
        distributor_id=_text(r["Distributor_ID"]),
        synthetic_contact_id=_text(r["Synthetic_Contact_ID"]),
        estimated_monthly_sales_inr=_int(r["Estimated_Monthly_Sales_INR"]),
    )


def _product(r: dict[str, Any]) -> Product:
    pack_quantity, pack_unit = parse_pack_size(_text(r["Pack_Size"]))
    return Product(
        sku_id=_text(r["SKU_ID"]),
        brand=_text(r["Brand"]),
        product_name=_text(r["Product_Name"]),
        pack_size=_text(r["Pack_Size"]),
        pack_quantity=pack_quantity,
        pack_unit=pack_unit,
        category=_text(r["Category"]),
        mrp_inr=_int(r["MRP_INR"]),
        distributor_billing_price_inr=_int(r["Distributor_Billing_Price_INR"]),
        selling_unit=_text(r["Selling_Unit"]),
        moq_units=_int(r["MOQ_Units"]),
    )


def _purchase(r: dict[str, Any]) -> PurchaseHistoryRecord:
    return PurchaseHistoryRecord(
        history_record_id=_text(r["Transaction_ID"]),
        retailer_id=_text(r["Retailer_ID"]),
        sku_id=_text(r["SKU_ID"]),
        last_order_date=_date(r["Order_Date"]),
        last_order_quantity_units=_int(r["Last_Order_Quantity_Units"]),
        previous_order_quantity_units=_int(r["Previous_Order_Quantity_Units"]),
        average_monthly_quantity_units=_int(r["Average_Monthly_Quantity_Units"]),
        days_since_last_order_at_snapshot=_int(r["Days_Since_Last_Order"]),
    )


def _inventory(r: dict[str, Any]) -> InventoryRecord:
    return InventoryRecord(
        distributor_id=_text(r["Distributor_ID"]),
        sku_id=_text(r["SKU_ID"]),
        snapshot_available_units=_int(r["Available_Stock_Units"]),
        stock_status=_text(r["Stock_Status"]),
        snapshot_date=_date(r["Last_Updated"]),
    )


def _preferences(r: dict[str, Any]) -> RetailerPreferences:
    start, end = _calling_window(r["Preferred_Calling_Window"])
    return RetailerPreferences(
        retailer_id=_text(r["Retailer_ID"]),
        calling_window_start=start,
        calling_window_end=end,
        preferred_language=_text(r["Preferred_Language"]),
        preferred_brands=_brands(r["Preferred_Brands"]),
        purchase_frequency_days=_int(r["Purchase_Frequency_Days"]),
        typical_order_value_inr=_int(r["Typical_Order_Value_INR"]),
        cross_sell_tag=_text(r["Cross_Sell_Opportunity"]),
        do_not_call=_yes_no(r["Do_Not_Call_Flag"]),
    )


def _scenario(r: dict[str, Any]) -> CallScenario:
    return CallScenario(
        scenario_id=_text(r["Scenario_ID"]),
        scenario_name=_text(r["Scenario_Name"]),
        retailer_statement_or_setup=_text(r["Retailer_Statement_or_Setup"]),
        expected_agent_behaviour=_text(r["Expected_Agent_Behaviour"]),
        pass_criteria=_text(r["Pass_Criteria"]),
    )


@dataclass(frozen=True)
class Dataset:
    retailers: tuple[Retailer, ...]
    products: tuple[Product, ...]
    purchase_history: tuple[PurchaseHistoryRecord, ...]
    inventory: tuple[InventoryRecord, ...]
    preferences: tuple[RetailerPreferences, ...]
    call_scenarios: tuple[CallScenario, ...]

    @property
    def distributor_ids(self) -> tuple[str, ...]:
        ids = {r.distributor_id for r in self.retailers} | {i.distributor_id for i in self.inventory}
        return tuple(sorted(ids))


def _parse_sheet(sheet: str, rows: Iterable[dict[str, Any]], parse: Callable[[dict[str, Any]], BaseModel]):
    parsed = []
    for row in rows:
        try:
            parsed.append(parse(row))
        except (ValueError, TypeError, ValidationError) as exc:
            raise WorkbookFormatError(f"{sheet} row {row['__row__']}: {exc}") from exc
    return tuple(parsed)


def parse_workbook(raw: dict[str, list[dict[str, Any]]]) -> Dataset:
    return Dataset(
        retailers=_parse_sheet("Retailer_Master", raw["Retailer_Master"], _retailer),
        products=_parse_sheet("Product_Master", raw["Product_Master"], _product),
        purchase_history=_parse_sheet("Purchase_History", raw["Purchase_History"], _purchase),
        inventory=_parse_sheet("Distributor_Inventory", raw["Distributor_Inventory"], _inventory),
        preferences=_parse_sheet("Retailer_Preferences", raw["Retailer_Preferences"], _preferences),
        call_scenarios=_parse_sheet("Call_Scenarios", raw["Call_Scenarios"], _scenario),
    )


# --------------------------------------------------------------------------
# Writing to SQLite
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class TableSpec:
    name: str
    columns: tuple[str, ...]
    key: tuple[str, ...]


# Parents before children (insert order); deletes run in reverse.
TABLES: tuple[TableSpec, ...] = (
    TableSpec("distributors", ("distributor_id",), ("distributor_id",)),
    TableSpec("products", tuple(Product.model_fields), ("sku_id",)),
    TableSpec("retailers", tuple(Retailer.model_fields), ("retailer_id",)),
    TableSpec("retailer_preferences", tuple(RetailerPreferences.model_fields), ("retailer_id",)),
    TableSpec("purchase_history", tuple(PurchaseHistoryRecord.model_fields), ("history_record_id",)),
    TableSpec("distributor_inventory", tuple(InventoryRecord.model_fields), ("distributor_id", "sku_id")),
    TableSpec("call_scenarios", tuple(CallScenario.model_fields), ("scenario_id",)),
)


def _sql_value(value: Any) -> Any:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, time):
        return value.strftime("%H:%M")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, tuple):
        return json.dumps(list(value))
    return value


def rows_for_dataset(dataset: Dataset) -> dict[str, list[tuple[Any, ...]]]:
    models: dict[str, Sequence[BaseModel]] = {
        "products": dataset.products,
        "retailers": dataset.retailers,
        "retailer_preferences": dataset.preferences,
        "purchase_history": dataset.purchase_history,
        "distributor_inventory": dataset.inventory,
        "call_scenarios": dataset.call_scenarios,
    }
    rows: dict[str, list[tuple[Any, ...]]] = {"distributors": [(d,) for d in dataset.distributor_ids]}
    for spec in TABLES[1:]:
        rows[spec.name] = [tuple(_sql_value(getattr(m, c)) for c in spec.columns) for m in models[spec.name]]
    return rows


@dataclass
class TableChanges:
    inserted: int = 0
    updated: int = 0
    deleted: int = 0
    unchanged: int = 0
    total: int = 0


@dataclass
class LoadSummary:
    source_file: str
    source_sha256: str
    tables: dict[str, TableChanges] = field(default_factory=dict)

    @property
    def changed(self) -> bool:
        return any(t.inserted or t.updated or t.deleted for t in self.tables.values())


class SchemaUpgradeRequired(RuntimeError):
    """The database uses an older or different schema; migrate it (v2, v3, v4) or rebuild it (v1)."""


# Operational tables (schema_orders.sql). Never written by the loader; never
# recreated from the workbook, so a rebuild refuses to run while any holds a row.
ORDER_TABLES: tuple[str, ...] = (
    "orders", "order_lines", "confirmation_challenges", "inventory_reservations",
    "confirmation_idempotency", "oms_outbox", "order_events",
)
# Tables a database of this project may contain (indexes and triggers belong to them).
# Call records of the AI agent (schema_calls.sql, v5). Operational too: never written
# by the loader, never recreated from the workbook.
CALL_TABLES: tuple[str, ...] = (
    "call_sessions", "contact_suppressions", "complaints", "escalations", "callback_requests", "market_insights",
)
OPERATIONAL_TABLES: tuple[str, ...] = ORDER_TABLES + CALL_TABLES
KNOWN_TABLES = frozenset({"dataset_metadata", *(spec.name for spec in TABLES), *OPERATIONAL_TABLES})
# Versions the controlled rebuild may replace: 1 = Phase 1 as first delivered,
# 2 = Phase 1/2 reference data; 3, 4 and 5 only while every operational table is empty.
REBUILDABLE_VERSIONS = frozenset({1, 2, 3, 4, SCHEMA_VERSION})
MIGRATABLE_VERSIONS = frozenset({2, 3, 4})  # upgraded in place by app.data.migrate
REBUILD_HINT = "run: python -m app.data.loader --rebuild (it backs up the database first)"
MIGRATE_HINT = "run: python -m app.data.migrate (in-place and non-destructive; it backs up the database first)"


def schema_script() -> str:
    """The complete current schema: reference tables, then order tables, then call records."""
    return "\n".join(path.read_text(encoding="utf-8") for path in SCHEMA_PATHS)


def schema_signature(conn: sqlite3.Connection) -> list[tuple[str, str, str]]:
    """All schema objects as (type, name, SQL), excluding SQLite internals."""
    rows = conn.execute(
        "SELECT type, name, sql FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*' ORDER BY type, name"
    ).fetchall()
    return [tuple(r) for r in rows]


def expected_schema_signature() -> list[tuple[str, str, str]]:
    reference = sqlite3.connect(":memory:")
    try:
        reference.executescript(schema_script())
        return schema_signature(reference)
    finally:
        reference.close()


def schema_matches(conn: sqlite3.Connection) -> bool:
    """True if the database is at SCHEMA_VERSION and its objects are exactly those of the schema files."""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    return version == SCHEMA_VERSION and schema_signature(conn) == expected_schema_signature()


def operational_schema_problem(conn: sqlite3.Connection) -> str | None:
    """Why application code must not run on this connection, or None if it may.

    It may when the database is exactly the current schema - every table, index
    and integrity trigger - and foreign keys are enforced. Used to fail closed at
    startup (the conversational agent refuses to start otherwise).
    """
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if not schema_matches(conn):
        return (f"the database schema (user_version {version}) is not exactly schema v{SCHEMA_VERSION}: a table, "
                f"index or integrity trigger is missing or different")
    if conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        return "foreign keys are not enforced on this connection"
    return None


def initialise_schema(conn: sqlite3.Connection) -> None:
    """Create the schema in a new database, or confirm an existing one is exactly current.

    ``CREATE TABLE IF NOT EXISTS`` never changes an existing table, so it is not
    relied on for upgrades: an older or drifted schema is refused. A v2, v3 or v4
    database must go through ``app.data.migrate`` (in place, keeps every row); a
    v1 database through :func:`rebuild_database`.
    """
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version == 0:
        if schema_signature(conn):
            raise RuntimeError("database contains objects but has no schema version; refusing to modify it")
        script = schema_script()
        try:
            conn.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {SCHEMA_VERSION};\nCOMMIT;")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    elif version == SCHEMA_VERSION:
        if schema_signature(conn) != expected_schema_signature():
            raise SchemaUpgradeRequired(
                f"database schema (version {version}) differs from {SCHEMA_FILES_LABEL}; "
                "inspect it manually - it is never rebuilt or altered automatically"
            )
    elif version in MIGRATABLE_VERSIONS:
        raise SchemaUpgradeRequired(
            f"database schema version {version} is older than {SCHEMA_VERSION}; {MIGRATE_HINT}"
        )
    elif version in REBUILDABLE_VERSIONS:
        raise SchemaUpgradeRequired(
            f"database schema version {version} is older than {SCHEMA_VERSION}; {REBUILD_HINT}"
        )
    else:
        raise RuntimeError(f"database schema version {version} is not supported (expected {SCHEMA_VERSION})")


@dataclass(frozen=True)
class ReservationConflict:
    """A distributor-SKU whose proposed snapshot would not cover its confirmed reservations."""

    distributor_id: str
    sku_id: str
    previous_snapshot_units: int
    previous_snapshot_date: str
    proposed_snapshot_units: int | None   # None: the new snapshot has no row for it
    proposed_snapshot_date: str | None
    reserved_units: int

    @property
    def shortfall_units(self) -> int:
        return self.reserved_units - (self.proposed_snapshot_units or 0)

    def as_dict(self) -> dict[str, Any]:
        return {
            "distributor_id": self.distributor_id, "sku_id": self.sku_id,
            "previous_snapshot_units": self.previous_snapshot_units,
            "previous_snapshot_date": self.previous_snapshot_date,
            "proposed_snapshot_units": self.proposed_snapshot_units,
            "proposed_snapshot_date": self.proposed_snapshot_date,
            "reserved_units": self.reserved_units, "shortfall_units": self.shortfall_units,
        }


class InventoryReconciliationError(RuntimeError):
    """The new inventory snapshot conflicts with confirmed reservations; the whole load was rolled back."""

    code = "INVENTORY_RECONCILIATION_CONFLICT"

    def __init__(self, conflicts: Iterable[ReservationConflict]) -> None:
        self.conflicts = tuple(conflicts)
        listed = "; ".join(
            f"{c.distributor_id}/{c.sku_id}: {c.reserved_units} units reserved, snapshot "
            f"{c.previous_snapshot_units} -> "
            f"{'row removed' if c.proposed_snapshot_units is None else c.proposed_snapshot_units}"
            for c in self.conflicts
        )
        super().__init__(
            f"inventory update rejected: {len(self.conflicts)} distributor-SKU(s) would hold fewer units than "
            f"confirmed orders have reserved ({listed}). Nothing was changed; no order was cancelled and no "
            f"reservation was released."
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "error": self.code,
            "policy": "fail_closed",
            "changes_applied": False,
            "orders_cancelled": 0,
            "reservations_released": 0,
            "conflicts": [c.as_dict() for c in self.conflicts],
            "resolution": "Correct the inventory source, or resolve the affected confirmed orders through an "
                          "authorised review workflow, then load again.",
        }


def reserved_units_by_stock(conn: sqlite3.Connection) -> dict[tuple[str, str], int]:
    """Units reserved by confirmed orders, per (distributor_id, sku_id). Empty before schema v3."""
    has_table = conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'inventory_reservations'").fetchone()
    if not has_table:
        return {}
    rows = conn.execute(
        "SELECT distributor_id, sku_id, SUM(quantity_units) FROM inventory_reservations "
        "GROUP BY distributor_id, sku_id").fetchall()
    return {(r[0], r[1]): r[2] for r in rows}


def reservation_conflicts(
    current_rows: dict[tuple, tuple], proposed_rows: Iterable[tuple], reserved: dict[tuple[str, str], int]
) -> list[ReservationConflict]:
    """Reserved distributor-SKUs whose proposed snapshot row is missing or below the reserved units.

    ``current_rows`` / ``proposed_rows`` are ``distributor_inventory`` rows in
    ``TableSpec`` column order (``current_rows`` keyed by (distributor_id, sku_id)).
    """
    spec = next(spec for spec in TABLES if spec.name == "distributor_inventory")
    key_at = [spec.columns.index(k) for k in spec.key]  # (distributor_id, sku_id)
    units, day = spec.columns.index("snapshot_available_units"), spec.columns.index("snapshot_date")
    proposed = {tuple(row[i] for i in key_at): row for row in proposed_rows}
    conflicts = []
    for key, reserved_units in sorted(reserved.items()):
        current, new = current_rows.get(key), proposed.get(key)
        if new is not None and new[units] >= reserved_units:
            continue
        conflicts.append(ReservationConflict(
            distributor_id=key[0], sku_id=key[1],
            previous_snapshot_units=current[units] if current else 0,
            previous_snapshot_date=current[day] if current else "",
            proposed_snapshot_units=None if new is None else new[units],
            proposed_snapshot_date=None if new is None else new[day],
            reserved_units=reserved_units,
        ))
    return conflicts


def load_dataset(
    conn: sqlite3.Connection, dataset: Dataset, *, source_file: str, source_sha256: str
) -> LoadSummary:
    """Synchronise the reference tables with ``dataset`` in a single transaction."""
    summary = LoadSummary(source_file=source_file, source_sha256=source_sha256)
    new_rows = rows_for_dataset(dataset)

    for spec in TABLES:  # duplicate keys in the source must never collapse silently
        keys = [tuple(row[spec.columns.index(k)] for k in spec.key) for row in new_rows[spec.name]]
        if len(keys) != len(set(keys)):
            duplicates = sorted({k for k in keys if keys.count(k) > 1})
            raise WorkbookFormatError(f"{spec.name}: duplicate keys {duplicates[:5]}")

    with transaction(conn):
        # Check foreign keys at COMMIT rather than per statement, so a legitimate
        # re-mapping (e.g. a retailer moving to a new distributor while the old
        # one disappears) can be applied in any statement order. The explicit
        # foreign_key_check below still rejects any violation before COMMIT.
        conn.execute("PRAGMA defer_foreign_keys = ON")
        existing: dict[str, dict[tuple, tuple]] = {}
        for spec in TABLES:
            cursor = conn.execute(f"SELECT {', '.join(spec.columns)} FROM {spec.name}")
            existing[spec.name] = {
                tuple(row[spec.columns.index(k)] for k in spec.key): tuple(row) for row in cursor
            }

        # Fail closed before writing anything: confirmed reservations must stay covered.
        conflicts = reservation_conflicts(existing["distributor_inventory"], new_rows["distributor_inventory"],
                                          reserved_units_by_stock(conn))
        if conflicts:
            raise InventoryReconciliationError(conflicts)

        # Delete stale rows first (children-first) so they cannot collide with
        # UNIQUE constraints of the rows that replace them.
        for spec in reversed(TABLES):
            new_keys = {tuple(row[spec.columns.index(k)] for k in spec.key) for row in new_rows[spec.name]}
            stale = [key for key in existing[spec.name] if key not in new_keys]
            where = " AND ".join(f"{k} = ?" for k in spec.key)
            conn.executemany(f"DELETE FROM {spec.name} WHERE {where}", stale)
            summary.tables[spec.name] = TableChanges(deleted=len(stale))

        # Upsert new/changed rows parents-first.
        for spec in TABLES:
            changes = summary.tables[spec.name]
            to_write = []
            for row in new_rows[spec.name]:
                key = tuple(row[spec.columns.index(k)] for k in spec.key)
                old = existing[spec.name].get(key)
                if old is None:
                    changes.inserted += 1
                    to_write.append(row)
                elif old != row:
                    changes.updated += 1
                    to_write.append(row)
                else:
                    changes.unchanged += 1
            non_key = [c for c in spec.columns if c not in spec.key]
            conflict = (
                "DO UPDATE SET " + ", ".join(f"{c} = excluded.{c}" for c in non_key) if non_key else "DO NOTHING"
            )
            conn.executemany(
                f"INSERT INTO {spec.name} ({', '.join(spec.columns)}) "
                f"VALUES ({', '.join('?' for _ in spec.columns)}) "
                f"ON CONFLICT ({', '.join(spec.key)}) {conflict}",
                to_write,
            )
            changes.total = len(new_rows[spec.name])

        violations = conn.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise sqlite3.IntegrityError(f"foreign key violations after load: {[tuple(v) for v in violations[:5]]}")

        metadata = {
            "schema_version": str(SCHEMA_VERSION),
            "source_workbook_file": source_file,
            "source_workbook_sha256": source_sha256,
            "row_counts": json.dumps({name: len(rows) for name, rows in new_rows.items()}, sort_keys=True),
        }
        current = {r[0]: r[1] for r in conn.execute("SELECT key, value FROM dataset_metadata")}
        if any(current.get(k) != v for k, v in metadata.items()) or summary.changed:
            metadata["loaded_at_utc"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            conn.executemany(
                "INSERT INTO dataset_metadata (key, value) VALUES (?, ?) "
                "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                sorted(metadata.items()),
            )
    return summary


def load_workbook_into_database(workbook_path: Path, database_path: Path) -> LoadSummary:
    """Read, parse and load the workbook. The workbook itself is never modified."""
    workbook_path = Path(workbook_path)
    sha_before = sha256_file(workbook_path)
    dataset = parse_workbook(read_workbook(workbook_path))
    if sha256_file(workbook_path) != sha_before:
        raise RuntimeError("source workbook changed while it was being read; aborting load")

    database_path = Path(database_path)
    database_path.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(database_path)
    try:
        initialise_schema(conn)
        return load_dataset(conn, dataset, source_file=workbook_path.name, source_sha256=sha_before)
    finally:
        conn.close()


# --------------------------------------------------------------------------
# Controlled rebuild (schema upgrades of the generated reference database)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class RebuildResult:
    database_path: Path
    backup_path: Path
    previous_version: int
    previous_row_counts: dict[str, int]
    summary: LoadSummary


def _table_counts(conn: sqlite3.Connection) -> dict[str, int]:
    names = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_schema WHERE type = 'table' AND name NOT GLOB 'sqlite_*' ORDER BY name")]
    return {name: conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0] for name in names}


def rebuild_database(workbook_path: Path, database_path: Path) -> RebuildResult:
    """Rebuild the generated reference database from the workbook, safely.

    A rebuild recreates the reference tables from the workbook; order data
    cannot be recreated, nor can call records (do-not-call suppressions,
    callbacks, complaints, escalations), so a database whose operational tables
    hold any row is refused. Upgrade a v2, v3 or v4 database with
    ``app.data.migrate`` instead.

    1. Refuse unless the database holds only known tables (no other tables, no
       views, no triggers other than those of the current schema), has a known
       schema version, has no order data and passes ``integrity_check``.
       Nothing unknown is ever deleted.
    2. Back it up with SQLite's backup API to ``<dir>/backups/`` and verify the
       copy (integrity, version, per-table row counts).
    3. Build a fresh database from the workbook in a temporary file and verify
       it (exact schema, foreign keys, row counts, source SHA-256).
    4. Atomically replace the original. Until this step it is untouched.
    """
    workbook_path, database_path = Path(workbook_path), Path(database_path)
    if not database_path.is_file():
        raise FileNotFoundError(f"{database_path} does not exist; run the normal load instead")
    for suffix in ("-wal", "-shm", "-journal"):
        if database_path.with_name(database_path.name + suffix).exists():
            raise RuntimeError(f"{database_path.name}{suffix} exists; close other connections before rebuilding")

    old = sqlite3.connect(database_path)
    try:
        version = old.execute("PRAGMA user_version").fetchone()[0]
        if version not in REBUILDABLE_VERSIONS:
            raise RuntimeError(f"refusing to rebuild: schema version {version} is not a known version")
        known_triggers = {name for kind, name, _ in expected_schema_signature() if kind == "trigger"}
        objects = old.execute("SELECT type, name FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*'").fetchall()
        unknown = sorted(f"{kind} {name}" for kind, name in objects
                         if (kind == "table" and name not in KNOWN_TABLES) or kind == "view"
                         or (kind == "trigger" and name not in known_triggers))
        if unknown:
            raise RuntimeError(f"refusing to rebuild: objects that are not part of this project's schema: {unknown}")
        if old.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("refusing to rebuild: integrity_check failed; inspect the database manually")
        previous_counts = _table_counts(old)
        order_rows = {name: previous_counts[name] for name in OPERATIONAL_TABLES if previous_counts.get(name)}
        if order_rows:
            which = "order tables" if order_rows.keys() & set(ORDER_TABLES) else "call record tables"
            raise RuntimeError(
                f"refusing to rebuild: {which} hold rows {order_rows}; a rebuild would discard orders, "
                "reservations, confirmations and call records (do-not-call suppressions, callbacks, complaints, "
                "escalations). Operational data is never deleted automatically."
            )

        backup_dir = database_path.parent / "backups"
        backup_dir.mkdir(exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        backup_path = backup_dir / f"{database_path.stem}.v{version}.{stamp}{database_path.suffix}"
        if backup_path.exists():
            raise FileExistsError(backup_path)
        target = sqlite3.connect(backup_path)
        try:
            old.backup(target)
        finally:
            target.close()
    finally:
        old.close()

    backup = sqlite3.connect(backup_path)
    try:
        backup_ok = (
            backup.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            and backup.execute("PRAGMA user_version").fetchone()[0] == version
            and _table_counts(backup) == previous_counts
        )
    finally:
        backup.close()
    if not backup_ok:
        raise RuntimeError(f"backup verification failed ({backup_path}); original database left unchanged")

    fd, temp_name = tempfile.mkstemp(prefix=f"{database_path.name}.", suffix=".rebuild", dir=database_path.parent)
    os.close(fd)
    temp_path = Path(temp_name)
    try:
        summary = load_workbook_into_database(workbook_path, temp_path)
        conn = connect(temp_path)
        try:
            problems = []
            if not schema_matches(conn):
                problems.append("schema does not match schema.sql")
            if conn.execute("PRAGMA foreign_key_check").fetchall():
                problems.append("foreign key violations")
            counts = _table_counts(conn)
            problems += [f"{name}: {counts.get(name)} rows, expected {t.total}"
                         for name, t in summary.tables.items() if counts.get(name) != t.total]
            if get_metadata(conn).get("source_workbook_sha256") != sha256_file(workbook_path):
                problems.append("source workbook hash mismatch")
        finally:
            conn.close()
        if problems:
            raise RuntimeError(f"rebuilt database failed verification: {problems}")
        # mkstemp creates the file 0600; keep the original database's permissions.
        os.chmod(temp_path, database_path.stat().st_mode & 0o7777)
        os.replace(temp_path, database_path)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise
    return RebuildResult(database_path, backup_path, version, previous_counts, summary)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Load Marico_Synthetic_Data.xlsx into SQLite.")
    parser.add_argument("--rebuild", action="store_true",
                        help="controlled rebuild of a database without order data (backup, verify, replace); "
                             "upgrade a v2, v3 or v4 database with python -m app.data.migrate instead")
    args = parser.parse_args(argv)
    settings = get_settings()

    if args.rebuild:
        result = rebuild_database(settings.workbook_path, settings.database_path)
        print(f"Backed up schema v{result.previous_version} database to {result.backup_path}")
        print(f"Previous row counts: {result.previous_row_counts}")
        print(f"Rebuilt {settings.database_path} at schema v{SCHEMA_VERSION} (verified)")
        summary = result.summary
    else:
        try:
            summary = load_workbook_into_database(settings.workbook_path, settings.database_path)
        except SchemaUpgradeRequired as exc:
            print(f"ERROR: {exc}")
            return 2
        except InventoryReconciliationError as exc:
            print(f"ERROR: {exc}")
            print(json.dumps(exc.as_dict(), indent=2))
            return 3
    print(f"Loaded {summary.source_file} (sha256 {summary.source_sha256[:12]}...) into {settings.database_path}")
    print(f"{'table':<24}{'total':>7}{'inserted':>10}{'updated':>9}{'deleted':>9}{'unchanged':>11}")
    for spec in TABLES:
        t = summary.tables[spec.name]
        print(f"{spec.name:<24}{t.total:>7}{t.inserted:>10}{t.updated:>9}{t.deleted:>9}{t.unchanged:>11}")
    print("No changes - database already matches the workbook." if not summary.changed else "Database updated.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
