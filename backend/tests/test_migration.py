"""Schema v2/v3/v4 -> v5 migration: in place, non-destructive, transactional, idempotent, strict about inputs."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest
from order_helpers import FakeClock, confirm_new_order

from app.data import migrate
from app.data.loader import (
    CALL_TABLES,
    CALLS_SCHEMA_PATH,
    OPERATIONAL_TABLES,
    ORDER_TABLES,
    SCHEMA_PATH,
    SchemaUpgradeRequired,
    expected_schema_signature,
    load_workbook_into_database,
    rebuild_database,
    schema_matches,
    schema_signature,
    sha256_file,
)
from app.data.migrate import (
    MigrationError,
    frozen_schema_signature,
    migrate_database,
    split_statements,
    v2_schema_signature,
)
from app.data.repository import connect
from app.services.order_management import OrderService

WORKBOOK = Path(__file__).resolve().parents[2] / "Marico_Synthetic_Data.xlsx"
REFERENCE_TABLES = ("dataset_metadata", "distributors", "products", "retailers", "retailer_preferences",
                    "purchase_history", "distributor_inventory", "call_scenarios")
V4_GUARD_TRIGGERS = ("trg_distributor_inventory_insert_covers_reservations",   # sorted by name
                     "trg_distributor_inventory_keeps_reserved_rows",
                     "trg_distributor_inventory_update_covers_reservations")


def v5_objects() -> tuple[str, ...]:
    """'type name' of every object v4 -> v5 adds, sorted like MigrationResult.created_objects."""
    v4 = {(kind, name) for kind, name, _ in frozen_schema_signature(4)}
    return tuple(sorted(f"{kind} {name}" for kind, name, _ in frozen_schema_signature(5) if (kind, name) not in v4))


def make_v2_database(path: Path, source: Path) -> Path:
    """A realistic schema-v2 database: the frozen v2 DDL holding the loaded reference data."""
    raw = sqlite3.connect(path)
    raw.executescript(migrate.V2_SCHEMA_PATH.read_text(encoding="utf-8"))
    raw.execute("PRAGMA user_version = 2")
    raw.execute("ATTACH DATABASE ? AS src", (str(source),))
    for table in REFERENCE_TABLES:
        raw.execute(f"INSERT INTO {table} SELECT * FROM src.{table}")
    raw.execute("UPDATE dataset_metadata SET value = '2' WHERE key = 'schema_version'")
    raw.commit()
    raw.execute("DETACH DATABASE src")
    raw.close()
    return path


def make_v3_database(path: Path, source: Path) -> Path:
    """A realistic schema-v3 database: frozen v2 DDL + the frozen v2 -> v3 script, holding the reference data."""
    make_v2_database(path, source)
    raw = sqlite3.connect(path)
    for statement in split_statements(migrate.V2_TO_V3_PATH.read_text(encoding="utf-8")):
        raw.execute(statement)
    raw.execute("PRAGMA user_version = 3")
    raw.execute("UPDATE dataset_metadata SET value = '3' WHERE key = 'schema_version'")
    raw.commit()
    raw.close()
    return path


def make_v4_database(path: Path, source: Path) -> Path:
    """A realistic schema-v4 database: the v3 database + the frozen v3 -> v4 script."""
    make_v3_database(path, source)
    raw = sqlite3.connect(path)
    for statement in split_statements(migrate.V3_TO_V4_PATH.read_text(encoding="utf-8")):
        raw.execute(statement)
    raw.execute("PRAGMA user_version = 4")
    raw.execute("UPDATE dataset_metadata SET value = '4' WHERE key = 'schema_version'")
    raw.commit()
    raw.close()
    return path


def _dump(path: Path, tables=REFERENCE_TABLES) -> dict[str, list[tuple]]:
    raw = sqlite3.connect(path)
    try:
        return {t: raw.execute(f"SELECT * FROM {t} ORDER BY rowid").fetchall() for t in tables}
    finally:
        raw.close()


def _signature(path: Path) -> list[tuple[str, str, str]]:
    raw = sqlite3.connect(path)
    try:
        return schema_signature(raw)
    finally:
        raw.close()


def _version(path: Path) -> int:
    raw = sqlite3.connect(path)
    try:
        return raw.execute("PRAGMA user_version").fetchone()[0]
    finally:
        raw.close()


@pytest.fixture
def v2_db(tmp_path, loaded_db) -> Path:
    return make_v2_database(tmp_path / "marico.db", loaded_db)


@pytest.fixture
def v3_db(tmp_path, loaded_db) -> Path:
    return make_v3_database(tmp_path / "marico.db", loaded_db)


@pytest.fixture
def v4_db_with_order(tmp_path, loaded_db, settings) -> Path:
    """A v4 database holding one confirmed order: R039 (D004), 10 x P001 reserved."""
    path = make_v4_database(tmp_path / "marico.db", loaded_db)
    connection = connect(path)
    try:
        confirm_new_order(OrderService(connection, settings, clock=FakeClock()), "R039", {"P001": 10})
    finally:
        connection.close()
    return path


@pytest.fixture
def v3_db_with_order(v3_db, settings) -> Path:
    """A v3 database holding one confirmed order: R039 (D004), 10 x P001 reserved."""
    connection = connect(v3_db)
    try:
        confirm_new_order(OrderService(connection, settings, clock=FakeClock()), "R039", {"P001": 10})
    finally:
        connection.close()
    return v3_db


# --- the migration script itself ------------------------------------------------------------


def test_v2_plus_migration_scripts_are_exactly_the_current_schema():
    reference = sqlite3.connect(":memory:")
    reference.executescript(migrate.V2_SCHEMA_PATH.read_text(encoding="utf-8"))
    for statement in split_statements(migrate.V2_TO_V3_PATH.read_text(encoding="utf-8")):
        reference.execute(statement)
    assert schema_signature(reference) == frozen_schema_signature(3) != expected_schema_signature()
    for statement in split_statements(migrate.V3_TO_V4_PATH.read_text(encoding="utf-8")):
        reference.execute(statement)
    assert schema_signature(reference) == frozen_schema_signature(4) != expected_schema_signature()
    for statement in split_statements(migrate.V4_TO_V5_PATH.read_text(encoding="utf-8")):
        reference.execute(statement)
    assert schema_signature(reference) == expected_schema_signature() == frozen_schema_signature(5)
    reference.close()


def test_v3_to_v4_only_adds_the_inventory_guard_triggers():
    v3 = {(kind, name): sql for kind, name, sql in frozen_schema_signature(3)}
    v4 = {(kind, name): sql for kind, name, sql in frozen_schema_signature(4)}
    assert v4.keys() - v3.keys() == {("trigger", name) for name in V4_GUARD_TRIGGERS}
    assert all(v4[key] == sql for key, sql in v3.items())                    # nothing applied was edited
    statements = ["\n".join(line for line in s.splitlines() if not line.lstrip().startswith("--")).strip()
                  for s in split_statements(migrate.V3_TO_V4_PATH.read_text(encoding="utf-8"))]
    assert len(statements) == 3 and all(s.startswith("CREATE TRIGGER IF NOT EXISTS") for s in statements)


def test_v4_to_v5_only_adds_the_call_record_objects():
    v4 = {(kind, name): sql for kind, name, sql in frozen_schema_signature(4)}
    v5 = {(kind, name): sql for kind, name, sql in expected_schema_signature()}
    added = v5.keys() - v4.keys()
    assert {name for kind, name in added if kind == "table"} == set(CALL_TABLES)
    assert v4.keys() <= v5.keys() and all(v5[key] == sql for key, sql in v4.items())   # nothing applied was edited
    statements = ["\n".join(line for line in s.splitlines() if not line.lstrip().startswith("--")).strip()
                  for s in split_statements(migrate.V4_TO_V5_PATH.read_text(encoding="utf-8"))]
    assert all(s.startswith(("CREATE TABLE IF NOT EXISTS", "CREATE INDEX IF NOT EXISTS",
                             "CREATE TRIGGER IF NOT EXISTS")) for s in statements)
    assert len(statements) == len(added)
    # The frozen script holds exactly the statements of schema_calls.sql.
    current = [s for s in split_statements(CALLS_SCHEMA_PATH.read_text(encoding="utf-8"))]
    frozen = split_statements(migrate.V4_TO_V5_PATH.read_text(encoding="utf-8"))
    strip = lambda s: "\n".join(l for l in s.splitlines() if not l.lstrip().startswith("--")).strip()  # noqa: E731
    assert [strip(s) for s in frozen] == [strip(s) for s in current]


def test_reference_schema_is_unchanged_since_v2():
    reference = sqlite3.connect(":memory:")
    reference.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    assert schema_signature(reference) == v2_schema_signature()
    reference.close()


def test_migration_only_adds_operational_objects():
    added = {(kind, name) for kind, name, _ in expected_schema_signature()} - {
        (kind, name) for kind, name, _ in v2_schema_signature()}
    tables = {name for kind, name in added if kind == "table"}
    assert tables == set(ORDER_TABLES) | set(CALL_TABLES) == set(OPERATIONAL_TABLES)
    assert {kind for kind, _ in added} == {"table", "index", "trigger"}
    assert not any(s.lstrip().upper().startswith(("DROP", "DELETE", "UPDATE", "ALTER", "INSERT"))
                   for path in (migrate.V2_TO_V3_PATH, migrate.V3_TO_V4_PATH, migrate.V4_TO_V5_PATH)
                   for s in split_statements(path.read_text(encoding="utf-8")))


# --- migrating ----------------------------------------------------------------------------------


def test_normal_load_refuses_v2_and_points_to_the_migration(v2_db):
    before = sha256_file(v2_db)
    with pytest.raises(SchemaUpgradeRequired, match="app.data.migrate"):
        load_workbook_into_database(WORKBOOK, v2_db)
    assert sha256_file(v2_db) == before


def test_migration_preserves_every_record(v2_db):
    before, metadata_before = _dump(v2_db), _dump(v2_db, ("dataset_metadata",))["dataset_metadata"]
    result = migrate_database(v2_db)
    assert (result.applied, result.from_version, result.to_version) == (True, 2, 5)
    assert _dump(v2_db, REFERENCE_TABLES[1:]) == {t: rows for t, rows in before.items() if t != "dataset_metadata"}
    metadata = dict(_dump(v2_db, ("dataset_metadata",))["dataset_metadata"])
    assert metadata == {**dict(metadata_before), "schema_version": "5"}   # only the version changed
    assert result.content_digests_before == result.content_digests_after
    assert {t: result.row_counts_after[t] for t in OPERATIONAL_TABLES} == dict.fromkeys(OPERATIONAL_TABLES, 0)
    # Backup: a verified copy of the v2 database.
    assert result.backup_path.parent == v2_db.parent / "backups"
    assert _version(result.backup_path) == 2 and _dump(result.backup_path) == before
    # Result: exactly the current schema, healthy.
    connection = connect(v2_db)
    try:
        assert schema_matches(connection)
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        connection.close()


def test_migration_is_idempotent(v2_db):
    migrate_database(v2_db)
    after_first, backups = sha256_file(v2_db), sorted((v2_db.parent / "backups").iterdir())
    second = migrate_database(v2_db)
    assert (second.applied, second.backup_path, second.created_objects) == (False, None, ())
    assert sha256_file(v2_db) == after_first and sorted((v2_db.parent / "backups").iterdir()) == backups


def test_migrated_database_keeps_orders_through_reloads(v2_db, settings):
    migrate_database(v2_db)
    assert not load_workbook_into_database(WORKBOOK, v2_db).changed           # ordinary loader still works
    connection = connect(v2_db)
    try:
        service = OrderService(connection, settings, clock=FakeClock())
        order = confirm_new_order(service, "R039", {"P001": 10}).order
        orders_before = {t: connection.execute(f"SELECT * FROM {t}").fetchall() for t in ORDER_TABLES}
    finally:
        connection.close()
    assert not load_workbook_into_database(WORKBOOK, v2_db).changed
    connection = connect(v2_db)
    try:
        assert {t: connection.execute(f"SELECT * FROM {t}").fetchall() for t in ORDER_TABLES} == orders_before
        assert OrderService(connection, settings).get_order(order.order_id).inventory_reserved
    finally:
        connection.close()


@pytest.mark.parametrize("version", [0, 1, 6, 99])
def test_unexpected_versions_are_rejected(v2_db, version):
    raw = sqlite3.connect(v2_db)
    raw.execute(f"PRAGMA user_version = {version}")
    raw.close()
    before = sha256_file(v2_db)
    with pytest.raises(MigrationError, match=f"cannot migrate schema version {version}"):
        migrate_database(v2_db)
    assert sha256_file(v2_db) == before and not (v2_db.parent / "backups").exists()


@pytest.mark.parametrize("change, reported", [
    ("CREATE TABLE field_notes (note TEXT)", "unexpected table field_notes"),
    ("CREATE INDEX idx_extra ON retailers (city)", "unexpected index idx_extra"),
    ("CREATE VIEW v_retailers AS SELECT * FROM retailers", "unexpected view v_retailers"),
    ("CREATE TRIGGER trg_x BEFORE DELETE ON products BEGIN SELECT 1; END", "unexpected trigger trg_x"),
    ("DROP INDEX idx_purchase_history_sku", "missing index idx_purchase_history_sku"),
    ("CREATE TABLE orders (order_id TEXT PRIMARY KEY)", "unexpected table orders"),
])
def test_unknown_or_modified_objects_are_rejected(v2_db, change, reported):
    raw = sqlite3.connect(v2_db)
    raw.execute(change)
    raw.commit()
    raw.close()
    before = sha256_file(v2_db)
    with pytest.raises(MigrationError, match=reported):
        migrate_database(v2_db)
    assert sha256_file(v2_db) == before and not (v2_db.parent / "backups").exists()


def test_failing_statement_rolls_everything_back(v2_db, tmp_path, monkeypatch):
    broken = tmp_path / "broken_v2_to_v3.sql"
    broken.write_text(migrate.V2_TO_V3_PATH.read_text(encoding="utf-8")
                      + "\nCREATE TABLE orders (duplicate_definition TEXT);\n", encoding="utf-8")
    monkeypatch.setattr(migrate, "V2_TO_V3_PATH", broken)
    before, signature = _dump(v2_db), _signature(v2_db)
    with pytest.raises(sqlite3.OperationalError, match="already exists"):
        migrate_database(v2_db)
    assert _version(v2_db) == 2 and _dump(v2_db) == before
    assert _signature(v2_db) == signature                                     # no order table survived


def test_failed_verification_rolls_everything_back(v2_db, monkeypatch):
    monkeypatch.setattr(migrate, "expected_schema_signature", lambda: [("table", "something_else", "")])
    before = _dump(v2_db)
    with pytest.raises(MigrationError, match="differs from the schema files"):
        migrate_database(v2_db)
    assert _version(v2_db) == 2 and _dump(v2_db) == before
    assert dict(_dump(v2_db, ("dataset_metadata",))["dataset_metadata"])["schema_version"] == "2"


def test_v3_with_drift_is_not_touched(v2_db):
    migrate_database(v2_db)
    raw = sqlite3.connect(v2_db)
    raw.execute("DROP TRIGGER trg_orders_never_deleted")
    raw.close()
    before = sha256_file(v2_db)
    with pytest.raises(MigrationError, match="differs from the schema files"):
        migrate_database(v2_db)
    assert sha256_file(v2_db) == before


def test_migration_requires_an_existing_database(tmp_path):
    with pytest.raises(FileNotFoundError):
        migrate_database(tmp_path / "missing.db")
    assert not (tmp_path / "missing.db").exists()


def test_cli(v2_db, monkeypatch, capsys):
    monkeypatch.setenv("MARICO_DATABASE_PATH", str(v2_db))
    assert migrate.main(["--check"]) == 1
    assert "schema version 2; migration needed" in capsys.readouterr().out
    assert migrate.main([]) == 0
    out = capsys.readouterr().out
    assert "schema v2 -> v5" in out and "CHANGED" not in out and "(verified)" in out
    assert migrate.main(["--check"]) == 0 and migrate.main([]) == 0
    assert "already at schema v5" in capsys.readouterr().out


# --- v3 -> v4: the inventory refresh guard ----------------------------------------------------------


def test_normal_load_refuses_v3_and_points_to_the_migration(v3_db_with_order):
    before = sha256_file(v3_db_with_order)
    with pytest.raises(SchemaUpgradeRequired, match="version 3 is older than 5.*app.data.migrate"):
        load_workbook_into_database(WORKBOOK, v3_db_with_order)
    assert sha256_file(v3_db_with_order) == before


def test_v3_migration_preserves_orders_and_reservations(v3_db_with_order):
    tables = REFERENCE_TABLES[1:] + tuple(ORDER_TABLES)
    before = _dump(v3_db_with_order, tables)
    metadata_before = dict(_dump(v3_db_with_order, ("dataset_metadata",))["dataset_metadata"])
    assert before["inventory_reservations"] and before["oms_outbox"]          # there is something to preserve
    result = migrate_database(v3_db_with_order)
    assert (result.applied, result.from_version, result.to_version) == (True, 3, 5)
    assert result.created_objects == tuple(sorted({*(f"trigger {name}" for name in V4_GUARD_TRIGGERS), *v5_objects()}))
    assert _dump(v3_db_with_order, tables) == before                         # every order row, bit for bit
    assert dict(_dump(v3_db_with_order, ("dataset_metadata",))["dataset_metadata"]) == {
        **metadata_before, "schema_version": "5"}
    assert set(result.content_digests_before) == set(tables)                 # order tables were verified too
    assert result.content_digests_before == result.content_digests_after
    assert _version(result.backup_path) == 3 and _dump(result.backup_path, tables) == before
    assert result.backup_path.name.startswith("marico.v3.")
    connection = connect(v3_db_with_order)
    try:
        assert schema_matches(connection)
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        with pytest.raises(sqlite3.IntegrityError, match="cannot drop below the units reserved"):
            connection.execute("UPDATE distributor_inventory SET snapshot_available_units = 9, "
                               "stock_status = 'Low stock' WHERE distributor_id = 'D004' AND sku_id = 'P001'")
    finally:
        connection.close()
    assert not load_workbook_into_database(WORKBOOK, v3_db_with_order).changed   # unchanged reload still works


def test_v3_migration_is_refused_when_reservations_already_exceed_the_snapshot(v3_db_with_order):
    raw = sqlite3.connect(v3_db_with_order)   # possible under v3: nothing guarded the snapshot yet
    raw.execute("UPDATE distributor_inventory SET snapshot_available_units = 4, stock_status = 'Low stock' "
                "WHERE distributor_id = 'D004' AND sku_id = 'P001'")
    raw.commit()
    raw.close()
    before = sha256_file(v3_db_with_order)
    with pytest.raises(MigrationError, match=r"exceed the inventory snapshot.*D004/P001: snapshot 4, reserved 10"):
        migrate_database(v3_db_with_order)
    assert sha256_file(v3_db_with_order) == before and _version(v3_db_with_order) == 3
    assert not (v3_db_with_order.parent / "backups").exists()


@pytest.mark.parametrize("change, reported", [
    ("DROP TRIGGER trg_orders_never_deleted", "missing trigger trg_orders_never_deleted"),
    ("CREATE TRIGGER trg_distributor_inventory_keeps_reserved_rows BEFORE DELETE ON distributor_inventory "
     "BEGIN SELECT 1; END", "unexpected trigger trg_distributor_inventory_keeps_reserved_rows"),
    ("CREATE INDEX idx_extra ON orders (status)", "unexpected index idx_extra"),
])
def test_modified_v3_databases_are_rejected(v3_db_with_order, change, reported):
    raw = sqlite3.connect(v3_db_with_order)
    raw.execute(change)
    raw.commit()
    raw.close()
    before = sha256_file(v3_db_with_order)
    with pytest.raises(MigrationError, match=f"not an unmodified schema-v3 database.*{reported}"):
        migrate_database(v3_db_with_order)
    assert sha256_file(v3_db_with_order) == before and not (v3_db_with_order.parent / "backups").exists()


def test_failing_v3_to_v4_statement_rolls_everything_back(v3_db_with_order, tmp_path, monkeypatch):
    broken = tmp_path / "broken_v3_to_v4.sql"
    broken.write_text(migrate.V3_TO_V4_PATH.read_text(encoding="utf-8")
                      + "\nCREATE TABLE orders (duplicate_definition TEXT);\n", encoding="utf-8")
    monkeypatch.setattr(migrate, "V3_TO_V4_PATH", broken)
    tables = REFERENCE_TABLES + tuple(ORDER_TABLES)
    before, signature = _dump(v3_db_with_order, tables), _signature(v3_db_with_order)
    with pytest.raises(sqlite3.OperationalError, match="already exists"):
        migrate_database(v3_db_with_order)
    assert _version(v3_db_with_order) == 3 and _dump(v3_db_with_order, tables) == before
    assert _signature(v3_db_with_order) == signature                         # no guard trigger survived


def test_cli_from_v3(v3_db_with_order, monkeypatch, capsys):
    monkeypatch.setenv("MARICO_DATABASE_PATH", str(v3_db_with_order))
    assert migrate.main(["--check"]) == 1
    assert "schema version 3; migration needed" in capsys.readouterr().out
    assert migrate.main([]) == 0
    out = capsys.readouterr().out
    assert "schema v3 -> v5" in out and "CHANGED" not in out and "(verified)" in out
    assert all(f"trigger {name}" in out for name in V4_GUARD_TRIGGERS)
    assert f"Created {3 + len(v5_objects())} objects" in out
    assert sorted(line.split()[0] for line in out.splitlines() if line.endswith("new table")) == sorted(CALL_TABLES)
    assert migrate.main(["--check"]) == 0


# --- v4 -> v5: call records of the AI agent ---------------------------------------------------------


def test_v4_migration_preserves_orders_and_reservations(v4_db_with_order):
    tables = REFERENCE_TABLES[1:] + tuple(ORDER_TABLES)
    before = _dump(v4_db_with_order, tables)
    assert before["inventory_reservations"] and before["oms_outbox"]
    result = migrate_database(v4_db_with_order)
    assert (result.applied, result.from_version, result.to_version) == (True, 4, 5)
    assert result.created_objects == v5_objects()
    assert _dump(v4_db_with_order, tables) == before                         # every order row, bit for bit
    assert result.content_digests_before == result.content_digests_after
    assert {t: result.row_counts_after[t] for t in CALL_TABLES} == dict.fromkeys(CALL_TABLES, 0)
    assert _version(result.backup_path) == 4 and result.backup_path.name.startswith("marico.v4.")
    connection = connect(v4_db_with_order)
    try:
        assert schema_matches(connection)
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        # the v4 guard still holds and the new do-not-call guards are live
        with pytest.raises(sqlite3.IntegrityError, match="cannot drop below the units reserved"):
            connection.execute("UPDATE distributor_inventory SET snapshot_available_units = 9, "
                               "stock_status = 'Low stock' WHERE distributor_id = 'D004' AND sku_id = 'P001'")
        with pytest.raises(sqlite3.IntegrityError, match="do-not-call"):
            connection.execute("INSERT INTO call_sessions (call_id, retailer_id, channel, status, identity_status, "
                               "consent_status, llm_provider, started_at) VALUES ('CALL-X', 'R001', "
                               "'TEXT_SIMULATION', 'IN_PROGRESS', 'PENDING', 'NOT_ASKED', 'scripted', "
                               "'2026-12-08T10:00:00.000Z')")
    finally:
        connection.close()
    assert not load_workbook_into_database(WORKBOOK, v4_db_with_order).changed   # unchanged reload still works


@pytest.mark.parametrize("change, reported", [
    ("DROP TRIGGER trg_distributor_inventory_keeps_reserved_rows",
     "missing trigger trg_distributor_inventory_keeps_reserved_rows"),
    ("CREATE TABLE call_sessions (call_id TEXT PRIMARY KEY)", "unexpected table call_sessions"),
])
def test_modified_v4_databases_are_rejected(v4_db_with_order, change, reported):
    raw = sqlite3.connect(v4_db_with_order)
    raw.execute(change)
    raw.commit()
    raw.close()
    before = sha256_file(v4_db_with_order)
    with pytest.raises(MigrationError, match=f"not an unmodified schema-v4 database.*{reported}"):
        migrate_database(v4_db_with_order)
    assert sha256_file(v4_db_with_order) == before and not (v4_db_with_order.parent / "backups").exists()


def test_failing_v4_to_v5_statement_rolls_everything_back(v4_db_with_order, tmp_path, monkeypatch):
    broken = tmp_path / "broken_v4_to_v5.sql"
    broken.write_text(migrate.V4_TO_V5_PATH.read_text(encoding="utf-8")
                      + "\nCREATE TABLE orders (duplicate_definition TEXT);\n", encoding="utf-8")
    monkeypatch.setattr(migrate, "V4_TO_V5_PATH", broken)
    tables = REFERENCE_TABLES + tuple(ORDER_TABLES)
    before, signature = _dump(v4_db_with_order, tables), _signature(v4_db_with_order)
    with pytest.raises(sqlite3.OperationalError, match="already exists"):
        migrate_database(v4_db_with_order)
    assert _version(v4_db_with_order) == 4 and _dump(v4_db_with_order, tables) == before
    assert _signature(v4_db_with_order) == signature                         # no call table survived


def test_cli_from_v4(v4_db_with_order, monkeypatch, capsys):
    monkeypatch.setenv("MARICO_DATABASE_PATH", str(v4_db_with_order))
    assert migrate.main(["--check"]) == 1
    assert "schema version 4; migration needed" in capsys.readouterr().out
    assert migrate.main([]) == 0
    out = capsys.readouterr().out
    assert "schema v4 -> v5" in out and "CHANGED" not in out and "(verified)" in out
    assert f"Created {len(v5_objects())} objects" in out
    assert migrate.main(["--check"]) == 0


# --- the destructive rebuild stays protected ------------------------------------------------------


def test_rebuild_refuses_a_database_with_orders(scratch_db, settings):
    connection = connect(scratch_db)
    try:
        confirm_new_order(OrderService(connection, settings, clock=FakeClock()), "R039", {"P001": 10})
    finally:
        connection.close()
    before = sha256_file(scratch_db)
    with pytest.raises(RuntimeError, match="order tables hold rows"):
        rebuild_database(WORKBOOK, scratch_db)
    assert sha256_file(scratch_db) == before and not (scratch_db.parent / "backups").exists()


def test_rebuild_refuses_a_database_with_call_records(scratch_db):
    connection = connect(scratch_db)
    try:
        connection.execute("INSERT INTO call_sessions (call_id, retailer_id, channel, status, blocked_reason, "
                           "outcome, identity_status, consent_status, llm_provider, started_at, ended_at) VALUES "
                           "('CALL-1', 'R001', 'TEXT_SIMULATION', 'BLOCKED', 'DO_NOT_CALL', 'BLOCKED_DO_NOT_CALL', "
                           "'NOT_ATTEMPTED', 'NOT_ASKED', 'none', '2026-12-08T10:00:00.000Z', "
                           "'2026-12-08T10:00:00.000Z')")
    finally:
        connection.close()
    before = sha256_file(scratch_db)
    with pytest.raises(RuntimeError, match=r"call record tables hold rows \{'call_sessions': 1\}"):
        rebuild_database(WORKBOOK, scratch_db)
    assert sha256_file(scratch_db) == before and not (scratch_db.parent / "backups").exists()


def test_rebuild_of_a_v2_database_without_orders_still_works(v2_db):
    os.chmod(v2_db, 0o644)
    result = rebuild_database(WORKBOOK, v2_db)
    assert result.previous_version == 2 and _version(v2_db) == 5
    connection = connect(v2_db)
    try:
        assert schema_matches(connection)
    finally:
        connection.close()
