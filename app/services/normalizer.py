"""Wine title parser, metadata extractor, and canonical key generator."""

from __future__ import annotations

from dataclasses import dataclass
import re
import unicodedata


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
    country: str | None
    volume_ml: int
    is_group_buy: bool
    is_label_damaged: bool
    is_flash_sale: bool
    is_non_wine: bool


NON_WINE_KEYWORDS = (
    "whisky", "whiskey", "scotch", "bourbon", "cognac", "armagnac", "calvados",
    "brandy", "tequila", "mezcal", "rum", "gin", "vodka", "sake", "shochu",
    "glass", "decanter", "opener", "corkscrew", "stopper", "coravin", "zalto",
    "riedel", "gabriel", "위스키", "스카치", "버번", "꼬냑", "코냑", "브랜디",
    "아르마냑", "칼바도스", "사케", "글라스", "잔", "디캔터", "오프너", "코라빈",
    "테이스팅 박스", "tasting box", "아이스팩", "보관 서비스", "배송비", "스티로폼",
    "뽑기", "티켓", "럭키박스", "럭키드로우", "lucky draw", "raffle", "ticket",
    "개인결제", "차액결제", "추가결제", "보관료", "셀러링", "선물포장", "쇼핑백",
)

PROMO_BRACKET_RE = re.compile(r"\[[^\]]*\]|\(공동구매\)|\(라벨\s*손상\)|\(레이블\s*불량\)|\(OC\)|\(OWC\)", re.I)
VINTAGE_RE = re.compile(r"\b(19[5-9]\d|20[0-2]\d)\b")
NV_RE = re.compile(r"\b(N\.?V\.?|Non[\s-]?Vintage)\b", re.I)
VOLUME_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(ml|l)\b", re.I)
MULTI_BOTTLE_RE = re.compile(r"(\d+)\s*(?:병\s*세트|병|btl|bottles?)", re.I)

TYPE_PATTERNS: list[tuple[str, tuple[str, ...]]] = [
    ("Sparkling", ("champagne", "샴페인", "brut", "브뤼", "cremant", "크레망", "prosecco", "cava", "sekt", "젝트", "sparkling", "스파클링", "blanc de blancs", "blanc de noirs", "블랑 드 블랑", "블랑 드 누아", "franciacorta", "millesime", "밀레짐", "degorg", "dg 20")),
    ("Rose", ("rosé", "rose ", " rose", "로제")),
    ("Dessert", ("sauternes", "소테른", "barsac", "tokaji", "auslese", "beerenauslese", "tba", "eiswein", "icewine", "port", "포트", "sherry", "madeira", "vin jaune", "디저트", "주정강화")),
    ("White", ("blanc", "블랑", "white", "화이트", "chardonnay", "샤르도네", "샤도네이", "riesling", "리슬링", "sauvignon blanc", "소비뇽 블랑", "chenin", "슈냉", "chablis", "샤블리", "meursault", "뫼르소", "puligny", "퓔리니", "chassagne", "샤사뉴", "montrachet", "몽라쉐", "corton-charlemagne", "pouilly", "sancerre", "aligote", "알리고떼", "muskateller", "gringet", "weissburgunder", "pinot blanc", "pinot gris", "gewurztraminer", "viognier", "roussanne", "marsanne", "savagnin")),
    ("Red", ("rouge", "루주", "루즈", "red", "레드", "pinot noir", "피노 누아", "피노누아", "cabernet", "카베르네", "까베르네", "merlot", "메를로", "syrah", "shiraz", "시라", "쉬라즈", "nebbiolo", "네비올로", "barolo", "바롤로", "barbaresco", "바르바레스코", "brunello", "브루넬로", "bdm", "sangiovese", "산지오베제", "grenache", "gamay", "가메", "bordeaux", "보르도", "pauillac", "margaux", "마고", "pomerol", "포므롤", "saint-julien", "saint-estephe", "pessac", "gevrey", "쥬브레", "vosne", "본 로마네", "chambolle", "샹볼", "morey", "nuits-saint", "pommard", "포마르", "volnay", "볼네", "cote-rotie", "코트 로티", "hermitage", "에르미타주", "chateauneuf", "샤토뇌프", "샤또네프", "rioja", "리오하", "ribera", "chianti", "키안티", "toscana", "토스카나", "malbec", "tempranillo")),
]

