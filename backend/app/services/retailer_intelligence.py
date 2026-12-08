"""Retailer intelligence service: the only place Phase 2 logic touches the database.

Each function loads what it needs through ``app.data.repository`` and hands it
to the pure functions in ``app.domain``. The business date and snapshot date
come from ``Settings``.

* Retailers are identified by ``Retailer_ID`` only. ``find_retailers_by_name``
  exists to show that names are not unique: it returns candidates and never
  identifies a retailer.
* Stock is always checked at the retailer's mapped distributor. A distributor
  ID supplied by a caller is never used for the lookup; if one is supplied and
  differs from the mapping, the check is refused.
"""

from __future__ import annotations

import sqlite3
from typing import Literal

from app.config import Settings
from app.data import repository
from app.domain.base import FrozenModel
from app.domain.catalogue import Catalogue
from app.domain.context import DistributorStockSection, PurchaseHistorySection, RetailerContext
from app.domain.errors import DataIntegrityError, DistributorMismatchError, UnknownRetailerError
from app.domain.inventory import StockCheck, check_stock
from app.domain.recommendations import RecommendationResponse, recommend
from app.domain.replenishment_due import DueAssessment, assess_due


def load_catalogue(conn: sqlite3.Connection) -> Catalogue:
    return Catalogue.of(repository.list_products(conn))


def load_retailer_context(conn: sqlite3.Connection, retailer_id: str, settings: Settings) -> RetailerContext:
    """Complete context for ``retailer_id`` on ``settings.business_date``.

    Raises ``UnknownRetailerError`` when no retailer has this exact ID (a name is
    never accepted in its place) and ``DataIntegrityError`` when its reference
    data is incomplete or the inventory snapshot date differs from settings.
    """
    retailer = repository.get_retailer(conn, retailer_id)
    if retailer is None:
        raise UnknownRetailerError(
            f"no retailer has Retailer_ID {retailer_id!r}; retailers are identified by ID, never by name")
    preferences = repository.get_preferences(conn, retailer_id)
    if preferences is None:
        raise DataIntegrityError(f"retailer {retailer_id} has no preferences record")
    history = repository.get_purchase_history(conn, retailer_id)
    if not history:
        raise DataIntegrityError(f"retailer {retailer_id} has no purchase history")
    inventory = repository.list_distributor_inventory(conn, retailer.distributor_id)
    if not inventory:
        raise DataIntegrityError(f"mapped distributor {retailer.distributor_id} has no inventory snapshot")
    snapshot_dates = {r.snapshot_date for r in inventory}
    if snapshot_dates != {settings.snapshot_date}:
        raise DataIntegrityError(
            f"inventory snapshot date(s) {sorted(snapshot_dates)} differ from the configured "
            f"snapshot date {settings.snapshot_date}")
    return RetailerContext(
        business_date=settings.business_date,
        retailer=retailer,
        preferences=preferences,
        purchase_history=PurchaseHistorySection(records=tuple(history)),
        distributor_stock=DistributorStockSection(
            distributor_id=retailer.distributor_id,
            snapshot_date=settings.snapshot_date,
            records=tuple(inventory),
        ),
    )


class RetailerNameCandidate(FrozenModel):
    retailer_id: str
    retailer_name: str
    city: str
    state: str
    distributor_id: str


class RetailerNameMatches(FrozenModel):
    """Retailers sharing a name. Never an identification: confirm the Retailer_ID."""

    name: str
    candidates: tuple[RetailerNameCandidate, ...]
    identified: Literal[False] = False
    note: str = "Retailer names are not unique; a retailer is identified only by Retailer_ID."


def find_retailers_by_name(conn: sqlite3.Connection, name: str) -> RetailerNameMatches:
    """Every retailer whose name equals ``name`` (case-insensitive)."""
    key = " ".join(name.split()).casefold()
    matches = tuple(
        RetailerNameCandidate(retailer_id=r.retailer_id, retailer_name=r.retailer_name, city=r.city,
                              state=r.state, distributor_id=r.distributor_id)
        for r in repository.list_retailers(conn)
        if " ".join(r.retailer_name.split()).casefold() == key
    )
    return RetailerNameMatches(name=name, candidates=matches)


def assess_all_due(conn: sqlite3.Connection, settings: Settings) -> tuple[DueAssessment, ...]:
    """Due assessment for every retailer on ``settings.business_date``, in Retailer_ID order.

    Due-ness only: do-not-call and other campaign restrictions are not applied here.
    """
    assessments = []
    for retailer in repository.list_retailers(conn):
        preferences = repository.get_preferences(conn, retailer.retailer_id)
        if preferences is None:
            raise DataIntegrityError(f"retailer {retailer.retailer_id} has no preferences record")
        assessments.append(assess_due(
            retailer.retailer_id,
            repository.get_purchase_history(conn, retailer.retailer_id),
            preferences.purchase_frequency_days,
            settings.business_date,
        ))
    return tuple(assessments)


def due_retailer_ids(conn: sqlite3.Connection, settings: Settings) -> tuple[str, ...]:
    return tuple(a.retailer_id for a in assess_all_due(conn, settings) if a.is_due)


def recommend_for_retailer(conn: sqlite3.Connection, retailer_id: str, settings: Settings) -> RecommendationResponse:
    return recommend(load_retailer_context(conn, retailer_id, settings), load_catalogue(conn))


def check_stock_for_retailer(
    conn: sqlite3.Connection,
    retailer_id: str,
    sku_id: str,
    requested_units: int,
    settings: Settings,
    *,
    claimed_distributor_id: str | None = None,
) -> StockCheck:
    """Snapshot stock check at the retailer's mapped distributor.

    ``claimed_distributor_id`` is never used for the lookup. If given and it is
    not the mapped distributor, ``DistributorMismatchError`` is raised.
    """
    load_catalogue(conn).require(sku_id)
    context = load_retailer_context(conn, retailer_id, settings)
    if claimed_distributor_id is not None and claimed_distributor_id != context.distributor_id:
        raise DistributorMismatchError(
            f"{retailer_id} is mapped to {context.distributor_id}, not {claimed_distributor_id}; "
            f"stock is only checked at the mapped distributor")
    return check_stock(context, sku_id, requested_units)
