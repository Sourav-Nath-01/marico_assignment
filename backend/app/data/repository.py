"""SQLite access: connections, transactions and read-only queries.

Every connection enforces foreign keys. Transactions are explicit
(``BEGIN IMMEDIATE`` ... ``COMMIT``/``ROLLBACK``) so a failure part-way through a
multi-statement write leaves the database unchanged.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from pathlib import Path

from app.domain.models import (
    CallScenario,
    InventoryRecord,
    Product,
    PurchaseHistoryRecord,
    Retailer,
    RetailerPreferences,
)


DEFAULT_BUSY_TIMEOUT_MS = 5000


def connect(database_path: Path | str, *, busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS) -> sqlite3.Connection:
    """Open a connection with foreign keys on and manual transaction control.

    ``busy_timeout_ms``: how long a ``BEGIN IMMEDIATE`` waits for another
    connection's write transaction before failing with "database is locked";
    concurrent order confirmations queue on it instead of failing at once.
    """
    if busy_timeout_ms < 0:
        raise ValueError("busy_timeout_ms cannot be negative")
    conn = sqlite3.connect(database_path, isolation_level=None)  # we issue BEGIN/COMMIT ourselves
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
    conn.execute("PRAGMA foreign_keys = ON")
    if conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        conn.close()
        raise RuntimeError("SQLite build does not support foreign key enforcement")
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Run a block atomically; any exception rolls back every statement in it."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")  # deferred constraint failures surface here
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


# --------------------------------------------------------------------------
# Row -> model helpers
# --------------------------------------------------------------------------


def _preferences(row: sqlite3.Row) -> RetailerPreferences:
    data = dict(row)
    data["preferred_brands"] = tuple(json.loads(data["preferred_brands"]))
    return RetailerPreferences.model_validate(data)


# --------------------------------------------------------------------------
# Queries
# --------------------------------------------------------------------------


def get_retailer(conn: sqlite3.Connection, retailer_id: str) -> Retailer | None:
    row = conn.execute("SELECT * FROM retailers WHERE retailer_id = ?", (retailer_id,)).fetchone()
    return Retailer.model_validate(dict(row)) if row else None


def list_retailers(conn: sqlite3.Connection) -> list[Retailer]:
    rows = conn.execute("SELECT * FROM retailers ORDER BY retailer_id").fetchall()
    return [Retailer.model_validate(dict(r)) for r in rows]


def get_product(conn: sqlite3.Connection, sku_id: str) -> Product | None:
    row = conn.execute("SELECT * FROM products WHERE sku_id = ?", (sku_id,)).fetchone()
    return Product.model_validate(dict(row)) if row else None


def list_products(conn: sqlite3.Connection) -> list[Product]:
    rows = conn.execute("SELECT * FROM products ORDER BY sku_id").fetchall()
    return [Product.model_validate(dict(r)) for r in rows]


def get_preferences(conn: sqlite3.Connection, retailer_id: str) -> RetailerPreferences | None:
    row = conn.execute(
        "SELECT * FROM retailer_preferences WHERE retailer_id = ?", (retailer_id,)
    ).fetchone()
    return _preferences(row) if row else None


def get_purchase_history(conn: sqlite3.Connection, retailer_id: str) -> list[PurchaseHistoryRecord]:
    rows = conn.execute(
        "SELECT * FROM purchase_history WHERE retailer_id = ? ORDER BY sku_id", (retailer_id,)
    ).fetchall()
    return [PurchaseHistoryRecord.model_validate(dict(r)) for r in rows]


def get_inventory(conn: sqlite3.Connection, distributor_id: str, sku_id: str) -> InventoryRecord | None:
    row = conn.execute(
        "SELECT * FROM distributor_inventory WHERE distributor_id = ? AND sku_id = ?",
        (distributor_id, sku_id),
    ).fetchone()
    return InventoryRecord.model_validate(dict(row)) if row else None


def list_distributor_inventory(conn: sqlite3.Connection, distributor_id: str) -> list[InventoryRecord]:
    """Every inventory snapshot row of one distributor, ordered by SKU."""
    rows = conn.execute(
        "SELECT * FROM distributor_inventory WHERE distributor_id = ? ORDER BY sku_id", (distributor_id,)
    ).fetchall()
    return [InventoryRecord.model_validate(dict(r)) for r in rows]


def get_inventory_for_retailer(
    conn: sqlite3.Connection, retailer_id: str, sku_id: str
) -> InventoryRecord | None:
    """Stock snapshot for ``sku_id`` at the retailer's *mapped* distributor.

    This is the only supported way to check stock for a retailer: the
    distributor always comes from ``retailers.distributor_id``, never from
    geography or from the caller.
    """
    row = conn.execute(
        """
        SELECT i.* FROM retailers r
        JOIN distributor_inventory i ON i.distributor_id = r.distributor_id
        WHERE r.retailer_id = ? AND i.sku_id = ?
        """,
        (retailer_id, sku_id),
    ).fetchone()
    return InventoryRecord.model_validate(dict(row)) if row else None


def list_call_scenarios(conn: sqlite3.Connection) -> list[CallScenario]:
    rows = conn.execute("SELECT * FROM call_scenarios ORDER BY scenario_id").fetchall()
    return [CallScenario.model_validate(dict(r)) for r in rows]


def latest_order_ages(conn: sqlite3.Connection, as_of: date) -> dict[str, int]:
    """LatestOrderAge per retailer on ``as_of``.

    LatestOrderAge(r) = MIN over r's supplied retailer-SKU records of
    (as_of - last_order_date) in days. At the snapshot date this equals
    MIN(days_since_last_order_at_snapshot). Purchase history is a per-SKU
    summary, not a full order ledger, so this is the latest *recorded* SKU
    purchase - not necessarily the retailer's latest overall purchase.
    This is a data accessor only;
    campaign eligibility (comparison with purchase frequency, do-not-call,
    calling window, stock) belongs to a later phase.
    """
    rows = conn.execute(
        """
        SELECT retailer_id,
               MIN(CAST(julianday(?) - julianday(last_order_date) AS INTEGER)) AS age
        FROM purchase_history
        GROUP BY retailer_id
        ORDER BY retailer_id
        """,
        (as_of.isoformat(),),
    ).fetchall()
    return {r["retailer_id"]: r["age"] for r in rows}


def get_metadata(conn: sqlite3.Connection) -> dict[str, str]:
    return {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM dataset_metadata")}
