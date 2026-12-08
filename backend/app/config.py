"""Application settings.

All settings can be overridden with environment variables; nothing here reads
API credentials (those belong to later phases and must never be logged).

Dates
-----
* ``snapshot_date``  - the date the synthetic dataset describes. Every
  inventory row is stamped 2026-11-20 and every purchase-history row satisfies
  ``last_order_date + days_since_last_order == 2026-11-20``. The validator
  verifies the data against this value.
* ``business_date``  - the simulated "today" the application runs on. It
  defaults to the snapshot date so that stock levels and purchase ages are
  consistent with each other. It may be moved forward (e.g. 2026-12-07), but
  inventory remains a snapshot from ``snapshot_date``: the application must
  never present it as real-time stock.

Order management
----------------
* ``confirmation_ttl_seconds`` - how long a read-back confirmation token stays
  valid (default 300 s). An expired token cannot confirm; a fresh read-back is
  needed.
* ``draft_order_ttl_seconds``  - an unconfirmed order idle for longer than this
  may be expired by ``OrderService.expire_stale_orders`` (default 24 h).

Order timestamps are real UTC wall-clock times, not the simulated business date.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
BACKEND_ROOT = PROJECT_ROOT / "backend"

DEFAULT_SNAPSHOT_DATE = date(2026, 11, 20)
DEFAULT_CONFIRMATION_TTL_SECONDS = 300
DEFAULT_DRAFT_ORDER_TTL_SECONDS = 24 * 60 * 60


@dataclass(frozen=True)
class Settings:
    workbook_path: Path
    database_path: Path
    docs_dir: Path
    snapshot_date: date
    business_date: date
    confirmation_ttl_seconds: int = DEFAULT_CONFIRMATION_TTL_SECONDS
    draft_order_ttl_seconds: int = DEFAULT_DRAFT_ORDER_TTL_SECONDS

    def __post_init__(self) -> None:
        for name in ("confirmation_ttl_seconds", "draft_order_ttl_seconds"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{name} must be a positive whole number of seconds, got {value!r}")

    @property
    def inventory_age_days(self) -> int:
        """How many days old the inventory snapshot is on the business date."""
        return (self.business_date - self.snapshot_date).days


def _env_path(name: str, default: Path) -> Path:
    value = os.environ.get(name)
    return Path(value).expanduser().resolve() if value else default


def _env_date(name: str, default: date) -> date:
    value = os.environ.get(name)
    if not value:
        return default
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{name} must be an ISO date (YYYY-MM-DD), got {value!r}") from exc


def _env_seconds(name: str, default: int) -> int:
    value = os.environ.get(name)
    if not value:
        return default
    if not value.isdigit() or int(value) <= 0:
        raise ValueError(f"{name} must be a positive whole number of seconds, got {value!r}")
    return int(value)


def get_settings() -> Settings:
    snapshot_date = _env_date("MARICO_SNAPSHOT_DATE", DEFAULT_SNAPSHOT_DATE)
    business_date = _env_date("MARICO_BUSINESS_DATE", snapshot_date)
    if business_date < snapshot_date:
        raise ValueError(
            f"MARICO_BUSINESS_DATE ({business_date}) cannot be earlier than the "
            f"dataset snapshot date ({snapshot_date})"
        )
    return Settings(
        workbook_path=_env_path("MARICO_WORKBOOK_PATH", PROJECT_ROOT / "Marico_Synthetic_Data.xlsx"),
        database_path=_env_path("MARICO_DATABASE_PATH", BACKEND_ROOT / "var" / "marico.db"),
        docs_dir=_env_path("MARICO_DOCS_DIR", PROJECT_ROOT / "docs"),
        snapshot_date=snapshot_date,
        business_date=business_date,
        confirmation_ttl_seconds=_env_seconds("MARICO_CONFIRMATION_TTL_SECONDS", DEFAULT_CONFIRMATION_TTL_SECONDS),
        draft_order_ttl_seconds=_env_seconds("MARICO_DRAFT_ORDER_TTL_SECONDS", DEFAULT_DRAFT_ORDER_TTL_SECONDS),
    )
