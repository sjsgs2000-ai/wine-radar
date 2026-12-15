"""Wine title parser, detailed sub-region/grape/tasting extractor, and canonical key generator."""

from __future__ import annotations

from dataclasses import dataclass, field
import html
import re
import unicodedata

from app.services.geography import GeoMatch, _default_grape, match_text, merge_geo
from app.services.producers import match_producer, vendor_confirmed


def _default_grape_for(geo: GeoMatch) -> str | None:
    return _default_grape(geo.country, geo.region, geo.sub_region) if geo.sub_region else None


@dataclass
class NormalizedWine:
    wine_key: str
    canonical_name: str
    english_name: str
    korean_name: str | None
    producer: str | None
    vintage: int | None
    is_nv: bool
    wine_type: str  # Red | White | Sparkling | Rose | Dessert | Unknown
    region: str | None
    sub_region: str | None
    country: str | None
    grapes: str | None
    tasting_notes: str | None
    aroma_tags: list[str] = field(default_factory=list)
    style_sweetness: int | None = None
    style_acidity: int | None = None
    style_body: int | None = None
    style_tannin: int | None = None
    volume_ml: int = 750
    is_group_buy: bool = False
    is_label_damaged: bool = False
    is_flash_sale: bool = False
    is_non_wine: bool = False


NON_WINE_KEYWORDS = (
    "whisky", "whiskey", "scotch", "bourbon", "cognac", "armagnac", "calvados",
    "brandy", "tequila", "mezcal", "rum", "gin", "vodka", "sake", "shochu",
    "glass", "decanter", "opener", "corkscrew", "stopper", "coravin", "zalto",
    "riedel", "gabriel glas", "위스키", "스카치", "버번", "꼬냑", "코냑", "브랜디",
    "아르마냑", "칼바도스", "사케", "글라스", "와인잔", "디캔터", "오프너", "코라빈",
    "테이스팅 박스", "tasting box", "아이스팩", "보관 서비스", "배송비", "스티로폼",
    "뽑기", "티켓", "럭키박스", "럭키드로우", "lucky draw", "raffle", "ticket",
    "개인결제", "차액결제", "추가결제", "보관료", "셀러링", "선물포장", "쇼핑백",
    "결제", "qa용", "테스트 상품", "test product",
)

PROMO_BRACKET_RE = re.compile(r"\[[^\]]*\]|\(공동구매\)|\(라벨\s*손상\)|\(레이블\s*불량\)|\(OC\)|\(OWC\)", re.I)
VINTAGE_RE = re.compile(r"\b(19[5-9]\d|20[0-2]\d)\b")
NV_RE = re.compile(r"\b(N\.?V\.?|Non[\s-]?Vintage)\b", re.I)
VOLUME_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(ml|l)\b", re.I)

