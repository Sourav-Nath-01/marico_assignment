"""Schema, constraints, loader idempotency/transactions and source-file integrity."""

from __future__ import annotations

import dataclasses
import json
import sqlite3
from datetime import time
from pathlib import Path

import pytest

from app.config import PROJECT_ROOT
from app.data.loader import (
    CALL_TABLES,
    COLUMN_MAPPING,
    ORDER_TABLES,
    SCHEMA_VERSION,
    SOURCE_SHEETS,
    TABLES,
    SchemaUpgradeRequired,
    WorkbookFormatError,
    load_dataset,
    load_workbook_into_database,
    parse_workbook,
    read_workbook,
    rebuild_database,
    schema_matches,
    sha256_file,
)
from app.data.repository import (
    connect,
    get_metadata,
    get_preferences,
    get_product,
    get_retailer,
    transaction,
)

WORKBOOK_PATH = PROJECT_ROOT / "Marico_Synthetic_Data.xlsx"
BRIEF_PATH = PROJECT_ROOT / "Marico_Candidate_Challenge (002).docx"
# SHA-256 of the original source files, recorded before any project file was created.
EXPECTED_WORKBOOK_SHA256 = "ae0c07a92988e2ae51c3e1792f7b5ed82dc6b5b965ec9ff8fab3a63274e167b7"
EXPECTED_BRIEF_SHA256 = "63c0453a048d21ec696a30487b7714f9d8a3776954b81dcfa4b1020aa6503285"

EXPECTED_REFERENCE_TABLES = {
    "dataset_metadata", "distributors", "products", "retailers", "retailer_preferences",
    "purchase_history", "distributor_inventory", "call_scenarios",
}
# Schema v3 (schema_orders.sql): operational tables, never written by the loader.
EXPECTED_ORDER_TABLES = {
    "orders", "order_lines", "confirmation_challenges", "inventory_reservations",
    "confirmation_idempotency", "oms_outbox", "order_events",
}
# Schema v5 (schema_calls.sql): call records of the AI agent, never written by the loader.
EXPECTED_CALL_TABLES = {
    "call_sessions", "contact_suppressions", "complaints", "escalations", "callback_requests", "market_insights",
}
EXPECTED_TABLES = EXPECTED_REFERENCE_TABLES | EXPECTED_ORDER_TABLES | EXPECTED_CALL_TABLES
EXPECTED_COUNTS = {
    "retailers": 100, "products": 20, "purchase_history": 1000, "distributor_inventory": 200,
    "retailer_preferences": 100, "call_scenarios": 19, "distributors": 10,
}


# --- schema -----------------------------------------------------------------


def test_schema_creates_expected_strict_tables(conn):
    rows = conn.execute("SELECT name, sql FROM sqlite_schema WHERE type = 'table'").fetchall()
    assert {r["name"] for r in rows} == EXPECTED_TABLES
    for row in rows:
        assert row["sql"].rstrip().endswith("STRICT"), f"{row['name']} is not a STRICT table"


def test_schema_version_is_recorded(conn):
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


def test_order_tables_are_empty_after_a_load_and_unknown_to_the_loader(conn):
    assert set(ORDER_TABLES) == EXPECTED_ORDER_TABLES
    assert not EXPECTED_ORDER_TABLES & {spec.name for spec in TABLES}  # the loader never writes them
    for table in EXPECTED_ORDER_TABLES:
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0, table


def test_call_tables_are_unknown_to_the_loader(conn):
    assert set(CALL_TABLES) == EXPECTED_CALL_TABLES
    assert not EXPECTED_CALL_TABLES & {spec.name for spec in TABLES}  # the loader never writes them


def test_foreign_keys_are_enforced_and_clean(conn):
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("table, expected", sorted(EXPECTED_COUNTS.items()))
def test_row_counts(conn, table, expected):
    assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == expected


