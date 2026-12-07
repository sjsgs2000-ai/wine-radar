"""Wine title parser, detailed sub-region/grape/tasting extractor, and canonical key generator."""

from __future__ import annotations

from dataclasses import dataclass, field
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

TYPE_PATTERNS: list[tuple[str, tuple[str, ...]]] = [
    ("Sparkling", ("champagne", "샴페인", "brut", "브뤼", "cremant", "크레망", "prosecco", "cava", "sekt", "젝트", "sparkling", "스파클링", "blanc de blancs", "blanc de noirs", "블랑 드 블랑", "블랑 드 누아", "franciacorta", "millesime", "밀레짐", "degorg", "dg 20")),
    ("Rose", ("rosé", "rose ", " rose", "로제")),
    ("Dessert", ("sauternes", "소테른", "barsac", "tokaji", "auslese", "beerenauslese", "tba", "eiswein", "icewine", "port", "포트", "sherry", "madeira", "vin jaune", "디저트", "주정강화")),
    ("White", ("blanc", "블랑", "white", "화이트", "chardonnay", "샤르도네", "샤도네이", "riesling", "리슬링", "sauvignon blanc", "소비뇽 블랑", "chenin", "슈냉", "chablis", "샤블리", "meursault", "뫼르소", "puligny", "퓔리니", "chassagne", "샤사뉴", "montrachet", "몽라쉐", "corton-charlemagne", "pouilly", "sancerre", "aligote", "알리고떼", "muskateller", "gringet", "weissburgunder", "pinot blanc", "pinot gris", "gewurztraminer", "viognier", "roussanne", "marsanne", "savagnin")),
    ("Red", ("rouge", "루주", "루즈", "red", "레드", "pinot noir", "피노 누아", "피노누아", "cabernet", "카베르네", "까베르네", "merlot", "메를로", "syrah", "shiraz", "시라", "쉬라즈", "nebbiolo", "네비올로", "barolo", "바롤로", "barbaresco", "바르바레스코", "brunello", "브루넬로", "bdm", "sangiovese", "산지오베제", "grenache", "gamay", "가메", "bordeaux", "보르도", "pauillac", "margaux", "마고", "pomerol", "포므롤", "saint-julien", "saint-estephe", "pessac", "gevrey", "쥬브레", "vosne", "본 로마네", "chambolle", "샹볼", "morey", "nuits-saint", "pommard", "포마르", "volnay", "볼네", "cote-rotie", "코트 로티", "hermitage", "에르미타주", "chateauneuf", "샤토뇌프", "샤또네프", "rioja", "리오하", "ribera", "chianti", "키안티", "toscana", "토스카나", "malbec", "tempranillo")),
]

