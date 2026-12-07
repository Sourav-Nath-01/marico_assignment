"""Business facts about the dataset that later phases depend on."""

from __future__ import annotations

from collections import Counter
from datetime import date

import pytest
from pydantic import ValidationError

from app.config import DEFAULT_SNAPSHOT_DATE, get_settings
from app.data.loader import read_readme
from app.data.repository import (
    get_inventory,
    get_inventory_for_retailer,
    get_preferences,
    get_product,
    get_purchase_history,
    latest_order_ages,
    list_products,
    list_retailers,
)
from app.domain.models import (
    InventoryRecord,
    Product,
    StockStatus,
    parse_pack_size,
    stock_status_for_units,
)

SNAPSHOT = date(2026, 11, 20)
LATER = date(2026, 12, 7)  # snapshot + 17 days
DEC_8 = date(2026, 12, 8)  # snapshot + 18 days


def _frequencies(conn) -> dict[str, int]:
    return {r[0]: r[1] for r in conn.execute("SELECT retailer_id, purchase_frequency_days FROM retailer_preferences")}


# --- compliance -----------------------------------------------------------------


def test_do_not_call_retailers(conn):
    dnc = {r.retailer_id for r in list_retailers(conn) if get_preferences(conn, r.retailer_id).do_not_call}
    assert dnc == {"R001", "R025", "R082"}


# --- campaign eligibility formula ------------------------------------------------


@pytest.mark.parametrize("as_of, expected_due", [(SNAPSHOT, 21), (LATER, 85), (DEC_8, 88)])
def test_due_retailers_use_latest_order_age(conn, as_of, expected_due):
    """Counts before do-not-call and other campaign restrictions."""
    ages, freq = latest_order_ages(conn, as_of), _frequencies(conn)
    assert sum(1 for r in freq if ages[r] >= freq[r]) == expected_due


def test_latest_order_age_at_snapshot_is_min_days_since_last_order(conn):
    stored = {r[0]: r[1] for r in conn.execute(
        "SELECT retailer_id, MIN(days_since_last_order_at_snapshot) FROM purchase_history GROUP BY retailer_id")}
    assert latest_order_ages(conn, SNAPSHOT) == stored
    later = latest_order_ages(conn, LATER)
    assert all(later[r] == stored[r] + 17 for r in stored)


def test_any_sku_alternative_gives_materially_different_results(conn):
    """The rejected rule (any single SKU older than the frequency) flags almost every retailer."""
    freq = _frequencies(conn)
    for as_of, expected in ((SNAPSHOT, 99), (LATER, 100)):
        oldest = {r[0]: r[1] for r in conn.execute(
            "SELECT retailer_id, MAX(CAST(julianday(?) - julianday(last_order_date) AS INTEGER)) "
            "FROM purchase_history GROUP BY retailer_id", (as_of.isoformat(),))}
        assert sum(1 for r in freq if oldest[r] >= freq[r]) == expected


# --- products, packs and pricing ----------------------------------------------------


def test_saffola_gold_has_one_litre_and_five_litre_skus(conn):
    gold = {(p.sku_id, p.pack_quantity, p.pack_unit, p.selling_unit)
            for p in list_products(conn) if p.product_name == "Saffola Gold"}
    assert gold == {("P006", 1000, "ml", "1-litre pack"), ("P007", 5000, "ml", "5-litre pack")}
    p007_buyers = conn.execute("SELECT COUNT(DISTINCT retailer_id) FROM purchase_history WHERE sku_id = 'P007'").fetchone()[0]
    assert p007_buyers == 45


def test_readme_unit_rule_omits_the_five_litre_pack(settings):
    rule = read_readme(settings.workbook_path)["Unit rule"]
    assert "1-litre" in rule and "5-litre" not in rule and "5 litre" not in rule


@pytest.mark.parametrize(
    "description, predicate, expected",
    [
        ("Parachute 200 ml", lambda p: p.brand == "Parachute" and p.pack_size == "200 ml", {"P002", "P004", "P005"}),
        ("coconut oil 500 ml", lambda p: p.category == "Coconut oil" and p.pack_size == "500 ml", {"P001", "P018"}),
        ("any 1 litre pack", lambda p: (p.pack_quantity, p.pack_unit) == (1000, "ml"), {"P003", "P006", "P008"}),
        ("Saffola oats", lambda p: p.brand == "Saffola" and "Oats" in p.product_name, {"P009", "P010", "P011"}),
    ],
)
def test_product_mentions_can_be_ambiguous(conn, description, predicate, expected):
    assert {p.sku_id for p in list_products(conn) if predicate(p)} == expected, description