def test_column_mapping_matches_workbook_headers_and_schema(conn):
    assert set(COLUMN_MAPPING) == EXPECTED_REFERENCE_TABLES - {"dataset_metadata", "distributors"}
    for table, (sheet, mapping) in COLUMN_MAPPING.items():
        assert tuple(source for source, _ in mapping) == SOURCE_SHEETS[sheet]
        mapped = [column for _, columns in mapping for column in columns]
        actual = [r["name"] for r in conn.execute(f"PRAGMA table_info({table})")]
        assert mapped == actual, table


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE products SET distributor_billing_price_inr = -5 WHERE sku_id = 'P001'",
        "UPDATE products SET distributor_billing_price_inr = mrp_inr + 1 WHERE sku_id = 'P001'",
        "UPDATE products SET moq_units = 0 WHERE sku_id = 'P001'",
        "UPDATE products SET mrp_inr = 'abc' WHERE sku_id = 'P001'",  # STRICT typing
        "UPDATE distributor_inventory SET snapshot_available_units = 5 "
        "WHERE distributor_id = 'D001' AND sku_id = 'P012'",  # 'Out of stock' with units
        "UPDATE distributor_inventory SET stock_status = 'Out of stock' "
        "WHERE distributor_id = 'D001' AND sku_id = 'P001'",  # out of stock with 134 units
        "UPDATE distributor_inventory SET stock_status = 'Maybe' WHERE distributor_id = 'D001' AND sku_id = 'P001'",
        "UPDATE purchase_history SET last_order_date = '2026-13-01' WHERE history_record_id = 'T00001'",
        "UPDATE retailer_preferences SET do_not_call = 2 WHERE retailer_id = 'R001'",
        "UPDATE retailer_preferences SET calling_window_start = '18:00' WHERE retailer_id = 'R001'",
        "UPDATE retailers SET distributor_id = 'D999' WHERE retailer_id = 'R001'",  # foreign key
        "INSERT INTO purchase_history VALUES ('T99999', 'R001', 'P007', '2026-11-01', 1, 1, 1, 19)",  # dup pair
        "INSERT INTO distributor_inventory VALUES ('D001', 'P999', 5, 'Low stock', '2026-11-20')",  # foreign key
    ],
)
def test_constraints_reject_invalid_rows(scratch_db, statement):
    connection = connect(scratch_db)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(statement)
    finally:
        connection.close()


# --- stock-status bands (schema v2) --------------------------------------------------

_SET_STOCK = ("UPDATE distributor_inventory SET snapshot_available_units = ?, stock_status = ? "
              "WHERE distributor_id = 'D001' AND sku_id = 'P001'")


@pytest.mark.parametrize("units, status", [(0, "Out of stock"), (1, "Low stock"), (15, "Low stock"), (16, "Available")])
def test_schema_accepts_valid_stock_status(scratch_db, units, status):
    connection = connect(scratch_db)
    try:
        connection.execute(_SET_STOCK, (units, status))
        row = connection.execute("SELECT snapshot_available_units, stock_status FROM distributor_inventory "
                                 "WHERE distributor_id = 'D001' AND sku_id = 'P001'").fetchone()
        assert tuple(row) == (units, status)
    finally:
        connection.close()


@pytest.mark.parametrize(
    "units, status",
    [(0, "Low stock"), (16, "Low stock"), (15, "Available"), (1, "Available"), (0, "Available"), (5, "Out of stock")],
)
def test_schema_rejects_invalid_stock_status(scratch_db, units, status):
    connection = connect(scratch_db)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(_SET_STOCK, (units, status))
    finally:
        connection.close()


# --- calling windows (schema v2) ---------------------------------------------------------
# R001's window is 15:00-17:00; the start-before-end rule still applies.