TYPE_PATTERNS: list[tuple[str, tuple[str, ...]]] = [
    ("Sparkling", ("champagne", "샴페인", "brut", "브뤼", "cremant", "크레망", "prosecco", "cava", "sekt", "젝트", "sparkling", "스파클링", "blanc de blancs", "blanc de noirs", "블랑 드 블랑", "블랑 드 누아", "franciacorta", "millesime", "밀레짐", "degorg", "dg 20")),
    ("Rose", ("rosé", "rose ", " rose", "로제")),
    ("Dessert", ("sauternes", "소테른", "barsac", "tokaji", "auslese", "beerenauslese", "tba", "eiswein", "icewine", "port", "포트", "sherry", "madeira", "vin jaune", "디저트", "주정강화")),
    ("White", ("blanc", "블랑", "white", "화이트", "chardonnay", "샤르도네", "샤도네이", "riesling", "리슬링", "sauvignon blanc", "소비뇽 블랑", "chenin", "슈냉", "chablis", "샤블리", "meursault", "뫼르소", "puligny", "퓔리니", "chassagne", "샤사뉴", "montrachet", "몽라쉐", "corton-charlemagne", "pouilly", "sancerre", "aligote", "알리고떼", "muskateller", "gringet", "weissburgunder", "pinot blanc", "pinot gris", "gewurztraminer", "viognier", "roussanne", "marsanne", "savagnin")),
    ("Red", ("rouge", "루주", "루즈", "red", "레드", "pinot noir", "피노 누아", "피노누아", "cabernet", "카베르네", "까베르네", "merlot", "메를로", "syrah", "shiraz", "시라", "쉬라즈", "nebbiolo", "네비올로", "barolo", "바롤로", "barbaresco", "바르바레스코", "brunello", "브루넬로", "bdm", "sangiovese", "산지오베제", "grenache", "gamay", "가메", "bordeaux", "보르도", "pauillac", "margaux", "마고", "pomerol", "포므롤", "saint-julien", "saint-estephe", "pessac", "gevrey", "쥬브레", "vosne", "본 로마네", "chambolle", "샹볼", "morey", "nuits-saint", "pommard", "포마르", "volnay", "볼네", "cote-rotie", "코트 로티", "hermitage", "에르미타주", "chateauneuf", "샤토뇌프", "샤또네프", "rioja", "리오하", "ribera", "chianti", "키안티", "toscana", "토스카나", "malbec", "tempranillo")),
]

GRAPE_PATTERNS: list[tuple[str, tuple[str, ...]]] = [
    ("피노 누아 (Pinot Noir)", ("pinot noir", "피노 누아", "피노누아", "spätburgunder", "spatburgunder", "슈페트부르군더")),
    ("샤르도네 (Chardonnay)", ("chardonnay", "샤르도네", "샤도네이")),
    ("카베르네 소비뇽 (Cabernet Sauvignon)", ("cabernet sauvignon", "카베르네 소비뇽", "까베르네 소비뇽")),
    ("메를로 (Merlot)", ("merlot", "메를로", "멀롯")),
    ("카베르네 프랑 (Cabernet Franc)", ("cabernet franc", "카베르네 프랑", "까베르네 프랑")),
    ("시라 (Syrah/Shiraz)", ("syrah", "shiraz", "시라", "쉬라즈")),
    ("네비올로 (Nebbiolo)", ("nebbiolo", "네비올로")),
    ("산지오베제 (Sangiovese)", ("sangiovese", "산지오베제")),
    ("리슬링 (Riesling)", ("riesling", "리슬링")),
    ("소비뇽 블랑 (Sauvignon Blanc)", ("sauvignon blanc", "소비뇽 블랑")),
    ("그르나슈 (Grenache)", ("grenache", "garnacha", "그르나슈", "가르나차")),
    ("템프라니요 (Tempranillo)", ("tempranillo", "템프라니요")),
    ("슈냉 블랑 (Chenin Blanc)", ("chenin blanc", "슈냉 블랑", "슈냉")),
    ("말벡 (Malbec)", ("malbec", "말벡")),
    ("알리고떼 (Aligoté)", ("aligote", "aligoté", "알리고떼", "알리고테")),
    ("가메 (Gamay)", ("gamay", "가메")),
    ("피노 뫼니에 (Pinot Meunier)", ("meunier", "뫼니에")),
    ("사바냥 (Savagnin)", ("savagnin", "사바냥")),
    ("비오니에 (Viognier)", ("viognier", "비오니에")),
    ("세미용 (Sémillon)", ("semillon", "sémillon", "세미용")),
]

