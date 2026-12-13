"""Canonical wine geography: country → region → sub-region taxonomy and matcher.

Every wine stores ONE consistent set of canonical English keys:

    wines.country    e.g. "France"
    wines.region     e.g. "Burgundy"
    wines.sub_region e.g. "Gevrey-Chambertin"

Korean display labels come from this table (``geo_labels``), so the UI filter is a
clean three-level tree. Store titles, Vivino, Dotori and Wine21 all describe places
in different languages and depths ("프랑스 > 보르도", "Pauillac", "보르도 > 포이약");
``match_text`` and ``canonicalize_external`` map every one of them into this
taxonomy instead of writing raw strings into the database.

Matching rules (to avoid the old substring false positives such as "론" matching any
Korean word, "aube" matching "Aubert" or "latour" matching "Louis Latour"):
- Latin aliases are matched on accent-stripped lowercase text with word boundaries.
- Korean aliases must start at a Hangul word boundary; spaces inside are optional.
- Producer names are only used when they are unambiguous (multi-word or unique).
- The most specific (deepest, then longest) match wins.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import html
import re
import unicodedata

# (key, korean_label, default_grape, aliases)
SubDef = tuple[str, str, str | None, tuple[str, ...]]
# (key, korean_label, aliases, sub_regions)
RegionDef = tuple[str, str, tuple[str, ...], list[SubDef]]
# (key, korean_label, aliases, regions)
CountryDef = tuple[str, str, tuple[str, ...], list[RegionDef]]

PN = "피노 누아 (Pinot Noir)"
CH = "샤르도네 (Chardonnay)"
CS_BLEND = "카베르네 소비뇽, 메를로"
MER_BLEND = "메를로, 카베르네 프랑"
SYR = "시라 (Syrah)"
NEB = "네비올로 (Nebbiolo)"
SAN = "산지오베제 (Sangiovese)"
RIES = "리슬링 (Riesling)"
TEMP = "템프라니요 (Tempranillo)"

TAXONOMY: list[CountryDef] = [
    ("France", "프랑스", ("france", "프랑스", "francia", "frankreich"), [
        ("Burgundy", "부르고뉴", ("burgundy", "bourgogne", "부르고뉴", "버건디", "cote de nuits", "cote de beaune", "꼬뜨 드 뉘", "코트 드 뉘", "꼬뜨 드 본", "코트 드 본", "hautes cotes de nuits", "hautes cotes de beaune", "cote de nuits villages", "cote de beaune villages", "coteaux bourguignons", "coteaux bourguignon", "bourgogne aligote", "bourgogne rouge", "bourgogne blanc", "saint bris", "irancy", "부르고뉴 루즈", "부르고뉴 블랑"), [
            ("Gevrey-Chambertin", "쥬브레 샹베르탱", PN, ("gevrey chambertin", "gevrey", "쥬브레 샹베르탱", "주브레 샹베르탱", "쥬브레", "chambertin", "샹베르탱", "clos de beze", "mazis chambertin", "charmes chambertin", "griotte chambertin", "latricieres chambertin", "ruchottes chambertin", "chapelle chambertin")),
            ("Vosne-Romanée", "본 로마네", PN, ("vosne romanee", "vosne", "본 로마네", "romanee conti", "로마네 콩티", "romanee saint vivant", "la tache", "라 타슈", "richebourg", "리슈부르", "echezeaux", "에셰조", "grands echezeaux", "la grande rue")),
            ("Chambolle-Musigny", "샹볼 뮈지니", PN, ("chambolle musigny", "chambolle", "샹볼 뮈지니", "샹볼", "musigny", "뮈지니", "bonnes mares", "본 마르")),
            ("Morey-Saint-Denis", "모레 생 드니", PN, ("morey saint denis", "morey st denis", "모레 생 드니", "clos de la roche", "클로 드 라 로슈", "끌로 드 라 로슈", "clos saint denis", "clos de tart", "clos des lambrays")),
            ("Nuits-Saint-Georges", "뉘 생 조르주", PN, ("nuits saint georges", "nuits st georges", "뉘 생 조르주", "clos des porrets", "les saint georges", "premeaux")),
            ("Vougeot", "부조", PN, ("clos de vougeot", "clos vougeot", "vougeot", "클로 부조", "끌로 부조", "클로 드 부조")),
            ("Marsannay / Fixin", "마르사네 · 픽상", PN, ("marsannay", "마르사네", "fixin", "픽상")),
            ("Meursault", "뫼르소", CH, ("meursault", "뫼르소", "므르소")),
            ("Puligny-Montrachet", "퓔리니 몽라쉐", CH, ("puligny montrachet", "puligny", "퓔리니 몽라쉐", "퓔리니")),
            ("Chassagne-Montrachet", "샤사뉴 몽라쉐", CH, ("chassagne montrachet", "chassagne", "샤사뉴 몽라쉐", "샤사뉴")),
            ("Montrachet Grand Cru", "몽라쉐 그랑크뤼", CH, ("batard montrachet", "chevalier montrachet", "bienvenues batard montrachet", "criots batard montrachet", "le montrachet", "montrachet grand cru", "몽라쉐 그랑크뤼", "바타르 몽라쉐", "슈발리에 몽라쉐")),
            ("Corton", "꼬르통", "피노 누아 / 샤르도네", ("pernand vergelesses", "페르낭 베르쥘레스", "ladoix", "corton charlemagne", "꼬르통 샤를마뉴", "코르통 샤를마뉴", "aloxe corton", "corton", "꼬르통", "코르통")),
            ("Pommard", "포마르", PN, ("pommard", "포마르")),
            ("Volnay", "볼네", PN, ("volnay", "볼네")),
            ("Beaune / Savigny", "본 · 사비니", "피노 누아 / 샤르도네", ("savigny les beaune", "사비니 레 본", "chorey les beaune", "beaune 1er cru", "beaune premier cru", "beaune greves", "beaune clos des mouches", "clos des mouches", "beaune bressandes")),
            ("Saint-Aubin / Santenay", "생토뱅 · 상트네", "샤르도네 / 피노 누아", ("saint aubin", "st aubin", "생토뱅", "생 토뱅", "santenay", "상트네", "auxey duresses", "monthelie", "saint romain")),
            ("Côte Chalonnaise", "꼬뜨 샬로네즈", "피노 누아 / 샤르도네", ("cote chalonnaise", "mercurey", "메르퀴레", "givry", "rully", "륄리", "montagny", "bouzeron")),
            ("Chablis", "샤블리", CH, ("chablis", "샤블리", "vincent dauvissat", "rene et vincent dauvissat", "raveneau", "라브노", "william fevre", "윌리엄 페브르")),
            ("Mâconnais", "마코네", CH, ("pouilly fuisse", "푸이 퓌세", "saint veran", "생 베랑", "macon", "마콩", "viré clessé", "vire clesse")),
        ]),
        ("Bordeaux", "보르도", ("bordeaux", "보르도", "bordeaux superieur", "entre deux mers"), [
            ("Pauillac", "포이약", CS_BLEND, ("pauillac", "포이약", "뽀이약", "chateau lafite", "lafite rothschild", "라피트 로칠드", "샤또 라피트", "샤토 라피트", "chateau latour", "샤또 라투르", "샤토 라투르", "les forts de latour", "mouton rothschild", "무통 로칠드", "샤또 무통", "샤토 무통", "lynch bages", "린치 바쥬", "pichon", "피숑", "pontet canet", "퐁테 카네", "duhart milon", "grand puy lacoste", "carruades")),
            ("Margaux", "마고", CS_BLEND, ("margaux", "마고", "chateau palmer", "샤또 팔머", "샤토 팔머", "giscours", "지스쿠르", "rauzan segla", "brane cantenac", "pavillon rouge")),
            ("Saint-Julien", "생 줄리앙", CS_BLEND, ("saint julien", "st julien", "생 줄리앙", "생줄리앙", "leoville", "레오빌", "ducru beaucaillou", "뒤크뤼", "beychevelle", "베이슈벨", "chateau talbot", "샤또 탈보", "샤토 탈보", "gruaud larose", "branaire ducru", "langoa barton")),
            ("Saint-Estèphe", "생 테스테프", CS_BLEND, ("saint estephe", "st estephe", "생 테스테프", "생테스테프", "cos d estournel", "꼬스 데스뚜르넬", "코스 데스투르넬", "calon segur", "칼롱 세귀르", "chateau montrose", "샤또 몽로즈", "샤토 몽로즈", "phelan segur")),
            ("Médoc / Haut-Médoc", "메독 · 오 메독", CS_BLEND, ("haut medoc", "오 메독", "medoc", "메독", "listrac", "moulis", "sociando mallet")),
            ("Pessac-Léognan / Graves", "페삭 레오냥 · 그라브", CS_BLEND, ("pessac leognan", "pessac", "페삭 레오냥", "페삭", "graves", "그라브", "haut brion", "오 브리옹", "mission haut brion", "smith haut lafitte", "스미스 오 라피트", "pape clement", "domaine de chevalier")),
            ("Pomerol", "포므롤", MER_BLEND, ("pomerol", "포므롤", "petrus", "페트뤼스", "페트루스", "l evangile", "레방질", "la conseillante", "vieux chateau certan", "lafleur", "eglise clinet", "chateau clinet", "le pin")),
            ("Saint-Émilion", "생테밀리옹", MER_BLEND, ("saint emilion", "st emilion", "생테밀리옹", "생 테밀리옹", "cheval blanc", "슈발 블랑", "chateau ausone", "샤또 오존", "샤토 오존", "angelus", "앙젤뤼스", "chateau pavie", "샤또 파비", "샤토 파비", "chateau canon", "figeac", "피작", "troplong mondot", "valandraud", "fleur cardinale", "croix de labrie", "tertre roteboeuf", "la mondotte", "beausejour")),
            ("Sauternes / Barsac", "소테른 · 바르삭", "세미용, 소비뇽 블랑", ("sauternes", "소테른", "barsac", "바르삭", "yquem", "디켐", "rieussec", "suduiraut", "climens", "coutet")),
            ("Bordeaux Right Bank Satellites", "보르도 우안 기타", MER_BLEND, ("fronsac", "lalande de pomerol", "cotes de bourg", "blaye", "castillon")),
        ]),
        ("Champagne", "샹파뉴", ("champagne", "샴페인", "샹파뉴", "coteaux champenois", "꼬또 샹프누아"), [
            ("Côte des Blancs", "꼬뜨 데 블랑", CH, ("cote des blancs", "꼬뜨 데 블랑", "chouilly", "vertus", "agrapart", "아그라파르", "guillaume selosse", "louison riviere", "avize", "아비즈", "le mesnil", "mesnil sur oger", "메닐", "cramant", "크라망", "oger", "champagne salon", "salon le mesnil", "jacques selosse", "셀로스", "pierre peters", "피에르 피터스", "larmandier")),
            ("Montagne de Reims", "몽타뉴 드 랭스", "피노 누아, 샤르도네", ("montagne de reims", "ambonnay", "앙보네", "bouzy", "verzenay", "egly ouriet", "에글리 우리에", "krug", "크룩", "bollinger", "볼랭저", "dom perignon", "돔 페리뇽", "돔페리뇽", "louis roederer", "루이 로드레", "cristal")),
            ("Vallée de la Marne", "발레 드 라 마른", "피노 뫼니에, 피노 누아", ("vallee de la marne", "tarlant", "타를랑", "jerome prevost", "제롬 프레보", "benoit lahaye", "ay grand cru", "dizy", "hautvillers")),
            ("Côte des Bar", "꼬뜨 데 바", PN, ("cote des bar", "aube champagne", "ruppert leroy", "cedric bouchard", "세드릭 부샤르", "marie courtin", "vouette et sorbee")),
        ]),
        ("Rhône", "론", ("rhone", "rhone valley", "cotes du rhone", "꼬뜨 뒤 론", "코트 뒤 론", "론 밸리", "론밸리", "vaucluse", "보클뤼즈", "ventoux", "luberon", "costieres de nimes", "grignan les adhemar", "vinsobres", "domaine de l anglore", "anglore"), [
            ("Côte-Rôtie", "꼬뜨 로띠", SYR, ("cote rotie", "꼬뜨 로띠", "꼬뜨 로티", "코트 로티", "jamet", "자메", "la mouline", "la landonne", "la turque")),
            ("Hermitage", "에르미타주", SYR, ("ermitage", "chapoutier le meal", "hermitage", "에르미타주", "crozes hermitage", "크로즈 에르미타주", "jean louis chave", "장 루이 샤브")),
            ("Cornas / Saint-Joseph", "코르나스 · 생 조제프", SYR, ("cornas", "코르나스", "saint joseph", "st joseph", "생 조제프", "생 조셉", "alain voge", "auguste clape")),
            ("Condrieu", "콩드리유", "비오니에 (Viognier)", ("condrieu", "콩드리유", "chateau grillet")),
            ("Châteauneuf-du-Pape", "샤또뇌프 뒤 파프", "그르나슈, 시라, 무르베드르", ("chateauneuf du pape", "chateauneuf", "샤토뇌프 뒤 파프", "샤또뇌프 뒤 파프", "샤토뇌프", "샤또뇌프", "샤또네프", "beaucastel", "보카스텔", "chateau rayas", "샤또 라야스", "샤토 라야스")),
            ("Gigondas / Vacqueyras", "지공다스 · 바케이라스", "그르나슈", ("gigondas", "지공다스", "vacqueyras", "바케이라스", "rasteau", "cairanne", "tavel", "타벨", "lirac", "리락")),
        ]),
        ("Loire", "루아르", ("loire", "루아르", "val de loire", "touraine", "투렌", "cheverny", "jasnieres", "coteaux du loir", "saint nicolas de bourgueil"), [
            ("Sancerre / Pouilly-Fumé", "상세르 · 푸이 퓌메", "소비뇽 블랑 (Sauvignon Blanc)", ("sancerre", "상세르", "pouilly fume", "푸이 퓌메", "dagueneau", "다그노")),
            ("Vouvray / Montlouis", "부브레 · 몽루이", "슈냉 블랑 (Chenin Blanc)", ("vouvray", "부브레", "montlouis", "몽루이")),
            ("Saumur / Chinon", "소뮈르 · 시농", "카베르네 프랑 (Cabernet Franc)", ("saumur", "소뮈르", "chinon", "시농", "bourgueil", "clos rougeard", "클로 루자르")),
            ("Savennières / Anjou", "사브니에르 · 앙주", "슈냉 블랑 (Chenin Blanc)", ("savennieres", "사브니에르", "anjou", "앙주", "coulee de serrant")),
            ("Muscadet", "뮈스카데", "믈롱 드 부르고뉴", ("muscadet", "뮈스카데")),
        ]),
        ("Alsace", "알자스", ("alsace", "알자스"), [
            ("Alsace Grand Cru", "알자스 그랑크뤼", "리슬링, 게뷔르츠트라미너", ("alsace grand cru", "trimbach", "트림바크", "zind humbrecht", "진트 훔브레히트", "clos sainte hune", "weinbach", "marcel deiss")),
        ]),
        ("Jura", "쥐라", ("jura", "쥐라", "vin jaune", "뱅 존", "savagnin", "사바냥", "l octavin", "domaine de la tournelle", "domaine des miroirs"), [
            ("Arbois / Côtes du Jura", "아르부아 · 꼬뜨 뒤 쥐라", "샤르도네, 사바냥, 풀사르", ("arbois", "아르부아", "chateau chalon", "샤토 샬롱", "샤또 샬롱", "cotes du jura", "ganevat", "가느바", "domaine labet", "pierre overnoy", "overnoy", "les dolomies", "돌로미")),
        ]),
        ("Beaujolais", "보졸레", ("beaujolais", "보졸레"), [
            ("Beaujolais Crus", "보졸레 크뤼", "가메 (Gamay)", ("morgon", "모르공", "fleurie", "플뢰리", "moulin a vent", "물랭 아 방", "brouilly", "chenas", "julienas", "saint amour", "regnie", "chiroubles")),
        ]),
        ("Languedoc-Roussillon", "랑그독 루씨용", ("languedoc", "랑그독", "roussillon", "루씨용", "pays d oc", "pays doc", "vin de pays d oc", "igp oc", "cotes catalanes", "꼬뜨 카탈란", "maury", "limoux", "saint chinian", "herault", "gard"), [
            ("Languedoc Crus", "랑그독 크뤼", "그르나슈, 시라", ("pic saint loup", "faugeres", "minervois", "corbieres", "terrasses du larzac", "mas de daumas gassac", "grange des peres", "collioure", "banyuls")),
        ]),
        ("Provence", "프로방스", ("provence", "프로방스", "cotes de provence"), [
            ("Bandol", "방돌", "무르베드르", ("bandol", "방돌", "domaine tempier")),
        ]),
        ("South West France", "프랑스 남서부", ("sud ouest", "south west france", "cahors", "까오르", "madiran", "jurancon", "bergerac", "cotes de gascogne", "gascogne", "가스코뉴", "gaillac", "marcillac", "irouleguy", "saint mont"), []),
        ("Savoie", "사부아", ("savoie", "사부아", "vin de savoie", "bugey", "mondeuse", "jacquere"), []),
        ("Corsica", "코르시카", ("corse", "corsica", "코르시카", "patrimonio", "ajaccio"), []),
    ]),
    ("Italy", "이탈리아", ("italy", "italia", "이탈리아"), [
        ("Piedmont", "피에몬테", ("piedmont", "piemonte", "피에몬테", "삐에몬테", "barbera d alba", "barbera d asti", "dolcetto d alba", "langhe", "랑게", "roero", "gavi", "가비", "nebbiolo d alba", "바르베라 달바", "바르베라 알바", "pio cesare", "피오 체사레"), [
            ("Barolo", "바롤로", NEB, ("barolo", "바롤로", "monfortino", "몬포르티노", "cannubi", "bussia", "serralunga d alba", "la morra", "castiglione falletto", "monforte d alba")),
            ("Barbaresco", "바르바레스코", NEB, ("barbaresco", "바르바레스코", "asili", "rabaja", "produttori del barbaresco")),
            ("Langhe / Alba", "랑게 · 알바", "네비올로 / 바르베라", ("langhe", "랑게", "barbera d alba", "바르베라 달바", "nebbiolo d alba", "dolcetto d alba", "roero")),
            ("Barbera d'Asti / Monferrato", "바르베라 다스티 · 몬페라토", "바르베라", ("barbera d asti", "바르베라 다스티", "monferrato", "nizza", "moscato d asti", "모스카토 다스티", "asti")),
        ]),
        ("Tuscany", "토스카나", ("tuscany", "toscana", "토스카나", "또스까나", "bolgheri", "볼게리", "maremma", "tua rita", "투아 리타", "redigaffi", "san giusto a rentennano", "percarlo", "castello dei rampolla", "rampolla", "montalcino"), [
            ("Brunello di Montalcino", "브루넬로 디 몬탈치노", SAN, ("brunello di montalcino", "brunello", "브루넬로", "montalcino", "몬탈치노", "rosso di montalcino", "로쏘 디 몬탈치노", "biondi santi", "비온디 산티", "soldera", "솔데라", "caparzo")),
            ("Bolgheri", "볼게리", "카베르네 소비뇽, 메를로, 카베르네 프랑", ("bolgheri", "볼게리", "sassicaia", "사시카이아", "ornellaia", "오르넬라이아", "masseto", "마세토", "guado al tasso", "구아도 알 타소", "grattamacco", "le macchiole")),
            ("Chianti Classico", "키안티 클라시코", SAN, ("chianti classico", "키안티 클라시코", "chianti", "키안티", "tignanello", "티냐넬로", "solaia", "솔라이아", "cepparello", "체파렐로", "flaccianello", "pergole torte", "fontodi")),
            ("Vino Nobile di Montepulciano", "비노 노빌레 디 몬테풀치아노", SAN, ("vino nobile", "비노 노빌레", "montepulciano di toscana")),
        ]),
        ("Veneto", "베네토", ("veneto", "베네토", "veronese", "베로네제", "verona", "bardolino", "바르돌리노", "chiaretto", "키아레토", "garda", "가르다", "lugana", "루가나", "zenato", "제나토"), [
            ("Valpolicella / Amarone", "발폴리첼라 · 아마로네", "코르비나", ("amarone", "아마로네", "valpolicella", "발폴리첼라", "ripasso", "리파소", "quintarelli", "dal forno")),
            ("Soave", "소아베", "가르가네가", ("soave", "소아베")),
            ("Prosecco", "프로세코", "글레라", ("prosecco", "프로세코", "valdobbiadene")),
        ]),
        ("Sicily", "시칠리아", ("sicily", "sicilia", "시칠리아"), [
            ("Etna", "에트나", "네렐로 마스칼레제", ("etna", "에트나")),
        ]),
        ("Friuli / Alto Adige", "프리울리 · 알토 아디제", ("friuli", "프리울리", "alto adige", "알토 아디제", "sudtirol", "trentino", "트렌티노", "colli orientali", "collio", "miani", "gravner", "radikon"), []),
        ("Central Italy", "중부 이탈리아", ("umbria", "움브리아", "montefalco", "몬테팔코", "sagrantino", "사그란티노", "orvieto", "marche", "마르케", "verdicchio", "lazio", "abruzzo", "아브루초", "montepulciano d abruzzo"), []),
        ("Emilia-Romagna", "에밀리아 로마냐", ("emilia romagna", "emilia", "에밀리아", "lambrusco", "람브루스코", "romagna"), []),
        ("Sardinia", "사르데냐", ("sardegna", "sardinia", "사르데냐", "gallura", "갈루라", "cannonau", "카노나우"), []),
        ("Lombardy", "롬바르디아", ("lombardy", "lombardia", "롬바르디아"), [
            ("Franciacorta", "프란치아코르타", "샤르도네, 피노 누아", ("franciacorta", "프란치아코르타")),
        ]),
        ("Southern Italy", "남부 이탈리아", ("campania", "캄파니아", "puglia", "풀리아", "basilicata", "taurasi", "aglianico", "primitivo", "salento", "calabria", "irpinia", "fiano di avellino", "greco di tufo"), []),
    ]),
    ("USA", "미국", ("usa", "united states", "u s a", "미국", "america"), [
        ("California", "캘리포니아", ("california", "캘리포니아"), [
            ("Napa Valley", "나파 밸리", "카베르네 소비뇽 (Cabernet Sauvignon)", ("napa valley", "napa", "나파 밸리", "나파밸리", "나파", "oakville", "오크빌", "rutherford", "러더포드", "stags leap", "howell mountain", "spring mountain", "opus one", "오퍼스 원", "harlan estate", "할란", "spottswoode", "스파츠우드", "chateau montelena", "dominus", "도미너스", "insignia", "인시그니아", "caymus", "케이머스", "shafer", "셰이퍼", "silver oak", "실버 오크", "screaming eagle", "scarecrow", "bond estates")),
            ("Sonoma", "소노마", "피노 누아 / 샤르도네", ("sonoma coast", "sonoma", "소노마", "russian river", "러시안 리버", "aubert wines", "kistler", "키슬러", "marcassin", "paul hobbs", "폴 홉스", "littorai", "williams selyem")),
            ("Santa Cruz Mountains", "산타 크루즈 마운틴", "카베르네 소비뇽", ("santa cruz mountains", "santa cruz", "ridge vineyards", "ridge monte bello", "monte bello", "몬테 벨로", "rhys vineyards")),
            ("Central Coast", "센트럴 코스트", "시라 / 피노 누아", ("paso robles", "파소 로블스", "saxum", "sine qua non", "santa barbara", "santa rita hills", "sta rita hills", "santa lucia highlands")),
        ]),
        ("Oregon", "오리건", ("oregon", "오레곤", "오리건"), [
            ("Willamette Valley", "윌래밋 밸리", PN, ("willamette", "윌라멧", "윌래밋", "dundee hills", "eola amity", "chehalem")),
        ]),
        ("Washington", "워싱턴", ("washington state", "columbia valley", "walla walla", "워싱턴 주"), []),
    ]),
    ("Spain", "스페인", ("spain", "espana", "스페인"), [
        ("Rioja", "리오하", ("rioja", "리오하"), [
            ("Rioja Alta / Alavesa", "리오하 알타 · 알라베사", TEMP, ("rioja alta", "rioja alavesa", "lopez de heredia", "tondonia", "muga", "marques de murrieta", "la rioja alta", "cvne", "remirez de ganuza", "artadi")),
        ]),
        ("Ribera del Duero", "리베라 델 두에로", ("ribera del duero", "리베라 델 두에로"), [
            ("Ribera del Duero Icons", "리베라 델 두에로 아이콘", TEMP, ("vega sicilia", "베가 시실리아", "alion", "알리온", "pingus", "핑구스", "aalto", "pesquera")),
        ]),
        ("Priorat", "프리오랏", ("priorat", "프리오랏", "montsant", "몬산트"), []),
        ("Toro / Rueda", "토로 · 루에다", ("toro do", "do toro", "numanthia", "teso la monja", "rueda do", "do rueda", "루에다"), []),
        ("Galicia", "갈리시아", ("rias baixas", "리아스 바이샤스", "albarino", "알바리뇨", "galicia", "ribeira sacra", "bierzo"), []),
        ("Jerez", "헤레스", ("jerez", "sherry", "셰리", "manzanilla"), []),
        ("Cava / Catalonia", "카바 · 카탈루냐", ("cava", "카바", "penedes", "catalunya", "corpinnat", "conca de barbera", "terra alta"), []),
        ("Central Spain / Levante", "중부 · 레반테", ("castilla", "카스티야", "la mancha", "라 만차", "vino de la tierra de castilla", "cebreros", "gredos", "sierra de gredos", "comando g", "vinos de madrid", "jumilla", "후미야", "yecla", "alicante", "알리칸테", "valencia", "발렌시아", "utiel requena", "manchuela", "juan gil", "후안 길", "bodegas juan gil", "torre oria"), []),
        ("Canary Islands", "카나리아 제도", ("canarias", "canary islands", "islas canarias", "tenerife", "테네리페", "lanzarote", "envinate", "엔비나테"), []),
    ]),
    ("Germany", "독일", ("germany", "deutschland", "독일"), [
        ("Mosel", "모젤", ("mosel", "모젤", "saar", "ruwer", "zeltinger", "zeltingen", "wehlener", "graacher", "bernkasteler", "piesporter", "urziger", "erdener", "brauneberger", "markus molitor", "마르쿠스 몰리터", "egon muller", "에곤 뮐러", "joh jos prum", "jj prum", "jos prum"), [
            ("Mosel Icons", "모젤 명산지", RIES, ("egon muller", "에곤 뮐러", "jj prum", "j j prum", "joh jos prum", "scharzhofberger", "bernkastel", "wehlener sonnenuhr", "graacher", "piesporter", "brauneberger")),
        ]),
        ("Rheingau", "라인가우", ("rheingau", "라인가우"), []),
        ("Rheinhessen", "라인헤센", ("rheinhessen", "라인헤센", "weingut keller", "kp keller", "dalsheim", "dalsheimer", "westhofen", "westhofener", "nierstein", "niersteiner"), []),
        ("Pfalz", "팔츠", ("pfalz", "팔츠"), []),
        ("Nahe", "나헤", ("nahe", "나헤", "donnhoff"), []),
        ("Baden / Franken", "바덴 · 프랑켄", ("baden", "바덴", "franken", "프랑켄"), []),
    ]),
    ("Austria", "오스트리아", ("austria", "osterreich", "오스트리아"), [
        ("Wachau", "바하우", ("wachau", "바하우"), []),
        ("Kamptal / Kremstal", "캄프탈 · 크렘스탈", ("kamptal", "kremstal", "캄프탈", "traisental", "josef dockner", "dockner"), []),
        ("Wien / Weinviertel", "빈 · 바인피어텔", ("wien", "vienna", "gemischter satz", "weinviertel"), []),
        ("Burgenland", "부르겐란트", ("burgenland", "부르겐란트"), []),
        ("Steiermark", "슈타이어마르크", ("steiermark", "styria", "tscheppe"), []),
    ]),
    ("Portugal", "포르투갈", ("portugal", "포르투갈"), [
        ("Douro / Porto", "도우루 · 포르투", ("douro", "도우루", "porto", "port wine", "포트 와인", "vintage port", "tawny"), []),
        ("Alentejo", "알렌테주", ("alentejo", "알렌테주"), []),
        ("Vinho Verde", "비뉴 베르드", ("vinho verde", "비뉴 베르드", "minho"), []),
        ("Lisboa / Setúbal", "리스보아 · 세투발", ("setubal", "세투발", "peninsula de setubal", "palmela", "lisboa", "tejo", "casa ermelinda freitas", "casa ermelinda", "ermelinda"), []),
        ("Dão / Bairrada", "다웅 · 바이라다", ("dao", "bairrada", "바이라다"), []),
        ("Madeira", "마데이라", ("madeira", "마데이라"), []),
    ]),
    ("Australia", "호주", ("australia", "호주"), [
        ("South Australia", "사우스 오스트레일리아", ("south australia",), [
            ("Barossa Valley", "바로사 밸리", "쉬라즈 (Shiraz)", ("barossa", "바로사", "torbreck", "토브렉", "penfolds grange", "펜폴즈 그랜지", "henschke", "헨쉬케")),
            ("McLaren Vale", "맥라렌 베일", "쉬라즈 (Shiraz)", ("mclaren vale", "맥라렌 베일", "d arenberg", "clarendon hills")),
            ("Coonawarra", "쿠나와라", "카베르네 소비뇽", ("coonawarra", "쿠나와라")),
            ("Adelaide Hills / Clare / Eden", "애들레이드 힐스 · 클레어 · 이든", "리슬링 / 샤르도네", ("adelaide hills", "clare valley", "eden valley")),
        ]),
        ("Victoria", "빅토리아", ("victoria australia", "yarra valley", "야라 밸리", "mornington", "heathcote", "geelong"), []),
        ("Western Australia", "웨스턴 오스트레일리아", ("margaret river", "마가렛 리버", "western australia"), []),
        ("New South Wales", "뉴사우스웨일스", ("hunter valley", "헌터 밸리", "new south wales", "mudgee", "orange nsw", "canberra"), []),
        ("Tasmania", "태즈메이니아", ("tasmania", "태즈메이니아"), []),
    ]),
    ("New Zealand", "뉴질랜드", ("new zealand", "뉴질랜드"), [
        ("Marlborough", "말보로", ("marlborough", "말보로", "cloudy bay", "클라우디 베이"), []),
        ("Central Otago", "센트럴 오타고", ("central otago", "센트럴 오타고"), []),
        ("Hawke's Bay / Martinborough", "혹스 베이 · 마틴버러", ("hawke s bay", "hawkes bay", "martinborough", "kusuda", "쿠수다", "ata rangi", "wairarapa", "gisborne"), []),
        ("Auckland / Kumeu", "오클랜드 · 쿠메우", ("kumeu", "kumeu river", "쿠메우", "auckland", "waiheke"), []),
    ]),
    ("Chile", "칠레", ("chile", "칠레"), [
        ("Maipo / Colchagua", "마이포 · 콜차과", ("maipo", "마이포", "colchagua", "콜차과", "cachapoal", "almaviva", "알마비바", "sena", "don melchor", "돈 멜초"), []),
        ("Casablanca / Aconcagua", "카사블랑카 · 아콩카과", ("casablanca valley", "aconcagua", "아콩카과", "san antonio valley"), []),
    ]),
    ("Argentina", "아르헨티나", ("argentina", "아르헨티나"), [
        ("Mendoza", "멘도사", ("mendoza", "멘도사", "uco valley", "lujan de cuyo", "catena zapata"), []),
        ("Salta", "살타", ("salta", "cafayate"), []),
    ]),
    ("South Africa", "남아프리카공화국", ("south africa", "남아프리카", "남아공"), [
        ("Stellenbosch / Swartland", "스텔렌보스 · 스와틀랜드", ("stellenbosch", "스텔렌보스", "swartland", "스와틀랜드", "franschhoek", "constantia", "paarl", "sadie family", "the sadie family", "columella", "palladius", "springfontein", "스프링폰테인", "hemel en aarde", "walker bay", "robertson", "bon courage", "western cape", "oude kaap", "racines"), []),
    ]),
    ("Hungary", "헝가리", ("hungary", "헝가리"), [
        ("Tokaj", "토카이", ("tokaj", "tokaji", "토카이", "aszu", "esszencia", "eszencia", "pajzos", "oremus", "disznoko", "royal tokaji"), []),
    ]),
    ("Japan", "일본", ("japan", "일본"), [
        ("Hokkaido", "홋카이도", ("hokkaido", "홋카이도", "yoichi", "요이치", "otaru", "오타루", "domaine takahiko", "도멘 타카히코", "nikki hills", "니키 힐즈", "agri coeur", "아그리 쾨르", "sorachi", "소라치"), []),
        ("Yamanashi", "야마나시", ("yamanashi", "야마나시", "koshu", "코슈", "고슈", "katsunuma", "rubaiyat", "grace wine", "그레이스 와인"), []),
        ("Nagano", "나가노", ("nagano", "나가노", "shiojiri", "kikyogahara"), []),
        ("Kyoto / Tamba", "교토 · 탄바", ("tamba wine", "kyoto wine", "단바 와인"), []),
    ]),
    ("Greece", "그리스", ("greece", "그리스", "santorini", "산토리니", "gerovassiliou", "게로바실라우", "ktima", "크티마", "naoussa", "nemea", "assyrtiko", "아시르티코", "xinomavro"), []),
    ("Lebanon", "레바논", ("lebanon", "레바논", "chateau musar", "샤또 뮈자르"), []),
    ("Israel", "이스라엘", ("israel", "이스라엘", "golan heights"), []),
    ("Canada", "캐나다", ("canada", "캐나다", "niagara", "okanagan"), []),
    ("Switzerland", "스위스", ("switzerland", "스위스", "valais"), []),
    ("Slovenia", "슬로베니아", ("slovenia", "슬로베니아", "brda"), []),
    ("Georgia", "조지아", ("georgia wine", "kakheti", "qvevri"), []),
]

# Korean country names Dotori / Wine21 use that are not already aliases
_EXTRA_COUNTRY_ALIASES: dict[str, tuple[str, ...]] = {
    "USA": ("미합중국",),
    "South Africa": ("남아프리카 공화국",),
}

LEVEL_COUNTRY = 1
LEVEL_REGION = 2
LEVEL_SUB = 3


@dataclass(frozen=True)
class GeoMatch:
    country: str | None = None
    region: str | None = None
    sub_region: str | None = None
    default_grape: str | None = None

    @property
    def depth(self) -> int:
        if self.sub_region:
            return 3
        if self.region:
            return 2
        if self.country:
            return 1
        return 0


def _strip_accents(text: str) -> str:
    """Remove Latin accents but keep Hangul syllables intact (NFKD splits them into jamo)."""
    nfkd = unicodedata.normalize("NFKD", text or "")
    stripped = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return unicodedata.normalize("NFC", stripped)


# Spelling variants folded onto one form for BOTH aliases and titles, so that
# "Côtes de Nuits", "Nuit St Georges" or "Marsanny" hit the same entries.
_TOKEN_CANON = {
    "cotes": "cote",
    "st": "saint",
    "ste": "sainte",
    "nuit": "nuits",
    "marsanny": "marsannay",
    "chateaux": "chateau",
    "꼬뜨": "코트",
    "샤또": "샤토",
}


def normalize_geo_text(text: str) -> str:
    """Lowercase, strip accents and turn punctuation into spaces (Hangul is kept)."""
    s = _strip_accents(html.unescape(text or "")).lower()
    s = re.sub(r"[^a-z0-9가-힣]+", " ", s)
    return " ".join(_TOKEN_CANON.get(t, t) for t in s.split())


def _alias_pattern(alias: str) -> str | None:
    norm = normalize_geo_text(alias)
    if not norm:
        return None
    tokens = norm.split()
    if re.search(r"[가-힣]", norm):
        if len(norm.replace(" ", "")) < 2:
            return None
        body = r"\s*".join(re.escape(t) for t in tokens)
        return rf"(?<![가-힣]){body}"
    if len(norm) < 3:
        return None
    body = r"\s+".join(re.escape(t) for t in tokens)
    return rf"(?<![a-z0-9]){body}(?![a-z0-9])"


@dataclass(frozen=True)
class _Entry:
    level: int
    match: GeoMatch
    alias_len: int
    regex: re.Pattern[str]


@lru_cache(maxsize=1)
def _entries() -> tuple[_Entry, ...]:
    out: list[_Entry] = []

    def _add(level: int, gm: GeoMatch, aliases: tuple[str, ...]) -> None:
        for alias in aliases:
            pat = _alias_pattern(alias)
            if pat:
                out.append(_Entry(level, gm, len(normalize_geo_text(alias)), re.compile(pat)))

    for c_key, c_label, c_aliases, regions in TAXONOMY:
        _add(LEVEL_COUNTRY, GeoMatch(c_key), (c_key, c_label, *c_aliases, *_EXTRA_COUNTRY_ALIASES.get(c_key, ())))
        for r_key, r_label, r_aliases, subs in regions:
            _add(LEVEL_REGION, GeoMatch(c_key, r_key), (r_key, r_label, *r_aliases))
            for s_key, s_label, grape, s_aliases in subs:
                _add(LEVEL_SUB, GeoMatch(c_key, r_key, s_key, grape), (s_key, s_label, *s_aliases))
    return tuple(out)


@lru_cache(maxsize=1)
def _label_index() -> dict[tuple[str, ...], str]:
    idx: dict[tuple[str, ...], str] = {}
    for c_key, c_label, _ca, regions in TAXONOMY:
        idx[(c_key,)] = c_label
        for r_key, r_label, _ra, subs in regions:
            idx[(c_key, r_key)] = r_label
            for s_key, s_label, _g, _sa in subs:
                idx[(c_key, r_key, s_key)] = s_label
    return idx


def _find_matches(norm_text: str) -> list[tuple[_Entry, int]]:
    found: list[tuple[_Entry, int]] = []
    for e in _entries():
        m = e.regex.search(norm_text)
        if m:
            found.append((e, m.start()))
    return found


def _best(found: list[tuple[_Entry, int]], within: GeoMatch | None = None) -> GeoMatch:
    if within and within.depth:
        found = [
            (e, p)
            for e, p in found
            if e.match.country == within.country
            and (not within.region or e.match.region == within.region)
        ]
    if not found:
        return GeoMatch()
    # deepest level first, then longest alias, then earliest position
    entry, _pos = max(found, key=lambda ep: (ep[0].level, ep[0].alias_len, -ep[1]))
    return entry.match


def match_text(title: str, body: str | None = None) -> GeoMatch:
    """Resolve canonical geography from a store title (primary) and description (fallback).

    The description is only used to fill in a missing level that is consistent with what
    the title already says, or when the title names no place at all.
    """
    title_hit = _best(_find_matches(normalize_geo_text(title)))
    if not body:
        return title_hit
    if title_hit.depth == 3:
        return title_hit
    body_norm = normalize_geo_text(body[:600])
    if not body_norm:
        return title_hit
    body_hit = _best(_find_matches(body_norm), within=title_hit if title_hit.depth else None)
    return merge_geo(title_hit, body_hit)


def canonicalize_external(*parts: str | None) -> GeoMatch:
    """Map place strings from Vivino / Dotori / Wine21 (any language, any depth) to the taxonomy."""
    text = " ".join(p for p in parts if p)
    if not text.strip():
        return GeoMatch()
    return _best(_find_matches(normalize_geo_text(text)))


def merge_geo(primary: GeoMatch, secondary: GeoMatch) -> GeoMatch:
    """Keep the primary place; let the secondary fill gaps only when it is consistent with it."""
    if not primary.depth:
        return secondary
    if not secondary.depth or secondary.depth <= primary.depth:
        return primary
    if secondary.country != primary.country:
        return primary
    if primary.region and secondary.region != primary.region:
        return primary
    return secondary


def geo_from_stored(country: str | None, region: str | None, sub_region: str | None) -> GeoMatch:
    """Return a GeoMatch for already-canonical stored values (or re-map legacy free text)."""
    idx = _label_index()
    if sub_region and (country, region, sub_region) in idx:
        return GeoMatch(country, region, sub_region, _default_grape(country, region, sub_region))
    if region and (country, region) in idx:
        refined = canonicalize_external(sub_region) if sub_region else GeoMatch()
        return merge_geo(GeoMatch(country, region), refined)
    if country and (country,) in idx and not region and not sub_region:
        return GeoMatch(country)
    return canonicalize_external(country, region, sub_region)


def _default_grape(country: str | None, region: str | None, sub_region: str | None) -> str | None:
    for c_key, _cl, _ca, regions in TAXONOMY:
        if c_key != country:
            continue
        for r_key, _rl, _ra, subs in regions:
            if r_key != region:
                continue
            for s_key, _sl, grape, _sa in subs:
                if s_key == sub_region:
                    return grape
    return None


def geo_labels(country: str | None, region: str | None, sub_region: str | None) -> dict[str, str | None]:
    idx = _label_index()
    c_l = idx.get((country,)) if country else None
    r_l = idx.get((country, region)) if region else None
    s_l = idx.get((country, region, sub_region)) if sub_region else None
    parts = [p for p in (c_l, r_l, s_l) if p]
    return {
        "country_label": c_l or country,
        "region_label": r_l or region,
        "sub_region_label": s_l or sub_region,
        "geo_path_label": " › ".join(parts) if parts else None,
    }


def country_order() -> dict[str, int]:
    return {c[0]: i for i, c in enumerate(TAXONOMY)}
