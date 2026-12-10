"""Monthly domestic wine deals (국내와인구매 탭).

도토리와인 (idataground.com) lists the current wine promotions of Korean marts and
convenience stores (코스트코, 이마트, 세븐일레븐 …) through the same public API the app
already uses for domestic purchase prices. Each promotion carries the sale price, the
regular price, the promotion period and the price range Dotori users actually paid.

We store every promotion (history included, so a month can be reviewed later) and score
the current ones:

- 할인 폭: sale price vs. regular price
- 시세 대비: sale price vs. what people usually pay (Dotori average / lowest)
- 평가: Vivino rating when the same wine is in our database
- 직구 비교: the cheapest direct-import offer of the same wine, when there is one
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import logging
from typing import Any
import uuid

import httpx

from app.config import USER_AGENT
from app.services.domestic_prices import DOTORI_API_BASE

logger = logging.getLogger(__name__)

# Dotori numbers its marts; only a few have a promotion at any time. The ids seen so far
# run 1..15, so a generous range costs a handful of empty responses.
MART_ID_RANGE = range(1, 31)


def _int(v: Any) -> int | None:
    try:
        n = int(float(v))
        return n if n > 0 else None
    except (TypeError, ValueError):
        return None


def _date(v: Any) -> str | None:
    """'2026.11.23' -> '2026-11-23'."""
    s = str(v or "").strip().replace(".", "-").replace("/", "-")
    parts = s.split("-")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        return None
    y, m, d = (int(p) for p in parts)
    return f"{y:04d}-{m:02d}-{d:02d}"


def parse_sale_item(raw: dict[str, Any]) -> dict[str, Any] | None:
    """One Dotori saleWine record -> our row, or None when it lacks the essentials."""
    wine_id = _int(raw.get("wine_id"))
    sale = _int(raw.get("sale_price"))
    name = str(raw.get("wine_name") or "").strip()
    mart_id = _int(raw.get("mart_id"))
    if not (wine_id and sale and name and mart_id):
        return None
    desc = str(raw.get("description") or "").strip()
    return {
        "mart_id": mart_id,
        "mart_name": str(raw.get("mart_name") or raw.get("mart_name_eng") or "").strip(),
        "dotori_wine_id": wine_id,
        "wine_name": name,
        "wine_name_eng": str(raw.get("wine_name_eng") or "").strip() or None,
        "winery": str(raw.get("winery") or "").strip() or None,
        "country": str(raw.get("country_kor") or raw.get("country_eng") or "").strip() or None,
        "country_code": str(raw.get("country_code") or "").strip().upper() or None,
        "region": str(raw.get("city_name") or "").strip() or None,
        "grape": str(raw.get("grape_variety") or "").strip() or None,
        "sale_price_krw": sale,
        "normal_price_krw": _int(raw.get("normal_price")),
        "market_min_krw": _int(raw.get("price_min")),
        "market_avg_krw": _int(raw.get("price_avg")),
        "market_max_krw": _int(raw.get("price_max")),
        "sightings": _int(raw.get("product_cnt")),
        "from_date": _date(raw.get("from_date")),
        "to_date": _date(raw.get("to_date")),
        "note": desc[:300] or None,
    }


async def fetch_domestic_sales(client: httpx.AsyncClient | None = None) -> list[dict[str, Any]]:
    """Download every mart's current promotions from Dotori."""
    own = client is None
    client = client or httpx.AsyncClient(timeout=15.0, headers={"User-Agent": USER_AGENT})
    headers = {"Accept": "application/json", "client-uuid": str(uuid.uuid4())}
    out: list[dict[str, Any]] = []
    try:
        for mart_id in MART_ID_RANGE:
            try:
                r = await client.get(f"{DOTORI_API_BASE}/saleWine/{mart_id}", headers=headers)
                arr = r.json() if r.status_code == 200 else []
            except Exception as exc:
                logger.debug("Dotori sale list %s failed: %s", mart_id, exc)
                continue
            if isinstance(arr, list):
                out.extend(row for row in (parse_sale_item(x) for x in arr if isinstance(x, dict)) if row)
            await asyncio.sleep(0.2)
    finally:
        if own:
            await client.aclose()
    return out


