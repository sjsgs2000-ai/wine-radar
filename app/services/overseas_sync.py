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
import re
from typing import Any

import httpx

from app.config import OVERSEAS_PRICES_URL, USER_AGENT

logger = logging.getLogger(__name__)

FORMAT_VERSION = 2
_WINE_ID_URL_RE = re.compile(r"/w/(\d+)")


def _wine_id_from_url(url: str | None) -> int | None:
    if not url:
        return None
    m = _WINE_ID_URL_RE.search(url)
    return int(m.group(1)) if m else None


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
INFO_FIELDS = ("vivino_rating", "vivino_ratings_count", "vivino_url", "vivino_wine_id", "vivino_vintage_id")


def _has_overseas_price(row: Any) -> bool:
    market = (row["vivino_market_country"] or "").upper()
    return bool(row["vivino_price_usd"]) and market not in ("", "KR")


def export_overseas(conn: Any, previous: dict[str, Any] | None = None) -> dict[str, Any]:
    """Every wine with a non-Korean Vivino price, rating, or cached Vivino ID, merged over ``previous``."""
    wines: dict[str, Any] = dict((previous or {}).get("wines") or {})
    wine_vintages: dict[str, dict[str, int]] = {
        str(k): {str(yk): int(yv) for yk, yv in v.items() if yv}
        for k, v in ((previous or {}).get("wine_vintages") or {}).items()
        if isinstance(v, dict)
    }

    rows = conn.execute(
        f"""
        SELECT wine_key, english_name, vintage, enriched_at,
               {", ".join(PRICE_FIELDS + INFO_FIELDS)}
        FROM wines
        WHERE vivino_rating IS NOT NULL
           OR vivino_price_usd IS NOT NULL
           OR vivino_url IS NOT NULL
           OR vivino_wine_id IS NOT NULL
        """
    ).fetchall()
    for r in rows:
        entry: dict[str, Any] = {k: r[k] for k in INFO_FIELDS if r[k] is not None}
        if not entry.get("vivino_wine_id") and entry.get("vivino_url"):
            wid_parsed = _wine_id_from_url(entry["vivino_url"])
            if wid_parsed:
                entry["vivino_wine_id"] = wid_parsed
        if _has_overseas_price(r):
            entry.update({k: r[k] for k in PRICE_FIELDS if r[k] is not None})
        if not entry:
            continue
        old = wines.get(r["wine_key"]) or {}
        # Keep an older price when this run only found a rating or wine_id
        if "vivino_price_usd" not in entry and "vivino_price_usd" in old:
            entry = {**old, **entry}
        elif (
            entry.get("fair_price_source") != "vivino_api_median"
            and old.get("fair_price_source") == "vivino_api_median"
            and old.get("vivino_price_usd")
        ):
            for k in PRICE_FIELDS:
                if k in old:
                    entry[k] = old[k]
        entry["english_name"] = r["english_name"]
        entry["vintage"] = r["vintage"]
        entry["checked_at"] = r["enriched_at"]
        wines[r["wine_key"]] = entry

    for k, v in list(wines.items()):
        if isinstance(v, dict) and not v.get("vivino_wine_id") and v.get("vivino_url"):
            wid_parsed = _wine_id_from_url(v["vivino_url"])
            if wid_parsed:
                v["vivino_wine_id"] = wid_parsed

    try:
        vrows = conn.execute(
            "SELECT vivino_wine_id, vintage_year, vivino_vintage_id FROM vivino_wine_vintages"
        ).fetchall()
        for vr in vrows:
            bucket = wine_vintages.setdefault(str(vr["vivino_wine_id"]), {})
            bucket[str(vr["vintage_year"])] = int(vr["vivino_vintage_id"])
    except Exception:
        pass

    return {
        "format": FORMAT_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "count": len(wines),
        "priced": sum(1 for v in wines.values() if isinstance(v, dict) and v.get("vivino_price_usd")),
        "wine_ids_count": sum(1 for v in wines.values() if isinstance(v, dict) and v.get("vivino_wine_id")),
        "wines": wines,
        "wine_vintages": wine_vintages,
    }


