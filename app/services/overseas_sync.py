"""Overseas (non-Korean market) Vivino prices collected on a server outside Korea.

Vivino shows each visitor the prices of their own market. From a Korean IP that is the
Korean shelf price, which already includes Korean liquor taxes and import margins, so the
app cannot use it as an overseas benchmark (see ``adjust_vivino_price_usd``).

A scheduled GitHub Actions job (``.github/workflows/overseas-prices.yml``) runs on a US
server: it collects the same direct-import stores, looks every wine up on Vivino and
publishes ``overseas_prices.json`` to the ``overseas-data`` branch. The local app downloads
that file and fills in the overseas price of every wine that does not have one yet.

Matching is by ``wine_key`` (the normalizer's deterministic key for name + vintage +
volume), so both sides must run the same code version to match well.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from typing import Any

import httpx

from app.config import OVERSEAS_PRICES_URL, USER_AGENT

logger = logging.getLogger(__name__)

FORMAT_VERSION = 1

# Fields copied from the server's wine row. Prices only count when their Vivino market
# is not Korea.
PRICE_FIELDS = (
    "vivino_price_usd",
    "vivino_market_country",
    "vivino_price_basis",
    "fair_price_krw",
    "fair_price_source",
    "fair_price_confidence",
    "benchmark_sources_json",
)
INFO_FIELDS = ("vivino_rating", "vivino_ratings_count", "vivino_url")


def _has_overseas_price(row: Any) -> bool:
    market = (row["vivino_market_country"] or "").upper()
    return bool(row["vivino_price_usd"]) and market not in ("", "KR")


def export_overseas(conn: Any, previous: dict[str, Any] | None = None) -> dict[str, Any]:
    """Every wine with a non-Korean Vivino price or a rating, merged over ``previous``."""
    wines: dict[str, Any] = dict((previous or {}).get("wines") or {})
    rows = conn.execute(
        f"""
        SELECT wine_key, english_name, vintage, enriched_at,
               {", ".join(PRICE_FIELDS + INFO_FIELDS)}
        FROM wines
        WHERE vivino_rating IS NOT NULL OR vivino_price_usd IS NOT NULL
        """
    ).fetchall()
    for r in rows:
        entry: dict[str, Any] = {k: r[k] for k in INFO_FIELDS if r[k] is not None}
        if _has_overseas_price(r):
            entry.update({k: r[k] for k in PRICE_FIELDS if r[k] is not None})
        if not entry:
            continue
        old = wines.get(r["wine_key"]) or {}
        # Keep an older price when this run only found a rating
        if "vivino_price_usd" not in entry and "vivino_price_usd" in old:
            entry = {**old, **entry}
        entry["english_name"] = r["english_name"]
        entry["vintage"] = r["vintage"]
        entry["checked_at"] = r["enriched_at"]
        wines[r["wine_key"]] = entry
    return {
        "format": FORMAT_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "count": len(wines),
        "priced": sum(1 for v in wines.values() if v.get("vivino_price_usd")),
        "wines": wines,
    }


def import_overseas(conn: Any, payload: dict[str, Any], *, mark_enriched: bool = False) -> dict[str, int]:
    """Fill in overseas prices for local wines that lack one (or only have a Korean price).

    ``mark_enriched`` is for the server side: wines already looked up in an earlier run
    are marked done so the Vivino backlog only handles new wines.
    """
    wines = (payload or {}).get("wines") or {}
    if not wines:
        return {"matched": 0, "priced": 0}
    matched = priced = 0
    now = datetime.now(timezone.utc).isoformat()
    for row in conn.execute(
        "SELECT id, wine_key, vivino_price_usd, vivino_market_country, vivino_rating FROM wines"
    ).fetchall():
        entry = wines.get(row["wine_key"])
        if not entry:
            continue
        matched += 1
        sets: dict[str, Any] = {}
        if entry.get("vivino_price_usd") and not _has_overseas_price(row):
            sets.update({k: entry.get(k) for k in PRICE_FIELDS})
            usd = float(entry["vivino_price_usd"])
            sets["vivino_price_krw"] = None  # recomputed from fair price / USD at rescore
            sets["vivino_price_usd"] = usd
            priced += 1
        for k in INFO_FIELDS:
            if entry.get(k) is not None:
                sets[k] = entry[k]
        if mark_enriched:
            sets["enriched_at"] = entry.get("checked_at") or now
            sets["enrich_attempts"] = 0
            sets["enrich_next_at"] = None
        elif sets.get("vivino_price_usd"):
            sets["enrich_attempts"] = 0
            sets["enrich_next_at"] = None
        if not sets:
            continue
        sets["updated_at"] = now
        conn.execute(
            f"UPDATE wines SET {', '.join(f'{k} = ?' for k in sets)} WHERE id = ?",
            [*sets.values(), row["id"]],
        )
    conn.execute(
        """
        INSERT INTO app_meta (key, value) VALUES ('overseas_sync', ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (json.dumps({"at": now, "generated_at": payload.get("generated_at"), "matched": matched, "priced": priced}),),
    )
    return {"matched": matched, "priced": priced}


async def download_overseas(url: str | None = None) -> dict[str, Any] | None:
    url = url or OVERSEAS_PRICES_URL
    if not url:
        return None
    try:
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True, headers={"User-Agent": USER_AGENT}) as c:
            r = await c.get(url)
        if r.status_code != 200:
            logger.info("Overseas price file not available (%s): %s", r.status_code, url)
            return None
        data = r.json()
        return data if isinstance(data, dict) and data.get("format") == FORMAT_VERSION else None
    except Exception as exc:
        logger.warning("Overseas price download failed: %s", exc)
        return None


def last_sync_info(conn: Any) -> dict[str, Any] | None:
    row = conn.execute("SELECT value FROM app_meta WHERE key = 'overseas_sync'").fetchone()
    try:
        return json.loads(row["value"]) if row else None
    except (TypeError, ValueError):
        return None
