"""Live exchange rate service with SQLite caching and resilient fallbacks."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import httpx

from app.config import USER_AGENT
from app.database import get_conn

logger = logging.getLogger(__name__)

# Safe fallback rates (KRW per 1 unit of foreign currency)
FALLBACK_RATES: dict[str, float] = {
    "KRW": 1.0,
    "USD": 1380.0,
    "EUR": 1480.0,
    "JPY": 9.1,
    "HKD": 177.0,
    "GBP": 1750.0,
    "CHF": 1560.0,
    "AUD": 900.0,
}

TRACKED_CURRENCIES = ("USD", "EUR", "JPY", "HKD", "GBP", "CHF", "AUD")


async def refresh_fx_rates() -> dict[str, float]:
    """Fetch latest KRW exchange rates from open.er-api.com and persist to SQLite."""
    now_iso = datetime.now(timezone.utc).isoformat()
    rates = dict(FALLBACK_RATES)
    source = "fallback"

    try:
        async with httpx.AsyncClient(timeout=10.0, headers={"User-Agent": USER_AGENT}) as client:
            resp = await client.get("https://open.er-api.com/v6/latest/KRW")
            resp.raise_for_status()
            payload = resp.json()
            raw_rates = payload.get("rates") or {}
            if raw_rates.get("USD") and raw_rates.get("EUR"):
                rates["KRW"] = 1.0
                for cur in TRACKED_CURRENCIES:
                    val = raw_rates.get(cur)
                    if val and val > 0:
                        rates[cur] = round(1.0 / float(val), 4)
                source = "open.er-api.com"
    except Exception as exc:
        logger.warning("FX rate refresh failed, using cached/fallback rates: %s", exc)
        cached = get_cached_fx_rates()
        if cached:
            return cached

    with get_conn() as conn:
        for cur, krw_val in rates.items():
            conn.execute(
                """
                INSERT INTO fx_rates (currency, krw_per_unit, source, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(currency) DO UPDATE SET
                    krw_per_unit = excluded.krw_per_unit,
                    source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                (cur, krw_val, source, now_iso),
            )
    return rates


def get_cached_fx_rates() -> dict[str, float]:
    """Return latest FX rates from SQLite (or fallback defaults if empty)."""
    rates = dict(FALLBACK_RATES)
    with get_conn() as conn:
        rows = conn.execute("SELECT currency, krw_per_unit FROM fx_rates").fetchall()
        for row in rows:
            rates[row["currency"]] = float(row["krw_per_unit"])
    return rates


def get_fx_metadata() -> list[dict]:
    """Return FX rates with timestamps for the UI."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT currency, krw_per_unit, source, updated_at FROM fx_rates ORDER BY currency"
        ).fetchall()
    if not rows:
        now_iso = datetime.now(timezone.utc).isoformat()
        return [
            {
                "currency": cur,
                "krw_per_unit": val,
                "source": "fallback",
                "updated_at": now_iso,
            }
            for cur, val in FALLBACK_RATES.items()
            if cur != "KRW"
        ]
    return [dict(r) for r in rows if r["currency"] != "KRW"]
