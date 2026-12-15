"""FastAPI server, REST API endpoints, instant-drop monitor, and daily KST scheduler for WineRadar v3.0."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import hmac
import ipaddress
import json
import logging
import re
from typing import Any
from urllib.parse import quote_plus

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
import httpx

from app.config import (
    ADMIN_TOKEN,
    AUTO_SCHEDULE_ENABLED,
    BASE_DIR,
    CORS_ORIGINS,
    DAILY_COLLECT_HOUR,
    DAILY_COLLECT_MINUTE,
    ENRICH_INTERVAL_MINUTES,
    OVERSEAS_SYNC_HOURS,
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
    masked_alert_settings,
    save_alert_settings,
)
from app.services.domestic_prices import build_domestic_reference_links, recompute_domestic_reference
from app.services.domestic_market import search_domestic_sources
from app.services.enrichment import enrich_wine_record
from app.services.fx import get_cached_fx_rates, get_fx_metadata, refresh_fx_rates
from app.services.geography import country_order, geo_labels
from app.services.vintage_chart import all_charts, chart_for
from app.services.pipeline import (
    KST,
    apply_enrichment,
    enrichment_backlog_counts,
    ensure_geo_backfill,
    run_enrichment_backlog,
    rescore_all_offers,
    run_collection_pipeline,
    sync_overseas_prices,
    sync_vinobot_if_due,
    sync_overseas_shops_if_due,
)
from app.services.domestic_sales import available_months, list_domestic_sales, sync_domestic_sales
from app.services.overseas_shops import SHOP_NAMES
from app.services.overseas_sync import last_sync_info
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
    w.benchmark_sources_json, w.shop_price_usd, w.shop_price_confidence, w.shop_price_note,
    w.domestic_price_krw, w.domestic_street_krw,
    w.domestic_price_min_krw, w.domestic_price_max_krw, w.domestic_price_count, w.dotori_wine_id,
    w.domestic_price_source, w.domestic_price_url, w.domestic_updated_at,
    w.domestic_ref_min_krw, w.domestic_ref_max_krw,
    w.rp_score, w.js_score, w.ws_critic_score, w.we_score
"""