def test_no_box_or_case_conversion_data_exists(conn):
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(products)")}
    assert not any(word in c for c in columns for word in ("box", "case", "carton"))
    assert {p.moq_units for p in list_products(conn)} == {1}


def test_order_value_uses_billing_price_not_mrp(conn):
    product = get_product(conn, "P001")  # Parachute Coconut Oil 500 ml: MRP 220, billing 176
    assert product.order_value_inr(15) == 176 * 15
    assert product.order_value_inr(15) != product.mrp_inr * 15
    with pytest.raises(ValueError):
        product.order_value_inr(0)
    with pytest.raises(TypeError):
        product.order_value_inr(1.5)
    with pytest.raises(TypeError):
        product.order_value_inr(True)


@pytest.mark.parametrize(
    "label, expected",
    [("500 ml", (500, "ml")), ("1 litre", (1000, "ml")), ("5 litre", (5000, "ml")), ("1 kg", (1000, "g")), ("40 g", (40, "g"))],
)
def test_pack_size_parsing(label, expected):
    assert parse_pack_size(label) == expected


@pytest.mark.parametrize("label", ["2 boxes", "1 dozen", "500", "half litre", ""])
def test_pack_size_parsing_rejects_unknown_formats(label):
    with pytest.raises(ValueError):
        parse_pack_size(label)


def _product(pack_size: str, pack_quantity: int, pack_unit: str) -> Product:
    return Product(
        sku_id="PX", brand="Brand", product_name="Product", pack_size=pack_size,
        pack_quantity=pack_quantity, pack_unit=pack_unit, category="Category",
        mrp_inr=100, distributor_billing_price_inr=80, selling_unit="piece", moq_units=1,
    )


@pytest.mark.parametrize(
    "pack_size, quantity, unit",
    [("500 ml", 500, "ml"), ("1 litre", 1000, "ml"), ("5 litre", 5000, "ml"), ("1 kg", 1000, "g")],
)
def test_product_accepts_consistent_pack_fields(pack_size, quantity, unit):
    product = _product(pack_size, quantity, unit)
    assert (product.pack_size, product.pack_quantity, product.pack_unit) == (pack_size, quantity, unit)


@pytest.mark.parametrize(
    "pack_size, quantity, unit",
    [
        ("1 litre", 1, "ml"),      # litre not converted
        ("5 litre", 1000, "ml"),   # wrong amount
        ("500 ml", 500, "g"),      # wrong unit
        ("1 kg", 1, "g"),
        ("2 boxes", 2, "g"),       # unparseable label
    ],
)
def test_product_rejects_inconsistent_pack_fields(pack_size, quantity, unit):
    with pytest.raises(ValidationError):
        _product(pack_size, quantity, unit)


def test_every_catalogue_product_has_consistent_pack_fields(conn):
    for product in list_products(conn):  # models are re-validated on read
        assert parse_pack_size(product.pack_size) == (product.pack_quantity, product.pack_unit)


def _inventory(units: int, status: str) -> InventoryRecord:
    return InventoryRecord(distributor_id="D001", sku_id="P001", snapshot_available_units=units,
                           stock_status=status, snapshot_date=SNAPSHOT)


@pytest.mark.parametrize("units, status", [(0, "Out of stock"), (1, "Low stock"), (15, "Low stock"), (16, "Available")])
def test_inventory_record_accepts_valid_stock_status(units, status):
    assert _inventory(units, status).stock_status == StockStatus(status)
    assert stock_status_for_units(units) == StockStatus(status)


@pytest.mark.parametrize(
    "units, status",
    [(0, "Low stock"), (16, "Low stock"), (15, "Available"), (1, "Available"), (0, "Available"), (3, "Out of stock")],
)
def test_inventory_record_rejects_invalid_stock_status(units, status):
    with pytest.raises(ValidationError):
        _inventory(units, status)


# --- inventory: mapped distributor, snapshot semantics ---------------------------------


def test_inventory_lookup_uses_the_mapped_distributor(conn):
    r041 = get_inventory_for_retailer(conn, "R041", "P006")  # R041 -> D005, both Saffola Gold packs at 0
    assert (r041.distributor_id, r041.snapshot_available_units, r041.stock_status) == ("D005", 0, StockStatus.OUT_OF_STOCK)
    assert get_inventory_for_retailer(conn, "R041", "P007").snapshot_available_units == 0
    assert get_inventory_for_retailer(conn, "R001", "P006").snapshot_available_units == 13  # D001
    # D009: only 1 x 1-litre but 28 x 5-litre - "10 litres" cannot be 10 x 1-litre here.
    assert get_inventory_for_retailer(conn, "R081", "P006").snapshot_available_units == 1
    assert get_inventory_for_retailer(conn, "R081", "P007").snapshot_available_units == 28
    assert get_inventory_for_retailer(conn, "R999", "P006") is None


