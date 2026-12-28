"""Command-line interface for WineRadar (collect, rescore, serve)."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

import uvicorn

from app.config import HOST, PORT
from app.database import get_conn, init_db
from app.services.domestic_sales import sync_domestic_sales
from app.services.enrichment import VIVINO_STATS, vivino_paused
from app.services.eu_retail import run_eu_retail_sync
from app.services.idealwine import run_idealwine_sync
from app.services.overseas_sync import download_overseas, export_overseas, import_overseas
from app.services.pipeline import (
    backfill_wine_metadata_and_vintages,
    rescore_all_offers,
    run_collection_pipeline,
    run_enrichment_backlog,
    run_vivino_two_stage_sync,
)


def main() -> None:
    parser = argparse.ArgumentParser(description="WineRadar CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_collect = sub.add_parser("collect", help="Run daily collection pipeline across wine stores")
    p_collect.add_argument("--stores", nargs="*", default=None, help="Store codes to collect")
    p_collect.add_argument("--max-items", type=int, default=1000, help="Max items per store (0 = unlimited)")
    p_collect.add_argument("--enrich-limit", type=int, default=120, help="Max wines to enrich via Vivino")

    sub.add_parser("rescore", help="Recalculate landed prices and Buy Scores")
    sub.add_parser("backfill", help="Re-map stored wines onto the country/region/sub-region taxonomy")
    p_enrich = sub.add_parser("enrich", help="Look up overseas prices for wines that still have none")
    p_enrich.add_argument("--batch", type=int, default=60, help="Wines per batch")
    p_enrich.add_argument("--rounds", type=int, default=1, help="Number of batches (0 = until done)")

    p_vsync = sub.add_parser("vivino-sync", help="Two-stage overseas Vivino ID discovery + batched /api/prices sync")
    p_vsync.add_argument("--harvest-store-limit", type=int, default=80, help="Max DirectWine pages to harvest Vivino URLs from")
    p_vsync.add_argument("--wine-pages", type=int, default=20, help="Max /w/{wine_id} pages to expand into vintage IDs")
    p_vsync.add_argument("--searches", type=int, default=15, help="Max unique /search/wines queries for unmatched wines")
    p_vsync.add_argument("--price-batches", type=int, default=12, help="Max batched /api/prices requests")

    p_iw = sub.add_parser(
        "idealwine-sync",
        help="iDealwine EU auction fallback (75cl) for high-value/collector wines without a Vivino price",
    )
    p_iw.add_argument("--limit", type=int, default=40, help="Max high-value candidate wines to look up")

    p_eu = sub.add_parser(
        "eu-retail-sync",
        help="Millesima/Tannico EU retail shelf prices for <=100만원 wines without an overseas price",
    )
    p_eu.add_argument("--limit", type=int, default=30, help="Max candidate wines to look up")
    p_eu.add_argument(
        "--shops", nargs="*", default=None, choices=["millesima", "tannico"],
        help="Shops to query (default: both)",
    )
    p_eu.add_argument(
        "--max-landed-krw", type=int, default=None,
        help="Max in-stock landed price (default: EU_RETAIL_MAX_LANDED_KRW)",
    )

    p_oexp = sub.add_parser("overseas-export", help="Write overseas Vivino prices to a JSON file (overseas server)")
    p_oexp.add_argument("--out", required=True)
    p_oexp.add_argument("--merge", default=None, help="Previous export to keep entries from")
    p_oimp = sub.add_parser("overseas-import", help="Apply an overseas price JSON file or URL")
    p_oimp.add_argument("--file", default=None)
    p_oimp.add_argument("--url", default=None, help="Default: OVERSEAS_PRICES_URL")
    p_oimp.add_argument("--mark-enriched", action="store_true", help="Server side: skip wines already looked up")
    sub.add_parser("sales", help="Refresh 도토리와인 mart/convenience-store wine promotions")

    p_serve = sub.add_parser("serve", help="Run FastAPI web server")
    p_serve.add_argument("--host", default=HOST)
    p_serve.add_argument("--port", type=int, default=PORT)
    p_serve.add_argument("--reload", action="store_true")

    args = parser.parse_args()
    init_db()

    if args.command == "collect":
        result = asyncio.run(
            run_collection_pipeline(
                store_codes=args.stores,
                max_items_per_store=args.max_items,
                enrich_limit=args.enrich_limit,
                trigger_type="cli",
            )
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.command == "rescore":
        cnt = rescore_all_offers(record_snapshot=False)
        print(f"Rescored {cnt} offers.")
    elif args.command == "backfill":
        cnt = backfill_wine_metadata_and_vintages()
        rescore_all_offers(record_snapshot=False)
        print(f"Re-mapped {cnt} wines.")
    elif args.command == "enrich":
        n = 0
        while True:
            res = asyncio.run(run_enrichment_backlog(limit=args.batch))
            n += 1
            print(json.dumps({**res, "vivino": dict(VIVINO_STATS)}, ensure_ascii=False))
            if res.get("status") != "ok" or (args.rounds and n >= args.rounds):
                break
            if vivino_paused():
                print("Vivino paused lookups; stopping early (next run resumes cleanly).")
                break
    elif args.command == "vivino-sync":
        res = asyncio.run(
            run_vivino_two_stage_sync(
                harvest_store_limit=args.harvest_store_limit,
                wine_page_limit=args.wine_pages,
                search_limit=args.searches,
                price_batches=args.price_batches,
            )
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.command == "idealwine-sync":
        res = asyncio.run(run_idealwine_sync(limit=args.limit))
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.command == "eu-retail-sync":
        res = asyncio.run(
            run_eu_retail_sync(limit=args.limit, shops=args.shops, max_landed_krw=args.max_landed_krw)
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.command == "overseas-export":
        prev = None
        if args.merge and Path(args.merge).is_file():
            try:
                prev = json.loads(Path(args.merge).read_text(encoding="utf-8"))
            except ValueError:
                prev = None
        with get_conn() as conn:
            payload = export_overseas(conn, prev)
        Path(args.out).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        print(f"Exported {payload['count']} wines ({payload['priced']} with an overseas price) to {args.out}")
    elif args.command == "overseas-import":
        if args.file:
            path = Path(args.file)
            payload = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
        else:
            payload = asyncio.run(download_overseas(args.url))
        if not payload:
            print("No overseas price file to import.")
            return
        with get_conn() as conn:
            res = import_overseas(conn, payload, mark_enriched=args.mark_enriched)
        if res["priced"] and not args.mark_enriched:
            rescore_all_offers(record_snapshot=False)
        print(json.dumps(res, ensure_ascii=False))
    elif args.command == "sales":
        n = asyncio.run(sync_domestic_sales(get_conn))
        print(f"Stored {n} domestic promotions.")
    elif args.command == "serve":
        uvicorn.run("app.main:app", host=args.host, port=args.port, reload=args.reload)


if __name__ == "__main__":
    main()