REGION_HINTS: list[tuple[str, str, tuple[str, ...]]] = [
    ("France", "Burgundy", ("burgundy", "bourgogne", "부르고뉴", "meursault", "뫼르소", "puligny", "퓔리니", "chassagne", "샤사뉴", "montrachet", "몽라쉐", "gevrey", "쥬브레", "chambertin", "샹베르탱", "vosne", "본 로마네", "chambolle", "샹볼", "pommard", "포마르", "volnay", "chablis", "샤블리", "clos de la roche", "클로 라 로슈", "끌로 드 라 로슈", "morey", "nuits", "beaune", "aloxe", "corton", "saint-veran", "생 베랑")),
    ("France", "Bordeaux", ("bordeaux", "보르도", "pauillac", "포이약", "margaux", "마고", "pomerol", "포므롤", "saint-julien", "생 줄리앙", "saint-estephe", "생 테스테프", "pessac", "페삭", "haut-brion", "오 브리옹", "latour", "라투르", "lafite", "라피트", "mouton", "무통", "sauternes", "소테른", "cos d'estournel", "꼬스 데스뚜르넬", "evangile", "레방질", "calon", "pichon", "pontet", "giscours", "지스쿠르")),
    ("France", "Champagne", ("champagne", "샴페인", "샹파뉴", "egly-ouriet", "에글리", "selosse", "셀로스", "krug", "크룩", "dom perignon", "돔 페리뇽", "bollinger", "볼랭저", "salon", "살롱", "lahaye", "prevost", "nowack", "노박", "larmandier", "라르망디에", "ruppert-leroy")),
    ("France", "Rhône", ("rhone", "rhône", "론", "cote-rotie", "côte-rôtie", "코트 로티", "hermitage", "에르미타주", "chateauneuf", "châteauneuf", "샤토뇌프", "샤또네프", "cornas", "코르나스", "condrieu", "jamet", "자메", "chave", "샤브", "beaucastel", "보카스텔")),
    ("France", "Jura", ("jura", "쥐라", "ganevat", "가느바", "arbois", "labet", "라베", "overnoj", "dolomies", "돌로미")),
    ("France", "Loire", ("loire", "루아르", "sancerre", "상세르", "pouilly-fume", "dagueneau", "다그노", "vouvray", "chinon", "saumur", "bonnezeaux")),
    ("France", "Alsace", ("alsace", "알자스", "trimbach", "트림바크", "zind-humbrecht")),
    ("Italy", "Piedmont", ("piedmont", "piemonte", "피에몬테", "barolo", "바롤로", "barbaresco", "바르바레스코", "langhe", "alba", "voerzio", "produttori", "gaja", "conterno", "chiara boschis")),
    ("Italy", "Tuscany", ("tuscany", "toscana", "토스카나", "brunello", "브루넬로", "montalcino", "몬탈치노", "bdm", "chianti", "키안티", "bolgheri", "볼게리", "sassicaia", "tignanello", "ornellaia", "cepparello", "체파렐로", "caparzo", "까파르조", "카파르조")),
    ("USA", "California", ("california", "캘리포니아", "napa", "나파", "sonoma", "소노마", "opus one", "오퍼스 원", "montelena", "aubert", "오베르", "paul hobbs", "폴 홉스", "kistler", "ridge", "spottswoode", "스파츠우드", "screeming eagle", "harlan")),
    ("USA", "Oregon", ("oregon", "오레곤", "willamette")),
    ("Germany", "Germany", ("germany", "독일", "mosel", "모젤", "pfalz", "팔츠", "rheingau", "라인가우", "rheinhessen", "egon muller", "keller", "robert weil", "로버트 바일", "jülg")),
    ("Austria", "Austria", ("austria", "오스트리아", "steiermark", "tscheppe", "wachau", "gruner veltliner")),
    ("Spain", "Spain", ("spain", "스페인", "rioja", "리오하", "ribera del duero", "리베라 델 두에로", "priorat", "vega sicilia", "alion", "알리온", "pingus", "envinate")),
    ("Australia", "Australia", ("australia", "호주", "barossa", "바로사", "torbreck", "runrig", "penfolds", "henschke", "clarendon")),
    ("Japan", "Japan", ("japan", "일본", "hokkaido", "홋카이도", "yamanashi", "야마나시", "nagano", "나가노", "koshu", "grace wine", "kido", "takahiko")),
    ("South Africa", "South Africa", ("south africa", "남아프리카", "stellenbosch", "swartland", "ken forrester", "켄 포레스터", "sadie")),
]


