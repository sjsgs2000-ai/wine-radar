"""100% Free Korean Domestic Wine Price & Rich Tasting Profile Lookup Service.

Sources:
1. Wine21.com (와인21닷컴) public search JSON + detail HTML:
   - 국내 공식 소비자가 (수입사 권장가) + 추정 국내 샵 실구매가
   - 세부 산지 계층 (국가 > 지역 > 세부 산지)
   - 주요 품종 (포도 품종)
   - 당도 / 산도 / 바디 / 타닌 (1~5단계)
   - 아로마 태그 & 추천 음식 & 음용 온도 & 테이스팅 노트
2. External Korean price reference links (도토리와인, 어쏨가이드, 와인21, 와인나라)
3. User-submitted domestic purchase price sightings (마트/와인샵 실구매가 제보)
"""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
import html as html_lib
import json
import logging
import re
import unicodedata
from typing import Any
from urllib.parse import quote_plus

import httpx

from app.config import USER_AGENT

logger = logging.getLogger(__name__)


@dataclass
class DomesticWineInfo:
    domestic_price_krw: int | None = None        # 국내 공식 소비자가 (와인21 등)
    domestic_street_krw: int | None = None       # 추정 국내 샵/마트 실구매가 (소비자가 * 0.80 참고)
    domestic_source: str | None = None
    domestic_url: str | None = None
    wine21_idx: int | None = None
    korean_name: str | None = None
    producer: str | None = None
    sub_region: str | None = None
    grapes: str | None = None
    tasting_notes: str | None = None
    aroma_tags: list[str] = field(default_factory=list)
    food_pairing: str | None = None
    style_sweetness: int | None = None           # 1..5
    style_acidity: int | None = None             # 1..5
    style_body: int | None = None                # 1..5
    style_tannin: int | None = None              # 1..5
    image_url: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _norm_tokens(text: str) -> set[str]:
    nfkd = unicodedata.normalize("NFKD", text or "")
    s = "".join(c for c in nfkd if not unicodedata.combining(c)).lower()
    s = re.sub(r"[^a-z0-9가-힣]+", " ", s)
    stop = {
        "the", "de", "du", "des", "la", "le", "les", "et", "and", "of",
        "chateau", "domaine", "maison", "wine", "cru", "grand", "premier",
        "1er", "docg", "doc", "igt", "aoc", "aop", "샤또", "샤토", "도멘", "와인",
    }
    return {t for t in s.split() if len(t) >= 2 and t not in stop and not t.isdigit()}


def _wine21_query_candidates(english_name: str | None, korean_name: str | None) -> list[str]:
    """Generate 1-3 progressive search queries tailored for Wine21's strict substring search."""
    candidates: list[str] = []

    def _add(q: str) -> None:
        q = re.sub(r"\s+", " ", q).strip()
        if len(q) >= 3 and q not in candidates:
            candidates.append(q)

    # 1. Clean English query (strip accents, vintage, cru/region noise)
    if english_name and not re.search(r"[가-힣]", english_name):
        nfkd = unicodedata.normalize("NFKD", english_name)
        en = "".join(c for c in nfkd if not unicodedata.combining(c))
        en = re.sub(r"\b(19|20)\d{2}\b", " ", en)
        en = re.sub(r"['\"()\[\],.\-]+", " ", en)
        en = re.sub(
            r"\b(chateau|domaine|maison|grand|cru|classe|1er|premier|5eme|2eme|3eme|4eme|brut|millesime|docg|doc|aoc|aop|750ml|1500ml|magnum)\b",
            " ",
            en,
            flags=re.I,
        )
        words = [w for w in en.split() if len(w) >= 2]
        if len(words) >= 3:
            _add(" ".join(words[:3]))
        if len(words) >= 2:
            _add(" ".join(words[:2]))

    # 2. Clean Korean query (very effective on Wine21!)
    if korean_name:
        kr = re.sub(r"\b(19|20)\d{2}\b", " ", korean_name)
        kr = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", kr)
        kr = re.sub(r"[,·/|]+", " ", kr)
        kr_words = [w for w in kr.split() if len(w) >= 2 and w not in ("샤또", "샤토", "도멘", "그랑크뤼", "크뤼", "프리미에")]
        if len(kr_words) >= 2:
            _add(" ".join(kr_words[:3]))
            _add(" ".join(kr_words[:2]))

    return candidates[:3]