@pytest.mark.parametrize("column, value", [("calling_window_end", "23:59"), ("calling_window_start", "00:00")])
def test_schema_accepts_valid_calling_window_times(scratch_db, column, value):
    connection = connect(scratch_db)
    try:
        connection.execute(f"UPDATE retailer_preferences SET {column} = ? WHERE retailer_id = 'R001'", (value,))
        assert connection.execute(f"SELECT {column} FROM retailer_preferences WHERE retailer_id = 'R001'").fetchone()[0] == value
    finally:
        connection.close()


@pytest.mark.parametrize(
    "column, value",
    [
        ("calling_window_end", "24:00"),    # hour out of range (start 15:00 < 24:00, so only the time rule fails)
        ("calling_window_end", "27:00"),
        ("calling_window_start", "24:00"),
        ("calling_window_start", "12:60"),  # invalid minutes
        ("calling_window_end", "16:75"),
        ("calling_window_end", "9:00"),     # not HH:MM
        ("calling_window_start", "16:00:00"),
    ],
)
def test_schema_rejects_invalid_calling_window_times(scratch_db, column, value):
    connection = connect(scratch_db)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(f"UPDATE retailer_preferences SET {column} = ? WHERE retailer_id = 'R001'", (value,))
    finally:
        connection.close()


def test_schema_keeps_start_before_end_rule(scratch_db):
    connection = connect(scratch_db)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("UPDATE retailer_preferences SET calling_window_start = '17:00' WHERE retailer_id = 'R001'")
    finally:
        connection.close()


# --- loader -------------------------------------------------------------------


def test_metadata_records_the_source_workbook(conn):
    metadata = get_metadata(conn)
    assert metadata["source_workbook_file"] == "Marico_Synthetic_Data.xlsx"
    assert metadata["source_workbook_sha256"] == sha256_file(WORKBOOK_PATH)
    assert metadata["schema_version"] == str(SCHEMA_VERSION)
    counts = json.loads(metadata["row_counts"])
    assert counts == EXPECTED_COUNTS


def test_loader_is_idempotent(tmp_path, dump):
    database = tmp_path / "idempotent.db"
    first = load_workbook_into_database(WORKBOOK_PATH, database)
    after_first = dump(database)
    second = load_workbook_into_database(WORKBOOK_PATH, database)

    assert first.changed
    assert not second.changed
    for name, changes in second.tables.items():
        assert (changes.inserted, changes.updated, changes.deleted) == (0, 0, 0), name
        assert changes.unchanged == changes.total == EXPECTED_COUNTS[name]
    assert dump(database) == after_first  # nothing rewritten, metadata included


def test_reload_restores_drifted_rows(scratch_db, loaded_db, dump):
    connection = connect(scratch_db)
    with transaction(connection):
        connection.execute("UPDATE products SET distributor_billing_price_inr = 1 WHERE sku_id = 'P001'")
        connection.execute("INSERT INTO call_scenarios VALUES ('CS99', 'Extra', 'x', 'y', 'z')")
        connection.execute("DELETE FROM purchase_history WHERE history_record_id = 'T00001'")
    connection.close()

    summary = load_workbook_into_database(WORKBOOK_PATH, scratch_db)

    assert summary.tables["products"].updated == 1
    assert summary.tables["call_scenarios"].deleted == 1
    assert summary.tables["purchase_history"].inserted == 1
    assert dump(scratch_db, include_metadata=False) == dump(loaded_db, include_metadata=False)


def test_failed_load_rolls_back_every_statement(scratch_db, dump):
    dataset = parse_workbook(read_workbook(WORKBOOK_PATH))
    # A valid change that would be written first, then an invalid row (unknown SKU).
    cheaper = dataset.products[0].model_copy(update={"distributor_billing_price_inr": 1})
    orphan = dataset.inventory[0].model_copy(update={"sku_id": "P999"})
    bad = dataclasses.replace(
        dataset, products=(cheaper,) + dataset.products[1:], inventory=dataset.inventory + (orphan,)
    )
    before = dump(scratch_db)

    connection = connect(scratch_db)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            load_dataset(connection, bad, source_file="bad.xlsx", source_sha256="0" * 64)
        assert not connection.in_transaction
    finally:
        connection.close()
    assert dump(scratch_db) == before