# Fine-grained sub-region rules: (country, region, sub_region_label, default_grape, keywords)
SUB_REGION_HINTS: list[tuple[str, str, str, str | None, tuple[str, ...]]] = [
    # Burgundy — Côte de Nuits
    ("France", "Burgundy", "꼬뜨 드 뉘 · 쥬브레 샹베르탱 (Gevrey-Chambertin)", "피노 누아 (Pinot Noir)", ("gevrey-chambertin", "gevrey chambertin", "쥬브레 샹베르탱", "쥬브레-샹베르탱", "chambertin", "샹베르탱")),
    ("France", "Burgundy", "꼬뜨 드 뉘 · 본 로마네 (Vosne-Romanée)", "피노 누아 (Pinot Noir)", ("vosne-romanee", "vosne romanee", "vosne-romanée", "본 로마네", "본-로마네", "echezeaux", "에셰조", "richebourg", "리슈부르", "romanee", "로마네")),
    ("France", "Burgundy", "꼬뜨 드 뉘 · 샹볼 뮈지니 (Chambolle-Musigny)", "피노 누아 (Pinot Noir)", ("chambolle-musigny", "chambolle musigny", "샹볼 뮈지니", "샹볼-뮈지니", "musigny", "뮈지니", "bonnes-mares", "본 마르")),
    ("France", "Burgundy", "꼬뜨 드 뉘 · 모레 생 드니 (Morey-Saint-Denis)", "피노 누아 (Pinot Noir)", ("morey-saint-denis", "morey saint denis", "모레 생 드니", "clos de la roche", "클로 드 라 로슈", "끌로 드 라 로슈", "clos saint-denis", "clos de tart")),
    ("France", "Burgundy", "꼬뜨 드 뉘 · 뉘 생 조르주 (Nuits-Saint-Georges)", "피노 누아 (Pinot Noir)", ("nuits-saint-georges", "nuits saint georges", "뉘 생 조르주", "뉘-생-조르주")),
    ("France", "Burgundy", "꼬뜨 드 뉘 · 부조 (Vougeot)", "피노 누아 (Pinot Noir)", ("clos de vougeot", "clos vougeot", "vougeot", "클로 부조", "끌로 부조")),
    ("France", "Burgundy", "꼬뜨 드 뉘 · 마르사네·픽상 (Marsannay/Fixin)", "피노 누아 (Pinot Noir)", ("marsannay", "마르사네", "fixin", "픽상")),
    # Burgundy — Côte de Beaune
    ("France", "Burgundy", "꼬뜨 드 본 · 뫼르소 (Meursault)", "샤르도네 (Chardonnay)", ("meursault", "뫼르소")),
    ("France", "Burgundy", "꼬뜨 드 본 · 퓔리니 몽라쉐 (Puligny-Montrachet)", "샤르도네 (Chardonnay)", ("puligny-montrachet", "puligny montrachet", "퓔리니 몽라쉐", "퓔리니-몽라쉐", "puligny")),
    ("France", "Burgundy", "꼬뜨 드 본 · 샤사뉴 몽라쉐 (Chassagne-Montrachet)", "샤르도네 (Chardonnay)", ("chassagne-montrachet", "chassagne montrachet", "샤사뉴 몽라쉐", "샤사뉴-몽라쉐", "chassagne")),
    ("France", "Burgundy", "꼬뜨 드 본 · 몽라쉐 그랑크뤼 (Montrachet)", "샤르도네 (Chardonnay)", ("batard-montrachet", "chevalier-montrachet", "montrachet", "몽라쉐")),
    ("France", "Burgundy", "꼬뜨 드 본 · 꼬르통 (Corton)", "피노 누아 / 샤르도네", ("corton-charlemagne", "꼬르통 샤를마뉴", "aloxe-corton", "corton", "꼬르통")),
    ("France", "Burgundy", "꼬뜨 드 본 · 포마르 (Pommard)", "피노 누아 (Pinot Noir)", ("pommard", "포마르")),
    ("France", "Burgundy", "꼬뜨 드 본 · 볼네 (Volnay)", "피노 누아 (Pinot Noir)", ("volnay", "볼네")),
    ("France", "Burgundy", "꼬뜨 드 본 · 본·사비니 (Beaune/Savigny)", "피노 누아 / 샤르도네", ("savigny-les-beaune", "사비니 레 본", "chorey-les-beaune", "beaune 1er", "본 프리미에")),
    ("France", "Burgundy", "샤블리 (Chablis)", "샤르도네 (Chardonnay)", ("chablis", "샤블리")),
    ("France", "Burgundy", "마코네 · 푸이 퓌세 (Mâconnais)", "샤르도네 (Chardonnay)", ("pouilly-fuisse", "pouilly-fuissé", "푸이 퓌세", "saint-veran", "생 베랑", "macon", "마콩")),
    # Bordeaux
    ("France", "Bordeaux", "보르도 좌안 · 포이약 (Pauillac)", "카베르네 소비뇽, 메를로", ("pauillac", "포이약", "뽀이약", "lafite", "라피트", "latour", "라투르", "mouton", "무통", "lynch-bages", "lynch bages", "린치 바쥬", "pichon", "피숑", "pontet-canet", "퐁테 카네")),
    ("France", "Bordeaux", "보르도 좌안 · 마고 (Margaux)", "카베르네 소비뇽, 메를로", ("margaux", "마고", "palmer", "팔머", "giscours", "지스쿠르", "rauza")),
    ("France", "Bordeaux", "보르도 좌안 · 생 줄리앙 (Saint-Julien)", "카베르네 소비뇽, 메를로", ("saint-julien", "st-julien", "st julien", "생 줄리앙", "leoville", "레오빌", "ducru", "뒤크뤼", "beychevelle", "베이슈벨", "talbot", "탈보")),
    ("France", "Bordeaux", "보르도 좌안 · 생 테스테프 (Saint-Estèphe)", "카베르네 소비뇽, 메를로", ("saint-estephe", "saint-estèphe", "st-estephe", "생 테스테프", "cos d'estournel", "꼬스 데스뚜르넬", "calon-segur", "calon segur", "칼롱 세귀르", "montrose", "몽로즈")),
    ("France", "Bordeaux", "보르도 좌안 · 페삭 레오냥 (Pessac-Léognan)", "카베르네 소비뇽, 메를로", ("pessac-leognan", "pessac-léognan", "pessac", "페삭", "haut-brion", "오 브리옹", "mission haut-brion", "smith haut lafitte", "pape clement", "domaine de chevalier")),
    ("France", "Bordeaux", "보르도 우안 · 포므롤 (Pomerol)", "메를로, 카베르네 프랑", ("pomerol", "포므롤", "petrus", "페트뤼스", "evangile", "레방질", "conseillante", "vieux chateau certan", "clinet", "l'eglise-clinet")),
    ("France", "Bordeaux", "보르도 우안 · 생테밀리옹 (Saint-Émilion)", "메를로, 카베르네 프랑", ("saint-emilion", "saint-émilion", "st-emilion", "생테밀리옹", "생 테밀리옹", "cheval blanc", "슈발 블랑", "ausone", "오존", "angelus", "앙젤뤼스", "pavie", "파비", "f 투자", "canon", "figeac", "피작")),
    ("France", "Bordeaux", "보르도 · 소테른 (Sauternes)", "세미용, 소비뇽 블랑", ("sauternes", "소테른", "barsac", "yquem", "디켐", "rieussec", "suduiraut", "climens")),
    # Champagne
    ("France", "Champagne", "샹파뉴 · 꼬뜨 데 블랑 (Côte des Blancs)", "샤르도네 (Chardonnay)", ("blanc de blancs", "블랑 드 블랑", "avize", "아비즈", "mesnil", "메닐", "cramant", "크라망", "salon", "살롱", "selosse", "셀로스", "pierre peters", "larmandier")),
    ("France", "Champagne", "샹파뉴 · 몽타뉴 드 랭스 (Montagne de Reims)", "피노 누아, 샤르도네", ("ambonnay", "앙보네", "bouzy", "부지", "verzenay", "egly-ouriet", "에글리", "krug", "크룩", "bollinger", "볼랭저", "dom perignon", "돔 페리뇽", "cristal", "크리스탈")),
    ("France", "Champagne", "샹파뉴 · 발레 드 라 마른 (Vallée de la Marne)", "피노 뫼니에, 피노 누아", ("vallée de la marne", "vallee de la marne", "prevost", "프레보", "lahaye", "meunier", "뫼니에")),
    ("France", "Champagne", "샹파뉴 · 꼬뜨 데 바 (Côte des Bar)", "피노 누아 (Pinot Noir)", ("côte des bar", "cote des bar", "aube", "ruppert-leroy", "cedric bouchard", "세드릭 부샤르")),
    # Rhône
    ("France", "Rhône", "북부 론 · 꼬뜨 로티 (Côte-Rôtie)", "시라 (Syrah)", ("cote-rotie", "côte-rôtie", "cote rotie", "코트 로티", "꼬뜨 로티", "jamet", "자메", "guigal")),
    ("France", "Rhône", "북부 론 · 에르미타주 (Hermitage)", "시라 (Syrah)", ("hermitage", "에르미타주", "chave", "샤브")),
    ("France", "Rhône", "북부 론 · 코르나스·생조셉 (Cornas/St-Joseph)", "시라 (Syrah)", ("cornas", "코르나스", "saint-joseph", "생 조셉", "alain voge", "clape")),
    ("France", "Rhône", "남부 론 · 샤토뇌프 뒤 파프 (Châteauneuf-du-Pape)", "그르나슈, 시라, 무르베드르", ("chateauneuf-du-pape", "châteauneuf-du-pape", "chateauneuf", "샤토뇌프", "샤또네프", "beaucastel", "보카스텔", "rayas", "라야스")),
    # Loire / Alsace / Jura
    ("France", "Loire", "루아르 · 상세르·푸이 퓌메 (Sancerre/Pouilly-Fumé)", "소비뇽 블랑 (Sauvignon Blanc)", ("sancerre", "상세르", "pouilly-fume", "pouilly-fumé", "푸이 퓌메", "dagueneau", "다그노")),
    ("France", "Loire", "루아르 · 부브레·소뮈르 (Vouvray/Saumur)", "슈냉 블랑 / 카베르네 프랑", ("vouvray", "부브레", "saumur", "소뮈르", "chinon", "시농", "clos rougeard")),
    ("France", "Jura", "쥐라 · 아르부아·샤토 샬롱 (Arbois/Jura)", "샤르도네, 사바냥, 풀사르", ("arbois", "아르부아", "ganevat", "가느바", "labet", "라베", "overnoj", "dolomies", "돌로미", "jura", "쥐라")),
    ("France", "Alsace", "알자스 (Alsace Grand Cru)", "리슬링, 게뷔르츠트라미너", ("alsace", "알자스", "trimbach", "트림바크", "zind-humbrecht")),
    # Italy
    ("Italy", "Piedmont", "피에몬테 · 바롤로 (Barolo DOCG)", "네비올로 (Nebbiolo)", ("barolo", "바롤로", "monfortino", "cannubi", "bussia", "serralunga")),
    ("Italy", "Piedmont", "피에몬테 · 바르바레스코 (Barbaresco DOCG)", "네비올로 (Nebbiolo)", ("barbaresco", "바르바레스코", "asili", "rabaja", "produttori del barbaresco")),
    ("Italy", "Piedmont", "피에몬테 · 랑게·알바 (Langhe/Alba)", "네비올로 / 바르베라", ("langhe", "랑게", "barbera d'alba", "dolcetto")),
    ("Italy", "Tuscany", "토스카나 · 몬탈치노 (Brunello di Montalcino)", "산지오베제 (Sangiovese)", ("brunello", "브루넬로", "montalcino", "몬탈치노", "bdm", "biondi-santi", "soldera", "caparzo")),
    ("Italy", "Tuscany", "토스카나 · 볼게리 (Bolgheri / Super Tuscan)", "카베르네 소비뇽, 메를로, 카베르네 프랑", ("bolgheri", "볼게리", "sassicaia", "사시카이아", "ornellaia", "오르넬라이아", "masseto", "마세토", "tignanello", "티냐넬로", "solaia", "솔라이아", "guado al tasso")),
    ("Italy", "Tuscany", "토스카나 · 키안티 클라시코 (Chianti Classico)", "산지오베제 (Sangiovese)", ("chianti classico", "키안티 클라시코", "chianti", "키안티", "cepparello", "체파렐로", "flaccianello")),
    # USA
    ("USA", "California", "캘리포니아 · 나파밸리 (Napa Valley)", "카베르네 소비뇽 (Cabernet Sauvignon)", ("napa valley", "napa", "나파", "oakville", "오크빌", "rutherford", "러더포드", "stags leap", "opus one", "오퍼스 원", "harlan", "spottswoode", "스파츠우드", "montelena", "dominus", "인시그니아", "insignia", "caymus", "케이머스", "shafer", "셰이퍼", "silver oak")),
    ("USA", "California", "캘리포니아 · 소노마 코스트 (Sonoma Coast)", "피노 누아 / 샤르도네", ("sonoma", "소노마", "russian river", "러시안 리버", "aubert", "오베르", "kistler", "키슬러", "marcassin", "paul hobbs", "폴 홉스")),
    ("USA", "California", "캘리포니아 · 산타 크루즈·파소 로블스", "카베르네 소비뇽 / 시라", ("santa cruz", "ridge", "monte bello", "paso robles", "saxum", "sine qua non")),
    ("USA", "Oregon", "오레곤 · 윌라멧 밸리 (Willamette Valley)", "피노 누아 (Pinot Noir)", ("willamette", "윌라멧", "oregon", "오레곤", "dundee hills", "eola-amity")),
    # Spain / Germany / Australia
    ("Spain", "Spain", "스페인 · 리오하 (Rioja)", "템프라니요 (Tempranillo)", ("rioja", "리오하", "lopez de heredia", "tondonia", "muga", "marques de murrieta")),
    ("Spain", "Spain", "스페인 · 리베라 델 두에로 (Ribera del Duero)", "템프라니요 (Tempranillo)", ("ribera del duero", "리베라 델 두에로", "vega sicilia", "베가 시실리아", "unico", "alion", "알리온", "pingus", "핑구스")),
    ("Spain", "Spain", "스페인 · 프리오랏 (Priorat)", "가르나차, 카리녜나", ("priorat", "프리오랏", "clos mogador", "l'ermita", "alvaro palacios")),
    ("Germany", "Germany", "독일 · 모젤 (Mosel)", "리슬링 (Riesling)", ("mosel", "모젤", "egon muller", "jj prum", "prüm", "bernkastel", "wehlener", "scharzhofberger")),
    ("Germany", "Germany", "독일 · 라인가우·팔츠 (Rheingau/Pfalz)", "리슬링 / 슈페트부르군더", ("rheingau", "라인가우", "pfalz", "팔츠", "rheinhessen", "keller", "robert weil", "로버트 바일", "jülg")),
    ("Australia", "Australia", "호주 · 바로사 밸리 (Barossa Valley)", "쉬라즈 (Shiraz)", ("barossa", "바로사", "torbreck", "runrig", "penfolds", "grange", "henschke")),
]