def store_domestic_sales(conn: Any, rows: list[dict[str, Any]]) -> int:
    now = datetime.now(timezone.utc).isoformat()
    cols = [
        "mart_id", "mart_name", "dotori_wine_id", "wine_name", "wine_name_eng", "winery",
        "country", "country_code", "region", "grape", "sale_price_krw", "normal_price_krw",
        "market_min_krw", "market_avg_krw", "market_max_krw", "sightings", "from_date",
        "to_date", "note",
    ]
    updates = ", ".join(f"{c} = excluded.{c}" for c in cols if c not in ("mart_id", "dotori_wine_id", "from_date"))
    for row in rows:
        conn.execute(
            f"""
            INSERT INTO domestic_sales ({", ".join(cols)}, first_seen_at, last_seen_at)
            VALUES ({", ".join("?" for _ in cols)}, ?, ?)
            ON CONFLICT(mart_id, dotori_wine_id, from_date) DO UPDATE SET {updates},
                last_seen_at = excluded.last_seen_at
            """,
            [row.get(c) for c in cols] + [now, now],
        )
    conn.execute(
        """
        INSERT INTO app_meta (key, value) VALUES ('domestic_sales_synced_at', ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (now,),
    )
    return len(rows)


def score_sale(
    *,
    sale: int,
    normal: int | None,
    market_avg: int | None,
    market_min: int | None,
    vivino_rating: float | None,
    direct_import_krw: int | None,
) -> tuple[float, list[str]]:
    """0-100 deal score for a domestic promotion, with short reasons.

    - 40: discount vs. the regular price (30% off = full marks)
    - 35: sale price vs. what Dotori users usually pay (25% under the average = full marks,
          at or under the lowest ever paid = bonus)
    - 25: Vivino rating (3.4 → 0, 4.2 → full); neutral 10 when unknown
    """
    reasons: list[str] = []
    disc = (1 - sale / normal) if normal and normal > sale else 0.0
    s_disc = min(40.0, disc / 0.30 * 40.0)
    if disc >= 0.15:
        reasons.append(f"정상가 대비 {disc * 100:.0f}% 할인")

    s_mkt = 14.0  # neutral when there is no market reference
    if market_avg:
        under = 1 - sale / market_avg
        s_mkt = max(0.0, min(30.0, 15.0 + under / 0.25 * 15.0))
        if under >= 0.10:
            reasons.append(f"평소 구매가보다 {under * 100:.0f}% 저렴")
    if market_min and sale <= market_min:
        s_mkt = min(35.0, s_mkt + 5.0)
        reasons.append("역대 최저 구매가 수준")

    if vivino_rating:
        s_rate = max(0.0, min(25.0, (vivino_rating - 3.4) / 0.8 * 25.0))
        if vivino_rating >= 4.0:
            reasons.append(f"비비노 {vivino_rating:.1f}")
    else:
        s_rate = 10.0

    if direct_import_krw and direct_import_krw < sale * 0.9:
        reasons.append(f"직구가 더 저렴 ({direct_import_krw:,}원)")
    elif direct_import_krw and direct_import_krw > sale:
        reasons.append("직구보다 저렴")

    return round(s_disc + s_mkt + s_rate, 1), reasons


def _grade(score: float) -> str:
    return "S" if score >= 75 else "A" if score >= 60 else "B" if score >= 45 else "C"


def list_domestic_sales(
    conn: Any,
    *,
    month: str | None = None,
    mart: str | None = None,
    active_only: bool = True,
    sort: str = "score",
    limit: int = 200,
) -> dict[str, Any]:
    """Current (or a given month's) promotions, scored and matched to our wine database.

    ``month`` is 'YYYY-MM': promotions running at any point in that month.
    """
    today = datetime.now(timezone.utc).date().isoformat()
    where = ["1=1"]
    params: list[Any] = []
    if month:
        where.append("(from_date IS NULL OR from_date <= ?) AND (to_date IS NULL OR to_date >= ?)")
        params += [f"{month}-31", f"{month}-01"]
    elif active_only:
        where.append("(to_date IS NULL OR to_date >= ?)")
        params.append(today)
    if mart:
        where.append("mart_name = ?")
        params.append(mart)
    rows = conn.execute(
        f"SELECT * FROM domestic_sales WHERE {' AND '.join(where)} ORDER BY to_date, mart_id",
        params,
    ).fetchall()

    wine_ids = sorted({r["dotori_wine_id"] for r in rows})
    matched: dict[int, dict[str, Any]] = {}
    if wine_ids:
        marks = ",".join("?" for _ in wine_ids)
        for m in conn.execute(
            f"""
            SELECT w.dotori_wine_id, MAX(w.vivino_rating) AS vivino_rating,
                   MIN(CASE WHEN o.in_stock = 1 THEN o.landed_krw END) AS best_landed,
                   (SELECT o2.id FROM offers o2 JOIN wines w2 ON w2.id = o2.wine_id
                    WHERE w2.dotori_wine_id = w.dotori_wine_id AND o2.in_stock = 1
                    ORDER BY o2.landed_krw LIMIT 1) AS best_offer_id
            FROM wines w LEFT JOIN offers o ON o.wine_id = w.id
            WHERE w.dotori_wine_id IN ({marks})
            GROUP BY w.dotori_wine_id
            """,
            wine_ids,
        ).fetchall():
            matched[int(m["dotori_wine_id"])] = dict(m)

    items: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        m = matched.get(int(r["dotori_wine_id"]), {})
        score, reasons = score_sale(
            sale=r["sale_price_krw"],
            normal=r["normal_price_krw"],
            market_avg=r["market_avg_krw"],
            market_min=r["market_min_krw"],
            vivino_rating=m.get("vivino_rating"),
            direct_import_krw=m.get("best_landed"),
        )
        normal = r["normal_price_krw"]
        d.update(
            {
                "discount_pct": round((1 - r["sale_price_krw"] / normal) * 100, 1) if normal and normal > r["sale_price_krw"] else 0.0,
                "vs_market_pct": round((1 - r["sale_price_krw"] / r["market_avg_krw"]) * 100, 1) if r["market_avg_krw"] else None,
                "vivino_rating": m.get("vivino_rating"),
                "direct_import_krw": m.get("best_landed"),
                "direct_import_offer_id": m.get("best_offer_id"),
                "deal_score": score,
                "deal_grade": _grade(score),
                "reasons": reasons,
                "is_active": (r["to_date"] or "9999") >= today,
                "dotori_url": f"https://idataground.com/wine/{r['dotori_wine_id']}",
            }
        )
        items.append(d)

    keyers = {
        "score": lambda x: -x["deal_score"],
        "discount": lambda x: -x["discount_pct"],
        "price_asc": lambda x: x["sale_price_krw"],
        "price_desc": lambda x: -x["sale_price_krw"],
        "ending": lambda x: x["to_date"] or "9999",
    }
    items.sort(key=keyers.get(sort, keyers["score"]))
    marts: dict[str, int] = {}
    for it in items:
        marts[it["mart_name"]] = marts.get(it["mart_name"], 0) + 1
    synced = conn.execute("SELECT value FROM app_meta WHERE key = 'domestic_sales_synced_at'").fetchone()
    return {
        "total": len(items),
        "marts": [{"name": k, "count": v} for k, v in sorted(marts.items(), key=lambda kv: -kv[1])],
        "synced_at": synced["value"] if synced else None,
        "items": items[:limit],
    }


def available_months(conn: Any) -> list[str]:
    rows = conn.execute(
        "SELECT DISTINCT substr(from_date, 1, 7) AS m FROM domestic_sales WHERE from_date IS NOT NULL "
        "UNION SELECT DISTINCT substr(to_date, 1, 7) FROM domestic_sales WHERE to_date IS NOT NULL ORDER BY 1 DESC"
    ).fetchall()
    return [r[0] for r in rows if r[0]]


async def sync_domestic_sales(get_conn_fn) -> int:
    rows = await fetch_domestic_sales()
    if not rows:
        return 0
    with get_conn_fn() as conn:
        return store_domestic_sales(conn, rows)
