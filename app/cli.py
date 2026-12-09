"""Command-line interface for WineRadar (collect, rescore, serve)."""

from __future__ import annotations

import argparse
import asyncio
import json

import uvicorn

from app.config import HOST, PORT
from app.database import init_db
from app.services.pipeline import (
    backfill_wine_metadata_and_vintages,
    rescore_all_offers,
    run_enrichment_backlog,
    run_collection_pipeline,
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
            print(json.dumps(res, ensure_ascii=False))
            if res.get("status") != "ok" or (args.rounds and n >= args.rounds):
                break
    elif args.command == "serve":
        uvicorn.run("app.main:app", host=args.host, port=args.port, reload=args.reload)


if __name__ == "__main__":
    main()