AROMA_KEYWORDS: list[tuple[str, tuple[str, ...]]] = [
    ("블랙베리·카시스", ("blackberry", "cassis", "blackcurrant", "블랙베리", "카시스", "까시스", "검은 과실", "검은 베리")),
    ("체리·라즈베리", ("cherry", "raspberry", "red berry", "체리", "라즈베리", "딸기", "붉은 과실", "붉은 베리")),
    ("장미·제비꽃", ("rose", "violet", "floral", "장미", "제비꽃", "꽃향", "플로럴")),
    ("오크·바닐라", ("oak", "vanilla", "toast", "오크", "바닐라", "토스트", "삼나무", "시더")),
    ("브리오슈·이스트", ("brioche", "yeast", "biscuit", "브리오슈", "이스트", "구운 빵", "견과")),
    ("시트러스·레몬", ("citrus", "lemon", "grapefruit", "시트러스", "레몬", "자몽", "라임")),
    ("청사과·복숭아", ("apple", "pear", "peach", "사과", "배", "복숭아", "백도")),
    ("미네랄·부싯돌", ("mineral", "flint", "chalk", "saline", "미네랄", "부싯돌", "석회", "짠내")),
    ("스파이스·후추", ("spice", "pepper", "licorice", "향신료", "후추", "스파이스", "감초")),
    ("가죽·트러플·어시", ("leather", "truffle", "earthy", "tobacco", "가죽", "트러플", "버섯", "담배", "흙내음")),
]


def _strip_accents(text: str) -> str:
    """Remove Latin accents but keep Hangul syllables intact (NFKD splits them into jamo)."""
    nfkd = unicodedata.normalize("NFKD", text or "")
    stripped = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return unicodedata.normalize("NFC", stripped)


_LATIN_KW_CACHE: dict[str, re.Pattern[str]] = {}


def kw_in(text_low: str, kw: str) -> bool:
    """Keyword test that respects word boundaries for Latin keywords.

    Plain substring tests caused false hits such as "red" in "Alfred", "port" in
    "Portugal", "gin" in "original" or "rum" in "Brumont". Korean keywords keep
    substring semantics because Korean product names are often written without spaces.
    """
    if re.search(r"[가-힣]", kw):
        return kw in text_low
    pat = _LATIN_KW_CACHE.get(kw)
    if pat is None:
        body = re.escape(kw.strip())
        pat = re.compile(rf"(?<![a-z0-9]){body}(?![a-z0-9])")
        _LATIN_KW_CACHE[kw] = pat
    return bool(pat.search(text_low))


_GENERIC_LATIN_TOKENS = {
    "1er", "cru", "grand", "premier", "brut", "nature", "extra", "nv", "vintage", "reserve",
    "riserva", "docg", "doc", "aoc", "aop", "igt", "blanc", "rouge", "rose", "red", "white",
    "magnum", "ml", "cl", "vv", "vieilles", "vignes", "de", "du", "la", "le", "les", "et",
    "owc", "oc", "classe", "superiore", "gran", "selezione",
}


def _has_distinct_latin_name(latin: str) -> bool:
    toks = [
        t for t in re.findall(r"[a-z][a-z'\-]+", _strip_accents(latin).lower())
        if t not in _GENERIC_LATIN_TOKENS and len(t) >= 3
    ]
    return len(toks) >= 2


def _contains_korean(text: str) -> bool:
    return bool(re.search(r"[가-힣]", text))


def _extract_english_from_body(body_text: str | None) -> str | None:
    if not body_text:
        return None
    for line in body_text.splitlines():
        line = line.strip()
        if not line or len(line) < 8 or len(line) > 130:
            continue
        if _contains_korean(line):
            continue
        ascii_letters = sum(1 for c in line if c.isalpha() and ord(c) < 256)
        if ascii_letters >= 8 and not line.lower().startswith(("http", "www.", "notice")):
            return re.sub(r"\s+", " ", line)

    head = body_text[:350]
    m = re.search(r"([A-ZÀ-ÿ][A-Za-zÀ-ÿ'&.\-]+(?:\s+[A-Za-zÀ-ÿ0-9'&.\-]+){1,8}(?:\s+(?:19|20)\d{2})?)", head)
    if m:
        cand = m.group(1).strip(" .,:-")
        if len(cand) >= 10 and not cand.lower().startswith(("http", "www")):
            return cand
    return None


