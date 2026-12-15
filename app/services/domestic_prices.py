"""100% Free Korean Domestic Market Price (Dotori Wine) & Tasting Profile Service.

Domestic Price Policy:
- NEVER uses Wine21 inflated importer MSRP prices.
- Fetches real Korean consumer purchase market prices (min / avg / max / purchase count /
  recent mart & bottle-shop sightings) directly from Dotori Wine (idataground.com) public API.
- Uses Wine21 ONLY as an optional free metadata supplement for Korean tasting notes,
  grapes, sub-region, aroma tags, and 5-step style gauges (sweetness/acidity/body/tannin) —
  strictly discarding Wine21 price fields.
"""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
import html as html_lib
import json
import logging
import re
import unicodedata
import uuid
from typing import Any
from urllib.parse import quote, quote_plus

import httpx

from app.config import USER_AGENT

logger = logging.getLogger(__name__)

DOTORI_API_BASE = "https://wine.idataground.com/api/flutter"

# Exclusive cuvée / tier / color markers: if present in one name and absent in the other, reject match!
EXCLUSIVE_MARKERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("rose", ("rosé", "rose", "로제")),
    ("riserva", ("riserva", "reserva", "리제르바", "리저브", "special selection", "스페셜 셀렉션", "gran selezione", "그란 셀레지오네")),
    ("grand_cru", ("grand cru", "그랑 크뤼", "그랑크뤼")),
    ("premier_cru", ("1er cru", "premier cru", "프리미에 크뤼", "프리미에크뤼")),
    ("blanc_de_blancs", ("blanc de blancs", "블랑 드 블랑", "bdb")),
    ("blanc_de_noirs", ("blanc de noirs", "블랑 드 누아", "bdn")),
    ("second_wine", ("hauts de", "petit ", "dame de", "echo de", "pauillac de", "margaux de", "alter ego", "carruades", "bahans", "forts de", "croix de", "blason", "pavillon rouge", "파비용 루즈", "오 드", "쁘띠 ", "세컨드")),
    ("brunello", ("brunello", "브루넬로")),
    ("barolo", ("barolo", "바롤로")),
    ("barbaresco", ("barbaresco", "바르바레스코")),
    ("rosso", ("rosso di montalcino", "로쏘 디 몬탈치노", "irrosso", "이로쏘", "rdm")),
    ("barbera", ("barbera", "바르베라")),
    ("dolcetto", ("dolcetto", "돌체토")),
    ("langhe", ("langhe", "랑게")),
    # appellation tiers that share words ("Côtes de Nuits-Villages" vs "Hautes-Côtes de Nuits")
    ("hautes_cotes", ("hautes cotes", "hautes-cotes", "오뜨 꼬뜨", "오트 코트")),
    ("villages", ("villages", "빌라쥬", "빌라지")),
    ("plenitude", (" p2", " p3", "plenitude", "플레니튜드")),
    # German Prädikat levels are different wines from the same vineyard
    ("kabinett", ("kabinett", "카비넷")),
    ("spatlese", ("spatlese", "spaetlese", "슈패트레제", "슈페트레제")),
    ("auslese", (" auslese", "아우스레제")),
    ("beerenauslese", ("beerenauslese", "trockenbeerenauslese", "베렌아우스레제")),
    ("eiswein", ("eiswein", "아이스바인")),
    ("lbv", ("late bottled", "lbv", "레이트 바틀드")),
)


@dataclass
class DotoriPurchaseSighting:
    mart_name: str
    branch_name: str
    price_krw: int
    vintage: str
    purchase_date: str
    is_sale: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class DomesticWineInfo:
    # Real Korean market prices from Dotori Wine (user purchase sightings)
    domestic_price_min_krw: int | None = None
    domestic_price_avg_krw: int | None = None
    domestic_price_max_krw: int | None = None
    domestic_price_count: int = 0
    domestic_source: str | None = None
    domestic_url: str | None = None
    dotori_wine_id: int | None = None
    recent_sightings: list[DotoriPurchaseSighting] = field(default_factory=list)
    # Rich Korean tasting profile metadata (from Dotori + Wine21 non-price metadata)
    korean_name: str | None = None
    english_name: str | None = None
    producer: str | None = None
    sub_region: str | None = None
    grapes: str | None = None
    tasting_notes: str | None = None
    aroma_tags: list[str] = field(default_factory=list)
    food_pairing: str | None = None
    style_sweetness: int | None = None
    style_acidity: int | None = None
    style_body: int | None = None
    style_tannin: int | None = None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["recent_sightings"] = [s.to_dict() for s in self.recent_sightings]
        return d


