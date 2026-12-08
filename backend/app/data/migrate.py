"""Upgrade an older database to the current schema (v5) in place.

Steps (frozen scripts in ``migrations/``; applied DDL is never edited):

* v2 -> v3 ``v2_to_v3.sql``: the order-management tables, indexes and triggers.
* v3 -> v4 ``v3_to_v4.sql``: two triggers that stop an inventory refresh (or any
  other writer) from lowering a snapshot below the units reserved by confirmed
  orders, or deleting a snapshot row that has reservations.
* v4 -> v5 ``v4_to_v5.sql``: the call records of the AI agent (call sessions,
  do-not-call suppressions, callbacks, complaints, escalations, market insights)
  and their triggers, including the do-not-call guards on new and confirmed
  orders. Only new objects; existing orders and reservations are untouched.

Non-destructive. No existing table, index or row is changed or removed; the
migration only creates objects and sets the schema version. A v2 or v3 database
goes straight to v5 in one transaction.

1. **Version gate.** ``user_version`` 5 with exactly the current schema: nothing
   to do (running the migration again is a no-op). ``user_version`` 2, 3 or 4:
   continue. Anything else is refused (v1 needs ``python -m app.data.loader
   --rebuild``; unknown or future versions are never touched).
2. **Exact source check.** Every object (table, index, trigger, view) must equal
   a reference database built from the frozen scripts for that version
   (``schema_v2.sql``, plus ``v2_to_v3.sql`` for v3, plus ``v3_to_v4.sql`` for
   v4). Unknown or modified objects are refused and listed.
3. **Health check.** ``integrity_check`` and ``foreign_key_check`` must pass, and
   no distributor-SKU may already hold fewer snapshot units than its confirmed
   reservations (the v4 rule is never installed over data that breaks it).
4. **Backup.** SQLite's online backup API copies the database to
   ``<dir>/backups/<name>.v<source>.<UTC stamp>.db``; the copy is verified
   (integrity, version, row counts, content digests) before anything is changed.
5. **One transaction.** ``BEGIN IMMEDIATE``; the version and source schema are
   re-checked under the write lock; every statement of every remaining step runs;
   then ``PRAGMA user_version = 5`` and the metadata ``schema_version``. Before
   ``COMMIT`` the result must equal the current schema files exactly, pass
   ``foreign_key_check`` and the reservation check, every pre-existing table
   (orders included) must have the same content digest as before, and new tables
   must be empty. Any failure rolls the whole transaction back: the database is
   left exactly as it was.

Usage: ``python -m app.data.migrate [--check]``.
"""

from __future__ import annotations

import argparse
import hashlib
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from app.config import get_settings
from app.data.loader import (
    SCHEMA_VERSION,
    TABLES,
    expected_schema_signature,
    schema_matches,
    schema_signature,
)
from app.data.repository import connect, transaction

MIGRATIONS_DIR = Path(__file__).with_name("migrations")
V2_SCHEMA_PATH = MIGRATIONS_DIR / "schema_v2.sql"
V2_TO_V3_PATH = MIGRATIONS_DIR / "v2_to_v3.sql"
V3_TO_V4_PATH = MIGRATIONS_DIR / "v3_to_v4.sql"
V4_TO_V5_PATH = MIGRATIONS_DIR / "v4_to_v5.sql"
OLDEST_MIGRATABLE_VERSION = 2
TARGET_VERSION = SCHEMA_VERSION

# Reference tables (the loader's); kept for callers of content_digests().
PRESERVED_TABLES: tuple[str, ...] = tuple(spec.name for spec in TABLES)
METADATA_TABLE = "dataset_metadata"  # the only pre-existing table the migration writes (schema_version)


def migration_steps() -> dict[int, tuple[Path, int]]:
    """``from_version -> (script, to_version)``; paths are read at call time."""
    return {2: (V2_TO_V3_PATH, 3), 3: (V3_TO_V4_PATH, 4), 4: (V4_TO_V5_PATH, 5)}