def _detect_volume_ml(text: str) -> int:
    m = VOLUME_RE.search(text)
    if m:
        val = float(m.group(1))
        unit = m.group(2).lower()
        ml = int(round(val * 1000)) if unit == "l" else int(round(val))
        if 180 <= ml <= 18000:
            return ml
    low = text.lower()
    if "magnum" in low or "매그넘" in low:
        return 1500
    if "half" in low or "하프" in low or "375" in low:
        return 375
    return 750


def _detect_wine_type(text: str, raw_type: str | None = None) -> str:
    combined = f"{raw_type or ''} {text}".lower()
    if raw_type:
        rt = raw_type.lower()
        if "sparkling" in rt or "champagne" in rt or "스파클링" in rt or "샴페인" in rt:
            return "Sparkling"
        if "rose" in rt or "rosé" in rt or "로제" in rt:
            return "Rose"
        if "white" in rt or "화이트" in rt:
            return "White"
        if "red" in rt or "레드" in rt:
            return "Red"
        if "dessert" in rt or "fortified" in rt or "디저트" in rt:
            return "Dessert"
    for wtype, keywords in TYPE_PATTERNS:
        for kw in keywords:
            if kw_in(combined, kw):
                return wtype
    return "Unknown"


def _detect_region_hierarchy(title: str, body: str | None = None) -> tuple[str | None, str | None, str | None, str | None]:
    """Return canonical (country, region, sub_region, default_grape) from the taxonomy."""
    gm = match_text(title, body)
    return gm.country, gm.region, gm.sub_region, gm.default_grape


def _detect_grapes(text: str, default_grape: str | None, wine_type: str, region: str | None) -> str | None:
    low = text.lower()
    found: list[str] = []
    for label, keywords in GRAPE_PATTERNS:
        if any(kw_in(low, kw) for kw in keywords):
            found.append(label)
    if found:
        return ", ".join(found[:3])
    if default_grape:
        return default_grape
    if region == "Burgundy":
        if wine_type == "White":
            return "샤르도네 (Chardonnay)"
        if wine_type == "Red":
            return "피노 누아 (Pinot Noir)"
    if region == "Champagne":
        return "샤르도네, 피노 누아, 피노 뫼니에"
    if region == "Bordeaux" and wine_type == "Red":
        return "카베르네 소비뇽, 메를로"
    return None


def _extract_tasting_notes_and_aromas(
    body_text: str | None,
    *,
    wine_type: str,
    region: str | None,
    sub_region: str | None,
    grapes: str | None,
) -> tuple[str | None, list[str]]:
    aromas: list[str] = []
    notes: str | None = None

    if body_text:
        clean_body = re.sub(r"\s+", " ", body_text).strip()
        low_b = clean_body.lower()
        for label, kws in AROMA_KEYWORDS:
            if any(k in low_b for k in kws):
                aromas.append(label)

        # Look for explicit Korean tasting note section or descriptive sentence
        m_tn = re.search(
            r"(?:테이스팅\s*노트|Tasting\s*Note|와인\s*설명|시음\s*노트)\s*[:：]?\s*(.{25,360})",
            clean_body,
            re.I,
        )
        if m_tn:
            notes = m_tn.group(1).strip()
        else:
            # Find first descriptive Korean sentence mentioning flavor/aroma/style
            sentences = re.split(r"(?<=[.!?다요])\s+", clean_body)
            flavor_hints = ("향", "과실", "아로마", "산미", "타닌", "바디", "피니시", "풍미", "숙성", "미네랄", "밸런스", "우아")
            picked = [
                s.strip()
                for s in sentences
                if 20 <= len(s.strip()) <= 260
                and any(h in s for h in flavor_hints)
                and not any(bad in s for bad in ("배송", "통관", "관세", "환불", "교환", "고객센터"))
            ]
            if picked:
                notes = " ".join(picked[:2])[:360]

    # Provide tasteful domain-accurate tasting summary when store body has none
    if not aromas:
        g_low = (grapes or "").lower()
        sr_low = (sub_region or region or "").lower()
        if "pinot noir" in g_low or "피노 누아" in g_low:
            aromas = ["체리·라즈베리", "장미·제비꽃", "스파이스·후추"]
        elif "cabernet" in g_low or "bordeaux" in sr_low or "나파" in sr_low:
            aromas = ["블랙베리·카시스", "오크·바닐라", "가죽·트러플·어시"]
        elif "nebbiolo" in g_low or "바롤로" in sr_low or "바르바레스코" in sr_low:
            aromas = ["체리·라즈베리", "장미·제비꽃", "가죽·트러플·어시"]
        elif "sangiovese" in g_low or "브루넬로" in sr_low or "키안티" in sr_low:
            aromas = ["체리·라즈베리", "가죽·트러플·어시", "스파이스·후추"]
        elif "syrah" in g_low or "시라" in g_low:
            aromas = ["블랙베리·카시스", "스파이스·후추", "가죽·트러플·어시"]
        elif wine_type == "Sparkling" or "champagne" in sr_low:
            aromas = ["시트러스·레몬", "브리오슈·이스트", "미네랄·부싯돌"]
        elif "chardonnay" in g_low or "샤르도네" in g_low:
            aromas = ["청사과·복숭아", "시트러스·레몬", "미네랄·부싯돌"]
        elif "riesling" in g_low or "리슬링" in g_low:
            aromas = ["시트러스·레몬", "청사과·복숭아", "미네랄·부싯돌"]

    return notes, aromas[:5]