def _strip_accents(text: str) -> str:
    """Remove Latin accents but keep Hangul syllables intact (NFKD splits them into jamo)."""
    nfkd = unicodedata.normalize("NFKD", text or "")
    stripped = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return unicodedata.normalize("NFC", stripped)


def _norm_tokens(text: str) -> set[str]:
    s = _strip_accents(text).lower()
    s = re.sub(r"[^a-z0-9가-힣]+", " ", s)
    stop = {
        "the", "de", "du", "des", "la", "le", "les", "et", "and", "of",
        "chateau", "domaine", "maison", "wine", "cru", "classe", "5eme",
        "2eme", "3eme", "4eme", "docg", "doc", "igt", "aoc", "aop", "brut",
        "champagne", "nv", "750ml", "1500ml", "샤또", "샤토", "도멘", "와인", "샴페인",
    }
    return {t for t in s.split() if len(t) >= 2 and t not in stop and not t.isdigit()}


def is_cuvee_compatible(target_text: str, candidate_text: str) -> bool:
    """Reject cross-cuvée, cross-tier, or cross-color mismatches (e.g., Riserva vs Normal, Rosé vs BdB)."""
    # Bordeaux classification labels ("Premier Cru Classé", "3ème Cru Classé") are not tiers
    classe = r"(1er\s+|premier\s+|deuxieme\s+|2eme\s+|troisieme\s+|3eme\s+|quatrieme\s+|4eme\s+|cinquieme\s+|5eme\s+)?(grand\s+)?cru\s+classe|premier\s+grand\s+cru"
    t_low = re.sub(classe, "", _strip_accents(target_text).lower())
    c_low = re.sub(classe, "", _strip_accents(candidate_text).lower())

    for _tag, kws in EXCLUSIVE_MARKERS:
        t_has = any(k in t_low for k in kws)
        c_has = any(k in c_low for k in kws)
        if t_has != c_has:
            return False
    return True


# Appellation, grape, tier and style words alone MUST NOT cause two different wines to match!
GENERIC_NAME_TOKENS = {
    "grand", "premier", "1er", "villages", "vieilles", "vieille", "vignes", "vigne", "vv",
    "cuvee", "reserve", "reserva", "riserva", "brut", "nature", "extra", "rose", "blanc",
    "rouge", "bianco", "rosso", "tinto", "estate", "vineyard", "vineyards", "winery",
    "cellars", "family", "selection", "old", "vines", "sec", "dry", "red", "white",
    "sparkling", "superiore", "gran", "noble", "single", "vineyard", "clos", "les", "di",
    "그랑", "크뤼", "프리미에", "빌라쥬", "비에유", "뀌베", "리저브", "브뤼", "로제", "블랑",
    "bolgheri", "valpolicella", "langhe", "alba", "asti", "ribera", "duero", "mendoza",
    "marlborough", "mosel", "rheingau", "alsace", "loire", "rhone", "cotes", "nuits", "beaune", "hautes",
    "chateauneuf", "pape", "sancerre", "pouilly", "fume", "fuisse", "vouvray", "savigny",
    "marsannay", "fixin", "georges", "morey", "denis", "vougeot", "corton", "charlemagne",
    "aloxe", "santenay", "rully", "mercurey", "givry", "macon", "aubin", "graves", "pessac",
    "leognan", "sauternes", "medoc", "morgon", "fleurie", "beaujolais", "amarone", "ripasso",
    "soave", "etna", "priorat", "toro", "rueda", "douro", "tokaji", "mclaren", "otago",
    "paso", "robles", "willamette", "샤또네프", "뉘", "생", "본",
    "brunello", "montalcino", "barolo", "barbaresco", "chianti", "classico", "toscana",
    "bordeaux", "pauillac", "margaux", "pomerol", "saint", "emilion", "julien", "estephe",
    "burgundy", "bourgogne", "chablis", "meursault", "puligny", "chassagne", "montrachet",
    "gevrey", "chambertin", "chambolle", "musigny", "vosne", "romanee", "pommard", "volnay",
    "champagne", "extra", "napa", "valley", "sonoma", "california", "rioja", "barossa",
    "cabernet", "sauvignon", "merlot", "pinot", "noir", "chardonnay", "syrah", "shiraz",
    "riesling", "nebbiolo", "sangiovese", "grenache", "blanc", "rouge", "superiore",
    "브루넬로", "몬탈치노", "바롤로", "바르바레스코", "키안티", "클라시코", "토스카나",
    "보르도", "포이약", "마고", "포므롤", "부르고뉴", "샤블리", "뫼르소", "샹볼", "뮈지니",
    "쥬브레", "샹베르탱", "카베르네", "까베르네", "소비뇽", "쇼비뇽", "메를로", "피노",
    "누아", "피노누아", "샤르도네", "샤도네이", "시라", "쉬라즈", "리슬링", "네비올로",
    "산지오베제", "리제르바", "리저브", "나파", "밸리",
}
RED_WORDS = ("rouge", "rosso", "tinto", " red", "루즈", "레드", "로쏘")
WHITE_WORDS = ("blanc", "bianco", "white", "블랑", "화이트", "비앙코")
# "blanc" inside these is a grape or a style, not the wine's colour
WHITE_NOT_COLOUR = ("sauvignon blanc", "chenin blanc", "pinot blanc", "blanc de", "소비뇽 블랑",
                    "쇼비뇽 블랑", "슈냉 블랑", "피노 블랑", "블랑 드", "cabernet sauvignon")