if max(to for _, to in migration_steps().values()) != SCHEMA_VERSION:  # pragma: no cover - future bump guard
    raise RuntimeError(f"app.data.migrate has no step to schema v{SCHEMA_VERSION}; add the next migration step")


class MigrationError(RuntimeError):
    """The database cannot be migrated safely; it has not been changed."""


@dataclass(frozen=True)
class MigrationResult:
    database_path: Path
    from_version: int
    to_version: int
    applied: bool                      # False: already current, nothing done
    backup_path: Path | None
    row_counts_before: dict[str, int]
    row_counts_after: dict[str, int]
    content_digests_before: dict[str, str]
    content_digests_after: dict[str, str]
    created_objects: tuple[str, ...]   # "type name" of every object the migration added


def split_statements(script: str) -> list[str]:
    """Split an SQL script into complete statements (trigger bodies stay whole)."""
    statements: list[str] = []
    buffer = ""
    for line in script.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            statements.append(buffer.strip())
            buffer = ""
    leftover = "\n".join(l for l in buffer.splitlines() if l.strip() and not l.strip().startswith("--"))
    if leftover:
        raise MigrationError(f"migration script ends with an incomplete statement: {leftover[:80]!r}")
    return statements


def _steps_from(version: int) -> list[tuple[int, Path, int]]:
    steps, chain = migration_steps(), []
    while version in steps:
        script, to = steps[version]
        chain.append((version, script, to))
        version = to
    return chain


def frozen_schema_signature(version: int) -> list[tuple[str, str, str]]:
    """The exact schema of a released ``version``, rebuilt from the frozen scripts."""
    if version < OLDEST_MIGRATABLE_VERSION or version > SCHEMA_VERSION:
        raise ValueError(f"no frozen schema for version {version}")
    reference = sqlite3.connect(":memory:")
    try:
        reference.executescript(V2_SCHEMA_PATH.read_text(encoding="utf-8"))
        for source, script, _ in _steps_from(OLDEST_MIGRATABLE_VERSION):
            if source >= version:
                break
            for statement in split_statements(script.read_text(encoding="utf-8")):
                reference.execute(statement)
        return schema_signature(reference)
    finally:
        reference.close()


def v2_schema_signature() -> list[tuple[str, str, str]]:
    return frozen_schema_signature(2)


def _schema_differences(actual: list[tuple[str, str, str]], expected: list[tuple[str, str, str]]) -> list[str]:
    actual_map = {(kind, name): sql for kind, name, sql in actual}
    expected_map = {(kind, name): sql for kind, name, sql in expected}
    problems = [f"unexpected {kind} {name}" for kind, name in sorted(actual_map.keys() - expected_map.keys())]
    problems += [f"missing {kind} {name}" for kind, name in sorted(expected_map.keys() - actual_map.keys())]
    problems += [f"modified {kind} {name}" for kind, name in sorted(actual_map.keys() & expected_map.keys())
                 if actual_map[(kind, name)] != expected_map[(kind, name)]]
    return problems


def table_counts(conn: sqlite3.Connection) -> dict[str, int]:
    names = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_schema WHERE type = 'table' AND name NOT GLOB 'sqlite_*' ORDER BY name")]
    return {name: conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0] for name in names}


def content_digests(conn: sqlite3.Connection, tables: tuple[str, ...] = PRESERVED_TABLES) -> dict[str, str]:
    """SHA-256 of every row of each table, in rowid order (detects any changed value)."""
    digests = {}
    for name in tables:
        digest = hashlib.sha256()
        for row in conn.execute(f'SELECT * FROM "{name}" ORDER BY rowid'):
            digest.update(repr(tuple(row)).encode("utf-8"))
        digests[name] = digest.hexdigest()
    return digests


