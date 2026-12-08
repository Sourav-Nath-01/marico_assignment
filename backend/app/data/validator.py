"""Validate the loaded database against the source workbook and write the audit.

Produces two files from the same data, with no timestamps so they are
reproducible and diff-friendly:

* ``docs/data_audit.json`` - machine-readable report;
* ``docs/data_audit.md``   - human-readable report.

Checks V01-V18 are the required Phase 1 validations; X01-X06 are additional
integrity checks. "Observations" are computed facts that later phases must
respect; they are reported, not pass/fail.

Usage: ``python -m app.data.validator [--check-only]`` (exit code 1 if any check fails).
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path
from typing import Any

from app.config import Settings, get_settings
from app.data.loader import (
    COLUMN_MAPPING,
    SCHEMA_FILES_LABEL,
    SCHEMA_VERSION,
    SOURCE_SHEETS,
    TABLES,
    WorkbookFormatError,
    parse_workbook,
    read_readme,
    read_workbook,
    rows_for_dataset,
    schema_matches,
    sha256_file,
)
from app.data.repository import connect, get_metadata, latest_order_ages, list_products
from app.domain.models import LOW_STOCK_MAX_UNITS

EXPECTED_ROW_COUNTS = {
    "retailers": 100,
    "products": 20,
    "purchase_history": 1000,
    "distributor_inventory": 200,
    "retailer_preferences": 100,
    "call_scenarios": 19,
}
EXPECTED_HISTORY_ROWS_PER_RETAILER = 10
EXPECTED_DO_NOT_CALL = ("R001", "R025", "R082")
# Dates for which campaign "due" counts are reported (plus the configured business date).
DUE_REFERENCE_DATES = (date(2026, 11, 20), date(2026, 12, 7), date(2026, 12, 8))

LATEST_ORDER_AGE_FORMULA = (
    "LatestOrderAge(r, D) = MIN over r's supplied retailer-SKU records of (D - last_order_date) in days "
    "= MIN(Days_Since_Last_Order) + (D - 2026-11-20). "
    "Retailer r is due on business date D iff LatestOrderAge(r, D) >= Purchase_Frequency_Days(r)."
)
LATEST_ORDER_AGE_CAVEAT = (
    "Purchase_History holds one summary record per retailer-SKU (10 SKUs per retailer), not a complete "
    "order ledger, so LatestOrderAge is the age of the latest recorded SKU purchase in the supplied "
    "history - not necessarily the retailer's latest overall purchase."
)


@dataclass(frozen=True)
class CheckResult:
    check_id: str
    name: str
    passed: bool
    detail: str


def _one(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> Any:
    return conn.execute(sql, params).fetchone()[0]


def _duplicates(values: list[Any]) -> list[Any]:
    return sorted(v for v, n in Counter(values).items() if n > 1)


# --------------------------------------------------------------------------
# Checks
# --------------------------------------------------------------------------


def run_checks(conn: sqlite3.Connection, settings: Settings) -> list[CheckResult]:
    raw = read_workbook(settings.workbook_path)
    results: list[CheckResult] = []

    def check(check_id: str, name: str, passed: bool, detail: str) -> None:
        results.append(CheckResult(check_id, name, bool(passed), detail))

    # V01-V06 row counts ----------------------------------------------------
    labels = {
        "retailers": ("V01", "100 retailers"),
        "products": ("V02", "20 products"),
        "purchase_history": ("V03", "1,000 purchase-history rows"),
        "distributor_inventory": ("V04", "200 distributor inventory records"),
        "retailer_preferences": ("V05", "100 retailer preferences"),
        "call_scenarios": ("V06", "19 call scenarios"),
    }
    for table, expected in EXPECTED_ROW_COUNTS.items():
        check_id, name = labels[table]
        actual = _one(conn, f"SELECT COUNT(*) FROM {table}")
        sheet = COLUMN_MAPPING[table][0]
        source = len(raw[sheet])
        check(check_id, name, actual == expected == source,
              f"database {actual}, workbook sheet {sheet} {source}, expected {expected}")

    # V07 unique retailer and SKU IDs (workbook and database) ---------------
    dup_retailers = _duplicates([r["Retailer_ID"] for r in raw["Retailer_Master"]])
    dup_skus = _duplicates([r["SKU_ID"] for r in raw["Product_Master"]])
    db_unique = (
        _one(conn, "SELECT COUNT(*) = COUNT(DISTINCT retailer_id) FROM retailers")
        and _one(conn, "SELECT COUNT(*) = COUNT(DISTINCT sku_id) FROM products")
    )
    check("V07", "Unique retailer IDs and SKU IDs", not dup_retailers and not dup_skus and db_unique,
          f"workbook duplicates: retailers {dup_retailers or 'none'}, SKUs {dup_skus or 'none'}; "
          f"database keys unique: {bool(db_unique)}")

    # V08 unique distributor-SKU inventory pairs -----------------------------
    dup_pairs = _duplicates([(r["Distributor_ID"], r["SKU_ID"]) for r in raw["Distributor_Inventory"]])
    db_pairs_unique = _one(
        conn, "SELECT COUNT(*) = (SELECT COUNT(*) FROM (SELECT DISTINCT distributor_id, sku_id "
              "FROM distributor_inventory)) FROM distributor_inventory")
    check("V08", "Unique distributor-SKU inventory combinations", not dup_pairs and db_pairs_unique,
          f"workbook duplicate pairs: {dup_pairs or 'none'}; database pairs unique: {bool(db_pairs_unique)}")

    # V09 foreign keys ---------------------------------------------------------
    fk_enabled = _one(conn, "PRAGMA foreign_keys") == 1
    fk_violations = conn.execute("PRAGMA foreign_key_check").fetchall()
    orphan_sql = {
        "retailers.distributor_id": "SELECT COUNT(*) FROM retailers r LEFT JOIN distributors d USING (distributor_id) WHERE d.distributor_id IS NULL",
        "retailer_preferences.retailer_id": "SELECT COUNT(*) FROM retailer_preferences p LEFT JOIN retailers r USING (retailer_id) WHERE r.retailer_id IS NULL",
        "purchase_history.retailer_id": "SELECT COUNT(*) FROM purchase_history h LEFT JOIN retailers r USING (retailer_id) WHERE r.retailer_id IS NULL",
        "purchase_history.sku_id": "SELECT COUNT(*) FROM purchase_history h LEFT JOIN products p USING (sku_id) WHERE p.sku_id IS NULL",
        "distributor_inventory.distributor_id": "SELECT COUNT(*) FROM distributor_inventory i LEFT JOIN distributors d USING (distributor_id) WHERE d.distributor_id IS NULL",
        "distributor_inventory.sku_id": "SELECT COUNT(*) FROM distributor_inventory i LEFT JOIN products p USING (sku_id) WHERE p.sku_id IS NULL",
    }
    orphans = {k: _one(conn, sql) for k, sql in orphan_sql.items()}
    check("V09", "All foreign keys valid", fk_enabled and not fk_violations and not any(orphans.values()),
          f"PRAGMA foreign_keys={'ON' if fk_enabled else 'OFF'}; foreign_key_check violations: "
          f"{len(fk_violations)}; orphan rows: {sum(orphans.values())} across {len(orphans)} relationships")

    # V10 exactly 10 history rows (and 10 distinct SKUs) per retailer ------------
    per_retailer = conn.execute(
        "SELECT r.retailer_id, COUNT(h.history_record_id) AS n, COUNT(DISTINCT h.sku_id) AS skus "
        "FROM retailers r LEFT JOIN purchase_history h USING (retailer_id) GROUP BY r.retailer_id").fetchall()
    bad = [r["retailer_id"] for r in per_retailer
           if not (r["n"] == r["skus"] == EXPECTED_HISTORY_ROWS_PER_RETAILER)]
    check("V10", "Exactly 10 purchase-history summary records per retailer", not bad,
          f"{len(per_retailer) - len(bad)}/{len(per_retailer)} retailers have exactly "
          f"{EXPECTED_HISTORY_ROWS_PER_RETAILER} rows covering {EXPECTED_HISTORY_ROWS_PER_RETAILER} distinct SKUs"
          + (f"; exceptions: {bad[:10]}" if bad else ""))

    # V11 exactly one preference record per retailer ----------------------------
    missing_prefs = [r[0] for r in conn.execute(
        "SELECT r.retailer_id FROM retailers r LEFT JOIN retailer_preferences p USING (retailer_id) "
        "WHERE p.retailer_id IS NULL")]
    pref_count = _one(conn, "SELECT COUNT(*) FROM retailer_preferences")
    retailer_count = _one(conn, "SELECT COUNT(*) FROM retailers")
    check("V11", "Each retailer has exactly one preference record",
          not missing_prefs and pref_count == retailer_count,
          f"{pref_count} preference rows for {retailer_count} retailers (primary key allows at most one); "
          f"retailers without preferences: {missing_prefs or 'none'}")

    # V12 inventory SKUs belong to the catalogue --------------------------------
    unknown_skus = [r[0] for r in conn.execute(
        "SELECT DISTINCT sku_id FROM distributor_inventory WHERE sku_id NOT IN (SELECT sku_id FROM products)")]
    check("V12", "Every inventory SKU belongs to the product catalogue", not unknown_skus,
          f"inventory SKUs outside Product_Master: {unknown_skus or 'none'}")

    # V13 stock quantity / status consistency -----------------------------------
    # Row-level rule (same bands as the schema CHECK and the domain model), so it
    # still catches rows written with CHECK constraints bypassed and never passes
    # merely because a status category is absent.
    invalid_stock = conn.execute(
        "SELECT distributor_id, sku_id, snapshot_available_units, stock_status FROM distributor_inventory "
        "WHERE NOT ((stock_status = 'Out of stock' AND snapshot_available_units = 0) "
        "        OR (stock_status = 'Low stock' AND snapshot_available_units BETWEEN 1 AND ?) "
        "        OR (stock_status = 'Available' AND snapshot_available_units >= ?)) "
        "ORDER BY distributor_id, sku_id",
        (LOW_STOCK_MAX_UNITS, LOW_STOCK_MAX_UNITS + 1)).fetchall()
    bands = {r["stock_status"]: (r["n"], r["lo"], r["hi"]) for r in conn.execute(
        "SELECT stock_status, COUNT(*) AS n, MIN(snapshot_available_units) AS lo, "
        "MAX(snapshot_available_units) AS hi FROM distributor_inventory GROUP BY stock_status")}
    check("V13", "Stock quantity and stock status are consistent", not invalid_stock,
          f"rule: 0 = Out of stock, 1-{LOW_STOCK_MAX_UNITS} = Low stock, >= {LOW_STOCK_MAX_UNITS + 1} = Available; "
          f"rows violating it: {len(invalid_stock)}"
          + (f" e.g. {[tuple(r) for r in invalid_stock[:5]]}" if invalid_stock else "")
          + "; observed: " + "; ".join(f"{s} {n} rows ({lo}-{hi} units)" for s, (n, lo, hi) in sorted(bands.items())))

    # V14 positive pricing and MOQ ------------------------------------------------
    bad_prices = [r[0] for r in conn.execute(
        "SELECT sku_id FROM products WHERE mrp_inr <= 0 OR distributor_billing_price_inr <= 0 "
        "OR distributor_billing_price_inr > mrp_inr OR moq_units < 1")]
    check("V14", "Valid positive pricing and MOQ values", not bad_prices,
          f"products with non-positive price, billing price above MRP or MOQ < 1: {bad_prices or 'none'}")

    # V15 order value uses Distributor_Billing_Price_INR -------------------------
    wrong: list[Any] = []
    try:
        for product in list_products(conn):
            for qty in sorted({1, product.moq_units, 10}):
                if product.order_value_inr(qty) != product.distributor_billing_price_inr * qty:
                    wrong.append((product.sku_id, qty))
    except (ValueError, TypeError) as exc:  # includes pydantic ValidationError
        wrong.append(f"products could not be read as valid domain models: {exc.__class__.__name__}")
    distinguishable = _one(conn, "SELECT COUNT(*) FROM products WHERE distributor_billing_price_inr < mrp_inr")
    check("V15", "Price calculations use Distributor_Billing_Price_INR", not wrong,
          f"Product.order_value_inr(q) == Distributor_Billing_Price_INR x q for every SKU "
          f"(mismatches: {wrong or 'none'}); billing price differs from MRP for {distinguishable} SKUs, "
          "so accidental use of MRP would be detected")

    # V16 do-not-call flags imported correctly ------------------------------------
    source_flags = {r["Retailer_ID"]: r["Do_Not_Call_Flag"] for r in raw["Retailer_Preferences"]}
    db_flags = {r[0]: r[1] for r in conn.execute("SELECT retailer_id, do_not_call FROM retailer_preferences")}
    invalid = sorted(k for k, v in source_flags.items() if v not in ("Yes", "No"))
    flag_mismatch = sorted(k for k in source_flags.keys() | db_flags.keys()
                           if (source_flags.get(k) == "Yes") != (db_flags.get(k) == 1))
    dnc = tuple(sorted(k for k, v in db_flags.items() if v == 1))
    check("V16", "Do-not-call flags correctly imported",
          not invalid and not flag_mismatch and dnc == EXPECTED_DO_NOT_CALL,
          f"do-not-call retailers in database: {list(dnc)} (expected {list(EXPECTED_DO_NOT_CALL)}); "
          f"source/database mismatches: {flag_mismatch or 'none'}; invalid source values: {invalid or 'none'}")

    # V17 purchase-history dates agree with the snapshot date --------------------
    snapshot = settings.snapshot_date.isoformat()
    history_off = _one(conn, "SELECT COUNT(*) FROM purchase_history WHERE "
                             "date(last_order_date, '+' || days_since_last_order_at_snapshot || ' days') != ?",
                       (snapshot,))
    future = _one(conn, "SELECT COUNT(*) FROM purchase_history WHERE last_order_date > ?", (snapshot,))
    inventory_dates = [r[0] for r in conn.execute("SELECT DISTINCT snapshot_date FROM distributor_inventory")]
    check("V17", "Purchase-history dates agree with the 2026-11-20 snapshot",
          history_off == 0 and future == 0 and inventory_dates == [snapshot],
          f"rows where Order_Date + Days_Since_Last_Order != {snapshot}: {history_off}; "
          f"orders after the snapshot: {future}; inventory snapshot dates: {inventory_dates}")

    # V18 retailer -> distributor mapping preserved -------------------------------
    source_map = {r["Retailer_ID"]: r["Distributor_ID"] for r in raw["Retailer_Master"]}
    db_map = {r[0]: r[1] for r in conn.execute("SELECT retailer_id, distributor_id FROM retailers")}
    map_mismatch = sorted(k for k in source_map.keys() | db_map.keys() if source_map.get(k) != db_map.get(k))
    check("V18", "Retailer-to-distributor mapping preserved", not map_mismatch and len(db_map) == len(source_map),
          f"{len(db_map)} retailers mapped to {len(set(db_map.values()))} distributors; "
          f"mismatches with Retailer_Master: {map_mismatch or 'none'}")

    # X01 source workbook integrity -------------------------------------------------
    metadata = get_metadata(conn)
    current_sha = sha256_file(settings.workbook_path)
    check("X01", "Database was loaded from the current, unmodified workbook",
          metadata.get("source_workbook_sha256") == current_sha,
          f"workbook sha256 {current_sha}; sha256 recorded at load {metadata.get('source_workbook_sha256')}")

    # X02 language consistency between sheets -----------------------------------------
    lang_mismatch = [r[0] for r in conn.execute(
        "SELECT r.retailer_id FROM retailers r JOIN retailer_preferences p USING (retailer_id) "
        "WHERE r.preferred_language != p.preferred_language")]
    check("X02", "Preferred language agrees between Retailer_Master and Retailer_Preferences",
          not lang_mismatch, f"mismatches: {lang_mismatch or 'none'}")

    # X03 mapped distributor carries every catalogue SKU --------------------------------
    gaps = _one(conn, "SELECT COUNT(*) FROM retailers r CROSS JOIN products p LEFT JOIN distributor_inventory i "
                      "ON i.distributor_id = r.distributor_id AND i.sku_id = p.sku_id WHERE i.sku_id IS NULL")
    check("X03", "Each retailer's mapped distributor has an inventory record for every SKU", gaps == 0,
          f"missing retailer x SKU inventory records at the mapped distributor: {gaps}")

    # X04 preferred brands exist in the catalogue ----------------------------------
    unknown_brands = sorted({r[0] for r in conn.execute(
        "SELECT j.value FROM retailer_preferences p, json_each(p.preferred_brands) j "
        "WHERE j.value NOT IN (SELECT brand FROM products)")})
    check("X04", "Preferred brands exist in the product catalogue", not unknown_brands,
          f"unknown brands: {unknown_brands or 'none'}")

    # X05 database content is an exact image of the workbook ------------------------
    try:
        expected_rows = rows_for_dataset(parse_workbook(raw))
        differences = {}
        for spec in TABLES:
            actual = set(map(tuple, conn.execute(f"SELECT {', '.join(spec.columns)} FROM {spec.name}")))
            wanted = set(expected_rows[spec.name])
            if actual != wanted:
                differences[spec.name] = f"{len(actual - wanted)} unexpected, {len(wanted - actual)} missing"
        detail = f"tables differing from the workbook: {differences or 'none'}"
    except WorkbookFormatError as exc:
        differences, detail = {"workbook": "unparseable"}, f"workbook could not be parsed: {exc}"
    check("X05", "Database content exactly matches the parsed workbook", not differences, detail)

    # X06 the live database really has the current schema (constraints included) ----
    version = _one(conn, "PRAGMA user_version")
    check("X06", f"Database schema is exactly schema version {SCHEMA_VERSION} ({SCHEMA_FILES_LABEL})",
          schema_matches(conn),
          f"user_version {version} (expected {SCHEMA_VERSION}); tables, indexes, triggers and constraints "
          f"compared object by object with a reference database built from {SCHEMA_FILES_LABEL}")

    return results


# --------------------------------------------------------------------------
# Observations
# --------------------------------------------------------------------------


def _history_skus(conn: sqlite3.Connection) -> dict[str, set[str]]:
    result: dict[str, set[str]] = defaultdict(set)
    for retailer_id, sku_id in conn.execute("SELECT retailer_id, sku_id FROM purchase_history"):
        result[retailer_id].add(sku_id)
    return result


def _due_counts(conn: sqlite3.Connection, as_of: date) -> dict[str, Any]:
    latest = latest_order_ages(conn, as_of)
    oldest = {r[0]: r[1] for r in conn.execute(
        "SELECT retailer_id, MAX(CAST(julianday(?) - julianday(last_order_date) AS INTEGER)) "
        "FROM purchase_history GROUP BY retailer_id", (as_of.isoformat(),))}
    freq = {r[0]: r[1] for r in conn.execute("SELECT retailer_id, purchase_frequency_days FROM retailer_preferences")}
    due = sorted(r for r in freq if r in latest and latest[r] >= freq[r])
    return {
        "as_of": as_of.isoformat(),
        "due_retailers": len(due),
        "due_retailers_if_strict_greater_than": sum(1 for r in freq if r in latest and latest[r] > freq[r]),
        "rejected_alternative_any_sku_age_gte_frequency": sum(1 for r in freq if r in oldest and oldest[r] >= freq[r]),
        "due_retailer_ids": due,
    }


def _readme_claims(settings: Settings, conn: sqlite3.Connection) -> dict[str, Any]:
    readme = read_readme(settings.workbook_path)
    records = readme.get("Records", "")

    def claimed(pattern: str) -> int | None:
        match = re.search(pattern, records)
        return int(match.group(1).replace(",", "")) if match else None

    claims = []
    for label, pattern, table in (
        ("retailers", r"([\d,]+)\s+retailers", "retailers"),
        ("SKUs", r"([\d,]+)\s+SKUs", "products"),
        ("purchase-history rows", r"([\d,]+)\s+purchase-history rows", "purchase_history"),
        ("distributor-SKU inventory rows", r"([\d,]+)\s+distributor-SKU inventory rows", "distributor_inventory"),
        ("preference rows", r"([\d,]+)\s+preference rows", "retailer_preferences"),
        ("test scenarios", r"([\d,]+)\s+test scenarios", "call_scenarios"),
    ):
        actual = _one(conn, f"SELECT COUNT(*) FROM {table}")
        value = claimed(pattern)
        claims.append({"item": label, "readme": value, "actual": actual, "consistent": value == actual})

    known = set(SOURCE_SHEETS) | {h for headers in SOURCE_SHEETS.values() for h in headers}
    referenced = sorted({t for text in readme.values() for t in re.findall(r"\b[A-Z][A-Za-z]*(?:_[A-Za-z]+)+\b", text)})
    gold = [dict(r) for r in conn.execute(
        "SELECT sku_id, pack_size, selling_unit FROM products WHERE product_name = 'Saffola Gold' ORDER BY sku_id")]
    return {
        "record_counts": claims,
        "unit_rule_text": readme.get("Unit rule", ""),
        "saffola_gold_skus_in_catalogue": gold,
        "unit_rule_consistent": len(gold) <= 1,
        "readme_names_not_found_in_workbook": [t for t in referenced if t not in known],
    }


def collect_observations(conn: sqlite3.Connection, settings: Settings) -> dict[str, Any]:
    products = {p.sku_id: p for p in list_products(conn)}
    history = _history_skus(conn)
    obs: dict[str, Any] = {}

    obs["do_not_call_retailers"] = [dict(r) for r in conn.execute(
        "SELECT r.retailer_id, r.retailer_name, r.city, r.distributor_id FROM retailers r "
        "JOIN retailer_preferences p USING (retailer_id) WHERE p.do_not_call = 1 ORDER BY r.retailer_id")]

    gold = [p for p in products.values() if p.product_name == "Saffola Gold"]
    obs["saffola_gold"] = {
        "skus": [{"sku_id": p.sku_id, "pack_size": p.pack_size, "selling_unit": p.selling_unit,
                  "billing_price_inr": p.distributor_billing_price_inr} for p in gold],
        "retailers_with_history": {p.sku_id: sum(1 for s in history.values() if p.sku_id in s) for p in gold},
        "retailers_with_both_packs": sum(1 for s in history.values() if all(p.sku_id in s for p in gold)),
        "rule": "If a retailer asks for N litres without naming the pack, ask which pack (1-litre or 5-litre); "
                "never convert litres to packs by assumption.",
    }

    obs["readme_vs_data"] = _readme_claims(settings, conn)

    def groups(key) -> list[dict[str, Any]]:
        buckets: dict[Any, list[str]] = defaultdict(list)
        for p in products.values():
            buckets[key(p)].append(p.sku_id)
        return [{"key": " / ".join(map(str, k)) if isinstance(k, tuple) else str(k),
                 "skus": [f"{s} {products[s].display_name}" for s in sorted(v)]}
                for k, v in sorted(buckets.items(), key=lambda kv: str(kv[0])) if len(v) > 1]

    obs["sku_ambiguity"] = {
        "same_product_name_multiple_packs": groups(lambda p: p.product_name),
        "same_brand_same_pack_size": groups(lambda p: (p.brand, p.pack_size)),
        "same_category_same_pack_size_different_brands": [
            g for g in groups(lambda p: (p.category, p.pack_size))
            if len({products[s.split()[0]].brand for s in g["skus"]}) > 1],
    }

    def sku_where(pred) -> set[str]:
        return {s for s, p in products.items() if pred(p)}

    parachute_200 = sku_where(lambda p: p.product_name == "Parachute Coconut Oil" and p.pack_size == "200 ml")
    saffola_gold = sku_where(lambda p: p.product_name == "Saffola Gold")
    saffola_oats = sku_where(lambda p: p.brand == "Saffola" and "Oats" in p.product_name)
    livon_setwet = sku_where(lambda p: p.brand in ("Livon", "Set Wet"))
    tags: dict[str, list[str]] = defaultdict(list)
    for retailer_id, tag in conn.execute("SELECT retailer_id, cross_sell_tag FROM retailer_preferences"):
        tags[tag].append(retailer_id)
    tag_checks = {
        "Parachute 200 ml to 500 ml trade-up": ("retailers_without_parachute_200ml_history", lambda s: not s & parachute_200),
        "Saffola Gold replenishment": ("retailers_without_any_saffola_gold_history", lambda s: not s & saffola_gold),
        "Saffola Oats cross-sell": ("retailers_already_buying_saffola_oats", lambda s: bool(s & saffola_oats)),
        "Livon / Set Wet personal care cross-sell": ("retailers_already_buying_livon_or_set_wet", lambda s: bool(s & livon_setwet)),
    }
    tag_rows = []
    for tag, members in sorted(tags.items()):
        row: dict[str, Any] = {"tag": tag, "retailers": len(members)}
        if tag in tag_checks:
            metric, pred = tag_checks[tag]
            row["metric"] = metric
            row["count"] = sum(1 for r in members if pred(history[r]))
        tag_rows.append(row)
    brands_bought = {r: {products[s].brand for s in skus} for r, skus in history.items()}
    pref_not_bought = sum(
        1 for r, brands in conn.execute("SELECT retailer_id, preferred_brands FROM retailer_preferences")
        if set(json.loads(brands)) - brands_bought.get(r, set()))
    obs["cross_sell_tags"] = {
        "tags": tag_rows,
        "retailers_with_a_preferred_brand_never_purchased": pref_not_bought,
        "rule": "Cross-sell tags are unverified historical hints: validate against purchase history and stock "
                "before use, and never state them to a retailer as fact.",
    }

    dates = conn.execute("SELECT MIN(last_order_date), MAX(last_order_date) FROM purchase_history").fetchone()
    obs["purchase_history_shape"] = {
        "rows": _one(conn, "SELECT COUNT(*) FROM purchase_history"),
        "distinct_retailer_sku_pairs": _one(conn, "SELECT COUNT(*) FROM (SELECT DISTINCT retailer_id, sku_id FROM purchase_history)"),
        "last_order_date_range": [dates[0], dates[1]],
        "quantity_range_units": list(conn.execute(
            "SELECT MIN(last_order_quantity_units), MAX(last_order_quantity_units) FROM purchase_history").fetchone()),
        "rule": "Each row is a retailer-SKU purchase summary, not an order transaction: Transaction_ID does not "
                "group order lines, and there are no delivered quantities or prices paid. Historical quantities "
                "do not describe the retailer's current shelf stock.",
    }

    obs["history_vs_snapshot_stock"] = {
        "rows_last_order_qty_exceeds_snapshot_stock_at_mapped_distributor": _one(conn,
            "SELECT COUNT(*) FROM purchase_history h JOIN retailers r USING (retailer_id) "
            "JOIN distributor_inventory i ON i.distributor_id = r.distributor_id AND i.sku_id = h.sku_id "
            "WHERE h.last_order_quantity_units > i.snapshot_available_units"),
        "rows_sku_out_of_stock_at_mapped_distributor": _one(conn,
            "SELECT COUNT(*) FROM purchase_history h JOIN retailers r USING (retailer_id) "
            "JOIN distributor_inventory i ON i.distributor_id = r.distributor_id AND i.sku_id = h.sku_id "
            "WHERE i.snapshot_available_units = 0"),
        "retailers_with_a_usual_sku_out_of_stock": _one(conn,
            "SELECT COUNT(DISTINCT h.retailer_id) FROM purchase_history h JOIN retailers r USING (retailer_id) "
            "JOIN distributor_inventory i ON i.distributor_id = r.distributor_id AND i.sku_id = h.sku_id "
            "WHERE i.snapshot_available_units = 0"),
        "distributor_sku_cells_where_mapped_monthly_demand_exceeds_stock": _one(conn,
            "SELECT COUNT(*) FROM (SELECT i.distributor_id, i.sku_id, i.snapshot_available_units AS stock, "
            "SUM(h.average_monthly_quantity_units) AS demand FROM distributor_inventory i "
            "JOIN retailers r ON r.distributor_id = i.distributor_id "
            "JOIN purchase_history h ON h.retailer_id = r.retailer_id AND h.sku_id = i.sku_id "
            "GROUP BY i.distributor_id, i.sku_id) WHERE demand > stock"),
    }

    obs["out_of_stock"] = [
        {"distributor_id": r[0], "sku_id": r[1], "product": products[r[1]].display_name}
        for r in conn.execute("SELECT distributor_id, sku_id FROM distributor_inventory "
                              "WHERE snapshot_available_units = 0 ORDER BY distributor_id, sku_id")]

    due_dates = sorted(set(DUE_REFERENCE_DATES) | {settings.business_date})
    obs["campaign_due"] = {
        "formula": LATEST_ORDER_AGE_FORMULA,
        "caveat": LATEST_ORDER_AGE_CAVEAT,
        "note": "Counts are before do-not-call, calling-window and other campaign restrictions. "
                "Retailer-level eligibility only; SKU-level recommendation ranking is a separate concern. "
                "The rejected alternative (any single SKU older than the frequency) flags almost every retailer.",
        "by_date": [_due_counts(conn, d) for d in due_dates],
    }

    name_groups = conn.execute(
        "SELECT retailer_name, COUNT(*) AS n, COUNT(DISTINCT city) AS cities, group_concat(retailer_id || ' ' || city, ', ') AS members "
        "FROM retailers GROUP BY retailer_name HAVING n > 1 ORDER BY retailer_name").fetchall()
    obs["retailer_name_collisions"] = {
        "shared_names": len(name_groups),
        "retailers_affected": sum(r["n"] for r in name_groups),
        "same_city_collisions": [{"name": r["retailer_name"], "members": r["members"]}
                                 for r in name_groups if r["cities"] < r["n"]],
        "rule": "Identify retailers by Retailer_ID / contact, never by name.",
    }

    obs["distributor_mapping"] = {
        "retailers_per_distributor": {r[0]: r[1] for r in conn.execute(
            "SELECT distributor_id, COUNT(*) FROM retailers GROUP BY distributor_id ORDER BY distributor_id")},
        "max_states_served_by_one_distributor": _one(conn,
            "SELECT MAX(n) FROM (SELECT COUNT(DISTINCT state) AS n FROM retailers GROUP BY distributor_id)"),
        "rule": "The mapping is not geographic; always use Retailer_Master.Distributor_ID for stock checks.",
    }

    obs["pricing"] = {
        "billing_price_to_mrp_ratios": sorted({round(p.distributor_billing_price_inr / p.mrp_inr, 4)
                                               for p in products.values()}),
        "selling_units": dict(Counter(p.selling_unit for p in products.values()).most_common()),
        "moq_values": sorted({p.moq_units for p in products.values()}),
        "case_or_box_pack_data_present": False,
    }

    obs["languages"] = {r[0]: r[1] for r in conn.execute(
        "SELECT preferred_language, COUNT(*) FROM retailers GROUP BY preferred_language ORDER BY COUNT(*) DESC, preferred_language")}

    brief_skus = {
        "Parachute Coconut Oil 500 ml": sku_where(lambda p: p.product_name == "Parachute Coconut Oil" and p.pack_size == "500 ml"),
        "Parachute Coconut Oil 200 ml": parachute_200,
        "Saffola Gold 1 litre": sku_where(lambda p: p.product_name == "Saffola Gold" and p.pack_size == "1 litre"),
        "Saffola Gold 5 litre": sku_where(lambda p: p.product_name == "Saffola Gold" and p.pack_size == "5 litre"),
    }
    r001_qty = {r[0]: r[1] for r in conn.execute(
        "SELECT sku_id, last_order_quantity_units FROM purchase_history WHERE retailer_id = 'R001'")}
    obs["brief_sample_call_retailer_R001"] = {
        "do_not_call": bool(_one(conn, "SELECT do_not_call FROM retailer_preferences WHERE retailer_id = 'R001'")),
        "last_order_quantity_units": {label: next((r001_qty[s] for s in skus if s in r001_qty), None)
                                      for label, skus in brief_skus.items()},
        "note": "The challenge brief's sample call addresses 'Sharma ji'; R001 Sharma Traders is do-not-call and its "
                "history does not match the script. Use a different retailer for the demo.",
    }
    return obs


# --------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------


def build_report(conn: sqlite3.Connection, settings: Settings) -> dict[str, Any]:
    checks = run_checks(conn, settings)
    metadata = get_metadata(conn)
    passed = sum(c.passed for c in checks)
    return {
        "report": "Marico synthetic dataset audit",
        "generated_by": "python -m app.data.validator",
        "source": {
            "workbook_file": settings.workbook_path.name,
            "workbook_sha256": sha256_file(settings.workbook_path),
            "sha256_recorded_at_load": metadata.get("source_workbook_sha256"),
            "schema_version": SCHEMA_VERSION,
        },
        "dates": {
            "snapshot_date": settings.snapshot_date.isoformat(),
            "business_date": settings.business_date.isoformat(),
            "inventory_age_days_on_business_date": settings.inventory_age_days,
            "statement": f"Inventory is a snapshot as of {settings.snapshot_date.isoformat()}. "
                         "It must never be presented as real-time stock.",
        },
        "summary": {"checks_total": len(checks), "checks_passed": passed,
                    "checks_failed": len(checks) - passed, "all_passed": passed == len(checks)},
        "checks": [asdict(c) for c in checks],
        "tables": {
            table: {
                "source_sheet": sheet,
                "rows": _one(conn, f"SELECT COUNT(*) FROM {table}"),
                "columns": [{"source": src, "database": list(dst)} for src, dst in mapping],
            }
            for table, (sheet, mapping) in COLUMN_MAPPING.items()
        },
        "observations": collect_observations(conn, settings),
    }


def _md_table(headers: list[str], rows: list[list[Any]]) -> list[str]:
    def cell(v: Any) -> str:
        return str(v).replace("|", "\\|").replace("\n", " ")
    lines = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    lines += ["| " + " | ".join(cell(v) for v in row) + " |" for row in rows]
    return lines


def render_markdown(report: dict[str, Any]) -> str:
    s, d, o = report["summary"], report["dates"], report["observations"]
    out: list[str] = [
        "# Data audit: Marico synthetic dataset",
        "",
        f"> Generated by `{report['generated_by']}` from the loaded SQLite database and the source workbook. "
        "Do not edit by hand; re-run the validator instead.",
        "",
        *_md_table(["Item", "Value"], [
            ["Source workbook", f"`{report['source']['workbook_file']}`"],
            ["Workbook SHA-256", f"`{report['source']['workbook_sha256']}`"],
            ["Schema version", report["source"]["schema_version"]],
            ["Data snapshot date", d["snapshot_date"]],
            ["Simulated business date", d["business_date"]],
            ["Inventory age on business date", f"{d['inventory_age_days_on_business_date']} days"],
        ]),
        "",
        f"**{d['statement']}**",
        "",
        f"## Validation checks: {s['checks_passed']}/{s['checks_total']} passed",
        "",
        *_md_table(["ID", "Check", "Result", "Detail"],
                   [[c["check_id"], c["name"], "PASS" if c["passed"] else "**FAIL**", c["detail"]]
                    for c in report["checks"]]),
        "",
        "## Tables and column mapping",
        "",
    ]
    for table, info in report["tables"].items():
        mapping = ", ".join(f"`{c['source']}` -> " + "/".join(f"`{x}`" for x in c["database"]) for c in info["columns"])
        out += [f"- **{table}** ({info['rows']} rows, from `{info['source_sheet']}`): {mapping}"]
    out += ["- **distributors**: derived from the distributor IDs in `Retailer_Master` and "
            "`Distributor_Inventory` (the workbook has no distributor master).",
            "- **dataset_metadata**: source file name, SHA-256, schema version, load time and row counts.", ""]

    rv = o["readme_vs_data"]
    out += ["## README vs. actual data", "",
            *_md_table(["README claim", "README", "Actual", "Consistent"],
                       [[c["item"], c["readme"], c["actual"], "yes" if c["consistent"] else "**no**"]
                        for c in rv["record_counts"]]),
            "",
            f"- Unit rule: \"{rv['unit_rule_text']}\" - but the catalogue has "
            + ", ".join(f"{g['sku_id']} {g['pack_size']} ({g['selling_unit']})" for g in rv["saffola_gold_skus_in_catalogue"])
            + (". The rule is incomplete." if not rv["unit_rule_consistent"] else "."),
            f"- Names used in README that are not sheet or column names: "
            + (", ".join(f"`{n}`" for n in rv["readme_names_not_found_in_workbook"]) or "none")
            + " (actual columns carry `_Units` / `_INR` suffixes).", ""]

    sg = o["saffola_gold"]
    out += ["## Observations later phases must respect", "",
            "### Do-not-call retailers", "",
            *_md_table(["Retailer", "Name", "City", "Distributor"],
                       [[r["retailer_id"], r["retailer_name"], r["city"], r["distributor_id"]]
                        for r in o["do_not_call_retailers"]]),
            "",
            "### Saffola Gold pack sizes", "",
            *_md_table(["SKU", "Pack", "Selling unit", "Billing price (INR)", "Retailers with history"],
                       [[g["sku_id"], g["pack_size"], g["selling_unit"], g["billing_price_inr"],
                         sg["retailers_with_history"][g["sku_id"]]] for g in sg["skus"]]),
            "",
            f"{sg['retailers_with_both_packs']} retailers have history for both packs. Rule: {sg['rule']}", "",
            "### SKU ambiguity (the resolver must ask, not guess)", ""]
    for label, key in (("Same product name, several packs", "same_product_name_multiple_packs"),
                       ("Same brand and pack size", "same_brand_same_pack_size"),
                       ("Same category and pack size, different brands", "same_category_same_pack_size_different_brands")):
        out += [f"- {label}: " + "; ".join(f"{g['key']} -> {', '.join(g['skus'])}" for g in o["sku_ambiguity"][key])]
    pr = o["pricing"]
    out += ["", f"Selling units: {pr['selling_units']}. MOQ values: {pr['moq_values']}. "
            "No case/box pack data exists, so box-to-piece conversion must never be assumed. "
            f"Billing price / MRP ratios: {pr['billing_price_to_mrp_ratios']} (synthetic; a uniform margin).", ""]

    cs = o["cross_sell_tags"]
    out += ["### Cross-sell tags are hints, not facts", "",
            *_md_table(["Tag", "Retailers", "Check against history", "Count"],
                       [[t["tag"], t["retailers"], t.get("metric", "-"), t.get("count", "-")] for t in cs["tags"]]),
            "",
            f"{cs['retailers_with_a_preferred_brand_never_purchased']} retailers list a preferred brand they have "
            f"never purchased. Rule: {cs['rule']}", ""]

    ph, hs = o["purchase_history_shape"], o["history_vs_snapshot_stock"]
    out += ["### Purchase history is a summary, not a ledger", "",
            f"{ph['rows']} rows = {ph['distinct_retailer_sku_pairs']} distinct retailer-SKU pairs; last order dates "
            f"{ph['last_order_date_range'][0]} to {ph['last_order_date_range'][1]}; last-order quantities "
            f"{ph['quantity_range_units'][0]}-{ph['quantity_range_units'][1]} units. {ph['rule']}", "",
            "### History vs. snapshot stock", "",
            *_md_table(["Measure", "Value"], [[k.replace("_", " "), v] for k, v in hs.items()]),
            "",
            "Repeating a past order without a stock check would break the inventory rule; shared distributor stock "
            "is oversubscribed, so confirmed orders will need atomic reservation.", "",
            "### Out-of-stock snapshot records", "",
            *_md_table(["Distributor", "SKU", "Product"],
                       [[r["distributor_id"], r["sku_id"], r["product"]] for r in o["out_of_stock"]]),
            ""]

    cd = o["campaign_due"]
    out += ["### Retailer campaign eligibility (due)", "", f"Formula: {cd['formula']}", "",
            f"Caveat: {cd['caveat']}", "", cd["note"], "",
            *_md_table(["Business date", "Due (>=)", "If strict (>)", "Rejected any-SKU method"],
                       [[b["as_of"], b["due_retailers"], b["due_retailers_if_strict_greater_than"],
                         b["rejected_alternative_any_sku_age_gte_frequency"]] for b in cd["by_date"]]),
            ""]
    first = cd["by_date"][0]
    out += [f"Due on {first['as_of']}: {', '.join(first['due_retailer_ids'])}.", ""]

    nc, dm = o["retailer_name_collisions"], o["distributor_mapping"]
    out += ["### Identity and mapping", "",
            f"- {nc['shared_names']} retailer names are shared by {nc['retailers_affected']} retailers; same-city "
            "collisions: " + "; ".join(f"{c['name']} ({c['members']})" for c in nc["same_city_collisions"])
            + f". {nc['rule']}",
            f"- Retailers per distributor: {dm['retailers_per_distributor']}. One distributor serves up to "
            f"{dm['max_states_served_by_one_distributor']} states. {dm['rule']}",
            f"- Languages: {o['languages']}.", ""]

    br = o["brief_sample_call_retailer_R001"]
    out += ["### The brief's sample call", "",
            f"R001 do-not-call: {br['do_not_call']}. Last-order quantities: "
            + ", ".join(f"{k}: {v if v is not None else 'never purchased'}" for k, v in br["last_order_quantity_units"].items())
            + f". {br['note']}", ""]
    return "\n".join(out)


def write_reports(report: dict[str, Any], docs_dir: Path) -> tuple[Path, Path]:
    docs_dir.mkdir(parents=True, exist_ok=True)
    json_path, md_path = docs_dir / "data_audit.json", docs_dir / "data_audit.md"
    json_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    md_path.write_text(render_markdown(report), encoding="utf-8")
    return json_path, md_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check-only", action="store_true", help="validate without writing report files")
    args = parser.parse_args(argv)

    settings = get_settings()
    if not settings.database_path.exists():
        print(f"Database not found at {settings.database_path}. Run: python -m app.data.loader")
        return 2
    conn = connect(settings.database_path)
    try:
        report = build_report(conn, settings)
    finally:
        conn.close()
    for c in report["checks"]:
        print(f"[{'PASS' if c['passed'] else 'FAIL'}] {c['check_id']} {c['name']}")
    s = report["summary"]
    print(f"{s['checks_passed']}/{s['checks_total']} checks passed")
    if not args.check_only:
        for path in write_reports(report, settings.docs_dir):
            print(f"wrote {path}")
    return 0 if s["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