def _stated_colour(text: str) -> str | None:
    low = f" {_strip_accents(text).lower()} "
    for phrase in WHITE_NOT_COLOUR:
        low = low.replace(phrase, " ")
    red = any(w in low for w in RED_WORDS)
    white = any(w in low for w in WHITE_WORDS)
    if red == white:
        return None
    return "red" if red else "white"


def name_match_score(
    english_name: str | None,
    korean_name: str | None,
    cand_en: str,
    cand_kr: str,
    producer: str | None = None,
) -> float:
    """0-1 similarity between our wine and a candidate listing (English or Korean name).

    Requires the cuvée/tier/colour markers to agree and at least one distinctive
    (producer or cuvée, not appellation or grape) word to match; 0.0 means "different wine".
    """
    target_full = f"{english_name or ''} {korean_name or ''} {producer or ''}".strip()
    cand_full = f"{cand_en} {cand_kr}".strip()
    if not cand_full or not is_cuvee_compatible(target_full, cand_full):
        return 0.0
    t_col, c_col = _stated_colour(target_full), _stated_colour(cand_full)
    if t_col and c_col and t_col != c_col:  # Marsannay Rouge is not Marsannay Blanc
        return 0.0

    prod_toks = _norm_tokens(producer or "")

    def side(target: str | None, cand: str) -> float:
        t_toks = _norm_tokens(target or "")
        c_toks = _norm_tokens(cand)
        if not t_toks or not c_toks:
            return 0.0
        t_distinct = t_toks - GENERIC_NAME_TOKENS
        c_distinct = c_toks - GENERIC_NAME_TOKENS
        # A name made only of grape/appellation words ("Cabernet Sauvignon") identifies nothing
        if not t_distinct or not (t_distinct & c_distinct):
            return 0.0
        # Sharing only the producer is not enough: "Gaja Sperss" is not "Gaja Dagromis".
        t_cuvee = t_distinct - prod_toks
        if prod_toks & t_toks and t_cuvee and not (t_cuvee & c_toks):
            return 0.0
        # Different producer on the same vineyard ("Rouget Echezeaux" vs "Charlopin
        # Echezeaux"): unless the producer is shared, every distinctive word of the
        # candidate must appear in our name ("Sassicaia" alone still matches).
        prod_distinct = prod_toks - GENERIC_NAME_TOKENS
        # The producer counts as shared only when all its words are there (A.F. Gros ≠ Michel Gros)
        prod_shared = bool(prod_distinct) and prod_distinct <= c_toks
        if not prod_shared and (prod_distinct & c_toks) and len(prod_distinct) > 1:
            return 0.0  # half the producer's name is another family member's domaine
        if not prod_shared and not c_distinct <= t_toks:
            return 0.0
        # Most of our distinctive words must be there ("Kistler Trenton Roadhouse" is not
        # "Kistler Chardonnay"), and a candidate naming a cuvée we don't have is another wine
        # ("Benoît Lahaye Grand Cru" is not "Benoît Lahaye Violaine").
        required = t_distinct if prod_shared else (t_cuvee or t_distinct)
        if len(required & c_toks) / len(required) <= 0.5 and len(required) > 1:
            return 0.0
        if prod_distinct and not t_cuvee and (c_distinct - prod_toks - t_toks):
            return 0.0
        # A listing that leaves the producer out ("Sassicaia") is measured against our name
        # without the producer words
        base = t_toks if prod_shared or not (t_toks - prod_toks) else t_toks - prod_toks
        ov = len(base & c_toks)
        prec = len(t_toks & c_toks) / len(c_toks)
        rec = ov / len(base)
        if ov < min(2, len(base), len(c_toks)) or not (prec >= 0.55 or rec >= 0.65):
            return 0.0
        return (2 * prec * rec) / max(0.01, prec + rec)

    return max(side(english_name, cand_en), side(korean_name, cand_kr))


