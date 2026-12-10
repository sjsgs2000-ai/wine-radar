"""One-off diagnostic (run on the overseas server): where can Vivino give a price for a wine?

Prints, for a few well-known wines, what each public Vivino page returns about price,
so we can pick the most complete source. Not used by the app.
"""
import json
import re
import sys
import time

import httpx

sys.path.insert(0, ".")
from app.config import USER_AGENT  # noqa: E402
from app.services.enrichment import _extract_vivino_matches  # noqa: E402

WINES = [
    "Chateau Lynch-Bages Pauillac",
    "Cloudy Bay Sauvignon Blanc",
    "Penfolds Bin 389 Cabernet Shiraz",
    "Gaja Barbaresco",
    "Domaine Leflaive Puligny-Montrachet",
    "Louis Roederer Cristal",
    "Marques de Riscal Reserva Rioja",
    "Felsina Chianti Classico",
]

c = httpx.Client(headers={"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"}, timeout=20, follow_redirects=True)


def show(label, r, keys=("price", "Price")):
    body = r.text
    hits = []
    for k in keys:
        for m in re.finditer(k, body):
            hits.append(body[max(0, m.start() - 80): m.start() + 160].replace("\n", " "))
            if len(hits) >= 4:
                break
    print(f"  [{label}] {r.status_code} len={len(body)} url={str(r.url)[:90]}")
    for h in hits[:4]:
        print("     ..", h)


for q in WINES:
    print("=" * 100)
    print(q)
    r = c.get("https://www.vivino.com/search/wines", params={"q": q})
    matches, cc = _extract_vivino_matches(r.text)
    priced = [m for m in matches if m.get("price") or m.get("prices")]
    print(f"  search: status={r.status_code} market={cc} matches={len(matches)} with_price={len(priced)}")
    if not matches:
        time.sleep(2)
        continue
    v = matches[0].get("vintage") or {}
    w = v.get("wine") or {}
    wid, vid, year = w.get("id"), v.get("id"), v.get("year")
    print(f"  first: wine_id={wid} vintage_id={vid} year={year} keys={sorted(matches[0].keys())}")
    if matches[0].get("price"):
        print("  first.price:", json.dumps(matches[0]["price"])[:300])
    time.sleep(1.5)
    # Wine page (what a person sees): look for the price block / embedded JSON
    r = c.get(f"https://www.vivino.com/w/{wid}", params={"year": year} if year else None)
    show("wine page", r, keys=(r'"price"', r"market_price", r"median", r"averagePrice", r"average_price"))
    time.sleep(1.5)
    for url in (
        f"https://www.vivino.com/api/vintages/{vid}",
        f"https://www.vivino.com/api/wines/{wid}/vintages",
        f"https://www.vivino.com/api/prices?vintage_ids[]={vid}",
        f"https://www.vivino.com/api/checkout_prices?vintage_ids[]={vid}",
        f"https://www.vivino.com/api/explore/explore?country_code=US&currency_code=USD&wine_ids[]={wid}",
    ):
        try:
            rr = c.get(url, headers={"Accept": "application/json"})
            print(f"  [{url.split('vivino.com')[1][:60]}] {rr.status_code} {rr.text[:260]}")
        except Exception as exc:
            print(f"  [{url}] ERR {exc}")
        time.sleep(1.2)