def _estimate_style_profile(
    wine_type: str, region: str | None, grapes: str | None
) -> tuple[int | None, int | None, int | None, int | None]:
    """Return baseline (sweetness, acidity, body, tannin) on 1..5 scale."""
    g = (grapes or "").lower()
    r = (region or "").lower()
    if wine_type == "Dessert":
        return 5, 4, 4, 1
    if wine_type == "Sparkling":
        return 1, 5, 3, 1
    if wine_type == "Rose":
        return 1, 4, 2, 1
    if wine_type == "White":
        if "riesling" in g or "리슬링" in g:
            return 2, 5, 2, 1
        if "chardonnay" in g or "burgundy" in r:
            return 1, 4, 4, 1
        return 1, 4, 3, 1
    if wine_type == "Red":
        if "pinot noir" in g or "burgundy" in r:
            return 1, 4, 3, 3
        if "nebbiolo" in g or "piedmont" in r:
            return 1, 5, 4, 5
        if "cabernet" in g or "bordeaux" in r or "california" in r:
            return 1, 3, 5, 4
        if "sangiovese" in g or "tuscany" in r:
            return 1, 4, 4, 4
        if "syrah" in g or "rhône" in r:
            return 1, 3, 5, 4
        return 1, 3, 4, 4
    return None, None, None, None


def make_wine_key(name: str, vintage: int | None, volume_ml: int = 750) -> str:
    """Create a canonical deduplication key across stores without collapsing distinct cuvées."""
    clean = _strip_accents(name).lower()
    clean = PROMO_BRACKET_RE.sub(" ", clean)
    clean = VINTAGE_RE.sub(" ", clean)
    # Keep blanc/rouge/1er/premier/grand/cru so distinct Burgundy climats & colors never collide
    clean = re.sub(
        r"\b(docg|doc|igt|aoc|aop|chateau|château|domaine|maison|weingut|bodegas|tenuta|wine|750ml|1500ml|nv)\b",
        " ",
        clean,
    )
    clean = re.sub(r"[^a-z0-9가-힣]+", " ", clean).strip()
    tokens = [t for t in clean.split() if len(t) >= 2]
    stem = "-".join(tokens[:10]) if tokens else "unknown-wine"
    vtag = str(vintage) if vintage else "nv"
    vol_tag = f"-{volume_ml}ml" if volume_ml != 750 else ""
    return f"{stem}-{vtag}{vol_tag}"


