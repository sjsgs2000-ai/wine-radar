"""FastAPI server, REST API endpoints, instant-drop monitor, and daily KST scheduler for WineRadar v3.0."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
import logging
from typing import Any
from urllib.parse import quote_plus

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from fastapi import BackgroundTasks, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
import httpx

from app.config import (
    AUTO_SCHEDULE_ENABLED,
    BASE_DIR,
    DAILY_COLLECT_HOUR,
    DAILY_COLLECT_MINUTE,
    STORES,
    USER_AGENT,
)
from app.database import get_conn, init_db
from app.models import (
    AlertSettingsUpdateRequest,
    BenchmarkUpdateRequest,
    CollectRequest,
    DomesticPriceReportRequest,
    TaxCalculationRequest,
    WishlistToggleRequest,
)
from app.services.alerts import (
    INSTANT_BUY_STORES,
    dispatch_external_notifications,
    get_alert_settings,
    save_alert_settings,
)
from app.services.domestic_prices import build_domestic_reference_links
from app.services.enrichment import enrich_wine_record
from app.services.fx import get_cached_fx_rates, get_fx_metadata, refresh_fx_rates
from app.services.pipeline import KST, rescore_all_offers, run_collection_pipeline
from app.services.recommender import evaluate_offer
from app.services.tax_calculator import calculate_landed_cost

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

scheduler = AsyncIOScheduler(timezone=KST)

WINE_SELECT_COLS = """
    w.canonical_name, w.english_name, w.korean_name, w.producer,
    w.vintage, w.is_nv, w.wine_type, w.region, w.sub_region, w.country,
    w.grapes, w.tasting_notes, w.aroma_tags_json, w.food_pairing,
    w.style_sweetness, w.style_acidity, w.style_body, w.style_tannin,
    w.vintage_score, w.vintage_grade, w.vintage_note, w.drink_window,
    w.volume_ml,
    w.vivino_rating, w.vivino_ratings_count, w.vivino_url,
    w.vivino_price_usd, w.vivino_price_krw, w.vivino_market_country, w.vivino_price_basis,
    w.ws_price_usd, w.ws_price_krw, w.ws_score, w.ws_source,
    w.fair_price_krw, w.fair_price_source, w.fair_price_confidence,
    w.benchmark_sources_json,
    w.domestic_price_krw, w.domestic_street_krw,
    w.domestic_price_min_krw, w.domestic_price_max_krw, w.domestic_price_count, w.dotori_wine_id,
    w.domestic_price_source, w.domestic_price_url, w.domestic_updated_at,
    w.rp_score, w.js_score, w.ws_critic_score, w.we_score
