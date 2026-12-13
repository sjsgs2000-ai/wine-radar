"""Producer recognition: who made the wine, and where that producer is.

Store data is unreliable for producers. Shopify ``vendor`` is often the store itself
("townwine US-OR"), an importer ("Millesimes") or a code ("MG"), and Cafe24 / WooCommerce
stores give no vendor at all. Producer is resolved in this order:

1. A curated dictionary (``PRODUCERS``) matched in the title, with the producer's home
   region, so that "Peter Michael Mon Plaisir" or "타를랑 브뤼 나튀르" also get a place.
2. The store vendor, only if the title itself confirms it.
3. A leading "Domaine X / Château X / Weingut X / 도멘 X" name in the title.
4. (pipeline) A prefix shared by several titles in the catalogue, then Vivino's winery.

Geography keys must exist in ``geography.TAXONOMY`` (checked by the tests).
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import re

from app.services.geography import GeoMatch, _alias_pattern, normalize_geo_text

US_CA = ("USA", "California", None)
NAPA = ("USA", "California", "Napa Valley")
SONOMA = ("USA", "California", "Sonoma")
CENTRAL_COAST = ("USA", "California", "Central Coast")
SANTA_CRUZ = ("USA", "California", "Santa Cruz Mountains")
WILLAMETTE = ("USA", "Oregon", "Willamette Valley")
WASH = ("USA", "Washington", None)
CHAMP = ("France", "Champagne", None)
CDB = ("France", "Champagne", "Côte des Blancs")
MDR = ("France", "Champagne", "Montagne de Reims")
VDM = ("France", "Champagne", "Vallée de la Marne")
CBAR = ("France", "Champagne", "Côte des Bar")
BURG = ("France", "Burgundy", None)
RHONE = ("France", "Rhône", None)
LOIRE = ("France", "Loire", None)
JURA = ("France", "Jura", "Arbois / Côtes du Jura")
LANG = ("France", "Languedoc-Roussillon", None)

# (canonical name, aliases (latin + korean), (country, region, sub_region))
PRODUCERS: list[tuple[str, tuple[str, ...], tuple[str | None, str | None, str | None]]] = [
    # ---- Champagne houses & growers
    ("Agrapart", ("agrapart", "아그라파르"), CDB),
    ("Billecart-Salmon", ("billecart salmon", "billecart", "빌카르 살몽", "빌르카르 살몽"), VDM),
    ("Bollinger", ("bollinger", "볼랭저"), VDM),
    ("Bruno Paillard", ("bruno paillard", "브루노 파이야르"), MDR),
    ("Charles Heidsieck", ("charles heidsieck", "샤를 에드시크"), MDR),
    ("Piper-Heidsieck", ("piper heidsieck", "파이퍼 하이직", "파이퍼 에드시크"), MDR),
    ("Chartogne-Taillet", ("chartogne taillet", "샤르토뉴 타이에"), MDR),
    ("De Venoge", ("de venoge", "드 브노주"), VDM),
    ("Deutz", ("champagne deutz", "deutz", "도츠"), VDM),
    ("Dom Pérignon", ("dom perignon", "돔 페리뇽", "돔페리뇽"), VDM),
    ("Dom Ruinart", ("dom ruinart", "ruinart", "뤼나르", "루이나르"), MDR),
    ("Egly-Ouriet", ("egly ouriet", "에글리 우리에"), MDR),
    ("Frédéric Savart", ("frederic savart", "savart", "프레데릭 사바르"), MDR),
    ("Henri Giraud", ("henri giraud", "앙리 지로"), VDM),
    ("Jacquesson", ("jacquesson", "자크송"), VDM),
    ("Jacques Selosse", ("jacques selosse", "자크 셀로스"), CDB),
    ("Guillaume Selosse", ("guillaume selosse", "기욤 셀로스"), CDB),
    ("Krug", ("krug", "크룩"), MDR),
    ("Laurent-Perrier", ("laurent perrier", "로랑 페리에"), VDM),
    ("Louis Roederer", ("louis roederer", "루이 로드레"), MDR),
    ("Moët & Chandon", ("moet chandon", "moet et chandon", "moet", "모엣 샹동", "모엣"), VDM),
    ("Pol Roger", ("pol roger", "폴 로저"), VDM),
    ("Pommery", ("pommery", "포므리"), MDR),
    ("Taittinger", ("taittinger", "떼땅져", "테탱저"), MDR),
    ("Veuve Clicquot", ("veuve clicquot", "뵈브 클리코", "뵈브클리코"), MDR),
    ("Salon", ("champagne salon", "salon le mesnil", "살롱 르 메닐"), CDB),
    ("Pierre Gerbais", ("pierre gerbais", "피에르 제르베"), CBAR),
    ("Pierre Mignon", ("pierre mignon", "피에르 미뇽"), VDM),
    ("Louison Rivière", ("louison riviere",), CDB),
    ("Tarlant", ("tarlant", "타를랑"), VDM),
    ("Aurélien Lemaire", ("aurelien lemaire", "오렐리앙 르메르"), VDM),
    ("Emmanuel Brochet", ("emmanuel brochet", "brochet emmanuel", "에마뉘엘 브로셰"), MDR),
    ("Gaspard Brochet", ("gaspard brochet",), MDR),
    ("Pierre Brocard", ("pierre brocard", "피에르 브로카르"), CBAR),
    ("Amaury Beaufort", ("amaury beaufort",), CBAR),
    ("Cédric Bouchard", ("cedric bouchard", "roses de jeanne", "세드릭 부샤르"), CBAR),
    ("Ulysse Collin", ("ulysse collin", "율리스 콜랭"), CHAMP),
    ("Jérôme Prévost", ("jerome prevost", "la closerie", "제롬 프레보"), VDM),
    ("Vouette et Sorbée", ("vouette et sorbee",), CBAR),
    ("Marie Courtin", ("marie courtin",), CBAR),
    ("Pierre Péters", ("pierre peters", "피에르 피터스"), CDB),
    ("Larmandier-Bernier", ("larmandier bernier", "라르망디에 베르니에"), CDB),
    ("Philipponnat", ("philipponnat", "필리포나"), VDM),
    ("Gosset", ("champagne gosset", "gosset", "고세"), VDM),
    ("Ruppert-Leroy", ("ruppert leroy",), CBAR),
    # ---- Bordeaux (names that the generic rules cannot cut correctly)
    ("Château Cheval Blanc", ("chateau cheval blanc", "cheval blanc", "샤토 슈발 블랑", "슈발 블랑"), ("France", "Bordeaux", "Saint-Émilion")),
    ("Château Haut-Brion", ("chateau haut brion", "샤토 오브리옹", "샤토 오 브리옹"), ("France", "Bordeaux", "Pessac-Léognan / Graves")),
    ("Château La Mission Haut-Brion", ("la mission haut brion", "라 미숑 오브리옹", "라 미시옹 오브리옹"), ("France", "Bordeaux", "Pessac-Léognan / Graves")),
    ("Château La Conseillante", ("la conseillante", "라 꽁세이앙트", "라 콩세이앙트"), ("France", "Bordeaux", "Pomerol")),
    ("Château Lafleur", ("chateau lafleur", "샤토 라플뢰르"), ("France", "Bordeaux", "Pomerol")),
    ("Château Lafite Rothschild", ("lafite rothschild", "chateau lafite", "샤토 라피트"), ("France", "Bordeaux", "Pauillac")),
    ("Château Latour", ("chateau latour", "les forts de latour", "샤토 라투르", "레 포르 드 라투르"), ("France", "Bordeaux", "Pauillac")),
    ("Château Mouton Rothschild", ("mouton rothschild", "샤토 무통", "무통 로칠드"), ("France", "Bordeaux", "Pauillac")),
    ("Château Margaux", ("chateau margaux", "pavillon rouge du chateau margaux", "샤토 마고"), ("France", "Bordeaux", "Margaux")),
    ("Château Palmer", ("chateau palmer", "샤토 팔머"), ("France", "Bordeaux", "Margaux")),
    ("Château Lynch-Bages", ("lynch bages", "린치 바쥬"), ("France", "Bordeaux", "Pauillac")),
    ("Château Pichon Baron", ("pichon baron", "pichon longueville baron", "피숑 바롱"), ("France", "Bordeaux", "Pauillac")),
    ("Château Pichon Comtesse", ("pichon comtesse", "pichon longueville comtesse", "피숑 콩테스"), ("France", "Bordeaux", "Pauillac")),
    ("Château Léoville Las Cases", ("leoville las cases", "레오빌 라스 카즈"), ("France", "Bordeaux", "Saint-Julien")),
    ("Château Cos d'Estournel", ("cos d estournel", "꼬스 데스뚜르넬", "코스 데스투르넬"), ("France", "Bordeaux", "Saint-Estèphe")),
    ("Château d'Yquem", ("chateau d yquem", "yquem", "샤토 디켐", "디켐"), ("France", "Bordeaux", "Sauternes / Barsac")),
    ("Pétrus", ("petrus", "페트뤼스", "페트루스"), ("France", "Bordeaux", "Pomerol")),
    ("Château Ausone", ("chateau ausone", "샤토 오존"), ("France", "Bordeaux", "Saint-Émilion")),
    ("Château Angélus", ("chateau angelus", "샤토 앙젤뤼스", "앙젤뤼스"), ("France", "Bordeaux", "Saint-Émilion")),
    ("Château Pavie", ("chateau pavie", "샤토 파비"), ("France", "Bordeaux", "Saint-Émilion")),
    ("Ornellaia", ("ornellaia", "오르넬라이아"), ("Italy", "Tuscany", None)),
    ("Fontodi", ("fontodi", "폰토디"), ("Italy", "Tuscany", "Chianti Classico")),
    ("Yann Durieux", ("yann durieux", "recrue des sens", "얀 뒤리유"), BURG),
    ("Domaine Bruno Clair", ("bruno clair", "브루노 클레어", "브뤼노 클레르"), ("France", "Burgundy", "Marsannay / Fixin")),
    # ---- Burgundy
    ("Domaine de la Romanée-Conti", ("domaine de la romanee conti", "drc", "로마네 콩티"), ("France", "Burgundy", "Vosne-Romanée")),
    ("Bouchard Père & Fils", ("bouchard pere et fils", "bouchard pere fils", "부샤르 페레 에 피스"), ("France", "Burgundy", "Beaune / Savigny")),
    ("Comte Liger-Belair", ("comte liger belair", "liger belair", "리제 벨에르"), ("France", "Burgundy", "Vosne-Romanée")),
    ("Domaine Anne Gros", ("domaine anne gros", "anne gros", "안 그로"), ("France", "Burgundy", "Vosne-Romanée")),
    ("Gros Frère et Sœur", ("gros frere et soeur", "그로 프레르 에 쇠르"), ("France", "Burgundy", "Vosne-Romanée")),
    ("Domaine Berthaut-Gerbet", ("berthaut gerbet", "베르토 제르베"), ("France", "Burgundy", "Marsannay / Fixin")),
    ("Domaine Henri Gouges", ("henri gouges", "domaine gouges", "앙리 구즈"), ("France", "Burgundy", "Nuits-Saint-Georges")),
    ("Domaine Caroline Morey", ("caroline morey", "캐롤린 모레"), ("France", "Burgundy", "Chassagne-Montrachet")),
    ("Domaine Sylvain Pataille", ("sylvain pataille", "실뱅 파타이"), ("France", "Burgundy", "Marsannay / Fixin")),
    ("Domaine Hudelot-Baillet", ("hudelot baillet",), ("France", "Burgundy", "Chambolle-Musigny")),
    ("Les Horées", ("les horees", "레 조레"), ("France", "Burgundy", "Corton")),
    ("Maison Fang", ("maison fang",), ("France", "Burgundy", "Corton")),
    ("Domaine Vincent Dauvissat", ("vincent dauvissat", "dauvissat", "도비사"), ("France", "Burgundy", "Chablis")),
    ("Domaine La Petite Empreinte", ("la petite empreinte",), ("France", "Burgundy", "Chablis")),
    ("Claire Naudin", ("claire naudin", "naudin ferrand", "henri naudin ferrand", "끌레르 노댕"), BURG),
    ("Domaine Leroy", ("domaine leroy", "maison leroy", "르루아"), ("France", "Burgundy", "Vosne-Romanée")),
    ("Domaine Armand Rousseau", ("armand rousseau", "아르망 루소"), ("France", "Burgundy", "Gevrey-Chambertin")),
    ("Domaine Roulot", ("domaine roulot", "roulot", "룰로"), ("France", "Burgundy", "Meursault")),
    ("Domaine Coche-Dury", ("coche dury", "코쉬 뒤리"), ("France", "Burgundy", "Meursault")),
    ("Domaine Leflaive", ("leflaive", "르플레브"), ("France", "Burgundy", "Puligny-Montrachet")),
    ("Domaine Georges Roumier", ("georges roumier", "roumier", "루미에"), ("France", "Burgundy", "Chambolle-Musigny")),
    ("Domaine Dujac", ("domaine dujac", "dujac", "뒤작"), ("France", "Burgundy", "Morey-Saint-Denis")),
    ("Domaine Ponsot", ("ponsot", "퐁소"), ("France", "Burgundy", "Morey-Saint-Denis")),
    ("Domaine Méo-Camuzet", ("meo camuzet", "메오 카뮈제"), ("France", "Burgundy", "Vosne-Romanée")),
    ("Domaine Fourrier", ("domaine fourrier", "fourrier", "푸리에"), ("France", "Burgundy", "Gevrey-Chambertin")),
    ("Louis Jadot", ("louis jadot", "루이 자도"), ("France", "Burgundy", "Beaune / Savigny")),
    ("Joseph Drouhin", ("joseph drouhin", "maison joseph drouhin", "조셉 드루앵"), ("France", "Burgundy", "Beaune / Savigny")),
    ("Domaine Faiveley", ("faiveley", "페블레"), ("France", "Burgundy", "Nuits-Saint-Georges")),
    ("Domaine Thomas Jacquin", ("thomas jacquin",), ("France", "Savoie", None)),
    ("Domaine Léon", ("domaine leon", "도멘 레옹"), BURG),
    # ---- Rhône / South
    ("M. Chapoutier", ("m chapoutier", "chapoutier", "샤푸티에"), ("France", "Rhône", "Hermitage")),
    ("Jean-Louis Chave", ("jean louis chave", "chave jean louis", "장 루이 샤브"), ("France", "Rhône", "Hermitage")),
    ("E. Guigal", ("guigal", "기갈"), ("France", "Rhône", "Côte-Rôtie")),
    ("Château de Beaucastel", ("chateau de beaucastel", "beaucastel", "보카스텔"), ("France", "Rhône", "Châteauneuf-du-Pape")),
    ("Domaine de l'Anglore", ("domaine de l anglore", "anglore", "앙글로르"), ("France", "Rhône", "Gigondas / Vacqueyras")),
    ("Domaine des Tours", ("domaine des tours", "도멘 데 뚜르", "도멘 데 투르"), RHONE),
    ("Reynaud Family", ("reynaud family",), RHONE),
    ("Mas Bécha", ("mas becha", "마스 베차"), ("France", "Languedoc-Roussillon", None)),
    ("Mas Granier", ("mas granier", "마스 그라니에"), LANG),
    ("Mas del Périé", ("mas del perie", "마스 델 페리에"), ("France", "South West France", None)),
    ("Domaine Gauby", ("domaine gauby", "gauby", "도멘 고비"), LANG),
    ("Domaine Olivier Pithon", ("olivier pithon", "올리비에 피통"), LANG),
    ("L'Aigle à Deux Têtes", ("l aigle a deux tetes", "aigle a deux tetes", "레글르 아 두 떼뜨"), JURA),
    ("Tony Bornard", ("tony bornard", "토니 보흐나", "토니 보르나르"), JURA),
    ("Domaine de la Tournelle", ("domaine de la tournelle",), JURA),
    ("Maxime Manon", ("maxime manon", "막심 마농"), LANG),
    ("Domaine Saint-Lannes", ("saint lannes",), ("France", "South West France", None)),
    ("Domaine Novak", ("domaine novak", "도멘 노박"), ("France", "Languedoc-Roussillon", None)),
    ("Domaine des Ardoisières", ("domaine des ardoisieres", "ardoisieres", "아르두아지에르"), ("France", "Savoie", None)),
    ("Jeff Carrel", ("jeff carrel",), LANG),
    # ---- Loire / Others France
    ("Clos Rougeard", ("clos rougeard", "클로 루자르"), ("France", "Loire", "Saumur / Chinon")),
    ("Didier Dagueneau", ("didier dagueneau", "dagueneau", "다그노"), ("France", "Loire", "Sancerre / Pouilly-Fumé")),
    # ---- Italy
    ("Tua Rita", ("tua rita", "투아 리타"), ("Italy", "Tuscany", None)),
    ("San Giusto a Rentennano", ("san giusto a rentennano", "산 주스토 아 렌테나노"), ("Italy", "Tuscany", "Chianti Classico")),
    ("Castello dei Rampolla", ("castello dei rampolla", "카스텔로 데이 람폴라"), ("Italy", "Tuscany", "Chianti Classico")),
    ("Tenuta San Guido", ("tenuta san guido", "sassicaia", "사시카이아"), ("Italy", "Tuscany", None)),
    ("Antinori", ("marchesi antinori", "antinori", "안티노리"), ("Italy", "Tuscany", "Chianti Classico")),
    ("Biondi-Santi", ("biondi santi", "비온디 산티"), ("Italy", "Tuscany", "Brunello di Montalcino")),
    ("Pio Cesare", ("pio cesare", "피오 체사레"), ("Italy", "Piedmont", None)),
    ("Giacomo Conterno", ("giacomo conterno", "자코모 콘테르노"), ("Italy", "Piedmont", "Barolo")),
    ("Bruno Giacosa", ("bruno giacosa", "브루노 지아코사"), ("Italy", "Piedmont", "Barbaresco")),
    ("Gaja", ("gaja", "가야"), ("Italy", "Piedmont", "Barbaresco")),
    ("Bartolo Mascarello", ("bartolo mascarello", "바르톨로 마스카렐로"), ("Italy", "Piedmont", "Barolo")),
    ("Zenato", ("zenato", "제나토"), ("Italy", "Veneto", None)),
    ("Miani", ("miani",), ("Italy", "Friuli / Alto Adige", None)),
    ("Surrau", ("surrau",), ("Italy", "Sardinia", None)),
    # ---- USA
    ("Peter Michael", ("peter michael", "피터 마이클"), SONOMA),
    ("Aubert", ("aubert vineyards", "aubert wines", "aubert sugar shack", "오베르"), SONOMA),
    ("Kosta Browne", ("kosta browne", "코스타 브라운"), SONOMA),
    ("Occidental", ("occidental wines", "occidental pinot", "occidental station", "occidental swk"), SONOMA),
    ("Ferren", ("ferren wines", "ferren"), SONOMA),
    ("Morlet Family Vineyards", ("morlet family", "morlet", "몰렛"), SONOMA),
    ("Ultramarine", ("ultramarine",), SONOMA),
    ("Kongsgaard", ("kongsgaard", "콩스가드"), NAPA),
    ("Kenzo Estate", ("kenzo estate", "켄조 에스테이트"), NAPA),
    ("Schrader Cellars", ("schrader cellars", "schrader", "슈레이더"), NAPA),
    ("Stag's Leap Wine Cellars", ("stag s leap wine cellars", "stags leap wine cellars", "스택스 립"), NAPA),
    ("Freemark Abbey", ("freemark abbey",), NAPA),
    ("Grace Family", ("grace family",), NAPA),
    ("Realm Cellars", ("realm cellars", "realm"), NAPA),
    ("Shibumi Knoll", ("shibumi knoll",), SONOMA),
    ("Andremily", ("andremily",), CENTRAL_COAST),
    ("Paul Lato", ("paul lato",), CENTRAL_COAST),
    ("Fingers Crossed", ("fingers crossed",), CENTRAL_COAST),
    ("Sine Qua Non", ("sine qua non",), CENTRAL_COAST),
    ("Saxum", ("saxum",), CENTRAL_COAST),
    ("Ridge Vineyards", ("ridge vineyards", "ridge monte bello"), SANTA_CRUZ),
    ("Domaine Drouhin Oregon", ("domaine drouhin oregon", "domaine drouhin louise", "drouhin oregon"), WILLAMETTE),
    ("Cayuse Vineyards", ("cayuse",), WASH),
    ("Quilceda Creek", ("quilceda creek",), WASH),
    # ---- Spain / Portugal
    ("Comando G", ("comando g",), ("Spain", "Central Spain / Levante", None)),
    ("Envínate", ("envinate", "엔비나테"), ("Spain", "Canary Islands", None)),
    ("Bodegas Juan Gil", ("juan gil", "후안 길"), ("Spain", "Central Spain / Levante", None)),
    ("Vega Sicilia", ("vega sicilia", "베가 시실리아"), ("Spain", "Ribera del Duero", "Ribera del Duero Icons")),
    ("Casa Ermelinda Freitas", ("casa ermelinda freitas", "casa ermelinda", "ermelinda"), ("Portugal", "Lisboa / Setúbal", None)),
    # ---- Germany / Austria / Hungary / Greece
    ("Markus Molitor", ("markus molitor", "마르쿠스 몰리터"), ("Germany", "Mosel", None)),
    ("Egon Müller", ("egon muller", "에곤 뮐러"), ("Germany", "Mosel", None)),
    ("Joh. Jos. Prüm", ("joh jos prum", "jj prum"), ("Germany", "Mosel", None)),
    ("Weingut Keller", ("weingut keller", "kp keller"), ("Germany", "Rheinhessen", None)),
    ("Josef Dockner", ("josef dockner", "dockner"), ("Austria", "Kamptal / Kremstal", None)),
    ("Château Pajzos", ("chateau pajzos", "pajzos"), ("Hungary", "Tokaj", None)),
    ("Ktima Gerovassiliou", ("ktima gerovassiliou", "gerovassiliou", "크티마 게로바실라우"), ("Greece", None, None)),
    # ---- Southern hemisphere / Japan
    ("The Sadie Family", ("sadie family", "the sadie family"), ("South Africa", "Stellenbosch / Swartland", None)),
    ("Springfontein", ("springfontein", "스프링폰테인"), ("South Africa", "Stellenbosch / Swartland", None)),
    ("Bon Courage", ("bon courage",), ("South Africa", "Stellenbosch / Swartland", None)),
    ("Kusuda", ("kusuda", "쿠수다"), ("New Zealand", "Hawke's Bay / Martinborough", None)),
    ("Kumeu River", ("kumeu river",), ("New Zealand", "Auckland / Kumeu", None)),
    ("Yangarra", ("yangarra",), ("Australia", "South Australia", "McLaren Vale")),
    ("Caliterra", ("caliterra",), ("Chile", "Maipo / Colchagua", None)),
    ("Sutil", ("vina sutil", "sutil"), ("Chile", "Maipo / Colchagua", None)),
    ("Agri Coeur", ("agri coeur",), ("Japan", "Hokkaido", None)),
]


@dataclass(frozen=True)
class ProducerMatch:
    name: str
    geo: GeoMatch
    start: int


@lru_cache(maxsize=1)
def _compiled() -> tuple[tuple[str, GeoMatch, int, re.Pattern[str]], ...]:
    out = []
    for name, aliases, (c, r, s) in PRODUCERS:
        gm = GeoMatch(c, r, s)
        for alias in (name, *aliases):
            pat = _alias_pattern(alias)
            if pat:
                out.append((name, gm, len(normalize_geo_text(alias)), re.compile(pat)))
    return tuple(out)


def match_producer(title: str) -> ProducerMatch | None:
    """Find a known producer in the title (earliest, then longest alias wins)."""
    norm = normalize_geo_text(title)
    best: tuple[int, int, str, GeoMatch] | None = None
    for name, gm, alen, rx in _compiled():
        m = rx.search(norm)
        if not m:
            continue
        key = (m.start(), -alen)
        if best is None or key < (best[0], best[1]):
            best = (m.start(), -alen, name, gm)
    if best is None:
        return None
    return ProducerMatch(best[2], best[3], best[0])


# Words that end a producer name when reading a title from the left.
_STOP_WORDS = {
    # styles, colours, sizes
    "rouge", "blanc", "blanco", "bianco", "rosso", "rose", "rosado", "rosato", "tinto", "branco",
    "red", "white", "brut", "extra", "nature", "zero", "sec", "demi", "doux", "dulce", "semidulce",
    "cuvee", "cuvée", "reserve", "reserva", "riserva", "gran", "grand", "grande", "premier", "1er",
    "cru", "crus", "vieilles", "vignes", "old", "vines", "vintage", "millesime", "nv", "mv",
    "magnum", "cl", "ml", "igt", "doc", "docg", "aoc", "aop", "dop", "vdf", "vin", "vino", "vinho",
    "blend", "selection", "selektion", "estate", "single", "vineyard", "clos", "les", "le", "la",
    "lieu", "dit", "monopole", "organic", "bio", "frizzante", "amabile", "spumante", "sparkling",
    "auslese", "spatlese", "kabinett", "trocken", "gg", "rosé",
    # grapes
    "pinot", "noir", "chardonnay", "cabernet", "sauvignon", "merlot", "syrah", "shiraz", "grenache",
    "garnacha", "tempranillo", "riesling", "gamay", "nebbiolo", "sangiovese", "malbec", "zinfandel",
    "chenin", "viognier", "mourvedre", "monastrell", "carmenere", "pinotage", "bobal", "verdejo",
    "albarino", "gewurztraminer", "gruner", "zweigelt", "touriga", "moscato", "muscat", "semillon",
    "savagnin", "trousseau", "poulsard", "aligote", "petit", "verdot", "franc", "cinsault", "carignan",
    "vermentino", "barbera", "dolcetto", "corvina", "primitivo", "aglianico", "sagrantino",
    "lambrusco", "furmint", "assyrtiko", "meunier",
}
_KO_STOP_WORDS = {
    "루즈", "루주", "블랑", "로제", "브뤼", "브뤼트", "나뛰르", "나튀르", "엑스트라", "뀌베", "퀴베",
    "피노", "누아", "샤르도네", "까베르네", "카베르네", "소비뇽", "메를로", "시라", "쉬라즈", "그르나슈",
    "리슬링", "가메", "네비올로", "산지오베제", "슈냉", "말벡", "템프라니요", "그랑", "프리미에",
    "크뤼", "빈티지", "레", "르", "라", "샹베르탱", "틴토", "블랑코",
}
_HOUSE_PREFIXES = {
    "domaine", "dom", "chateau", "maison", "weingut", "bodegas", "bodega", "tenuta", "cantina",
    "castello", "fattoria", "azienda", "agricola", "quinta", "herdade", "mas", "clos", "champagne",
    "cave", "caves", "celler", "vina", "vinedos", "podere", "ktima", "estate",
    # generic first words of Spanish/Italian/Portuguese brands: group by the next word too
    "torre", "casa", "finca", "conde", "monte", "pago", "villa", "vinha", "cal", "mar",
    "el", "los", "las", "il", "lo", "the",
}
_KO_HOUSE_PREFIXES = {"도멘", "샤토", "메종", "마스", "클로", "끌로", "바이너리", "보데가", "테누타", "카스텔로"}
_PARTICLES = {"de", "du", "des", "la", "le", "l", "d", "di", "del", "della", "dei", "von", "et", "and", "&"}


_GIVEN_NAMES = {
    "pierre", "jean", "michel", "louis", "henri", "francois", "jacques", "paul", "marc", "alain",
    "bernard", "philippe", "claude", "pascal", "olivier", "vincent", "nicolas", "thomas", "antoine",
    "bruno", "rene", "albert", "jean marc", "georges", "joseph", "lucien", "emmanuel", "frederic",
    "브루노", "르네", "알베르", "조르주", "조셉", "에마뉘엘",
    "피에르", "장", "미쉘", "미셸", "루이", "앙리", "프랑수아", "자크", "폴", "마르크", "알랭", "필립",
    "올리비에", "뱅상", "니콜라", "토마",
}


def _norm_first(tok: str) -> str:
    return normalize_geo_text(tok)


def _is_house(tok: str) -> bool:
    n = _norm_first(tok)
    return n in _HOUSE_PREFIXES or n in _KO_HOUSE_PREFIXES


def _title_tokens(title: str) -> list[str]:
    # Keep original casing/accents for display. A quoted cuvée name ends the producer part.
    t = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", title)
    t = re.split(r"(?:^|\s)['\"“‘]", t, maxsplit=1)[0]
    t = re.sub(r"[,\"“”‘’`]", " ", t)
    t = re.sub(r"'(?!\w)|(?<!\w)'", " ", t)  # keep apostrophes inside names (d'Estournel)
    return [tok for tok in t.split() if tok]


def _starts_with_place(text: str) -> bool:
    from app.services.geography import _find_matches  # local: avoid import cycle

    norm = normalize_geo_text(text)
    return any(pos == 0 for _e, pos in _find_matches(norm))


def _is_stop(tok: str) -> bool:
    low = normalize_geo_text(tok)
    if not low:
        return True
    if re.fullmatch(r"\d+", low.replace(" ", "")):
        return True
    if low in _STOP_WORDS or low in _KO_STOP_WORDS:
        return True
    return False


def leading_name(title: str, max_tokens: int = 4) -> str | None:
    """Leading producer-like words of a title, stopping at a grape/style/vintage/place word."""
    tokens = _title_tokens(title)
    out: list[str] = []
    for tok in tokens:
        if len(out) >= max_tokens:
            break
        low = normalize_geo_text(tok)
        if out and low in _PARTICLES:
            out.append(tok)
            continue
        if _is_stop(tok):
            break
        # stop when the remaining text starts with a place name ("Pauillac 1986 ...",
        # "Chave Ermitage ...", "Nicolas Côtes du Jura ..."); a house name such as
        # "Château Margaux" is kept whole.
        rest = " ".join(tokens[len(out):])
        in_house_name = (not out and _is_house(tok)) or (len(out) == 1 and _is_house(out[0]))
        if not in_house_name and _starts_with_place(rest):
            break
        out.append(tok)
    while out and normalize_geo_text(out[-1]) in _PARTICLES:
        out.pop()
    name = " ".join(out).strip(" -–·,")
    return name or None


def house_name(title: str) -> str | None:
    """'Domaine X Y', 'Château X', 'Weingut X', '도멘 X' at the start of a title."""
    tokens = _title_tokens(title)
    if len(tokens) < 2:
        return None
    if not _is_house(tokens[0]):
        return None
    name = leading_name(title, max_tokens=5)
    if not name or len(_title_tokens(name)) < 2:
        return None
    return name


def _code_like(vendor: str) -> bool:
    """Store/importer codes such as "MG", "ZIPUP", "TWM"."""
    compact = re.sub(r"[^A-Za-z]", "", vendor)
    return bool(compact) and compact.isupper() and len(compact) <= 5 and " " not in vendor.strip()


def vendor_confirmed(
    vendor: str | None,
    title: str,
    store_code: str | None = None,
    trusted: bool | None = None,
) -> str | None:
    """Return the store vendor when it names the producer of this title.

    ``trusted`` stores (whose vendor field is the producer, see StoreConfig) are accepted
    even when the title does not repeat it (Korean titles, "Estate Cabernet Sauvignon").
    Other stores' vendors must be confirmed by the title.
    """
    if not vendor or not vendor.strip():
        return None
    v = re.sub(r"\s*\([^)]*\)", "", vendor).strip()  # "Julian Haart (율리앙 하트)"
    if not v:
        return None
    v_norm = normalize_geo_text(v)
    if store_code and store_code.lower() in v_norm.replace(" ", ""):
        return None
    if _code_like(v):
        return None
    if trusted is None and store_code:
        from app.config import STORES

        cfg = STORES.get(store_code)
        trusted = bool(cfg and cfg.vendor_is_producer)
    if trusted and len(v_norm.replace(" ", "")) >= 3:
        return v
    t_norm = normalize_geo_text(title)
    tokens = [t for t in v_norm.split() if len(t) >= 3 and t not in _HOUSE_PREFIXES and t not in _PARTICLES]
    if not tokens:
        return None
    hits = sum(1 for t in tokens if re.search(rf"(?<![a-z0-9가-힣]){re.escape(t)}(?![a-z0-9])", t_norm))
    if hits >= max(1, (len(tokens) + 1) // 2):
        return v
    return None


def same_producer_key(name: str | None) -> str | None:
    """Normalised key for grouping producer spellings ("Domaine X" == "X")."""
    if not name:
        return None
    toks = [t for t in normalize_geo_text(name).split() if t not in _HOUSE_PREFIXES and t not in _PARTICLES]
    return " ".join(toks) or None


def _lead_tokens(title: str) -> list[str]:
    tokens = _title_tokens(title)
    if not tokens:
        return []
    is_house = _is_house(tokens[0])
    lead = leading_name(title, max_tokens=5 if is_house else 4)
    return _title_tokens(lead) if lead else []


def _group_key(lead: list[str]) -> str | None:
    if not lead:
        return None
    # group on the first meaningful word(s): skip house words and particles, and take one
    # more word after a given name ("Domaine Pierre X" vs "Domaine Pierre Y")
    norms = [normalize_geo_text(t) for t in lead]
    i = 0
    while i < len(norms) and (_is_house(lead[i]) or norms[i] in _PARTICLES):
        i += 1
    if i >= len(norms):
        return None
    key = norms[: i + 1]
    if norms[i] in _GIVEN_NAMES and i + 1 < len(norms):
        key = norms[: i + 2]
    return " ".join(key)


def infer_producers(titles: dict[int, str]) -> dict[int, str]:
    """Infer producers from a whole catalogue of titles (wine_id -> title).

    Titles that share a leading name ("Peter Michael Mon Plaisir", "Peter Michael La
    Carrière") give their longest common prefix. A lone title gives its leading name
    only when it is short and starts like a producer.
    """
    leads = {wid: _lead_tokens(t) for wid, t in titles.items()}
    groups: dict[str, list[int]] = {}
    for wid, lead in leads.items():
        key = _group_key(lead)
        if key:
            groups.setdefault(key, []).append(wid)

    out: dict[int, str] = {}
    for key, wids in groups.items():
        distinct = {tuple(normalize_geo_text(t) for t in leads[w]) for w in wids}
        if len(distinct) >= 2:
            seqs = list(distinct)
            n = 0
            while all(len(s) > n for s in seqs) and len({s[n] for s in seqs}) == 1:
                n += 1
            if n == 0:
                continue
            base = leads[wids[0]][:n]
            while base and normalize_geo_text(base[-1]) in _PARTICLES:
                base = base[:-1]
            if not base or all(_is_house(t) or normalize_geo_text(t) in _PARTICLES for t in base):
                continue
            name = " ".join(base).strip(" -–·,")
            if _acceptable(name):
                for w in wids:
                    out[w] = name
        else:
            for w in wids:
                lead = leads[w]
                is_house = _is_house(lead[0])
                limit = 5 if is_house else 3
                if is_house and len(lead) < 2:
                    continue
                name = " ".join(lead).strip(" -–·,")
                if len(lead) <= limit and _acceptable(name):
                    out[w] = name
    return out


def _acceptable(name: str) -> bool:
    norm = normalize_geo_text(name)
    if len(norm.replace(" ", "")) < 4:
        return False
    toks = norm.split()
    if all(t in _HOUSE_PREFIXES or t in _KO_HOUSE_PREFIXES or t in _PARTICLES for t in toks):
        return False
    if toks[-1] in _GIVEN_NAMES:
        return False
    return True
