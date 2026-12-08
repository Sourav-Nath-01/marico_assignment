"""Shared fixtures.

Tests always load the workbook into temporary databases, so they never touch
backend/var/marico.db, and they pin the snapshot and business dates so
environment variables cannot change the outcome.
"""

from __future__ import annotations

import dataclasses
import shutil
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from app.config import DEFAULT_SNAPSHOT_DATE, PROJECT_ROOT, Settings
from app.data.loader import load_workbook_into_database
from app.data.repository import connect
from app.domain.catalogue import Catalogue
from app.domain.context import RetailerContext
from app.domain.sku_resolver import SkuResolver
from app.services.retailer_intelligence import load_catalogue, load_retailer_context

WORKBOOK_PATH = PROJECT_ROOT / "Marico_Synthetic_Data.xlsx"


@pytest.fixture(scope="session")
def settings(tmp_path_factory: pytest.TempPathFactory) -> Settings:
    return Settings(
        workbook_path=WORKBOOK_PATH,
        database_path=tmp_path_factory.mktemp("db") / "marico.db",
        docs_dir=PROJECT_ROOT / "docs",
        snapshot_date=DEFAULT_SNAPSHOT_DATE,
        business_date=DEFAULT_SNAPSHOT_DATE,
    )


@pytest.fixture(scope="session")
def loaded_db(settings: Settings) -> Path:
    load_workbook_into_database(settings.workbook_path, settings.database_path)
    return settings.database_path


@pytest.fixture
def conn(loaded_db: Path) -> Iterator[sqlite3.Connection]:
    connection = connect(loaded_db)
    yield connection
    connection.close()


@pytest.fixture
def scratch_db(loaded_db: Path, tmp_path: Path) -> Path:
    """A private copy of the loaded database that a test may modify."""
    path = tmp_path / "scratch.db"
    shutil.copyfile(loaded_db, path)
    return path


@pytest.fixture
def scratch_settings(settings: Settings, scratch_db: Path) -> Settings:
    return dataclasses.replace(settings, database_path=scratch_db)


@pytest.fixture(scope="session")
def catalogue(loaded_db: Path) -> Catalogue:
    connection = connect(loaded_db)
    try:
        return load_catalogue(connection)
    finally:
        connection.close()


@pytest.fixture(scope="session")
def resolver(catalogue: Catalogue) -> SkuResolver:
    return SkuResolver(catalogue)


@pytest.fixture
def context_for(conn: sqlite3.Connection, settings: Settings):
    """``context_for(retailer_id, business_date=None)`` -> RetailerContext from the test database."""

    def build(retailer_id: str, business_date=None) -> RetailerContext:
        s = settings if business_date is None else dataclasses.replace(settings, business_date=business_date)
        return load_retailer_context(conn, retailer_id, s)

    return build


@pytest.fixture
def dump():
    """``dump(path, include_metadata=True)`` -> every row of every table."""
    return dump_tables


def dump_tables(database_path: Path, *, include_metadata: bool = True) -> dict[str, list[tuple]]:
    """Every row of every table, for before/after comparisons."""
    connection = sqlite3.connect(database_path)
    try:
        tables = [r[0] for r in connection.execute(
            "SELECT name FROM sqlite_schema WHERE type = 'table' ORDER BY name")]
        if not include_metadata:
            tables = [t for t in tables if t != "dataset_metadata"]
        return {t: sorted(connection.execute(f"SELECT * FROM {t}").fetchall()) for t in tables}
    finally:
        connection.close()


# --- order management (Phase 3) ---------------------------------------------------


@pytest.fixture
def clock():
    from order_helpers import FakeClock

    return FakeClock()


@pytest.fixture
def order_conn(scratch_db: Path) -> Iterator[sqlite3.Connection]:
    """A connection to a private copy of the loaded (current schema) database."""
    connection = connect(scratch_db)
    yield connection
    connection.close()


@pytest.fixture
def service(order_conn: sqlite3.Connection, scratch_settings: Settings, clock):
    from app.services.order_management import OrderService

    return OrderService(order_conn, scratch_settings, clock=clock)
