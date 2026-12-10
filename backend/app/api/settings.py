"""Demo API settings, from environment variables (validated; see ``app.settings`` for the whole set).

==================================  ======================  ==========================================
Variable                            Default                 Meaning
==================================  ======================  ==========================================
MARICO_API_HOST                     127.0.0.1               bind address
MARICO_API_PORT                     8000                    bind port (1-65535)
MARICO_API_CORS_ORIGINS             the Vite console        comma-separated browser origins
MARICO_LIVE_MODE                    0                       1 = offer LIVE calls (paid providers)
MARICO_API_PERSIST                  0                       1 = LIVE calls write to the working database
MARICO_API_MAX_ACTIVE_CALLS         8                       concurrent calls (1-100)
MARICO_API_IDLE_TIMEOUT_SECONDS     1800                    an idle call is ended after this (60-86400)
==================================  ======================  ==========================================

An empty value means the default, so ``.env.example`` can list every variable empty.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

DEFAULT_CORS_ORIGINS = ("http://localhost:5173", "http://127.0.0.1:5173")


def _text(name: str, default: str) -> str:
    return os.environ.get(name, "").strip() or default


def _whole(name: str, default: int, low: int, high: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    if not (raw.isascii() and raw.isdigit()) or not low <= int(raw) <= high:
        raise ValueError(f"{name} must be a whole number from {low} to {high}, got {raw!r}")
    return int(raw)


def _flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    if raw not in ("0", "1"):
        raise ValueError(f"{name} must be 0 or 1, got {raw!r}")
    return raw == "1"


@dataclass(frozen=True)
class ApiSettings:
    host: str = "127.0.0.1"
    port: int = 8000
    cors_origins: tuple[str, ...] = DEFAULT_CORS_ORIGINS
    live_enabled: bool = False          # MARICO_LIVE_MODE=1: offer LIVE calls (paid providers)
    persist: bool = False               # MARICO_API_PERSIST=1: LIVE calls write to the working database
    max_active_calls: int = 8
    idle_timeout_seconds: int = 1800

    @classmethod
    def from_env(cls) -> ApiSettings:
        origins = tuple(o.strip() for o in os.environ.get("MARICO_API_CORS_ORIGINS", "").split(",") if o.strip())
        for origin in origins:
            if not origin.startswith(("http://", "https://")):
                raise ValueError(f"MARICO_API_CORS_ORIGINS entries must start with http:// or https://, got {origin!r}")
        return cls(
            host=_text("MARICO_API_HOST", "127.0.0.1"),
            port=_whole("MARICO_API_PORT", 8000, 1, 65535),
            cors_origins=origins or DEFAULT_CORS_ORIGINS,
            live_enabled=_flag("MARICO_LIVE_MODE", False),
            persist=_flag("MARICO_API_PERSIST", False),
            max_active_calls=_whole("MARICO_API_MAX_ACTIVE_CALLS", 8, 1, 100),
            idle_timeout_seconds=_whole("MARICO_API_IDLE_TIMEOUT_SECONDS", 1800, 60, 86_400),
        )