# Words that differ between store listings of the SAME bottle: house words, classification
# decoration, the red colour word (white/rosé stay, they change the wine), format words.
_PEER_STOP = {
    "chateau", "domaine", "maison", "weingut", "bodegas", "bodega", "tenuta", "cantina", "the",
    "de", "du", "des", "la", "le", "les", "di", "del", "della", "von", "y", "et", "and",
    "docg", "doc", "igt", "aoc", "aop", "do", "doca", "ava", "vin", "wine", "vino",
    "classe", "classee", "1855", "eme", "2eme", "3eme", "4eme", "5eme", "cinquieme",
    "rouge", "red", "tinto", "rosso", "750ml", "750", "ml", "nv", "bottle",
}
_GRAND_CRU_CLASSE_RE = re.compile(r"\b(grand\s+)?cru\s+class[eé]e?s?\b")


def peer_match_key(
    name: str | None,
    vintage: int | None,
    volume_ml: int | None,
    place_words: str = "",
) -> tuple | None:
    """Order-insensitive key for spotting the same bottle sold by different stores.

    'Chateau Lynch-Bages 2010' and 'Château Lynch-Bages Pauillac 2010' get the same key:
    the appellation words (place_words: region, sub-region, country) are taken out of the
    name but kept as a separate part of the key, and house words and 'Grand Cru Classé'
    decoration are ignored. Distinct cuvées keep distinct keys because every
    remaining word must match ('Echo de Lynch-Bages' keeps 'echo'). None when too little is left.
    """
    if not name:
        return None
    clean = _strip_accents(html.unescape(name)).lower()
    clean = PROMO_BRACKET_RE.sub(" ", clean)
    clean = VINTAGE_RE.sub(" ", clean)
    clean = _GRAND_CRU_CLASSE_RE.sub(" ", clean)
    clean = re.sub(r"[^a-z0-9]+", " ", clean)
    places = set(re.sub(r"[^a-z0-9]+", " ", _strip_accents(place_words or "").lower()).split())
    tokens = frozenset(t for t in clean.split() if len(t) >= 2 and t not in _PEER_STOP and t not in places)
    if len(tokens) < 2:
        return None
    # The place stays in the key, so one producer's Barolo and Barbaresco never merge
    return (tokens, frozenset(places), int(vintage) if vintage else None, int(volume_ml or 750))