REGION_HINTS: list[tuple[str, str, tuple[str, ...]]] = [
    ("France", "Burgundy", ("burgundy", "bourgogne", "부르고뉴", "cote de nuits", "cote de beaune", "꼬뜨")),
    ("France", "Bordeaux", ("bordeaux", "보르도", "medoc", "메독", "haut-medoc", "graves", "그라브")),
    ("France", "Champagne", ("champagne", "샴페인", "샹파뉴")),
    ("France", "Rhône", ("rhone", "rhône", "론")),
    ("France", "Jura", ("jura", "쥐라")),
    ("France", "Loire", ("loire", "루아르")),
    ("France", "Alsace", ("alsace", "알자스")),
    ("Italy", "Piedmont", ("piedmont", "piemonte", "피에몬테")),
    ("Italy", "Tuscany", ("tuscany", "toscana", "토스카나")),
    ("USA", "California", ("california", "캘리포니아")),
    ("USA", "Oregon", ("oregon", "오레곤")),
    ("Germany", "Germany", ("germany", "독일")),
    ("Austria", "Austria", ("austria", "오스트리아", "steiermark", "wachau", "tscheppe")),
    ("Spain", "Spain", ("spain", "스페인")),
    ("Australia", "Australia", ("australia", "호주")),
    ("Japan", "Japan", ("japan", "일본", "hokkaido", "홋카이도", "yamanashi", "야마나시", "nagano", "나가노")),
    ("South Africa", "South Africa", ("south africa", "남아프리카", "stellenbosch", "swartland")),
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
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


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
            if kw in combined:
                return wtype
    return "Unknown"


def _detect_region_hierarchy(text: str) -> tuple[str | None, str | None, str | None, str | None]:
    """Return (country, region, sub_region, default_grape)."""
    low = text.lower()
    for country, region, sub_region, default_grape, keywords in SUB_REGION_HINTS:
        for kw in keywords:
            if kw in low:
                return country, region, sub_region, default_grape
    for country, region, keywords in REGION_HINTS:
        for kw in keywords:
            if kw in low:
                return country, region, None, None
    return None, None, None, None


def _detect_grapes(text: str, default_grape: str | None, wine_type: str, region: str | None) -> str | None:
    low = text.lower()
    found: list[str] = []
    for label, keywords in GRAPE_PATTERNS:
        if any(kw in low for kw in keywords):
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


def normalize_wine(
    raw_title: str,
    *,
    vendor: str | None = None,
    raw_type: str | None = None,
    body_text: str | None = None,
    tags: list[str] | None = None,
) -> NormalizedWine:
    """Normalize a raw store listing into structured wine fields including sub-region, grapes & style."""
    full_text = f"{raw_title} {vendor or ''} {' '.join(tags or [])}"
    low_title = raw_title.lower()

    is_non_wine = any(kw in low_title or kw in (raw_type or "").lower() for kw in NON_WINE_KEYWORDS)
    is_group_buy = any(k in low_title for k in ("공동구매", "공구", "pick", "사전예약", "예약"))
    is_label_damaged = any(k in low_title for k in ("라벨 손상", "레이블 불량", "라벨 불량", "damaged label", "label damage"))
    is_flash_sale = any(k in low_title for k in ("특가", "데일리픽", "세일", "할인", "sale", "special"))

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
    country, region, sub_region, default_grape = _detect_region_hierarchy(
        f"{cleaned_title} {vendor or ''} {body_head}"
    )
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
        elif vendor and not _contains_korean(vendor):
            english_name = f"{vendor} {vintage}" if vintage and str(vintage) not in vendor else vendor
        else:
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