def _build_search_queries(english_name: str | None, korean_name: str | None) -> list[str]:
    """Generate clean 2-3 word queries (Korean + English) suitable for Dotori Wine & Wine21."""
    queries: list[str] = []

    def _add(q: str) -> None:
        q = re.sub(r"\s+", " ", q).strip()
        if len(q) >= 2 and q not in queries:
            queries.append(q)

    # 1. Clean Korean name (best recall on Dotori Wine)
    if korean_name and re.search(r"[가-힣]", korean_name):
        kr = re.sub(r"\b(19|20)\d{2}\b", " ", korean_name)
        kr = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", kr)
        kr = re.sub(r"[,·/|]+", " ", kr)
        kr_words = [
            w for w in kr.split()
            if len(w) >= 2 and w not in ("샤또", "샤토", "도멘", "그랑크뤼", "크뤼", "프리미에", "브뤼", "DOCG", "AOC")
        ]
        if len(kr_words) >= 3:
            _add(" ".join(kr_words[:3]))
        if len(kr_words) >= 2:
            _add(" ".join(kr_words[:2]))
        elif kr_words:
            _add(kr_words[0])

    # 2. Clean English name (also supported directly by Dotori Wine wineSearch)
    if english_name and not re.search(r"[가-힣]", english_name):
        en = _strip_accents(english_name)
        en = re.sub(r"\b(19|20)\d{2}\b", " ", en)
        en = re.sub(r"['\"()\[\],.\-]+", " ", en)
        en = re.sub(
            r"\b(chateau|domaine|maison|grand|cru|classe|1er|premier|5eme|2eme|3eme|4eme|brut|millesime|docg|doc|aoc|aop|750ml|1500ml|magnum|vineyards|winery)\b",
            " ",
            en,
            flags=re.I,
        )
        words = [w for w in en.split() if len(w) >= 2]
        if len(words) >= 3:
            _add(" ".join(words[:3]))
        if len(words) >= 2:
            _add(" ".join(words[:2]))
        elif words:
            _add(words[0])

    return queries[:4]