async def _scheduled_daily_job() -> None:
    logger.info("Starting scheduled daily WineRadar collection job...")
    try:
        # Wait behind a running quick scan instead of silently skipping today's full run
        res = await run_collection_pipeline(trigger_type="daily_cron", wait_if_running=True)
        logger.info(
            "Scheduled daily collection %s: %s items, %s alerts",
            res.get("status"),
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
        if res.get("status") == "already_running":
            logger.info("Instant watch skipped: another collection is running")
        else:
            logger.info("Instant watch finished: %s alerts", res.get("alerts_created"))
    except Exception as exc:
        logger.debug("Instant watch skipped/failed: %s", exc)


async def _scheduled_enrichment_backlog_job() -> None:
    """Every few minutes: fetch overseas prices for wines that still have none."""
    try:
        res = await run_enrichment_backlog()
        if res.get("status") == "ok":
            logger.info(
                "Enrichment backlog: %s processed, %s found, %s still due",
                res.get("processed"), res.get("found"), res.get("due"),
            )
    except Exception as exc:
        logger.warning("Enrichment backlog failed: %s", exc)


async def _scheduled_vinobot_job() -> None:
    """Refresh the 비노봇 domestic price list when it is a week old (checked every 6 hours)."""
    try:
        n = await sync_vinobot_if_due()
        if n:
            logger.info("비노봇 price list synced: %d wines", n)
    except Exception as exc:
        logger.warning("비노봇 sync failed: %s", exc)


async def _scheduled_overseas_shops_job() -> None:
    """Refresh the US wine shops' price lists once a day (checked every 6 hours)."""
    try:
        n = await sync_overseas_shops_if_due()
        if n:
            logger.info("Overseas wine shop lists synced: %d wines", n)
    except Exception as exc:
        logger.warning("Overseas wine shop sync failed: %s", exc)


async def _scheduled_overseas_sync_job() -> None:
    """Pull overseas Vivino prices published by the GitHub Actions job (every few hours)."""
    try:
        res = await sync_overseas_prices()
        if res.get("status") == "ok":
            logger.info("Overseas prices synced: %s matched, %s newly priced", res.get("matched"), res.get("priced"))
    except Exception as exc:
        logger.warning("Overseas price sync failed: %s", exc)


async def _scheduled_domestic_sales_job() -> None:
    """Refresh the 도토리와인 mart promotions (they change weekly to monthly)."""
    try:
        n = await sync_domestic_sales(get_conn)
        logger.info("Domestic promotions refreshed: %d", n)
    except Exception as exc:
        logger.warning("Domestic promotion sync failed: %s", exc)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    try:
        ensure_geo_backfill()
    except Exception as exc:  # never block startup on a data migration
        logger.warning("Geography backfill failed: %s", exc)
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
            max_instances=1,
            coalesce=True,
        )
        scheduler.add_job(
            _scheduled_enrichment_backlog_job,
            IntervalTrigger(minutes=max(1, ENRICH_INTERVAL_MINUTES), timezone=KST),
            id="enrichment_backlog",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        scheduler.add_job(
            _scheduled_vinobot_job,
            IntervalTrigger(hours=6, timezone=KST),
            id="vinobot_sync",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            next_run_time=datetime.now(timezone.utc) + timedelta(minutes=2),
        )
        scheduler.add_job(
            _scheduled_overseas_shops_job,
            IntervalTrigger(hours=6, timezone=KST),
            id="overseas_shops_sync",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            next_run_time=datetime.now(timezone.utc) + timedelta(minutes=4),
        )
        scheduler.add_job(
            _scheduled_overseas_sync_job,
            IntervalTrigger(hours=max(1, OVERSEAS_SYNC_HOURS), timezone=KST),
            id="overseas_sync",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            next_run_time=datetime.now(timezone.utc) + timedelta(seconds=30),
        )
        scheduler.add_job(
            _scheduled_domestic_sales_job,
            CronTrigger(hour=7, minute=30, timezone=KST),
            id="domestic_sales",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            next_run_time=datetime.now(timezone.utc) + timedelta(seconds=20),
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
    description="10개 와인 직구대행 사이트 실구매가 + 국내 실구매가(직접입력·도토리, 비교용) + 비비노 순수 해외 중앙값 + 산지별 빈티지 차트 + 실시간 가격변동·공구 알림",
    version="3.0.0",
    lifespan=lifespan,
)

if CORS_ORIGINS:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=CORS_ORIGINS,
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["Content-Type", "X-Admin-Token", "Authorization"],
    )

# Read-only or harmless endpoints that never need the admin token
_PUBLIC_WRITE_PATHS = {"/api/tax/calculate"}
_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
_PROTECTED_READ_PATHS = {"/api/alerts/settings"}