def test_duplicate_source_keys_are_rejected(scratch_db, dump):
    dataset = parse_workbook(read_workbook(WORKBOOK_PATH))
    duplicated = dataclasses.replace(dataset, retailers=dataset.retailers + (dataset.retailers[0],))
    before = dump(scratch_db)
    connection = connect(scratch_db)
    try:
        with pytest.raises(WorkbookFormatError, match="duplicate keys"):
            load_dataset(connection, duplicated, source_file="dup.xlsx", source_sha256="0" * 64)
    finally:
        connection.close()
    assert dump(scratch_db) == before


def test_unsupported_schema_version_is_refused(tmp_path):
    database = tmp_path / "future.db"
    raw = sqlite3.connect(database)
    raw.execute("PRAGMA user_version = 99")
    raw.close()
    with pytest.raises(RuntimeError, match="schema version 99"):
        load_workbook_into_database(WORKBOOK_PATH, database)


# --- schema upgrade: controlled rebuild ----------------------------------------------------

V1_SCHEMA = Path(__file__).parent / "fixtures" / "schema_v1.sql"
_COPY_ORDER = ("dataset_metadata", "distributors", "products", "retailers", "retailer_preferences",
               "purchase_history", "distributor_inventory", "call_scenarios")


def _make_v1_database(path: Path, source: Path) -> Path:
    """A realistic schema-v1 database (frozen v1 DDL) holding the loaded reference data."""
    raw = sqlite3.connect(path)
    raw.executescript(V1_SCHEMA.read_text(encoding="utf-8"))
    raw.execute("PRAGMA user_version = 1")
    raw.execute("ATTACH DATABASE ? AS src", (str(source),))
    for table in _COPY_ORDER:
        raw.execute(f"INSERT INTO {table} SELECT * FROM src.{table}")
    raw.execute("UPDATE dataset_metadata SET value = '1' WHERE key = 'schema_version'")
    raw.commit()
    raw.execute("DETACH DATABASE src")
    raw.close()
    return path


def test_v1_schema_differs_from_current():
    assert V1_SCHEMA.read_text(encoding="utf-8") != (PROJECT_ROOT / "backend/app/data/schema.sql").read_text(encoding="utf-8")
    # v2 added the stock/calling-window constraints, v3 the order tables, v4 the inventory refresh guard,
    # v5 the call records of the AI agent
    assert SCHEMA_VERSION == 5


def test_v1_database_is_refused_by_a_normal_load(tmp_path, loaded_db):
    database = _make_v1_database(tmp_path / "v1.db", loaded_db)
    before = sha256_file(database)
    with pytest.raises(SchemaUpgradeRequired, match="--rebuild"):
        load_workbook_into_database(WORKBOOK_PATH, database)
    assert sha256_file(database) == before  # untouched: no silent CREATE TABLE IF NOT EXISTS "upgrade"