async def fetch_dotori_domestic_price(
    client: httpx.AsyncClient,
    *,
    english_name: str | None,
    korean_name: str | None,
    producer: str | None = None,
) -> DomesticWineInfo | None:
    """Query Dotori Wine (idataground.com) public API for real Korean market prices (min/avg/max + sightings)."""
    queries = _build_search_queries(english_name, korean_name)
    if not queries:
        return None

    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
        "client-uuid": str(uuid.uuid4()),
    }

    candidates: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    for q in queries[:3]:
        try:
            url = f"{DOTORI_API_BASE}/wineSearch/{quote(q, safe='')}"
            resp = await client.get(url, headers=headers, timeout=10.0)
            if resp.status_code != 200:
                continue
            arr = resp.json()
            if isinstance(arr, list):
                for item in arr[:15]:
                    wid = item.get("wine_id")
                    if wid and wid not in seen_ids:
                        seen_ids.add(int(wid))
                        candidates.append(item)
            if len(candidates) >= 12:
                break
        except Exception as exc:
            logger.debug("Dotori search failed (%s): %s", q, exc)
            continue

    if not candidates:
        return None

    best_item: dict[str, Any] | None = None
    best_score = 0.0

    for item in candidates:
        price_avg = int(item.get("price_avg") or 0)
        price_min = int(item.get("price_min") or 0)
        if price_avg < 5000 and price_min < 5000:
            continue

        cand_en = f"{item.get('winery') or ''} {item.get('wine_name_eng') or ''}".strip()
        cand_kr = f"{item.get('wine_name') or ''} {item.get('adj_wine_name') or ''}".strip()
        score = name_match_score(english_name, korean_name, cand_en, cand_kr, producer)
        if score >= 0.62 and score > best_score:
            best_score = score
            best_item = item

    if not best_item:
        return None

    dotori_id = int(best_item["wine_id"])
    p_min = int(best_item.get("price_min") or 0) or None
    p_avg = int(best_item.get("price_avg") or 0) or p_min
    p_max = int(best_item.get("price_max") or 0) or p_avg
    cnt = int(best_item.get("product_cnt") or 0)

    info = DomesticWineInfo(
        domestic_price_min_krw=p_min,
        domestic_price_avg_krw=p_avg,
        domestic_price_max_krw=p_max,
        domestic_price_count=cnt,
        domestic_source=f"도토리와인 실구매가 ({cnt}건)" if cnt > 0 else "도토리와인 실구매가",
        domestic_url=f"https://idataground.com/wine/{dotori_id}",
        dotori_wine_id=dotori_id,
        korean_name=str(best_item.get("wine_name") or "").strip() or None,
        english_name=str(best_item.get("wine_name_eng") or "").strip() or None,
        producer=str(best_item.get("winery") or "").strip() or None,
        grapes=str(best_item.get("grape_variety") or "").strip() or None,
    )
    city = str(best_item.get("city_name") or "").strip()
    country_kor = str(best_item.get("country_kor") or "").strip()
    if city:
        info.sub_region = f"{country_kor} > {city}" if country_kor else city

    # Fetch recent Korean mart / bottle-shop purchase sightings
    try:
        pr = await client.get(f"{DOTORI_API_BASE}/winePurchase/{dotori_id}", headers=headers, timeout=8.0)
        if pr.status_code == 200:
            rows = pr.json()
            if isinstance(rows, list):
                for row in rows[:8]:
                    p_val = int(row.get("purchase_price") or 0)
                    if p_val < 5000:
                        continue
                    info.recent_sightings.append(
                        DotoriPurchaseSighting(
                            mart_name=str(row.get("mart_name") or "국내 판매처").strip(),
                            branch_name=str(row.get("branch_name") or "").strip(),
                            price_krw=p_val,
                            vintage=str(row.get("vintage") or "").strip(),
                            purchase_date=str(row.get("purchase_date") or "").strip(),
                            is_sale=str(row.get("input_class") or "").upper() == "S",
                        )
                    )
    except Exception as exc:
        logger.debug("Dotori purchase list fetch failed (%s): %s", dotori_id, exc)

    return info


def _parse_wine21_tasting_only(html_body: str) -> DomesticWineInfo:
    """Extract ONLY non-price Korean tasting profile from Wine21 (NEVER reads Wine21 MSRP price)."""
    info = DomesticWineInfo()

    for label, attr in (
        ("당도", "style_sweetness"),
        ("산도", "style_acidity"),
        ("바디", "style_body"),
        ("타닌", "style_tannin"),
    ):
        m_bar = re.search(
            rf'<p class="wine-c-txt">\s*{label}\s*</p>\s*<div[^>]*class="filter-grade"[^>]*>(.*?)</div>',
            html_body,
            re.S,
        )
        if m_bar:
            cnt = len(re.findall(r"class=['\"]on['\"]", m_bar.group(1)))
            if 1 <= cnt <= 5:
                setattr(info, attr, cnt)

    m_aroma = re.search(
        r'class="view-wine-matching".*?아로마.*?<ul[^>]*>(.*?)</ul>',
        html_body,
        re.S,
    )
    if m_aroma:
        aromas = [
            html_lib.unescape(re.sub(r"<[^>]+>", "", p)).strip()
            for p in re.findall(r"<p>(.*?)</p>", m_aroma.group(1), re.S)
        ]
        info.aroma_tags = [re.sub(r"\s+", " ", a) for a in aromas if a and len(a) <= 24][:6]

    info_block_m = re.search(r'class="wine-d-box-info-list"(.*?)</div>', html_body, re.S)
    if info_block_m:
        block = info_block_m.group(1)
        for dt_raw, dd_raw in re.findall(r"<dt>(.*?)</dt>\s*<dd>(.*?)</dd>", block, re.S):
            dt = re.sub(r"<[^>]+>", "", dt_raw).strip()
            dd = html_lib.unescape(re.sub(r"<[^>]+>", " ", dd_raw))
            dd = re.sub(r"\s+", " ", dd).strip()
            if not dd:
                continue
            if "생산자" in dt:
                info.producer = dd[:100]
            elif "생산지역" in dt or "국가" in dt:
                parts = [p.strip() for p in dd.split(">") if p.strip()]
                if len(parts) >= 2:
                    info.sub_region = " > ".join(parts[-2:])[:120]
            elif "품종" in dt:
                info.grapes = dd[:160]
            elif "음식" in dt:
                info.food_pairing = dd[:140]

    if info.aroma_tags or info.food_pairing:
        bits = []
        if info.aroma_tags:
            bits.append(f"주요 아로마: {', '.join(info.aroma_tags)}")
        if info.food_pairing:
            bits.append(f"추천 페어링: {info.food_pairing}")
        info.tasting_notes = " · ".join(bits)

    return info