def reserved_beyond_snapshot(conn: sqlite3.Connection) -> list[tuple[str, str, int, int]]:
    """``(distributor_id, sku_id, snapshot_units, reserved_units)`` where reservations exceed the snapshot."""
    if not conn.execute("SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'inventory_reservations'"
                        ).fetchone():
        return []
    rows = conn.execute(
        "SELECT r.distributor_id, r.sku_id, COALESCE(i.snapshot_available_units, 0), SUM(r.quantity_units) "
        "FROM inventory_reservations r LEFT JOIN distributor_inventory i "
        "ON i.distributor_id = r.distributor_id AND i.sku_id = r.sku_id "
        "GROUP BY r.distributor_id, r.sku_id HAVING SUM(r.quantity_units) > COALESCE(i.snapshot_available_units, 0) "
        "ORDER BY r.distributor_id, r.sku_id").fetchall()
    return [tuple(row) for row in rows]


def _require_exact(conn: sqlite3.Connection, version: int) -> None:
    actual = conn.execute("PRAGMA user_version").fetchone()[0]
    if actual != version:
        raise MigrationError(f"database schema version changed to {actual} during the migration; nothing done")
    problems = _schema_differences(schema_signature(conn), frozen_schema_signature(version))
    if problems:
        raise MigrationError(f"database is not an unmodified schema-v{version} database: {problems}")


def _require_reservations_covered(conn: sqlite3.Connection) -> None:
    shortfalls = reserved_beyond_snapshot(conn)
    if shortfalls:
        listed = [f"{d}/{s}: snapshot {units}, reserved {reserved}" for d, s, units, reserved in shortfalls]
        raise MigrationError(
            f"confirmed reservations exceed the inventory snapshot ({listed}); resolve them manually first; "
            "nothing was changed")


def _backup(conn: sqlite3.Connection, database_path: Path, version: int) -> Path:
    backup_dir = database_path.parent / "backups"
    backup_dir.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup_path = backup_dir / f"{database_path.stem}.v{version}.{stamp}{database_path.suffix}"
    if backup_path.exists():
        raise FileExistsError(backup_path)
    target = sqlite3.connect(backup_path)
    try:
        conn.backup(target)
    finally:
        target.close()
    return backup_path


def _verify_backup(backup_path: Path, version: int, counts: dict[str, int], digests: dict[str, str]) -> None:
    backup = sqlite3.connect(backup_path)
    try:
        ok = (backup.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
              and backup.execute("PRAGMA user_version").fetchone()[0] == version
              and table_counts(backup) == counts
              and content_digests(backup, tuple(digests)) == digests)
    finally:
        backup.close()
    if not ok:
        raise MigrationError(f"backup verification failed ({backup_path}); database left unchanged")