def test_rebuild_upgrades_v1_database_with_verified_backup(tmp_path, loaded_db, dump):
    database = _make_v1_database(tmp_path / "v1.db", loaded_db)
    v1_dump = dump(database)
    # Prove the v1 database really has the weak constraint that v2 fixes.
    raw = sqlite3.connect(database)
    raw.execute("SAVEPOINT probe")
    raw.execute("UPDATE retailer_preferences SET calling_window_end = '27:00' WHERE retailer_id = 'R001'")
    raw.execute("ROLLBACK TO probe")
    raw.close()
    database.chmod(0o644)

    result = rebuild_database(WORKBOOK_PATH, database)

    # Backup: verified copy of the v1 database.
    assert result.previous_version == 1
    assert result.backup_path.parent == tmp_path / "backups" and result.backup_path.exists()
    assert dump(result.backup_path) == v1_dump
    backup = sqlite3.connect(result.backup_path)
    assert backup.execute("PRAGMA user_version").fetchone()[0] == 1
    backup.close()
    # Rebuilt database: current schema, same reference data, new constraints enforced.
    connection = connect(database)
    try:
        assert schema_matches(connection)
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert get_metadata(connection)["source_workbook_sha256"] == EXPECTED_WORKBOOK_SHA256
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("UPDATE retailer_preferences SET calling_window_end = '27:00' WHERE retailer_id = 'R001'")
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(_SET_STOCK, (1, "Available"))
    finally:
        connection.close()
    assert dump(database, include_metadata=False) == dump(loaded_db, include_metadata=False)
    assert database.stat().st_mode & 0o777 == 0o644  # permissions kept across the swap
    assert sorted(p.name for p in tmp_path.iterdir()) == ["backups", "v1.db"]  # no temp files left


def test_rebuild_refuses_unknown_tables_and_changes_nothing(tmp_path, loaded_db):
    database = _make_v1_database(tmp_path / "v1.db", loaded_db)
    raw = sqlite3.connect(database)
    raw.execute("CREATE TABLE field_notes (note TEXT)")
    raw.execute("INSERT INTO field_notes VALUES ('do not lose me')")
    raw.commit()
    raw.close()
    before = sha256_file(database)

    with pytest.raises(RuntimeError, match="field_notes"):
        rebuild_database(WORKBOOK_PATH, database)
    assert sha256_file(database) == before
    assert not (tmp_path / "backups").exists()


def test_unversioned_database_with_tables_is_refused(tmp_path):
    database = tmp_path / "unversioned.db"
    raw = sqlite3.connect(database)
    raw.execute("CREATE TABLE something (x INTEGER)")
    raw.close()
    with pytest.raises(RuntimeError, match="no schema version"):
        load_workbook_into_database(WORKBOOK_PATH, database)


def test_schema_drift_at_current_version_is_refused(scratch_db):
    connection = connect(scratch_db)
    connection.execute("DROP INDEX idx_purchase_history_sku")
    connection.close()
    with pytest.raises(SchemaUpgradeRequired, match="differs from schema.sql"):
        load_workbook_into_database(WORKBOOK_PATH, scratch_db)


# --- source integrity -----------------------------------------------------------


def test_source_files_match_their_original_hashes():
    assert sha256_file(WORKBOOK_PATH) == EXPECTED_WORKBOOK_SHA256
    assert sha256_file(BRIEF_PATH) == EXPECTED_BRIEF_SHA256


def test_loading_does_not_modify_the_workbook(tmp_path):
    before_hash, before_stat = sha256_file(WORKBOOK_PATH), WORKBOOK_PATH.stat()
    load_workbook_into_database(WORKBOOK_PATH, tmp_path / "integrity.db")
    after_stat = WORKBOOK_PATH.stat()
    assert sha256_file(WORKBOOK_PATH) == before_hash
    assert (after_stat.st_size, after_stat.st_mtime_ns) == (before_stat.st_size, before_stat.st_mtime_ns)


# --- repository round trip ---------------------------------------------------------


def test_repository_returns_typed_models(conn):
    retailer = get_retailer(conn, "R039")
    assert (retailer.retailer_name, retailer.city, retailer.distributor_id) == ("Anand Stores", "Patna", "D004")

    prefs = get_preferences(conn, "R001")
    assert prefs.do_not_call is True
    assert (prefs.calling_window_start, prefs.calling_window_end) == (time(15, 0), time(17, 0))
    assert prefs.preferred_brands == ("Set Wet", "Nihar", "Saffola")

    product = get_product(conn, "P006")
    assert (product.pack_quantity, product.pack_unit, product.selling_unit) == (1000, "ml", "1-litre pack")
    assert get_retailer(conn, "R999") is None