def _parse_wine21_detail_html(html_body: str, wine_idx: int) -> DomesticWineInfo:
    info = DomesticWineInfo(
        wine21_idx=wine_idx,
        domestic_source="와인21 (국내 소비자가)",
        domestic_url=f"https://www.wine21.com/13_search/wine_view.html?Idx={wine_idx}",
    )

    m_price = re.search(
        r'class="wine-price"[^>]*>.*?<strong[^>]*>\s*([0-9,]+)\s*원',
        html_body,
        re.S,
    )
    if m_price:
        val = int(m_price.group(1).replace(",", ""))
        if 5000 <= val <= 50_000_000:
            info.domestic_price_krw = val
            info.domestic_street_krw = int(round((val * 0.80) / 1000.0) * 1000)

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
        info.aroma_tags = [a for a in aromas if a and len(a) <= 20][:8]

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
                elif parts:
                    info.sub_region = parts[0][:120]
            elif "품종" in dt:
                info.grapes = dd[:160]
            elif "음식" in dt:
                info.food_pairing = dd[:140]

    m_note = re.search(r'class="wine-d-txt"[^>]*>(.*?)</(?:div|p)>', html_body, re.S)
    if m_note:
        note_clean = html_lib.unescape(re.sub(r"<[^>]+>", " ", m_note.group(1)))
        note_clean = re.sub(r"\s+", " ", note_clean).strip()
        if len(note_clean) >= 20:
            info.tasting_notes = note_clean[:400]

    if not info.tasting_notes and (info.aroma_tags or info.food_pairing):
        bits = []
        if info.aroma_tags:
            bits.append(f"주요 아로마: {', '.join(info.aroma_tags)}")
        if info.food_pairing:
            bits.append(f"추천 페어링: {info.food_pairing}")
        info.tasting_notes = " · ".join(bits)

    return info


async def fetch_wine21_domestic_info(
    client: httpx.AsyncClient,
    *,
    english_name: str | None,
    korean_name: str | None,
) -> DomesticWineInfo | None:
    """Query Wine21.com free JSON search + detail page for domestic KRW price & tasting profile."""
    queries = _wine21_query_candidates(english_name, korean_name)
    if not queries:
        return None

    items: list[dict] = []
    for query in queries:
        try:
            resp = await client.post(
                "https://www.wine21.com/13_search/proc/proc_wine_list_more.php",
                data={
                    "rPage": "1",
                    "rPageSize": "8",
                    "shKeyword": query,
                },
                headers={
                    "User-Agent": USER_AGENT,
                    "X-Requested-With": "XMLHttpRequest",
                    "Referer": "https://www.wine21.com/13_search/wine_list.html",
                },
                timeout=10.0,
            )
            if resp.status_code != 200:
                continue
            raw_text = resp.text.lstrip("\ufeff").strip()
            payload = json.loads(raw_text)
            found = payload.get("listData") or []
            if found:
                items = found
                break
        except Exception as exc:
            logger.debug("Wine21 search failed (%s): %s", query, exc)
            continue

    if not items:
        return None

    target_tokens = _norm_tokens(f"{english_name or ''} {korean_name or ''}")
    if not target_tokens:
        return None

    second_wine_markers = ("hauts de", "petit ", "dame de", "echo de", "pauillac de", "margaux de", "alter ego", "carruades", "bahans", "forts de", "croix de", "blason", "reserve de", "오 드", "쁘띠 ")
    target_low = f"{english_name or ''} {korean_name or ''}".lower()

    best_item = None
    best_score = 0.0
    for it in items:
        cand_text = " ".join(
            str(it.get(k) or "")
            for k in ("strWINE_ENAME", "strWINE_KNAME", "strWINERY_ENAME", "strWINERY_KNAME")
        )
        cand_low = cand_text.lower()
        if any(m in cand_low and m not in target_low for m in second_wine_markers):
            continue
        cand_tokens = _norm_tokens(cand_text)
        if not cand_tokens:
            continue
        overlap = len(target_tokens & cand_tokens)
        coverage = overlap / max(1, min(len(target_tokens), len(cand_tokens)))
        if overlap >= min(2, len(target_tokens)) and coverage >= 0.45 and coverage > best_score:
            best_score = coverage
            best_item = it

    if not best_item or not best_item.get("dWINE_IDX"):
        return None

    wine_idx = int(best_item["dWINE_IDX"])
    img_path = str(best_item.get("strIMAGE_PATH") or "").strip()
    img_url = f"https://wine21.speedgabia.com{img_path}" if img_path.startswith("/") else None

    try:
        detail_resp = await client.get(
            f"https://www.wine21.com/13_search/wine_view.html?Idx={wine_idx}",
            headers={"User-Agent": USER_AGENT},
            timeout=10.0,
        )
        if detail_resp.status_code != 200:
            return None
        info = _parse_wine21_detail_html(detail_resp.text, wine_idx)
        info.korean_name = str(best_item.get("strWINE_KNAME") or "").strip() or None
        if img_url:
            info.image_url = img_url
        return info
    except Exception as exc:
        logger.debug("Wine21 detail fetch failed (Idx=%s): %s", wine_idx, exc)
        return None


def build_domestic_reference_links(
    korean_name: str | None,
    english_name: str | None,
    wine21_url: str | None = None,
) -> dict[str, str]:
    """Build quick comparison links to Korean domestic wine price databases."""
    q_kr = re.sub(r"\b(19|20)\d{2}\b", "", (korean_name or english_name or "")).strip()
    q_kr = re.sub(r"\[[^\]]*\]|\([^)]*\)", "", q_kr).strip()
    q_enc = quote_plus(q_kr[:45])
    return {
        "dotori_url": f"https://idataground.com/search?q={q_enc}",
        "wine21_url": wine21_url or f"https://www.wine21.com/13_search/wine_list.html?shKeyword={q_enc}",
        "winenara_url": f"https://www.winenara.com/shop/product/product_lists?sh_keyword={q_enc}",
        "asommguide_url": "https://asommguide.com/",
    }