def _is_private_client(host: str | None) -> bool:
    if not host:
        return False
    if host in ("localhost", "testclient"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private


def _request_token(request: Request) -> str:
    tok = request.headers.get("x-admin-token") or ""
    auth = request.headers.get("authorization") or ""
    if not tok and auth.lower().startswith("bearer "):
        tok = auth[7:]
    return tok.strip()


@app.middleware("http")
async def admin_guard(request: Request, call_next):
    """Protect state-changing API calls and secret settings.

    - ADMIN_TOKEN set: every write (and the alert-settings read) needs the token
      in ``X-Admin-Token`` or ``Authorization: Bearer``.
    - ADMIN_TOKEN unset: writes are accepted only from loopback / private-network clients,
      so a server published to the internet cannot be reconfigured by strangers.
    """
    path = request.url.path
    needs_guard = path.startswith("/api/") and (
        (request.method not in _SAFE_METHODS and path not in _PUBLIC_WRITE_PATHS)
        or path in _PROTECTED_READ_PATHS
    )
    if needs_guard:
        if ADMIN_TOKEN:
            if not hmac.compare_digest(_request_token(request), ADMIN_TOKEN):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "관리자 토큰이 필요합니다 (X-Admin-Token).", "auth_required": True},
                )
        elif not _is_private_client(request.client.host if request.client else None):
            return JSONResponse(
                status_code=403,
                content={
                    "detail": "외부 네트워크에서의 변경 요청은 차단됩니다. 서버에 ADMIN_TOKEN을 설정하세요.",
                    "auth_required": True,
                },
            )
    return await call_next(request)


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
    d.update(geo_labels(d.get("country"), d.get("region"), d.get("sub_region")))
    d["has_domestic_price"] = bool(d.get("domestic_street_krw"))
    # Without an overseas benchmark the price pillar is provisional (see recommender)
    d["price_verified"] = bool(d.get("benchmark_krw"))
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

    # How far the overseas benchmark can be trusted (high | medium | low), set by the scorer
    sb = d.get("score_breakdown") if isinstance(d.get("score_breakdown"), dict) else {}
    d["price_confidence"] = sb.get("price_confidence") if d["price_verified"] else None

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
        overseas = last_sync_info(conn)
        shops = conn.execute(
            """
            SELECT (SELECT COUNT(*) FROM overseas_shop_catalog) AS listings,
                   (SELECT MAX(synced_at) FROM overseas_shop_catalog) AS synced_at,
                   (SELECT COUNT(*) FROM wines WHERE shop_price_usd IS NOT NULL) AS matched
            """
        ).fetchone()
    return {
        "overseas_sync": overseas,
        "overseas_shops": dict(shops) if shops else None,
        "status": "ok",
        "version": "3.0.0",
        "offers_count": offer_cnt,
        "unread_alerts": unread_alerts,
        "stores_configured": len(STORES),
        "scheduler_active": scheduler.running,
        "next_daily_run_kst": next_run,
        "enrichment_backlog": enrichment_backlog_counts(),
        "pricing_engine": "비비노 순수 해외 중앙값 + 국내 실구매가(직접입력·도토리, 비교용) + 빈티지 차트(15점)",
    }


def _median_ws_ratio() -> float | None:
    """Median landed/overseas ratio of in-stock offers (an average is dragged up by outliers)."""
    with get_conn() as conn:
        vals = [
            r[0]
            for r in conn.execute(
                "SELECT ws_ratio FROM offers WHERE in_stock = 1 AND ws_ratio IS NOT NULL ORDER BY ws_ratio"
            ).fetchall()
        ]
    if not vals:
        return None
    mid = len(vals) // 2
    med = vals[mid] if len(vals) % 2 else (vals[mid - 1] + vals[mid]) / 2
    return round(float(med), 2)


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
                SUM(CASE WHEN o.in_stock = 1 AND w.domestic_street_krw IS NOT NULL THEN 1 ELSE 0 END) AS domestic_matched_count,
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
            "avg_ws_ratio": _median_ws_ratio(),
            "wishlist_count": wishlist_cnt,
            "unread_alerts": unread_alerts,
        },
        "stores": stores_out,
        "fx_rates": get_fx_metadata(),
        "last_run": dict(last_run) if last_run else None,
        "next_daily_run_kst": next_run,
        "daily_schedule_kst": f"{DAILY_COLLECT_HOUR:02d}:{DAILY_COLLECT_MINUTE:02d} KST",
        "pricing_engine": "비비노 순수 해외 중앙값 + 국내 실구매가(직접입력·도토리, 비교용) + 빈티지 차트",
    }


