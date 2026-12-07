"""The validator: every required check passes on the real data and fails on corrupted data."""

from __future__ import annotations

import json
import sqlite3

import pytest

from app.data.repository import connect
from app.data.validator import build_report, render_markdown, run_checks
from app.domain.models import Product

EXPECTED_CHECK_IDS = [f"V{i:02d}" for i in range(1, 19)] + ["X01", "X02", "X03", "X04", "X05", "X06"]


def _failed(database, settings) -> set[str]:
    connection = connect(database)
    try:
        return {r.check_id for r in run_checks(connection, settings) if not r.passed}
    finally:
        connection.close()


def test_all_validation_checks_pass(conn, settings):
    results = run_checks(conn, settings)
    assert [r.check_id for r in results] == EXPECTED_CHECK_IDS
    failed = [(r.check_id, r.detail) for r in results if not r.passed]
    assert not failed, failed


# Each corruption must be caught by exactly the checks listed. X05 (database == workbook)
# additionally catches every change to the data tables, but not to metadata.
@pytest.mark.parametrize(
    "statement, expected",
    [
        ("DELETE FROM purchase_history WHERE history_record_id = 'T00001'", {"V03", "V10", "X05"}),
        ("DELETE FROM distributor_inventory WHERE distributor_id = 'D001' AND sku_id = 'P001'", {"V04", "X03", "X05"}),
        ("DELETE FROM retailer_preferences WHERE retailer_id = 'R050'", {"V05", "V11", "X05"}),
        ("DELETE FROM call_scenarios WHERE scenario_id = 'CS19'", {"V06", "X05"}),
        ("UPDATE retailer_preferences SET do_not_call = 1 WHERE retailer_id = 'R002'", {"V16", "X05"}),
        ("UPDATE retailer_preferences SET do_not_call = 0 WHERE retailer_id = 'R082'", {"V16", "X05"}),
        ("UPDATE purchase_history SET last_order_date = '2026-11-12' WHERE history_record_id = 'T00001'", {"V17", "X05"}),
        ("UPDATE distributor_inventory SET snapshot_date = '2026-12-07' "
         "WHERE distributor_id = 'D001' AND sku_id = 'P001'", {"V17", "X05"}),
        ("UPDATE retailers SET distributor_id = 'D002' WHERE retailer_id = 'R005'", {"V18", "X05"}),
        ("UPDATE dataset_metadata SET value = 'tampered' WHERE key = 'source_workbook_sha256'", {"X01"}),
        ("UPDATE retailer_preferences SET preferred_language = 'English' WHERE retailer_id = 'R010'", {"X02", "X05"}),
        ("UPDATE retailer_preferences SET preferred_brands = '[\"Dabur\"]' WHERE retailer_id = 'R003'", {"X04", "X05"}),
    ],
)
def test_validator_detects_corruption(scratch_db, scratch_settings, statement, expected):
    connection = connect(scratch_db)
    connection.execute(statement)
    connection.close()
    assert _failed(scratch_db, scratch_settings) == expected


def test_validator_detects_foreign_key_and_catalogue_violations(scratch_db, scratch_settings):
    raw = sqlite3.connect(scratch_db)  # foreign keys OFF on this raw connection
    raw.execute("INSERT INTO distributor_inventory VALUES ('D001', 'P999', 5, 'Low stock', '2026-11-20')")
    raw.commit()
    raw.close()
    assert _failed(scratch_db, scratch_settings) == {"V04", "V09", "V12", "X05"}


def test_validator_detects_invalid_pricing(scratch_db, scratch_settings):
    raw = sqlite3.connect(scratch_db)
    raw.execute("PRAGMA ignore_check_constraints = ON")  # simulate data that bypassed the schema
    raw.execute("UPDATE products SET distributor_billing_price_inr = mrp_inr + 1 WHERE sku_id = 'P001'")
    raw.commit()
    raw.close()
    assert _failed(scratch_db, scratch_settings) == {"V14", "V15", "X05"}


@pytest.mark.parametrize(
    "units, status",
    [
        (0, "Low stock"),
        (16, "Low stock"),
        (15, "Available"),
        (1, "Available"),
        (0, "Available"),
    ],
)
def test_validator_detects_invalid_stock_status_with_checks_bypassed(scratch_db, scratch_settings, units, status):
    raw = sqlite3.connect(scratch_db)
    raw.execute("PRAGMA ignore_check_constraints = ON")  # the schema would reject these rows
    raw.execute(
        "UPDATE distributor_inventory SET snapshot_available_units = ?, stock_status = ? "
        "WHERE distributor_id = 'D001' AND sku_id = 'P001'", (units, status))
    raw.commit()
    raw.close()
    assert _failed(scratch_db, scratch_settings) == {"V13", "X05"}


def test_v13_does_not_pass_when_a_status_category_is_missing(scratch_db, scratch_settings):
    """Every Low stock row turned into an invalid 'Available' row: no Low stock category remains."""
    raw = sqlite3.connect(scratch_db)
    raw.execute("PRAGMA ignore_check_constraints = ON")
    raw.execute("UPDATE distributor_inventory SET stock_status = 'Available' WHERE stock_status = 'Low stock'")
    raw.commit()
    raw.close()
    assert "V13" in _failed(scratch_db, scratch_settings)


def test_validator_detects_schema_drift(scratch_db, scratch_settings):
    connection = connect(scratch_db)
    connection.execute("DROP INDEX idx_purchase_history_sku")
    connection.close()
    assert _failed(scratch_db, scratch_settings) == {"X06"}


def test_validator_detects_order_value_based_on_mrp(conn, settings, monkeypatch):
    monkeypatch.setattr(Product, "order_value_inr", lambda self, quantity: self.mrp_inr * quantity)
    failed = {r.check_id for r in run_checks(conn, settings) if not r.passed}
    assert failed == {"V15"}


def test_validator_detects_any_difference_from_the_workbook(scratch_db, scratch_settings):
    connection = connect(scratch_db)
    connection.execute("UPDATE retailers SET retailer_name = 'Renamed' WHERE retailer_id = 'R002'")
    connection.close()
    # No field-specific check covers retailer names; X05 still catches the change.
    assert _failed(scratch_db, scratch_settings) == {"X05"}


def test_report_is_deterministic_and_serialisable(conn, settings):
    first, second = build_report(conn, settings), build_report(conn, settings)
    assert first == second
    assert json.loads(json.dumps(first)) == first
    markdown = render_markdown(first)
    assert markdown == render_markdown(second)
    assert first["summary"] == {"checks_total": 24, "checks_passed": 24, "checks_failed": 0, "all_passed": True}
    for fragment in ("24/24 passed", "R001", "R025", "R082", "P007 | 5 litre", "never be presented as real-time"):
        assert fragment in markdown


def test_committed_audit_docs_are_current(conn, settings):
    """docs/data_audit.* must equal a fresh report (regenerate with: python -m app.data.validator)."""
    report = build_report(conn, settings)
    json_path, md_path = settings.docs_dir / "data_audit.json", settings.docs_dir / "data_audit.md"
    assert json.loads(json_path.read_text(encoding="utf-8")) == report
    assert md_path.read_text(encoding="utf-8") == render_markdown(report)