async def fetch_wine21_tasting_only(
    client: httpx.AsyncClient,
    *,
    english_name: str | None,
    korean_name: str | None,
) -> DomesticWineInfo | None:
    """Optional free metadata lookup on Wine21 for Korean style bars/aromas/grapes ONLY (no prices)."""
    queries = _build_search_queries(english_name, korean_name)
    if not queries:
        return None

    items: list[dict] = []
    for query in queries[:2]:
        try:
            resp = await client.post(
                "https://www.wine21.com/13_search/proc/proc_wine_list_more.php",
                data={"rPage": "1", "rPageSize": "6", "shKeyword": query},
                headers={
                    "User-Agent": USER_AGENT,
                    "X-Requested-With": "XMLHttpRequest",
                    "Referer": "https://www.wine21.com/13_search/wine_list.html",
                },
                timeout=8.0,
            )
            if resp.status_code != 200:
                continue
            payload = json.loads(resp.text.lstrip("\ufeff").strip())
            found = payload.get("listData") or []
            if found:
                items = found
                break
        except Exception:
            continue

    if not items:
        return None

    target_full = f"{english_name or ''} {korean_name or ''}"
    target_tokens = _norm_tokens(target_full)
    best_item = None
    best_score = 0.0
    for it in items:
        cand_text = " ".join(
            str(it.get(k) or "")
            for k in ("strWINE_ENAME", "strWINE_KNAME", "strWINERY_ENAME", "strWINERY_KNAME")
        )
        if not is_cuvee_compatible(target_full, cand_text):
            continue
        cand_tokens = _norm_tokens(cand_text)
        if not cand_tokens:
            continue
        ov = len(target_tokens & cand_tokens)
        cov = ov / max(1, min(len(target_tokens), len(cand_tokens)))
        if ov >= min(2, len(target_tokens)) and cov >= 0.50 and cov > best_score:
            best_score = cov
            best_item = it

    if not best_item or not best_item.get("dWINE_IDX"):
        return None

    try:
        detail_resp = await client.get(
            f"https://www.wine21.com/13_search/wine_view.html?Idx={int(best_item['dWINE_IDX'])}",
            headers={"User-Agent": USER_AGENT},
            timeout=8.0,
        )
        if detail_resp.status_code != 200:
            return None
        return _parse_wine21_tasting_only(detail_resp.text)
    except Exception:
        return None


MANUAL_REPORT_LIMIT = 10


SOURCE_LABELS = {"dotori": "도토리와인", "vinobot": "비노봇", "dailyshot": "데일리샷"}