@app.get("/api/regions")
def list_regions(in_stock_only: bool = Query(default=True)) -> dict[str, Any]:
    """Return the canonical country → region → sub-region tree with offer counts."""
    stock_sql = "AND o.in_stock = 1" if in_stock_only else ""
    with get_conn() as conn:
        rows = conn.execute(
            f"""
            SELECT w.country, w.region, w.sub_region, COUNT(*) AS cnt
            FROM offers o JOIN wines w ON w.id = o.wine_id
            WHERE o.landed_krw >= 10000 {stock_sql}
            GROUP BY w.country, w.region, w.sub_region
            """
        ).fetchall()

    order = country_order()
    tree: dict[str, dict[str, Any]] = {}
    unknown = 0
    for r in rows:
        c, rg, sr, cnt = r["country"], r["region"], r["sub_region"], int(r["cnt"])
        if not c:
            unknown += cnt
            continue
        labels = geo_labels(c, rg, sr)
        cn = tree.setdefault(c, {"country": c, "label": labels["country_label"], "cnt": 0, "_regions": {}})
        cn["cnt"] += cnt
        if not rg:
            continue
        rn = cn["_regions"].setdefault(rg, {"region": rg, "label": labels["region_label"], "cnt": 0, "_subs": {}})
        rn["cnt"] += cnt
        if sr:
            sn = rn["_subs"].setdefault(sr, {"sub_region": sr, "label": labels["sub_region_label"], "cnt": 0})
            sn["cnt"] += cnt

    countries = []
    for cn in sorted(tree.values(), key=lambda x: (-x["cnt"], order.get(x["country"], 999))):
        regions = []
        for rn in sorted(cn.pop("_regions").values(), key=lambda x: -x["cnt"]):
            rn["sub_regions"] = sorted(rn.pop("_subs").values(), key=lambda x: -x["cnt"])
            regions.append(rn)
        cn["regions"] = regions
        countries.append(cn)
    return {"countries": countries, "unknown_count": unknown}