def import_overseas(conn: Any, payload: dict[str, Any], *, mark_enriched: bool = False) -> dict[str, int]:
    """Fill in overseas prices and cached Vivino IDs for local wines.

    ``mark_enriched`` is for the server side: wines that already got an overseas price
    in an earlier run are marked done; URL/rating-only rows stay eligible for Stage 2 pricing.
    """
    wine_vintages = (payload or {}).get("wine_vintages") or {}
    now = datetime.now(timezone.utc).isoformat()
    if isinstance(wine_vintages, dict):
        for wid_str, yr_map in wine_vintages.items():
            if not str(wid_str).isdigit() or not isinstance(yr_map, dict):
                continue
            wid_int = int(wid_str)
            for yr_str, vid in yr_map.items():
                if str(yr_str).lstrip("-").isdigit() and vid:
                    conn.execute(
                        """
                        INSERT INTO vivino_wine_vintages (vivino_wine_id, vintage_year, vivino_vintage_id, updated_at)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(vivino_wine_id, vintage_year) DO UPDATE SET
                            vivino_vintage_id = excluded.vivino_vintage_id,
                            updated_at = excluded.updated_at
                        """,
                        (wid_int, int(yr_str), int(vid), now),
                    )

    wines = (payload or {}).get("wines") or {}
    if not wines:
        return {"matched": 0, "priced": 0}
    matched = priced = 0
    for row in conn.execute(
        """
        SELECT id, wine_key, vintage, is_nv, vivino_price_usd, vivino_market_country,
               fair_price_source, vivino_rating, vivino_ratings_count, vivino_url,
               vivino_wine_id, vivino_vintage_id
        FROM wines
        """
    ).fetchall():
        entry = wines.get(row["wine_key"])
        if not entry:
            continue
        matched += 1
        sets: dict[str, Any] = {}
        is_api_upgrade = (
            entry.get("fair_price_source") == "vivino_api_median"
            and row["fair_price_source"] != "vivino_api_median"
        )
        entry_mc = (entry.get("vivino_market_country") or "").upper()
        if entry.get("vivino_price_usd") and entry_mc != "KR" and (not _has_overseas_price(row) or is_api_upgrade):
            sets.update({k: entry.get(k) for k in PRICE_FIELDS})
            usd = float(entry["vivino_price_usd"])
            sets["vivino_price_krw"] = None  # recomputed from USD at rescore
            sets["vivino_price_usd"] = usd
            priced += 1
        for k in INFO_FIELDS:
            if entry.get(k) is not None and row[k] is None:
                sets[k] = entry[k]
        wid = sets.get("vivino_wine_id") or row["vivino_wine_id"]
        if not wid:
            wid = _wine_id_from_url(sets.get("vivino_url") or row["vivino_url"] or entry.get("vivino_url"))
            if wid:
                sets["vivino_wine_id"] = wid
        if wid and not (sets.get("vivino_vintage_id") or row["vivino_vintage_id"]):
            yr_key = 0 if (row["is_nv"] or not row["vintage"]) else int(row["vintage"])
            vrow = conn.execute(
                "SELECT vivino_vintage_id FROM vivino_wine_vintages WHERE vivino_wine_id = ? AND vintage_year = ?",
                (int(wid), yr_key),
            ).fetchone()
            if vrow:
                sets["vivino_vintage_id"] = int(vrow["vivino_vintage_id"])
        if mark_enriched:
            if entry.get("vivino_price_usd"):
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
        return data if isinstance(data, dict) and data.get("format") in (1, FORMAT_VERSION) else None
    except Exception as exc:
        logger.warning("Overseas price download failed: %s", exc)
        return None


def last_sync_info(conn: Any) -> dict[str, Any] | None:
    row = conn.execute("SELECT value FROM app_meta WHERE key = 'overseas_sync'").fetchone()
    try:
        return json.loads(row["value"]) if row else None
    except (TypeError, ValueError):
        return None