def migrate_database(database_path: Path | str) -> MigrationResult:
    """Migrate ``database_path`` from schema v2, v3 or v4 to the current version in place (see module docstring)."""
    database_path = Path(database_path)
    if not database_path.is_file():
        raise FileNotFoundError(f"{database_path} does not exist; run python -m app.data.loader to create it")

    conn = connect(database_path)
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version == TARGET_VERSION:
            if not schema_matches(conn):
                raise MigrationError(
                    f"database is at version {TARGET_VERSION} but its schema differs from the schema files; "
                    "inspect it manually"
                )
            counts = table_counts(conn)
            digests = content_digests(conn, tuple(t for t in counts if t != METADATA_TABLE))
            return MigrationResult(database_path, version, version, False, None,
                                   counts, counts, digests, digests, ())
        steps = _steps_from(version)
        if not steps:
            hint = " (a v1 database is upgraded with python -m app.data.loader --rebuild)" if version == 1 else ""
            supported = ", ".join(f"v{v} -> v{TARGET_VERSION}" for v in sorted(migration_steps()))
            raise MigrationError(
                f"cannot migrate schema version {version}: supported upgrades are {supported}{hint}; "
                "nothing was changed"
            )
        _require_exact(conn, version)
        if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise MigrationError("integrity_check failed; inspect the database manually; nothing was changed")
        if conn.execute("PRAGMA foreign_key_check").fetchall():
            raise MigrationError("foreign_key_check reports violations; nothing was changed")
        _require_reservations_covered(conn)

        counts_before = table_counts(conn)
        preserved = tuple(t for t in counts_before if t != METADATA_TABLE)  # every row of these must survive
        digests_before = content_digests(conn, preserved)
        backup_path = _backup(conn, database_path, version)
        _verify_backup(backup_path, version, counts_before, digests_before)

        statements = [s for _, script, _ in steps for s in split_statements(script.read_text(encoding="utf-8"))]
        before_objects = {(kind, name) for kind, name, _ in schema_signature(conn)}
        with transaction(conn):
            _require_exact(conn, version)  # re-check under the write lock
            if table_counts(conn) != counts_before or content_digests(conn, preserved) != digests_before:
                raise MigrationError("database changed after the backup was taken; nothing was changed")
            for statement in statements:
                conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {TARGET_VERSION}")
            conn.execute(
                "INSERT INTO dataset_metadata (key, value) VALUES ('schema_version', ?) "
                "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (str(TARGET_VERSION),),
            )
            # Verify before COMMIT; raising here rolls everything back.
            problems = _schema_differences(schema_signature(conn), expected_schema_signature())
            if problems:
                raise MigrationError(f"migrated schema differs from the schema files: {problems}")
            if conn.execute("PRAGMA foreign_key_check").fetchall():
                raise MigrationError("foreign key violations after migration")
            _require_reservations_covered(conn)
            if content_digests(conn, preserved) != digests_before:
                raise MigrationError("table content changed during migration")
            counts_after = table_counts(conn)
            new_with_rows = {t: n for t, n in counts_after.items() if t not in counts_before and n}
            if new_with_rows or any(counts_after.get(t) != n for t, n in counts_before.items()):
                raise MigrationError(f"row counts changed during migration: {counts_before} -> {counts_after}")

        if not schema_matches(conn):  # after COMMIT
            raise MigrationError("post-migration verification failed: schema does not match")
        created = tuple(sorted(f"{kind} {name}" for kind, name, _ in schema_signature(conn)
                               if (kind, name) not in before_objects))
        return MigrationResult(database_path, version, TARGET_VERSION, True, backup_path,
                               counts_before, table_counts(conn), digests_before,
                               content_digests(conn, preserved), created)
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=f"Migrate the database to schema v{TARGET_VERSION} in place (from v2, v3 or v4).")
    parser.add_argument("--check", action="store_true", help="report the schema version only; change nothing")
    args = parser.parse_args(argv)
    database_path = get_settings().database_path

    if args.check:
        if not database_path.is_file():
            print(f"{database_path} does not exist")
            return 2
        conn = connect(database_path)
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            current = schema_matches(conn)
        finally:
            conn.close()
        print(f"{database_path}: schema version {version}; "
              f"{'current' if current else 'migration needed' if version in migration_steps() else 'not current'}")
        return 0 if current else 1

    try:
        result = migrate_database(database_path)
    except MigrationError as exc:
        print(f"ERROR: {exc}")
        return 2
    if not result.applied:
        print(f"{database_path} is already at schema v{TARGET_VERSION}; nothing to do.")
        return 0
    print(f"Backed up schema v{result.from_version} database to {result.backup_path} (verified)")
    print(f"Migrated {database_path}: schema v{result.from_version} -> v{result.to_version}")
    print(f"Created {len(result.created_objects)} objects: {', '.join(result.created_objects)}")
    print(f"{'table':<26}{'rows before':>12}{'rows after':>12}  content")
    for name in sorted(result.row_counts_after):
        before = result.row_counts_before.get(name, "-")
        if name in result.content_digests_before:
            same = ("unchanged" if result.content_digests_before[name] == result.content_digests_after[name]
                    else "CHANGED")
        else:
            same = "new table" if name != METADATA_TABLE else f"schema_version set to {TARGET_VERSION}"
        print(f"{name:<26}{before!s:>12}{result.row_counts_after[name]:>12}  {same}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