@app.get("/api/recommendations")
def list_recommendations(
    store: str | None = Query(default=None),
    origin: str | None = Query(default=None),
    country: str | None = Query(default=None),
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
    if country:
        if country == "__unknown__":
            where.append("w.country IS NULL")
        else:
            where.append("w.country = ?")
            params.append(country)
    if region:
        where.append("w.region = ?")
        params.append(region)
    if sub_region:
        where.append("w.sub_region = ?")
        params.append(sub_region)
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
        where.append("w.domestic_street_krw IS NOT NULL")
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
    with get_conn() as conn:
        offer["wine_price_history"] = _wine_price_history(conn, offer["wine_id"])
        offer["vintage_compare"] = _vintage_compare(conn, offer)
    offer["other_stores"] = peer_list
    offer["domestic_reports"] = [dict(dr) for dr in dom_reports]
    with get_conn() as conn:
        offer["domestic_market"] = [
            dict(r)
            for r in conn.execute(
                """
                SELECT source, title, price_krw, vintage, url, store, matched_at
                FROM domestic_market_prices WHERE wine_id = ? ORDER BY price_krw
                """,
                (offer["wine_id"],),
            ).fetchall()
        ]
        offer["overseas_shops"] = [
            {**dict(r), "shop_name": SHOP_NAMES.get(r["shop"], r["shop"])}
            for r in conn.execute(
                """
                SELECT shop, title, vintage, price_usd, url
                FROM overseas_shop_prices WHERE wine_id = ? ORDER BY price_usd
                """,
                (offer["wine_id"],),
            ).fetchall()
        ]
    return offer


_VINTAGE_TAG_RE = re.compile(r"-(?:\d{4}|nv)(?:-\d+ml)?$")


def _wine_stem(wine_key: str | None) -> str | None:
    """wine_key without its vintage/volume tail: identifies the same wine across vintages."""
    if not wine_key:
        return None
    stem = _VINTAGE_TAG_RE.sub("", wine_key)
    return stem if stem and stem != wine_key and len(stem) >= 6 else None


def _wine_price_history(conn: Any, wine_id: int) -> list[dict[str, Any]]:
    """Daily landed-price series of every store selling this wine (store currency + KRW)."""
    rows = conn.execute(
        """
        SELECT o.id AS offer_id, o.store_code, o.currency, s.snapshot_date, s.list_price_fx,
               s.landed_krw, s.in_stock
        FROM offers o
        JOIN price_snapshots s ON s.offer_id = o.id
        WHERE o.wine_id = ? AND s.snapshot_date >= date('now', '-180 day')
        ORDER BY o.id, s.snapshot_date
        """,
        (wine_id,),
    ).fetchall()
    series: dict[int, dict[str, Any]] = {}
    for r in rows:
        cfg = STORES.get(r["store_code"])
        sr = series.setdefault(
            r["offer_id"],
            {
                "offer_id": r["offer_id"],
                "store_code": r["store_code"],
                "store_name": cfg.name if cfg else r["store_code"],
                "currency": r["currency"],
                "points": [],
            },
        )
        sr["points"].append(
            {
                "date": r["snapshot_date"],
                "landed_krw": r["landed_krw"],
                "list_price_fx": r["list_price_fx"],
                "in_stock": bool(r["in_stock"]),
            }
        )
    return list(series.values())


def _vintage_compare(conn: Any, offer: dict[str, Any]) -> dict[str, Any]:
    """Regional vintage chart for this wine + the other vintages of the same wine on sale."""
    chart = chart_for(
        country=offer.get("country"),
        region=offer.get("region"),
        sub_region=offer.get("sub_region"),
        wine_type=offer.get("wine_type"),
    )
    siblings: list[dict[str, Any]] = []
    wk = conn.execute("SELECT wine_key FROM wines WHERE id = ?", (offer["wine_id"],)).fetchone()
    stem = _wine_stem(wk["wine_key"] if wk else None)
    if stem:
        rows = conn.execute(
            """
            SELECT w.id AS wine_id, w.wine_key, w.vintage, w.is_nv, w.vintage_score, w.vintage_grade,
                   w.vivino_rating, w.volume_ml,
                   o.id AS offer_id, o.store_code, o.landed_krw, o.in_stock, o.buy_score
            FROM wines w
            JOIN offers o ON o.wine_id = w.id
            WHERE w.wine_key LIKE ? ESCAPE '\\'
            ORDER BY w.vintage, o.landed_krw
            """,
            (stem.replace("%", "\\%").replace("_", "\\_") + "-%",),
        ).fetchall()
        best: dict[int, dict[str, Any]] = {}
        for r in rows:
            if _wine_stem(r["wine_key"]) != stem or int(r["volume_ml"] or 750) != int(offer.get("volume_ml") or 750):
                continue
            cur = best.get(r["wine_id"])
            key = (0 if r["in_stock"] else 1, r["landed_krw"] or 10**12)
            if cur is None or key < cur["_key"]:
                cfg = STORES.get(r["store_code"])
                best[r["wine_id"]] = {
                    "_key": key,
                    "wine_id": r["wine_id"],
                    "vintage": r["vintage"],
                    "is_nv": bool(r["is_nv"]),
                    "vintage_score": r["vintage_score"],
                    "vintage_grade": r["vintage_grade"],
                    "vivino_rating": r["vivino_rating"],
                    "offer_id": r["offer_id"],
                    "store_name": cfg.name if cfg else r["store_code"],
                    "landed_krw": r["landed_krw"],
                    "in_stock": bool(r["in_stock"]),
                    "buy_score": r["buy_score"],
                    "offers_count": 0,
                }
            best[r["wine_id"]]["offers_count"] += 1
        siblings = sorted(
            ({k: v for k, v in b.items() if k != "_key"} for b in best.values()),
            key=lambda x: (x["vintage"] or 0),
        )
    return {"chart": chart, "vintages": siblings, "current_vintage": offer.get("vintage")}


@app.get("/api/domestic-search")
async def domestic_search(q: str = Query(..., min_length=2, max_length=80)) -> dict[str, Any]:
    """Look a wine up by name in Korean domestic price sources (도토리와인 · 비노봇 · 데일리샷)."""
    return await search_domestic_sources(get_conn, q)


@app.get("/api/domestic/sales")
def get_domestic_sales(
    month: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
    mart: str | None = Query(default=None, max_length=40),
    sort: str = Query(default="score", pattern="^(score|discount|price_asc|price_desc|ending)$"),
    max_price: int | None = Query(default=None, ge=1000),
    limit: int = Query(default=200, ge=1, le=500),
) -> dict[str, Any]:
    """국내와인구매 탭: 도토리와인 마트·편의점 할인 행사, 할인폭·시세·평점으로 점수화."""
    with get_conn() as conn:
        res = list_domestic_sales(conn, month=month, mart=mart, sort=sort, limit=500)
        res["months"] = available_months(conn)
    if max_price:
        res["items"] = [x for x in res["items"] if x["sale_price_krw"] <= max_price]
    res["items"] = res["items"][:limit]
    return res


@app.post("/api/domestic/sales/refresh")
async def refresh_domestic_sales() -> dict[str, Any]:
    n = await sync_domestic_sales(get_conn)
    return {"status": "ok", "stored": n}


@app.post("/api/overseas/sync")
async def trigger_overseas_sync() -> dict[str, Any]:
    return await sync_overseas_prices()


@app.get("/api/vintage-charts")
def get_vintage_charts() -> dict[str, Any]:
    return {"charts": all_charts()}


@app.get("/api/price-changes")
def get_price_changes(
    days: int = Query(default=7, ge=1, le=90),
    direction: str = Query(default="down", pattern="^(down|up|all)$"),
    store: str | None = Query(default=None),
    min_pct: float = Query(default=1.0, ge=0.0, le=90.0),
    limit: int = Query(default=40, ge=1, le=200),
) -> dict[str, Any]:
    """Recent price moves of in-stock listings, measured in the store's own currency.

    The reference is the most recent earlier daily snapshot whose price differs from the
    current one, within the window, so FX swings alone never show up as a "price drop".
    "new_low" marks prices at or below every snapshot of the last 180 days.
    """
    params: list[Any] = [f"-{days} day"]
    store_sql = ""
    if store:
        store_sql = " AND o.store_code = ?"
        params.append(store)

    with get_conn() as conn:
        conn_rows = conn.execute(
            f"""
            WITH prev AS (
                SELECT s.offer_id, s.list_price_fx AS prev_fx, s.landed_krw AS prev_krw,
                       s.snapshot_date AS prev_date,
                       ROW_NUMBER() OVER (PARTITION BY s.offer_id ORDER BY s.snapshot_date DESC) AS rn
                FROM price_snapshots s
                JOIN offers o ON o.id = s.offer_id
                WHERE s.snapshot_date >= date('now', ?)
                  AND s.snapshot_date < date('now')
                  AND ABS(s.list_price_fx - o.list_price_fx) > 0.005 * o.list_price_fx
            ),
            hist AS (
                SELECT offer_id, MIN(list_price_fx) AS min_fx, MAX(list_price_fx) AS max_fx, COUNT(*) AS n
                FROM price_snapshots
                WHERE snapshot_date >= date('now', '-180 day')
                GROUP BY offer_id
            )
            SELECT o.*, {WINE_SELECT_COLS},
                   p.prev_fx, p.prev_krw, p.prev_date, h.min_fx, h.max_fx, h.n AS snapshots
            FROM offers o
            JOIN wines w ON w.id = o.wine_id
            JOIN prev p ON p.offer_id = o.id AND p.rn = 1
            LEFT JOIN hist h ON h.offer_id = o.id
            WHERE o.in_stock = 1{store_sql}
            """,
            params,
        ).fetchall()
        items = []
        for r in conn_rows:
            cur = float(r["list_price_fx"] or 0)
            prev = float(r["prev_fx"] or 0)
            if cur <= 0 or prev <= 0:
                continue
            pct = (cur - prev) / prev * 100.0
            if abs(pct) < min_pct:
                continue
            if direction == "down" and pct >= 0:
                continue
            if direction == "up" and pct <= 0:
                continue
            d = _format_offer_row(r)
            d["change_pct"] = round(pct, 1)
            d["prev_list_price_fx"] = prev
            d["prev_landed_krw"] = r["prev_krw"]
            d["prev_date"] = r["prev_date"]
            d["change_krw"] = (r["landed_krw"] or 0) - (r["prev_krw"] or 0)
            d["new_low"] = bool(r["min_fx"] is not None and cur <= float(r["min_fx"]) + 1e-6 and (r["snapshots"] or 0) >= 2)
            items.append(d)
        items.sort(key=lambda x: (x["change_pct"] if direction != "up" else -x["change_pct"]))
        items = items[:limit]
        # sparkline points (store currency) for the listed offers
        if items:
            ids = [i["id"] for i in items]
            ph = ",".join("?" for _ in ids)
            spark: dict[int, list[dict[str, Any]]] = {}
            for s in conn.execute(
                f"""SELECT offer_id, snapshot_date, list_price_fx FROM price_snapshots
                    WHERE offer_id IN ({ph}) AND snapshot_date >= date('now', '-90 day')
                    ORDER BY snapshot_date""",
                ids,
            ).fetchall():
                spark.setdefault(s["offer_id"], []).append(
                    {"date": s["snapshot_date"], "price": s["list_price_fx"]}
                )
            for i in items:
                i["spark"] = spark.get(i["id"], [])
    return {"days": days, "direction": direction, "total": len(items), "items": items}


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

        median_street = recompute_domestic_reference(conn, wine_id)
        conn.execute(
            "UPDATE wines SET domestic_updated_at = ?, updated_at = ? WHERE id = ?",
            (now_iso, now_iso, wine_id),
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
                body.vivino_rating,
                body.vivino_ratings_count,
                body.rp_score,
                body.js_score,
                body.ws_critic_score,
                now_iso,
                wine_id,
            ),
        )
        if body.domestic_price_krw:
            conn.execute(
                """
                INSERT INTO domestic_price_reports (wine_id, channel_name, price_krw, note, purchased_at, created_at)
                VALUES (?, '직접입력', ?, NULL, ?, ?)
                """,
                (wine_id, int(body.domestic_price_krw), now_iso[:10], now_iso),
            )
            recompute_domestic_reference(conn, wine_id)

    rescore_all_offers(fx_rates=rates, record_snapshot=False)
    return {"status": "updated", "wine_id": wine_id}


@app.post("/api/enrich/backlog")
async def trigger_enrichment_backlog(limit: int = Query(default=60, ge=1, le=300)) -> dict[str, Any]:
    """Look up overseas prices now for wines that still lack one (also runs automatically)."""
    return await run_enrichment_backlog(limit=limit)


@app.post("/api/wines/{wine_id}/enrich")
async def enrich_single_wine(wine_id: int) -> dict[str, Any]:
    """Run live free Vivino + Dotori price and Wine21 tasting-note (no prices) enrichment for one wine."""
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

    with get_conn() as conn:
        apply_enrichment(conn, wine_id, edata, usd_rate)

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
        "country": edata.country,
        "region": edata.region,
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
    # Secrets are masked (last 4 chars only); the UI echoes the mask back to mean "unchanged"
    return masked_alert_settings()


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
    # Always revalidate, so a browser never mixes a new page with an old cached script
    return FileResponse(str(index_file), headers={"Cache-Control": "no-cache"})


@app.middleware("http")
async def no_stale_assets(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/assets/"):
        response.headers["Cache-Control"] = "no-cache"
    return response