def test_inventory_is_a_dated_snapshot(conn):
    dates = {r[0] for r in conn.execute("SELECT DISTINCT snapshot_date FROM distributor_inventory")}
    assert dates == {"2026-11-20"}
    record = get_inventory(conn, "D001", "P001")
    assert record.snapshot_date == SNAPSHOT and record.snapshot_available_units == 134


def test_stock_status_bands(conn):
    bands = {r[0]: (r[1], r[2], r[3]) for r in conn.execute(
        "SELECT stock_status, COUNT(*), MIN(snapshot_available_units), MAX(snapshot_available_units) "
        "FROM distributor_inventory GROUP BY stock_status")}
    assert bands == {"Out of stock": (16, 0, 0), "Low stock": (43, 1, 15), "Available": (141, 16, 180)}


def test_each_distributor_serves_ten_retailers_and_stocks_the_full_catalogue(conn):
    per_distributor = Counter(r.distributor_id for r in list_retailers(conn))
    assert per_distributor == {f"D{i:03d}": 10 for i in range(1, 11)}
    rows = conn.execute("SELECT distributor_id, COUNT(*) FROM distributor_inventory GROUP BY distributor_id").fetchall()
    assert {r[0]: r[1] for r in rows} == {f"D{i:03d}": 20 for i in range(1, 11)}


# --- purchase history semantics ------------------------------------------------------


def test_purchase_history_is_one_summary_row_per_retailer_sku(conn):
    total, pairs = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT retailer_id || '|' || sku_id) FROM purchase_history").fetchone()
    assert total == pairs == 1000
    assert len(get_purchase_history(conn, "R039")) == 10


def test_historical_quantities_can_exceed_snapshot_stock(conn):
    exceeding = conn.execute(
        "SELECT COUNT(*) FROM purchase_history h JOIN retailers r USING (retailer_id) "
        "JOIN distributor_inventory i ON i.distributor_id = r.distributor_id AND i.sku_id = h.sku_id "
        "WHERE h.last_order_quantity_units > i.snapshot_available_units").fetchone()[0]
    assert exceeding == 174


def test_cross_sell_tags_are_not_reliable_facts(conn):
    gold_replenishment_without_gold = conn.execute(
        "SELECT COUNT(*) FROM retailer_preferences p WHERE p.cross_sell_tag = 'Saffola Gold replenishment' "
        "AND NOT EXISTS (SELECT 1 FROM purchase_history h WHERE h.retailer_id = p.retailer_id "
        "AND h.sku_id IN ('P006', 'P007'))").fetchone()[0]
    oats_cross_sell_already_buying = conn.execute(
        "SELECT COUNT(*) FROM retailer_preferences p WHERE p.cross_sell_tag = 'Saffola Oats cross-sell' "
        "AND EXISTS (SELECT 1 FROM purchase_history h WHERE h.retailer_id = p.retailer_id "
        "AND h.sku_id IN ('P009', 'P010', 'P011'))").fetchone()[0]
    assert gold_replenishment_without_gold == 4
    assert oats_cross_sell_already_buying == 13


def test_retailer_names_are_not_unique_even_within_a_city(conn):
    same_city = conn.execute(
        "SELECT retailer_id FROM retailers WHERE retailer_name = 'City Traders' AND city = 'Hyderabad' "
        "ORDER BY retailer_id").fetchall()
    assert [r[0] for r in same_city] == ["R053", "R073"]


# --- configuration: business date ---------------------------------------------------------


def test_business_date_defaults_to_the_snapshot(monkeypatch):
    for name in ("MARICO_SNAPSHOT_DATE", "MARICO_BUSINESS_DATE"):
        monkeypatch.delenv(name, raising=False)
    settings = get_settings()
    assert settings.snapshot_date == settings.business_date == DEFAULT_SNAPSHOT_DATE == SNAPSHOT
    assert settings.inventory_age_days == 0


def test_business_date_is_configurable(monkeypatch):
    monkeypatch.delenv("MARICO_SNAPSHOT_DATE", raising=False)
    monkeypatch.setenv("MARICO_BUSINESS_DATE", "2026-12-07")
    settings = get_settings()
    assert settings.business_date == LATER
    assert settings.inventory_age_days == 17  # stock stays a 17-day-old snapshot


@pytest.mark.parametrize("value", ["2026-11-19", "07/12/2026"])
def test_invalid_business_dates_are_rejected(monkeypatch, value):
    monkeypatch.delenv("MARICO_SNAPSHOT_DATE", raising=False)
    monkeypatch.setenv("MARICO_BUSINESS_DATE", value)
    with pytest.raises(ValueError):
        get_settings()
