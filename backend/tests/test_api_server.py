"""`python -m app.api.server` checks the database before it starts the server."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app.api import server


@pytest.fixture
def no_server(monkeypatch: pytest.MonkeyPatch) -> None:
    def run(*args: object, **kwargs: object) -> None:
        pytest.fail("the server must not start")
    monkeypatch.setattr(server.uvicorn, "run", run)


def test_a_missing_database_stops_with_the_loader_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                         capsys: pytest.CaptureFixture[str], no_server: None) -> None:
    missing = tmp_path / "missing.db"
    monkeypatch.setenv("MARICO_DATABASE_PATH", str(missing))
    assert server.main([]) == 2
    err = capsys.readouterr().err
    assert "not found" in err and "python -m app.data.loader" in err
    assert not missing.exists()                     # the check creates nothing


def test_a_database_with_the_wrong_schema_stops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                capsys: pytest.CaptureFixture[str], no_server: None) -> None:
    empty = tmp_path / "empty.db"
    sqlite3.connect(empty).close()
    monkeypatch.setenv("MARICO_DATABASE_PATH", str(empty))
    assert server.main([]) == 2
    err = capsys.readouterr().err
    assert "schema" in err and "app.data.migrate --check" in err


def test_a_loaded_database_starts_the_server(loaded_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MARICO_DATABASE_PATH", str(loaded_db))
    started: dict[str, object] = {}
    monkeypatch.setattr(server.uvicorn, "run", lambda app, **kwargs: started.update(kwargs))
    assert server.main(["--port", "8123"]) == 0
    assert started["port"] == 8123
    assert server.database_problem(loaded_db) is None