def _strip_accents(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def _contains_korean(text: str) -> bool:
    return bool(re.search(r"[가-힣]", text))


def _extract_english_from_body(body_text: str | None) -> str | None:
    """Extract an English wine title from standalone lines or inline in Korean descriptions."""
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

    # Inline Latin wine name inside first 300 chars (e.g. "샤또 린치 바쥬 2008 Chateau Lynch-Bages 2008은...")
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
            if kw in combined:
                return wtype
    return "Unknown"


def _detect_region(text: str) -> tuple[str | None, str | None]:
    low = text.lower()
    for country, region, keywords in REGION_HINTS:
        for kw in keywords:
            if kw in low:
                return country, region
    return None, None


def make_wine_key(name: str, vintage: int | None, volume_ml: int = 750) -> str:
    """Create a canonical deduplication key across stores."""
    clean = _strip_accents(name).lower()
    clean = PROMO_BRACKET_RE.sub(" ", clean)
    clean = VINTAGE_RE.sub(" ", clean)
    clean = re.sub(r"\b(docg|doc|igt|aoc|aop|chateau|château|domaine|maison|weingut|bodegas|tenuta|wine|red|white|blanc|rouge|750ml|1500ml|nv)\b", " ", clean)
    clean = re.sub(r"[^a-z0-9가-힣]+", " ", clean).strip()
    tokens = [t for t in clean.split() if len(t) >= 2]
    stem = "-".join(tokens[:7]) if tokens else "unknown-wine"
    vtag = str(vintage) if vintage else "nv"
    vol_tag = f"-{volume_ml}ml" if volume_ml != 750 else ""
    return f"{stem}-{vtag}{vol_tag}"


def normalize_wine(
    raw_title: str,
    *,
    vendor: str | None = None,
    raw_type: str | None = None,
    body_text: str | None = None,
    tags: list[str] | None = None,
) -> NormalizedWine:
    """Normalize a raw store listing into structured wine fields."""
    full_text = f"{raw_title} {vendor or ''} {' '.join(tags or [])}"
    low_title = raw_title.lower()

    is_non_wine = any(kw in low_title or kw in (raw_type or "").lower() for kw in NON_WINE_KEYWORDS)
    # Exclude multi-bottle bundles unless needed; still mark cleanly
    is_group_buy = any(k in low_title for k in ("공동구매", "공구", "pick", "사전예약", "예약"))
    is_label_damaged = any(k in low_title for k in ("라벨 손상", "레이블 불량", "라벨 불량", "damaged label", "label damage"))
    is_flash_sale = any(k in low_title for k in ("특가", "데일리픽", "세일", "할인", "sale", "special"))

    cleaned_title = PROMO_BRACKET_RE.sub("", raw_title).strip()
    cleaned_title = re.sub(r"^\s*[-·:|/]+\s*", "", cleaned_title).strip()
    cleaned_title = re.sub(r"\s+", " ", cleaned_title)

    # Extract vintage (prefer valid wine vintage years)
    vintage: int | None = None
    vintages = [int(y) for y in VINTAGE_RE.findall(cleaned_title) if 1950 <= int(y) <= 2026]
    if vintages:
        vintage = vintages[-1]
    is_nv = vintage is None and (bool(NV_RE.search(cleaned_title)) or "champagne" in full_text.lower() or "샴페인" in full_text.lower())

    volume_ml = _detect_volume_ml(f"{raw_title} {(body_text or '')[:300]}")
    wine_type = _detect_wine_type(f"{cleaned_title} {(body_text or '')[:400]}", raw_type=raw_type)
    country, region = _detect_region(f"{cleaned_title} {vendor or ''} {(body_text or '')[:500]}")

    # Determine English name (critical for Vivino & Wine-Searcher matching!)
    english_name = ""
    korean_name: str | None = None
    if _contains_korean(cleaned_title):
        korean_name = cleaned_title
        from_body = _extract_english_from_body(body_text)
        if from_body:
            english_name = from_body
        elif vendor and not _contains_korean(vendor):
            english_name = f"{vendor} {vintage}" if vintage and str(vintage) not in vendor else vendor
        else:
            # Strip Korean characters if mixed
            latin = re.sub(r"[가-힣]+", " ", cleaned_title)
            latin = re.sub(r"\s+", " ", latin).strip()
            english_name = latin if len(latin) >= 6 else cleaned_title
    else:
        english_name = cleaned_title

    canonical_name = korean_name or english_name
    key_source = english_name if not _contains_korean(english_name) else canonical_name
    wine_key = make_wine_key(key_source, vintage, volume_ml)

    producer = vendor.strip() if vendor and vendor.strip() else None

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
        country=country,
        volume_ml=volume_ml,
        is_group_buy=is_group_buy,
        is_label_damaged=is_label_damaged,
        is_flash_sale=is_flash_sale,
        is_non_wine=is_non_wine,
    )