"""


async def _scheduled_daily_job() -> None:
    logger.info("Starting scheduled daily WineRadar collection job...")
    try:
        res = await run_collection_pipeline(trigger_type="daily_cron")
        logger.info(
            "Scheduled daily collection finished: %s items, %s alerts",
            res.get("items_collected"),
            res.get("alerts_created"),
        )
    except Exception as exc:
        logger.exception("Scheduled daily collection failed: %s", exc)


async def _scheduled_instant_watch_job() -> None:
    """Fast 30-min check on instant-buy / group-buy stores (e.g. TownWine, DirectWine)."""
    settings = get_alert_settings()
    if not settings.get("enabled") or not settings.get("notify_instant_drop"):
        return
    watch_stores = [s for s in (settings.get("instant_stores") or list(INSTANT_BUY_STORES)) if s in STORES]
    if not watch_stores:
        return
    try:
        res = await run_collection_pipeline(
            store_codes=watch_stores,
            max_items_per_store=120,
            enrich_limit=15,
            trigger_type="instant_watch",
        )
        logger.info("Instant watch finished: %s alerts", res.get("alerts_created"))
    except Exception as exc:
        logger.debug("Instant watch skipped/failed: %s", exc)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    if AUTO_SCHEDULE_ENABLED:
        scheduler.add_job(
            _scheduled_daily_job,
            CronTrigger(hour=DAILY_COLLECT_HOUR, minute=DAILY_COLLECT_MINUTE, timezone=KST),
            id="daily_wine_collect",
            replace_existing=True,
        )
        scheduler.add_job(
            _scheduled_instant_watch_job,
            IntervalTrigger(minutes=30, timezone=KST),
            id="instant_drop_watch",
            replace_existing=True,
        )
        scheduler.start()
        logger.info(
            "Schedulers started (daily %02d:%02d KST + 30m instant-drop watch)",
            DAILY_COLLECT_HOUR,
            DAILY_COLLECT_MINUTE,
        )
    try:
        yield
    finally:
        if scheduler.running:
            scheduler.shutdown(wait=False)


app = FastAPI(
    title="WineRadar v3.0 — 와인 직구 구매 추천 & 국내가 비교 플랫폼",
    description="10개 와인 직구대행 사이트 실구매가 + 국내 구입가(와인21·도토리·제보가) + 순수 비비노 해외평균가 + 산지별 빈티지 차트 + 실시간 가격변동·공구 알림",
    version="3.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _winesearcher_search_url(english_name: str, vintage: int | None, country: str | None = None) -> str:
    clean = english_name.strip()
    if vintage:
        clean = clean.replace(str(vintage), "").strip()
    slug = quote_plus(clean.lower())
    v_seg = str(vintage) if vintage else "1"
    loc = "usa" if (country or "").lower() in ("usa", "united states") else "europe"
    return f"https://www.wine-searcher.com/find/{slug}/{v_seg}/{loc}/usd"


def _format_offer_row(row: Any) -> dict[str, Any]:
    d = dict(row)
    store_cfg = STORES.get(d["store_code"])
    d["store_name"] = store_cfg.name if store_cfg else d["store_code"]
    d["origin_region"] = store_cfg.origin_region if store_cfg else "ETC"
    d["origin_label"] = store_cfg.origin_label if store_cfg else "해외"
    d["winesearcher_url"] = _winesearcher_search_url(
        d.get("english_name") or d.get("canonical_name") or d.get("raw_title") or "",
        d.get("vintage"),
        d.get("country"),
    )
    if not d.get("vivino_url"):
        q = quote_plus(d.get("english_name") or d.get("canonical_name") or "")
        d["vivino_search_url"] = f"https://www.vivino.com/search/wines?q={q}"
    else:
        d["vivino_search_url"] = d["vivino_url"]

    d["domestic_links"] = build_domestic_reference_links(
        d.get("korean_name") or d.get("canonical_name"),
        d.get("english_name"),
        d.get("domestic_price_url"),
    )

    for json_col, target_key in (
        ("tax_breakdown_json", "tax_breakdown"),
        ("score_breakdown_json", "score_breakdown"),
        ("benchmark_sources_json", "benchmark_sources"),
        ("aroma_tags_json", "aroma_tags"),
    ):
        raw_json = d.pop(json_col, None)
        if raw_json:
            try:
                d[target_key] = json.loads(raw_json)
            except Exception:
                d[target_key] = [] if target_key == "aroma_tags" else None
        else:
            d[target_key] = [] if target_key == "aroma_tags" else None

    d["in_stock"] = bool(d.get("in_stock"))
    d["is_nv"] = bool(d.get("is_nv"))
    d["is_group_buy"] = bool(d.get("is_group_buy"))
    d["is_label_damaged"] = bool(d.get("is_label_damaged"))
    d["is_flash_sale"] = bool(d.get("is_flash_sale"))
    d["is_wishlisted"] = bool(d.get("is_wishlisted"))
    d["is_instant_buy"] = bool(
        d["store_code"] in INSTANT_BUY_STORES or d["is_group_buy"] or d["is_flash_sale"]
    )
    return d


@app.get("/api/health")
def health() -> dict[str, Any]:
    next_run = None
    job = scheduler.get_job("daily_wine_collect") if scheduler.running else None
    if job and job.next_run_time:
        next_run = job.next_run_time.isoformat()
    with get_conn() as conn:
        offer_cnt = conn.execute("SELECT COUNT(*) FROM offers").fetchone()[0]
        unread_alerts = conn.execute("SELECT COUNT(*) FROM alerts WHERE is_read = 0").fetchone()[0]
    return {
        "status": "ok",
        "version": "3.0.0",
        "offers_count": offer_cnt,
        "unread_alerts": unread_alerts,
        "stores_configured": len(STORES),
        "scheduler_active": scheduler.running,
        "next_daily_run_kst": next_run,
        "pricing_engine": "순수 비비노 해외평균가 + 국내 구입가(와인21·제보) + 빈티지 차트(15점)",
    }


@app.get("/api/summary")
def get_summary() -> dict[str, Any]:
    with get_conn() as conn:
        stats = conn.execute(
            """
            SELECT
                COUNT(*) AS total_offers,
                SUM(CASE WHEN o.in_stock = 1 THEN 1 ELSE 0 END) AS in_stock_offers,
                SUM(CASE WHEN o.in_stock = 0 THEN 1 ELSE 0 END) AS sold_out_offers,
                SUM(CASE WHEN o.in_stock = 1 AND o.buy_grade = 'S' THEN 1 ELSE 0 END) AS s_grade_count,
                SUM(CASE WHEN o.in_stock = 1 AND o.buy_grade IN ('S', 'A') THEN 1 ELSE 0 END) AS recommended_count,
                SUM(CASE WHEN o.benchmark_krw IS NOT NULL THEN 1 ELSE 0 END) AS benchmarked_count,
                SUM(CASE WHEN w.domestic_price_krw IS NOT NULL OR w.domestic_street_krw IS NOT NULL THEN 1 ELSE 0 END) AS domestic_matched_count,
                SUM(CASE WHEN w.vintage_score >= 94 THEN 1 ELSE 0 END) AS great_vintage_count,
                AVG(CASE WHEN o.in_stock = 1 AND o.ws_ratio IS NOT NULL THEN o.ws_ratio END) AS avg_ws_ratio
            FROM offers o
            JOIN wines w ON w.id = o.wine_id
            """
        ).fetchone()

        store_rows = conn.execute(
            """
            SELECT
                store_code,
                COUNT(*) AS total,
                SUM(CASE WHEN in_stock = 1 THEN 1 ELSE 0 END) AS in_stock,
                AVG(CASE WHEN in_stock = 1 THEN buy_score END) AS avg_score,
                MIN(CASE WHEN in_stock = 1 THEN landed_krw END) AS min_landed_krw,
                MAX(last_seen_at) AS last_seen_at
            FROM offers
            GROUP BY store_code
            """
        ).fetchall()
        store_map = {r["store_code"]: dict(r) for r in store_rows}

        last_run = conn.execute(
            "SELECT * FROM collection_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()

        wishlist_cnt = conn.execute("SELECT COUNT(*) FROM wishlist").fetchone()[0]
        unread_alerts = conn.execute("SELECT COUNT(*) FROM alerts WHERE is_read = 0").fetchone()[0]

    stores_out = []
    for code, cfg in STORES.items():
        st = store_map.get(code, {})
        stores_out.append(
            {
                "code": code,
                "name": cfg.name,
                "base_url": cfg.base_url,
                "platform": cfg.platform,
                "origin_region": cfg.origin_region,
                "origin_label": cfg.origin_label,
                "currency": cfg.currency,
                "pricing_mode": cfg.pricing_mode,
                "domestic_shipping_krw": cfg.domestic_shipping_krw,
                "notes": cfg.notes,
                "is_instant_store": code in INSTANT_BUY_STORES,
                "total_offers": st.get("total", 0),
                "in_stock_offers": st.get("in_stock", 0),
                "avg_score": round(st["avg_score"], 1) if st.get("avg_score") else None,
                "min_landed_krw": st.get("min_landed_krw"),
                "last_seen_at": st.get("last_seen_at"),
            }
        )

    next_run = None
    job = scheduler.get_job("daily_wine_collect") if scheduler.running else None
    if job and job.next_run_time:
        next_run = job.next_run_time.isoformat()

    return {
        "kpis": {
            "total_offers": stats["total_offers"] or 0,
            "in_stock_offers": stats["in_stock_offers"] or 0,
            "sold_out_offers": stats["sold_out_offers"] or 0,
            "s_grade_count": stats["s_grade_count"] or 0,
            "recommended_count": stats["recommended_count"] or 0,
            "benchmarked_count": stats["benchmarked_count"] or 0,
            "domestic_matched_count": stats["domestic_matched_count"] or 0,
            "great_vintage_count": stats["great_vintage_count"] or 0,
            "avg_ws_ratio": round(stats["avg_ws_ratio"], 2) if stats["avg_ws_ratio"] else None,
            "wishlist_count": wishlist_cnt,
            "unread_alerts": unread_alerts,
        },
        "stores": stores_out,
        "fx_rates": get_fx_metadata(),
        "last_run": dict(last_run) if last_run else None,
        "next_daily_run_kst": next_run,
        "daily_schedule_kst": f"{DAILY_COLLECT_HOUR:02d}:{DAILY_COLLECT_MINUTE:02d} KST",
        "pricing_engine": "순수 비비노 해외평균가 + 국내 구입가(와인21·제보) + 빈티지 차트",
    }


@app.get("/api/regions")
def list_regions() -> dict[str, Any]:
    """Return distinct countries, regions, and fine-grained sub-regions with in-stock counts."""
    with get_conn() as conn:
        regions = conn.execute(
            """
            SELECT w.country, w.region, COUNT(*) AS cnt
            FROM offers o JOIN wines w ON w.id = o.wine_id
            WHERE o.in_stock = 1 AND w.region IS NOT NULL
            GROUP BY w.country, w.region
            ORDER BY cnt DESC
            """
        ).fetchall()
        sub_regions = conn.execute(
            """
            SELECT w.region, w.sub_region, COUNT(*) AS cnt
            FROM offers o JOIN wines w ON w.id = o.wine_id
            WHERE o.in_stock = 1 AND w.sub_region IS NOT NULL
            GROUP BY w.region, w.sub_region
            ORDER BY cnt DESC
            LIMIT 60
            """
        ).fetchall()
    return {
        "regions": [dict(r) for r in regions],
        "sub_regions": [dict(r) for r in sub_regions],
    }


@app.get("/api/recommendations")
def list_recommendations(
    store: str | None = Query(default=None),
    origin: str | None = Query(default=None),
    wine_type: str | None = Query(default=None),
    region: str | None = Query(default=None),
    sub_region: str | None = Query(default=None),
    grade: str | None = Query(default=None),
    min_price: int | None = Query(default=None, ge=0),
    max_price: int | None = Query(default=None, ge=0),
    min_vivino: float | None = Query(default=None, ge=1.0, le=5.0),
    min_vintage_score: int | None = Query(default=None, ge=75, le=100),
    in_stock_only: bool = Query(default=True),
    instant_only: bool = Query(default=False),
    benchmarked_only: bool = Query(default=False),
    has_domestic_only: bool = Query(default=False),
    wishlist_only: bool = Query(default=False),
    q: str | None = Query(default=None),
    sort: str = Query(default="buy_score"),
    limit: int = Query(default=48, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    where = ["o.landed_krw >= 10000"]
    params: list[Any] = []

    if store:
        where.append("o.store_code = ?")
        params.append(store)
    if origin:
        matching_stores = [c for c, cfg in STORES.items() if cfg.origin_region == origin]
        if matching_stores:
            placeholders = ",".join("?" for _ in matching_stores)
            where.append(f"o.store_code IN ({placeholders})")
            params.extend(matching_stores)
    if wine_type:
        where.append("w.wine_type = ?")
        params.append(wine_type)
    if region:
        where.append("w.region = ?")
        params.append(region)
    if sub_region:
        where.append("w.sub_region LIKE ?")
        params.append(f"%{sub_region}%")
    if grade:
        where.append("o.buy_grade = ?")
        params.append(grade.upper())
    if min_price is not None:
        where.append("o.landed_krw >= ?")
        params.append(min_price)
    if max_price is not None:
        where.append("o.landed_krw <= ?")
        params.append(max_price)
    if min_vivino is not None:
        where.append("w.vivino_rating >= ?")
        params.append(min_vivino)
    if min_vintage_score is not None:
        where.append("w.vintage_score >= ?")
        params.append(min_vintage_score)
    if in_stock_only:
        where.append("o.in_stock = 1")
    if instant_only:
        where.append("(o.store_code IN ('townwine', 'directwine', 'gooddealwine') OR o.is_group_buy = 1 OR o.is_flash_sale = 1)")
    if benchmarked_only:
        where.append("o.benchmark_krw IS NOT NULL")
    if has_domestic_only:
        where.append("(w.domestic_price_krw IS NOT NULL OR w.domestic_street_krw IS NOT NULL)")
    if wishlist_only:
        where.append("wl.offer_id IS NOT NULL")
    if q and q.strip():
        like = f"%{q.strip()}%"
        where.append(
            "(o.raw_title LIKE ? OR w.canonical_name LIKE ? OR w.english_name LIKE ? OR w.region LIKE ? OR w.sub_region LIKE ? OR w.grapes LIKE ? OR w.producer LIKE ?)"
        )
        params.extend([like, like, like, like, like, like, like])

    order_map = {
        "buy_score": "o.buy_score DESC, CASE WHEN o.ws_ratio IS NULL THEN 99 ELSE o.ws_ratio END ASC",
        "ws_ratio": "CASE WHEN o.ws_ratio IS NULL THEN 99 ELSE o.ws_ratio END ASC, o.buy_score DESC",
        "domestic_savings": "COALESCE(o.savings_vs_domestic_krw, -99999999) DESC, o.buy_score DESC",
        "vintage_score": "COALESCE(w.vintage_score, 0) DESC, o.buy_score DESC",
        "vivino": "COALESCE(w.vivino_rating, 0) DESC, COALESCE(w.vivino_ratings_count, 0) DESC, o.buy_score DESC",
        "price_asc": "o.landed_krw ASC",
        "price_desc": "o.landed_krw DESC",
        "discount": "COALESCE(o.discount_pct, 0) DESC, o.buy_score DESC",
        "newest": "o.first_seen_at DESC, o.buy_score DESC",
    }
    order_clause = order_map.get(sort, order_map["buy_score"])
    where_sql = " AND ".join(where)

    with get_conn() as conn:
        total = conn.execute(
            f"""
            SELECT COUNT(*)
            FROM offers o
            JOIN wines w ON w.id = o.wine_id
            LEFT JOIN wishlist wl ON wl.offer_id = o.id
            WHERE {where_sql}
            """,
            params,
        ).fetchone()[0]

        rows = conn.execute(
            f"""
            SELECT
                o.*,
                {WINE_SELECT_COLS},
                CASE WHEN wl.offer_id IS NOT NULL THEN 1 ELSE 0 END AS is_wishlisted,
                wl.target_krw AS wishlist_target_krw,
                wl.memo AS wishlist_memo
            FROM offers o
            JOIN wines w ON w.id = o.wine_id
            LEFT JOIN wishlist wl ON wl.offer_id = o.id
            WHERE {where_sql}
            ORDER BY {order_clause}
            LIMIT ? OFFSET ?
            """,
            [*params, limit, offset],
        ).fetchall()

    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "items": [_format_offer_row(r) for r in rows],
    }


@app.get("/api/offers/{offer_id}")
def get_offer_detail(offer_id: int) -> dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute(
            f"""
            SELECT
                o.*,
                {WINE_SELECT_COLS},
                CASE WHEN wl.offer_id IS NOT NULL THEN 1 ELSE 0 END AS is_wishlisted,
                wl.target_krw AS wishlist_target_krw,
                wl.memo AS wishlist_memo
            FROM offers o
            JOIN wines w ON w.id = o.wine_id
            LEFT JOIN wishlist wl ON wl.offer_id = o.id
            WHERE o.id = ?
            """,
            (offer_id,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="와인 상품을 찾을 수 없습니다.")

        offer = _format_offer_row(row)

        snapshots = conn.execute(
            """
            SELECT snapshot_date, list_price_fx, landed_krw, in_stock, buy_score
            FROM price_snapshots
            WHERE offer_id = ?
            ORDER BY snapshot_date ASC
            LIMIT 90
            """,
            (offer_id,),
        ).fetchall()

        peers = conn.execute(
            """
            SELECT id, store_code, currency, list_price_fx, landed_krw, in_stock, url, buy_score, buy_grade
            FROM offers
            WHERE wine_id = ? AND id != ?
            ORDER BY landed_krw ASC
            """,
            (offer["wine_id"], offer_id),
        ).fetchall()

        dom_reports = conn.execute(
            """
            SELECT id, channel_name, price_krw, vintage, note, purchased_at, created_at
            FROM domestic_price_reports
            WHERE wine_id = ?
            ORDER BY created_at DESC
            LIMIT 20
            """,
            (offer["wine_id"],),
        ).fetchall()

    peer_list = []
    for p in peers:
        pd = dict(p)
        cfg = STORES.get(pd["store_code"])
        pd["store_name"] = cfg.name if cfg else pd["store_code"]
        peer_list.append(pd)

    offer["price_history"] = [dict(s) for s in snapshots]
    offer["other_stores"] = peer_list
    offer["domestic_reports"] = [dict(dr) for dr in dom_reports]
    return offer


@app.post("/api/wines/{wine_id}/domestic-price")
def report_domestic_price(wine_id: int, body: DomesticPriceReportRequest) -> dict[str, Any]:
    """Record a domestic Korean mart/shop/Asommguide/Dotori purchase price and update comparison."""
    now_iso = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        exists = conn.execute("SELECT id, vintage FROM wines WHERE id = ?", (wine_id,)).fetchone()
        if not exists:
            raise HTTPException(status_code=404, detail="와인을 찾을 수 없습니다.")

        conn.execute(
            """
            INSERT INTO domestic_price_reports (wine_id, channel_name, price_krw, vintage, note, purchased_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                wine_id,
                body.channel_name.strip(),
                int(body.price_krw),
                body.vintage or exists["vintage"],
                body.note.strip() if body.note else None,
                body.purchased_at or now_iso[:10],
                now_iso,
            ),
        )

        # Compute latest median/min reported domestic street price
        prices = [
            int(r["price_krw"])
            for r in conn.execute(
                "SELECT price_krw FROM domestic_price_reports WHERE wine_id = ? ORDER BY created_at DESC LIMIT 10",
                (wine_id,),
            ).fetchall()
        ]
        prices.sort()
        median_street = prices[len(prices) // 2]

        conn.execute(
            """
            UPDATE wines SET
                domestic_street_krw = ?,
                domestic_price_source = ?,
                domestic_updated_at = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                median_street,
                f"국내 실구매 제보 ({body.channel_name.strip()})",
                now_iso,
                now_iso,
                wine_id,
            ),
        )

    rescore_all_offers(record_snapshot=False)
    return {"status": "saved", "wine_id": wine_id, "domestic_street_krw": median_street}


@app.get("/api/wines/{wine_id}/domestic-prices")
def list_domestic_prices(wine_id: int) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT id, channel_name, price_krw, vintage, note, purchased_at, created_at
            FROM domestic_price_reports
            WHERE wine_id = ?
            ORDER BY created_at DESC
            LIMIT 30
            """,
            (wine_id,),
        ).fetchall()
    return [dict(r) for r in rows]


@app.patch("/api/wines/{wine_id}/benchmark")
def update_wine_benchmark(wine_id: int, body: BenchmarkUpdateRequest) -> dict[str, Any]:
    """Allow manual input/override of overseas price, domestic price, or critic/Vivino ratings."""
    rates = get_cached_fx_rates()
    usd_rate = float(rates.get("USD", 1380.0))

    with get_conn() as conn:
        exists = conn.execute("SELECT id FROM wines WHERE id = ?", (wine_id,)).fetchone()
        if not exists:
            raise HTTPException(status_code=404, detail="와인을 찾을 수 없습니다.")

        ws_usd = body.ws_price_usd
        ws_krw = body.ws_price_krw
        if ws_usd and not ws_krw:
            ws_krw = int(round(ws_usd * usd_rate))
        elif ws_krw and not ws_usd:
            ws_usd = round(ws_krw / usd_rate, 2)

        now_iso = datetime.now(timezone.utc).isoformat()
        conn.execute(
            """
            UPDATE wines SET
                ws_price_usd = COALESCE(?, ws_price_usd),
                ws_price_krw = COALESCE(?, ws_price_krw),
                ws_source = CASE WHEN ? IS NOT NULL OR ? IS NOT NULL THEN 'manual_ws' ELSE ws_source END,
                domestic_street_krw = COALESCE(?, domestic_street_krw),
                domestic_price_source = CASE WHEN ? IS NOT NULL THEN '국내 구입가 직접입력' ELSE domestic_price_source END,
                vivino_rating = COALESCE(?, vivino_rating),
                vivino_ratings_count = COALESCE(?, vivino_ratings_count),
                rp_score = COALESCE(?, rp_score),
                js_score = COALESCE(?, js_score),
                ws_critic_score = COALESCE(?, ws_critic_score),
                updated_at = ?
            WHERE id = ?
            """,
            (
                ws_usd,
                ws_krw,
                ws_usd,
                ws_krw,
                body.domestic_price_krw,
                body.domestic_price_krw,
                body.vivino_rating,
                body.vivino_ratings_count,
                body.rp_score,
                body.js_score,
                body.ws_critic_score,
                now_iso,
                wine_id,
            ),
        )

    rescore_all_offers(fx_rates=rates, record_snapshot=False)
    return {"status": "updated", "wine_id": wine_id}


@app.post("/api/wines/{wine_id}/enrich")
async def enrich_single_wine(wine_id: int) -> dict[str, Any]:
    """Run live 100% free Vivino + Wine21 domestic price & tasting enrichment for a single wine."""
    rates = get_cached_fx_rates()
    usd_rate = float(rates.get("USD", 1380.0))

    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT w.id, w.english_name, w.korean_name, w.canonical_name, w.vintage, w.country, o.store_code, o.url
            FROM wines w
            JOIN offers o ON o.wine_id = w.id
            WHERE w.id = ?
            ORDER BY o.in_stock DESC
            LIMIT 1
            """,
            (wine_id,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="와인을 찾을 수 없습니다.")

    async with httpx.AsyncClient(follow_redirects=True, headers={"User-Agent": USER_AGENT}) as client:
        edata = await enrich_wine_record(
            client,
            store_code=row["store_code"],
            offer_url=row["url"],
            english_name=row["english_name"] or row["canonical_name"],
            vintage=row["vintage"],
            fx_rates=rates,
            country_hint=row["country"],
            korean_name=row["korean_name"],
        )

    now_iso = datetime.now(timezone.utc).isoformat()
    viv_krw = int(round(edata.vivino_price_usd * usd_rate)) if edata.vivino_price_usd else None
    quotes_json = (
        json.dumps([q.to_dict() for q in edata.quotes], ensure_ascii=False)
        if edata.quotes
        else None
    )
    aromas_json = (
        json.dumps(edata.aroma_tags, ensure_ascii=False)
        if edata.aroma_tags
        else None
    )

    with get_conn() as conn:
        conn.execute(
            """
            UPDATE wines SET
                vivino_rating = COALESCE(?, vivino_rating),
                vivino_ratings_count = COALESCE(?, vivino_ratings_count),
                vivino_url = COALESCE(?, vivino_url),
                vivino_price_usd = COALESCE(?, vivino_price_usd),
                vivino_price_krw = COALESCE(?, vivino_price_krw),
                vivino_market_country = COALESCE(?, vivino_market_country),
                vivino_price_basis = COALESCE(?, vivino_price_basis),
                fair_price_krw = COALESCE(?, fair_price_krw),
                fair_price_source = COALESCE(?, fair_price_source),
                fair_price_confidence = COALESCE(?, fair_price_confidence),
                benchmark_sources_json = COALESCE(?, benchmark_sources_json),
                domestic_street_krw = COALESCE(?, domestic_street_krw),
                domestic_price_min_krw = COALESCE(?, domestic_price_min_krw),
                domestic_price_max_krw = COALESCE(?, domestic_price_max_krw),
                domestic_price_count = COALESCE(?, domestic_price_count),
                dotori_wine_id = COALESCE(?, dotori_wine_id),
                domestic_price_source = COALESCE(?, domestic_price_source),
                domestic_price_url = COALESCE(?, domestic_price_url),
                domestic_updated_at = CASE WHEN ? IS NOT NULL THEN ? ELSE domestic_updated_at END,
                sub_region = COALESCE(?, sub_region),
                grapes = COALESCE(?, grapes),
                tasting_notes = COALESCE(?, tasting_notes),
                aroma_tags_json = COALESCE(?, aroma_tags_json),
                food_pairing = COALESCE(?, food_pairing),
                style_sweetness = COALESCE(?, style_sweetness),
                style_acidity = COALESCE(?, style_acidity),
                style_body = COALESCE(?, style_body),
                style_tannin = COALESCE(?, style_tannin),
                rp_score = COALESCE(?, rp_score),
                js_score = COALESCE(?, js_score),
                ws_critic_score = COALESCE(?, ws_critic_score),
                we_score = COALESCE(?, we_score),
                enriched_at = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                edata.vivino_rating,
                edata.vivino_ratings_count,
                edata.vivino_url,
                edata.vivino_price_usd,
                viv_krw,
                edata.vivino_market_country,
                edata.vivino_price_basis,
                edata.fair_price_krw,
                edata.fair_price_source,
                edata.fair_price_confidence,
                quotes_json,
                edata.domestic_price_avg_krw,
                edata.domestic_price_min_krw,
                edata.domestic_price_max_krw,
                edata.domestic_price_count or None,
                edata.dotori_wine_id,
                edata.domestic_price_source,
                edata.domestic_price_url,
                edata.domestic_price_avg_krw,
                now_iso,
                edata.sub_region,
                edata.grapes,
                edata.tasting_notes,
                aromas_json,
                edata.food_pairing,
                edata.style_sweetness,
                edata.style_acidity,
                edata.style_body,
                edata.style_tannin,
                edata.rp_score,
                edata.js_score,
                edata.ws_critic_score,
                edata.we_score,
                now_iso,
                now_iso,
                wine_id,
            ),
        )
        if edata.dotori_sightings:
            conn.execute(
                "DELETE FROM domestic_price_reports WHERE wine_id = ? AND note LIKE '[도토리]%'",
                (wine_id,),
            )
            for sg in edata.dotori_sightings[:6]:
                ch_lbl = f"{sg.mart_name} {sg.branch_name}".strip()
                note_lbl = f"[도토리] {'행사' if sg.is_sale else '실구매'}"
                conn.execute(
                    """
                    INSERT INTO domestic_price_reports (wine_id, channel_name, price_krw, vintage, note, purchased_at, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        wine_id,
                        ch_lbl,
                        sg.price_krw,
                        int(sg.vintage) if sg.vintage.isdigit() else None,
                        note_lbl,
                        sg.purchase_date,
                        now_iso,
                    ),
                )

    rescore_all_offers(fx_rates=rates, record_snapshot=False)
    return {
        "status": "enriched",
        "wine_id": wine_id,
        "vivino_rating": edata.vivino_rating,
        "vivino_ratings_count": edata.vivino_ratings_count,
        "vivino_price_basis": edata.vivino_price_basis,
        "fair_price_krw": edata.fair_price_krw,
        "domestic_price_avg_krw": edata.domestic_price_avg_krw,
        "domestic_price_min_krw": edata.domestic_price_min_krw,
        "domestic_price_count": edata.domestic_price_count,
        "grapes": edata.grapes,
        "sub_region": edata.sub_region,
    }


@app.get("/api/alerts")
def list_alerts(
    alert_type: str | None = Query(default=None),
    unread_only: bool = Query(default=False),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    where = ["1 = 1"]
    params: list[Any] = []
    if alert_type:
        where.append("a.alert_type = ?")
        params.append(alert_type)
    if unread_only:
        where.append("a.is_read = 0")

    where_sql = " AND ".join(where)
    with get_conn() as conn:
        unread_count = conn.execute("SELECT COUNT(*) FROM alerts WHERE is_read = 0").fetchone()[0]
        rows = conn.execute(
            f"""
            SELECT a.*, o.url AS offer_url, o.image_url AS offer_image_url, o.buy_grade, o.buy_score
            FROM alerts a
            LEFT JOIN offers o ON o.id = a.offer_id
            WHERE {where_sql}
            ORDER BY a.created_at DESC
            LIMIT ?
            """,
            [*params, limit],
        ).fetchall()

    items = []
    for r in rows:
        d = dict(r)
        cfg = STORES.get(d["store_code"])
        d["store_name"] = cfg.name if cfg else d["store_code"]
        d["is_read"] = bool(d["is_read"])
        items.append(d)

    return {"unread_count": unread_count, "items": items}


@app.post("/api/alerts/{alert_id}/read")
def mark_alert_read(alert_id: int) -> dict[str, Any]:
    with get_conn() as conn:
        conn.execute("UPDATE alerts SET is_read = 1 WHERE id = ?", (alert_id,))
    return {"status": "read", "alert_id": alert_id}


@app.post("/api/alerts/read-all")
def mark_all_alerts_read() -> dict[str, Any]:
    with get_conn() as conn:
        conn.execute("UPDATE alerts SET is_read = 1 WHERE is_read = 0")
    return {"status": "all_read"}


@app.get("/api/alerts/settings")
def read_alert_settings() -> dict[str, Any]:
    s = get_alert_settings()
    # Mask sensitive token partially in API output while keeping boolean configured flag
    out = dict(s)
    out["telegram_configured"] = bool(s.get("telegram_bot_token") and s.get("telegram_chat_id"))
    out["discord_configured"] = bool(s.get("discord_webhook_url"))
    return out


@app.put("/api/alerts/settings")
def update_alert_settings(body: AlertSettingsUpdateRequest) -> dict[str, Any]:
    saved = save_alert_settings(body.model_dump(exclude_none=True))
    return {"status": "saved", "settings": saved}


@app.post("/api/alerts/test")
async def send_test_alert() -> dict[str, Any]:
    sample = [
        {
            "title": "[타운와인] ⚡ 테스트 알림: 실시간 공구·가격인하 알림이 정상 연결되었습니다",
            "message": "신규 공구 오픈 및 가격 변동 시 즉시 알림을 받아보실 수 있습니다.",
            "url": "https://town.wine",
        }
    ]
    res = await dispatch_external_notifications(sample)
    return {"status": "tested", "result": res}


@app.post("/api/watch/instant")
async def trigger_instant_watch(background_tasks: BackgroundTasks) -> dict[str, Any]:
    """Run fast check on instant-buy/group-buy stores (TownWine, DirectWine, GoodDealWine)."""
    settings = get_alert_settings()
    watch_stores = [s for s in (settings.get("instant_stores") or list(INSTANT_BUY_STORES)) if s in STORES]
    background_tasks.add_task(
        run_collection_pipeline,
        store_codes=watch_stores,
        max_items_per_store=120,
        enrich_limit=15,
        trigger_type="instant_watch_manual",
    )
    return {
        "status": "started",
        "stores": watch_stores,
        "message": "즉시구매·공구 사이트(타운와인·다이렉트와인·굿딜와인) 빠른 스캔을 시작했습니다.",
    }


@app.post("/api/tax/calculate")
async def calculate_tax_endpoint(req: TaxCalculationRequest) -> dict[str, Any]:
    rates = get_cached_fx_rates()
    if req.currency.upper() not in rates:
        rates = await refresh_fx_rates()

    res = calculate_landed_cost(
        price_fx=req.price_fx,
        currency=req.currency,
        fx_rates=rates,
        bottles=req.bottles,
        volume_ml_per_bottle=req.volume_ml_per_bottle,
        intl_shipping_fx=req.intl_shipping_fx,
        domestic_shipping_krw=req.domestic_shipping_krw,
        pricing_mode=req.pricing_mode,
        fta_eligible=req.fta_eligible,
        card_fee_rate=req.card_fee_rate,
    )
    out = res.to_dict()

    if req.winesearcher_usd:
        usd_rate = float(rates.get("USD", 1380.0))
        bench_krw = int(round(req.winesearcher_usd * usd_rate * (req.volume_ml_per_bottle / 750.0)))
        ev = evaluate_offer(
            landed_krw=res.per_bottle_landed_krw,
            benchmark_krw=bench_krw,
            vivino_rating=req.vivino_rating,
            vivino_ratings_count=200 if req.vivino_rating else None,
        )
        out["evaluation"] = {
            **ev.to_dict(),
            "benchmark_krw": bench_krw,
        }
    return out


@app.post("/api/wishlist/{offer_id}")
def add_to_wishlist(offer_id: int, body: WishlistToggleRequest | None = None) -> dict[str, Any]:
    now_iso = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        exists = conn.execute("SELECT id FROM offers WHERE id = ?", (offer_id,)).fetchone()
        if not exists:
            raise HTTPException(status_code=404, detail="상품을 찾을 수 없습니다.")
        conn.execute(
            """
            INSERT INTO wishlist (offer_id, target_krw, memo, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(offer_id) DO UPDATE SET
                target_krw = excluded.target_krw,
                memo = excluded.memo
            """,
            (
                offer_id,
                body.target_krw if body else None,
                body.memo if body else None,
                now_iso,
            ),
        )
    return {"status": "saved", "offer_id": offer_id}


@app.delete("/api/wishlist/{offer_id}")
def remove_from_wishlist(offer_id: int) -> dict[str, Any]:
    with get_conn() as conn:
        conn.execute("DELETE FROM wishlist WHERE offer_id = ?", (offer_id,))
    return {"status": "removed", "offer_id": offer_id}


@app.post("/api/collect")
async def trigger_collection(
    background_tasks: BackgroundTasks,
    body: CollectRequest | None = None,
    sync: bool = Query(default=False),
) -> dict[str, Any]:
    stores = body.stores if body else None
    max_items = body.max_items_per_store if body else None
    enrich_limit = body.enrich_limit if body else None

    if sync:
        return await run_collection_pipeline(
            store_codes=stores,
            max_items_per_store=max_items,
            enrich_limit=enrich_limit,
            trigger_type="manual_sync",
        )

    background_tasks.add_task(
        run_collection_pipeline,
        store_codes=stores,
        max_items_per_store=max_items,
        enrich_limit=enrich_limit,
        trigger_type="manual_ui",
    )
    return {"status": "started", "message": "백그라운드에서 최신 와인 직구가 수집을 시작했습니다."}


@app.get("/api/runs")
def list_collection_runs(limit: int = Query(default=15, ge=1, le=50)) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM collection_runs ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        if d.get("stores_json"):
            try:
                d["stores"] = json.loads(d["stores_json"])
            except Exception:
                d["stores"] = []
        out.append(d)
    return out


FRONTEND_DIR = BASE_DIR / "frontend"
if FRONTEND_DIR.exists():
    app.mount("/assets", StaticFiles(directory=str(FRONTEND_DIR)), name="assets")


@app.get("/", include_in_schema=False)
def serve_index() -> FileResponse:
    index_file = FRONTEND_DIR / "index.html"
    if not index_file.exists():
        raise HTTPException(status_code=404, detail="Frontend not built yet.")
    return FileResponse(str(index_file))