def recompute_domestic_reference(conn: Any, wine_id: int) -> int | None:
    """Pick the domestic (Korean) comparison price for a wine and store it in ``domestic_street_krw``.

    The domestic price is ONLY a comparison reference; it never decides whether a wine is
    listed. Priority:
    1. Median of the latest prices people entered by hand (마트·보틀샵·어쏨가이드 등)
    2. Median of the automated sources: Dotori Wine purchase average, 비노봇, 데일리샷
    The low-high range across every source is kept in domestic_ref_min/max_krw.
    Wine21 importer prices are never used.
    """
    rows = conn.execute(
        """
        SELECT channel_name, price_krw FROM domestic_price_reports
        WHERE wine_id = ? AND (note IS NULL OR note NOT LIKE '[도토리]%')
        ORDER BY created_at DESC LIMIT ?
        """,
        (wine_id, MANUAL_REPORT_LIMIT),
    ).fetchall()
    w = conn.execute(
        "SELECT dotori_price_avg_krw, domestic_price_count, domestic_price_min_krw, domestic_price_max_krw "
        "FROM wines WHERE id = ?",
        (wine_id,),
    ).fetchone()

    auto: dict[str, int] = {}
    span: list[int] = []
    if w and w["dotori_price_avg_krw"]:
        auto["dotori"] = int(w["dotori_price_avg_krw"])
        span += [int(v) for v in (w["domestic_price_min_krw"], w["domestic_price_max_krw"]) if v]
    for r in conn.execute(
        "SELECT source, price_krw FROM domestic_market_prices WHERE wine_id = ?", (wine_id,)
    ).fetchall():
        span.append(int(r["price_krw"]))
    from app.services.domestic_market import market_price_summary  # local: avoids an import cycle

    auto.update(market_price_summary(conn, wine_id) or {})
    span += list(auto.values())

    ref: int | None = None
    source: str | None = None
    if rows:
        prices = sorted(int(r["price_krw"]) for r in rows)
        span += prices
        mid = len(prices) // 2
        ref = prices[mid] if len(prices) % 2 else int(round((prices[mid - 1] + prices[mid]) / 2))
        channels = []
        for r in rows:
            ch = str(r["channel_name"]).strip()
            if ch and ch not in channels:
                channels.append(ch)
        source = f"국내 실구매 입력 {len(prices)}건 ({', '.join(channels[:3])})"
    elif auto:
        vals = sorted(auto.values())
        mid = len(vals) // 2
        ref = vals[mid] if len(vals) % 2 else int(round((vals[mid - 1] + vals[mid]) / 2))
        names = [SOURCE_LABELS.get(k, k) for k in ("dotori", "vinobot", "dailyshot") if k in auto]
        if len(auto) == 1 and "dotori" in auto:
            cnt = int(w["domestic_price_count"] or 0)
            source = f"도토리와인 실구매가 ({cnt}건)" if cnt else "도토리와인 실구매가"
        else:
            source = f"국내가 {'·'.join(names)} 중앙값" if len(names) > 1 else f"{names[0]} 국내가"
    conn.execute(
        """
        UPDATE wines SET domestic_street_krw = ?, domestic_price_source = ?,
            domestic_ref_min_krw = ?, domestic_ref_max_krw = ?
        WHERE id = ?
        """,
        (ref, source, min(span) if span and ref else None, max(span) if span and ref else None, wine_id),
    )
    return ref


def build_domestic_reference_links(
    korean_name: str | None,
    english_name: str | None,
    dotori_url: str | None = None,
) -> dict[str, str]:
    """Search links to Korean domestic price sources and shops (Dotori, Asommguide, 데일리샷, 비노봇, 와인나라, Naver)."""
    q_kr = re.sub(r"\b(19|20)\d{2}\b", "", (korean_name or english_name or "")).strip()
    q_kr = re.sub(r"\[[^\]]*\]|\([^)]*\)", "", q_kr).strip()
    q_enc = quote_plus(q_kr[:45])
    q_en = re.sub(r"\b(19|20)\d{2}\b", "", english_name or "").strip()
    asomm_q = quote_plus((q_en if q_en and not re.search(r"[가-힣]", q_en) else q_kr)[:60])
    en_q = quote_plus((q_en if q_en and not re.search(r"[가-힣]", q_en) else q_kr)[:60])
    return {
        "dotori_url": dotori_url or f"https://idataground.com/search?q={q_enc}",
        "asommguide_url": f"https://asommguide.shop/search-results?q={asomm_q}",
        "winenara_url": f"https://www.winenara.com/shop/product/product_lists?sh_keyword={q_enc}",
        "dailyshot_url": f"https://dailyshot.co/m/search/result?q={en_q}",
        "vinobot_url": f"https://vino-bot.com/?s={q_enc}",
        "naver_url": f"https://search.naver.com/search.naver?query={quote_plus((q_kr or q_en)[:60] + ' 와인 가격')}",
    }