def normalize_wine(
    raw_title: str,
    *,
    vendor: str | None = None,
    raw_type: str | None = None,
    body_text: str | None = None,
    tags: list[str] | None = None,
    store_code: str | None = None,
) -> NormalizedWine:
    """Normalize a raw store listing into structured wine fields including sub-region, grapes & style."""
    raw_title = html.unescape(raw_title or "")
    full_text = f"{raw_title} {vendor or ''} {' '.join(tags or [])}"
    low_title = raw_title.lower()

    low_raw_type = (raw_type or "").lower()
    is_non_wine = any(kw_in(low_title, kw) or kw_in(low_raw_type, kw) for kw in NON_WINE_KEYWORDS)
    is_group_buy = any(kw_in(low_title, k) for k in ("공동구매", "공구", "pick", "사전예약", "예약"))
    is_label_damaged = any(k in low_title for k in ("라벨 손상", "레이블 불량", "라벨 불량", "damaged label", "label damage"))
    is_flash_sale = any(kw_in(low_title, k) for k in ("특가", "데일리픽", "세일", "할인", "sale", "special"))

    cleaned_title = PROMO_BRACKET_RE.sub("", raw_title).strip()
    cleaned_title = re.sub(r"^\s*[-·:|/]+\s*", "", cleaned_title).strip()
    cleaned_title = re.sub(r"\s+", " ", cleaned_title)

    vintage: int | None = None
    vintages = [int(y) for y in VINTAGE_RE.findall(cleaned_title) if 1950 <= int(y) <= 2026]
    if vintages:
        vintage = vintages[-1]
    is_nv = vintage is None and (
        bool(NV_RE.search(cleaned_title))
        or "champagne" in full_text.lower()
        or "샴페인" in full_text.lower()
    )

    body_head = (body_text or "")[:800]
    volume_ml = _detect_volume_ml(f"{raw_title} {body_head[:300]}")
    wine_type = _detect_wine_type(f"{cleaned_title} {body_head[:400]}", raw_type=raw_type)
    # Producer: curated dictionary > vendor confirmed by the title > "Domaine X" style prefix.
    # A raw vendor is never trusted on its own (stores put their own name, importer or codes there).
    producer_hit = match_producer(cleaned_title)
    confirmed_vendor = vendor_confirmed(vendor, cleaned_title, store_code)
    if producer_hit:
        producer = producer_hit.name
    else:
        # Other names ("Domaine X", shared prefixes) are inferred over the whole catalogue
        # by producers.infer_producers, which can see several titles of the same house.
        producer = confirmed_vendor

    title_geo = match_text(f"{cleaned_title} {confirmed_vendor or ''}", body_head)
    geo = title_geo
    if producer_hit and producer_hit.geo.depth:
        pg = producer_hit.geo
        # A producer's home village is a guess for most of its wines (a Burgundy domaine
        # bottles many villages; "Bourgogne Rouge Coche-Dury" is not a Meursault), so the
        # producer only fills levels the title does not name, and never adds a Burgundy village.
        if pg.region == "Burgundy" or title_geo.depth >= 2:
            pg = GeoMatch(pg.country, pg.region)
        geo = merge_geo(title_geo, pg) if title_geo.depth else pg
    country, region, sub_region = geo.country, geo.region, geo.sub_region
    default_grape = geo.default_grape or _default_grape_for(geo)
    grapes = _detect_grapes(f"{cleaned_title} {body_head}", default_grape, wine_type, region)
    tasting_notes, aroma_tags = _extract_tasting_notes_and_aromas(
        body_text,
        wine_type=wine_type,
        region=region,
        sub_region=sub_region,
        grapes=grapes,
    )
    sweet, acid, body_s, tannin = _estimate_style_profile(wine_type, region, grapes)

    english_name = ""
    korean_name: str | None = None
    if _contains_korean(cleaned_title):
        korean_name = cleaned_title
        from_body = _extract_english_from_body(body_text)
        if from_body:
            english_name = from_body
        elif confirmed_vendor and not _contains_korean(confirmed_vendor):
            english_name = (
                f"{confirmed_vendor} {vintage}"
                if vintage and str(vintage) not in confirmed_vendor
                else confirmed_vendor
            )
        else:
            latin = re.sub(r"[가-힣]+", " ", cleaned_title)
            latin = re.sub(r"\s+", " ", latin).strip()
            # Only trust the Latin fragment when it names the wine itself. Fragments such as
            # "1er Cru 2019" or "Brut NV" are shared by many wines and would merge them.
            english_name = latin if _has_distinct_latin_name(latin) else cleaned_title
    else:
        english_name = cleaned_title

    canonical_name = korean_name or english_name
    key_source = english_name if not _contains_korean(english_name) else canonical_name
    wine_key = make_wine_key(key_source, vintage, volume_ml)

    return NormalizedWine(
        wine_key=wine_key,
        canonical_name=canonical_name,
        english_name=english_name,
        korean_name=korean_name,
        producer=producer,
        vintage=vintage,
        is_nv=is_nv,
        wine_type=wine_type,
        region=region,
        sub_region=sub_region,
        country=country,
        grapes=grapes,
        tasting_notes=tasting_notes,
        aroma_tags=aroma_tags,
        style_sweetness=sweet,
        style_acidity=acid,
        style_body=body_s,
        style_tannin=tannin,
        volume_ml=volume_ml,
        is_group_buy=is_group_buy,
        is_label_damaged=is_label_damaged,
        is_flash_sale=is_flash_sale,
        is_non_wine=is_non_wine,
    )
