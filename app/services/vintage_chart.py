"""Curated International Fine Wine Vintage Chart Engine (1995-2025).

Cross-references wine region, sub-region, and wine color against widely accepted
international vintage ratings (Wine Advocate / Wine Spectator / Decanter consensus)
to score vintage quality and estimate optimal drinking windows.
"""

from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Any


@dataclass(frozen=True)
class VintageAssessment:
    region_key: str
    region_label: str
    vintage: int | None
    score: int | None          # 75-99 scale (None for NV or unknown)
    grade: str                 # 레전드 | 그레이트 | 우수 | 양호 | 보통 | NV | 정보없음
    note: str
    drink_window: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# Regional vintage chart: score (0-100 scale, typically 80-99)
# Curated from public vintage consensus across Bordeaux, Burgundy, Champagne,
# Rhône, Piedmont, Tuscany, Napa, Oregon, Rioja, Germany, and Australia.
VINTAGE_CHARTS: dict[str, tuple[str, dict[int, int]]] = {
    "bordeaux_left_red": (
        "보르도 좌안 (메독·그라브)",
        {
            1995: 94, 1996: 96, 1997: 85, 1998: 90, 1999: 88,
            2000: 98, 2001: 90, 2002: 88, 2003: 94, 2004: 89,
            2005: 97, 2006: 90, 2007: 85, 2008: 91, 2009: 99,
            2010: 99, 2011: 87, 2012: 89, 2013: 81, 2014: 91,
            2015: 95, 2016: 99, 2017: 89, 2018: 96, 2019: 97,
            2020: 96, 2021: 89, 2022: 98, 2023: 94, 2024: 90,
        },
    ),
    "bordeaux_right_red": (
        "보르도 우안 (포므롤·생테밀리옹)",
        {
            1995: 94, 1996: 89, 1997: 86, 1998: 97, 1999: 89,
            2000: 98, 2001: 92, 2002: 86, 2003: 89, 2004: 89,
            2005: 98, 2006: 90, 2007: 85, 2008: 92, 2009: 98,
            2010: 98, 2011: 88, 2012: 92, 2013: 80, 2014: 91,
            2015: 97, 2016: 98, 2017: 88, 2018: 96, 2019: 96,
            2020: 97, 2021: 90, 2022: 98, 2023: 94, 2024: 90,
        },
    ),
    "bordeaux_sweet_white": (
        "보르도 화이트·소테른",
        {
            1995: 89, 1996: 91, 1997: 93, 1998: 91, 1999: 89,
            2000: 90, 2001: 99, 2002: 88, 2003: 95, 2004: 89,
            2005: 95, 2006: 91, 2007: 96, 2008: 91, 2009: 98,
            2010: 95, 2011: 94, 2012: 90, 2013: 91, 2014: 94,
            2015: 96, 2016: 94, 2017: 92, 2018: 93, 2019: 94,
            2020: 94, 2021: 92, 2022: 95, 2023: 93, 2024: 91,
        },
    ),
    "burgundy_red": (
        "부르고뉴 레드 (꼬뜨 드 뉘·본)",
        {
            1995: 91, 1996: 93, 1997: 87, 1998: 88, 1999: 97,
            2000: 87, 2001: 90, 2002: 95, 2003: 90, 2004: 83,
            2005: 98, 2006: 89, 2007: 87, 2008: 90, 2009: 96,
            2010: 97, 2011: 87, 2012: 93, 2013: 88, 2014: 91,
            2015: 97, 2016: 95, 2017: 92, 2018: 94, 2019: 98,
            2020: 96, 2021: 91, 2022: 96, 2023: 94, 2024: 90,
        },
    ),
    "burgundy_white": (
        "부르고뉴 화이트 (꼬뜨 드 본·샤블리)",
        {
            1995: 92, 1996: 95, 1997: 88, 1998: 88, 1999: 91,
            2000: 90, 2001: 90, 2002: 96, 2003: 85, 2004: 91,
            2005: 94, 2006: 90, 2007: 93, 2008: 94, 2009: 93,
            2010: 96, 2011: 89, 2012: 92, 2013: 89, 2014: 98,
            2015: 92, 2016: 92, 2017: 95, 2018: 92, 2019: 96,
            2020: 96, 2021: 92, 2022: 95, 2023: 94, 2024: 91,
        },
    ),
    "champagne": (
        "샹파뉴 (샴페인)",
        {
            1995: 94, 1996: 98, 1997: 87, 1998: 91, 1999: 91,
            2000: 90, 2001: 83, 2002: 98, 2003: 88, 2004: 94,
            2005: 89, 2006: 93, 2007: 91, 2008: 99, 2009: 93,
            2010: 88, 2011: 85, 2012: 98, 2013: 95, 2014: 92,
            2015: 93, 2016: 91, 2017: 88, 2018: 94, 2019: 96,
            2020: 95, 2021: 90, 2022: 95, 2023: 92,
        },
    ),
    "rhone_north": (
        "북부 론 (꼬뜨 로티·에르미타주)",
        {
            1995: 92, 1996: 88, 1997: 90, 1998: 93, 1999: 96,
            2000: 91, 2001: 93, 2002: 81, 2003: 93, 2004: 90,
            2005: 95, 2006: 92, 2007: 92, 2008: 85, 2009: 97,
            2010: 98, 2011: 90, 2012: 93, 2013: 91, 2014: 89,
            2015: 98, 2016: 96, 2017: 95, 2018: 94, 2019: 96,
            2020: 95, 2021: 91, 2022: 95, 2023: 93,
        },
    ),
    "rhone_south": (
        "남부 론 (샤토뇌프 뒤 파프)",
        {
            1995: 92, 1996: 86, 1997: 86, 1998: 97, 1999: 91,
            2000: 94, 2001: 95, 2002: 78, 2003: 92, 2004: 90,
            2005: 95, 2006: 92, 2007: 98, 2008: 85, 2009: 96,
            2010: 98, 2011: 90, 2012: 93, 2013: 88, 2014: 88,
            2015: 96, 2016: 99, 2017: 94, 2018: 92, 2019: 96,
            2020: 95, 2021: 90, 2022: 95, 2023: 93,
        },
    ),
    "loire_alsace_jura": (
        "루아르·알자스·쥐라",
        {
            2005: 95, 2006: 88, 2007: 91, 2008: 92, 2009: 94,
            2010: 95, 2011: 89, 2012: 91, 2013: 88, 2014: 94,
            2015: 95, 2016: 92, 2017: 93, 2018: 94, 2019: 96,
            2020: 95, 2021: 90, 2022: 95, 2023: 93, 2024: 90,
        },
    ),
    "piedmont": (
        "피에몬테 (바롤로·바르바레스코)",
        {
            1996: 97, 1997: 93, 1998: 93, 1999: 95, 2000: 92,
            2001: 96, 2002: 80, 2003: 86, 2004: 97, 2005: 90,
            2006: 96, 2007: 93, 2008: 94, 2009: 90, 2010: 98,
            2011: 91, 2012: 91, 2013: 96, 2014: 87, 2015: 95,
            2016: 99, 2017: 91, 2018: 91, 2019: 98, 2020: 95,
            2021: 97, 2022: 93, 2023: 92,
        },
    ),
    "tuscany": (
        "토스카나 (브루넬로·볼게리·키안티)",
        {
            1997: 96, 1998: 90, 1999: 94, 2000: 89, 2001: 96,
            2002: 79, 2003: 87, 2004: 95, 2005: 89, 2006: 96,
            2007: 94, 2008: 90, 2009: 90, 2010: 98, 2011: 91,
            2012: 93, 2013: 94, 2014: 84, 2015: 97, 2016: 98,
            2017: 90, 2018: 91, 2019: 97, 2020: 94, 2021: 96,
            2022: 94, 2023: 92,
        },
    ),
    "california_red": (
        "캘리포니아 레드 (나파·소노마)",
        {
            1997: 96, 1998: 86, 1999: 92, 2000: 87, 2001: 97,
            2002: 95, 2003: 91, 2004: 93, 2005: 94, 2006: 91,
            2007: 97, 2008: 92, 2009: 93, 2010: 93, 2011: 86,
            2012: 96, 2013: 98, 2014: 95, 2015: 95, 2016: 97,
            2017: 91, 2018: 98, 2019: 96, 2020: 88, 2021: 98,
            2022: 93, 2023: 96,
        },
    ),
    "california_white": (
        "캘리포니아 화이트·오레곤 피노",
        {
            2008: 93, 2009: 92, 2010: 92, 2011: 88, 2012: 95,
            2013: 95, 2014: 95, 2015: 94, 2016: 96, 2017: 93,
            2018: 96, 2019: 95, 2020: 89, 2021: 97, 2022: 94,
            2023: 95,
        },
    ),
    "spain": (
        "스페인 (리오하·리베라 델 두에로)",
        {
            2001: 97, 2004: 96, 2005: 95, 2006: 90, 2007: 90,
            2008: 90, 2009: 94, 2010: 97, 2011: 94, 2012: 92,
            2013: 87, 2014: 90, 2015: 95, 2016: 96, 2017: 91,
            2018: 93, 2019: 97, 2020: 95, 2021: 95, 2022: 94,
        },
    ),
    "germany_austria": (
        "독일·오스트리아 (모젤·라인가우)",
        {
            2001: 97, 2005: 96, 2007: 95, 2008: 93, 2009: 95,
            2010: 93, 2011: 94, 2012: 93, 2013: 91, 2014: 89,
            2015: 97, 2016: 93, 2017: 93, 2018: 94, 2019: 98,
            2020: 95, 2021: 97, 2022: 94, 2023: 94,
        },
    ),
    "australia": (
        "호주 (바로사·맥라렌베일)",
        {
            2004: 95, 2005: 94, 2006: 94, 2008: 93, 2010: 96,
            2012: 97, 2013: 94, 2014: 93, 2015: 95, 2016: 96,
            2017: 92, 2018: 97, 2019: 94, 2020: 93, 2021: 97,
            2022: 94, 2023: 94,
        },
    ),
}


def _resolve_chart_key(
    *,
    country: str | None,
    region: str | None,
    sub_region: str | None,
    wine_type: str | None,
) -> str | None:
    c = (country or "").lower()
    r = (region or "").lower()
    sr = (sub_region or "").lower()
    wt = (wine_type or "").lower()
    combined = f"{c} {r} {sr}"

    if "champagne" in combined or "샹파뉴" in combined or "샴페인" in combined or wt == "sparkling":
        if "france" in combined or "champagne" in combined or "샹파뉴" in combined or "샴페인" in combined:
            return "champagne"

    if "bordeaux" in combined or "보르도" in combined or any(
        k in combined for k in ("pauillac", "포이약", "margaux", "마고", "julien", "줄리앙", "estephe", "테스테프", "pessac", "페삭", "pomerol", "포므롤", "emilion", "생테밀리옹", "sauternes", "소테른")
    ):
        if wt in ("white", "dessert") or "sauternes" in combined or "소테른" in combined or "barsac" in combined:
            return "bordeaux_sweet_white"
        if any(k in combined for k in ("pomerol", "포므롤", "emilion", "émilion", "생테밀리옹", "fronsac", "우안")):
            return "bordeaux_right_red"
        return "bordeaux_left_red"

    if "burgundy" in combined or "bourgogne" in combined or "부르고뉴" in combined or any(
        k in combined for k in ("gevrey", "쥬브레", "vosne", "본 로마네", "chambolle", "샹볼", "meursault", "뫼르소", "puligny", "퓔리니", "chassagne", "샤사뉴", "chablis", "샤블리", "nuits", "beaune", "pommard", "volnay", "corton", "montrachet", "morey")
    ):
        if wt == "white" or any(k in combined for k in ("meursault", "뫼르소", "puligny", "퓔리니", "chassagne", "샤사뉴", "chablis", "샤블리", "montrachet", "몽라쉐", "charlemagne", "pouilly-fuisse", "saint-veran")):
            return "burgundy_white"
        return "burgundy_red"

    if "rhone" in combined or "rhône" in combined or "론" in combined or any(
        k in combined for k in ("rotie", "rôtie", "로티", "hermitage", "에르미타주", "cornas", "코르나스", "chateauneuf", "샤토뇌프", "샤또네프", "gigondas", "condrieu")
    ):
        if any(k in combined for k in ("chateauneuf", "châteauneuf", "샤토뇌프", "샤또네프", "gigondas", "vacqueyras", "남부")):
            return "rhone_south"
        return "rhone_north"

    if any(k in combined for k in ("loire", "루아르", "alsace", "알자스", "jura", "쥐라", "sancerre", "상세르", "arbois")):
        return "loire_alsace_jura"

    if any(k in combined for k in ("piedmont", "piemonte", "피에몬테", "barolo", "바롤로", "barbaresco", "바르바레스코", "langhe", "랑게")):
        return "piedmont"

    if any(k in combined for k in ("tuscany", "toscana", "토스카나", "brunello", "브루넬로", "montalcino", "몬탈치노", "chianti", "키안티", "bolgheri", "볼게리")):
        return "tuscany"

    if any(k in combined for k in ("california", "캘리포니아", "napa", "나파", "sonoma", "소노마", "oregon", "오레곤", "willamette", "usa")):
        if wt == "white" or "oregon" in combined or "오레곤" in combined:
            return "california_white"
        return "california_red"

    if any(k in combined for k in ("spain", "스페인", "rioja", "리오하", "ribera", "리베라", "priorat")):
        return "spain"

    if any(k in combined for k in ("germany", "독일", "mosel", "모젤", "rheingau", "라인가우", "pfalz", "팔츠", "austria", "오스트리아")):
        return "germany_austria"

    if any(k in combined for k in ("australia", "호주", "barossa", "바로사", "mclaren")):
        return "australia"

    return None


def _estimate_drink_window(region_key: str, vintage: int, score: int) -> str:
    if region_key in ("bordeaux_left_red", "bordeaux_right_red", "piedmont"):
        start = vintage + (6 if score >= 95 else 4)
        end = vintage + (24 if score >= 96 else 16 if score >= 92 else 12)
    elif region_key in ("burgundy_red", "rhone_north", "tuscany", "california_red"):
        start = vintage + (4 if score >= 95 else 3)
        end = vintage + (18 if score >= 96 else 13 if score >= 92 else 9)
    elif region_key in ("champagne", "bordeaux_sweet_white"):
        start = vintage + 6
        end = vintage + (22 if score >= 95 else 15)
    else:
        start = vintage + 2
        end = vintage + (11 if score >= 94 else 8)
    return f"{start}–{end}년"


def evaluate_vintage(
    *,
    vintage: int | None,
    is_nv: bool = False,
    country: str | None = None,
    region: str | None = None,
    sub_region: str | None = None,
    wine_type: str | None = None,
) -> VintageAssessment:
    """Evaluate a wine's vintage against the curated regional vintage chart."""
    if is_nv or vintage is None:
        return VintageAssessment(
            region_key="nv",
            region_label="논빈티지 (NV)",
            vintage=None,
            score=None,
            grade="NV",
            note="하우스 스타일 블렌딩(NV) · 출시 직후 음용 최적",
            drink_window="현재 음용 적기",
        )

    chart_key = _resolve_chart_key(
        country=country,
        region=region,
        sub_region=sub_region,
        wine_type=wine_type,
    )
    if not chart_key or chart_key not in VINTAGE_CHARTS:
        return VintageAssessment(
            region_key="unknown",
            region_label=region or country or "기타 산지",
            vintage=vintage,
            score=None,
            grade="정보없음",
            note=f"{vintage} 빈티지 (세부 산지 차트 미등록)",
            drink_window=None,
        )

    region_label, year_scores = VINTAGE_CHARTS[chart_key]
    score = year_scores.get(int(vintage))
    if score is None:
        # Older classic or very recent unrated vintage
        if vintage < min(year_scores.keys()):
            return VintageAssessment(
                region_key=chart_key,
                region_label=region_label,
                vintage=vintage,
                score=90,
                grade="올드빈티지",
                note=f"{region_label} {vintage} 올드 빈티지 · 보관 상태 확인 권장",
                drink_window="현재 음용 권장",
            )
        return VintageAssessment(
            region_key=chart_key,
            region_label=region_label,
            vintage=vintage,
            score=None,
            grade="정보없음",
            note=f"{region_label} {vintage} 최신 빈티지 (평가 집계 중)",
            drink_window=None,
        )

    if score >= 97:
        grade = "레전드"
        desc = f"{region_label} {vintage} 레전드 빈티지 ({score}점) · 장기 숙성·소장 가치 최상"
    elif score >= 94:
        grade = "그레이트"
        desc = f"{region_label} {vintage} 그레이트 빈티지 ({score}점) · 뛰어난 균형과 집중도"
    elif score >= 91:
        grade = "우수"
        desc = f"{region_label} {vintage} 우수 빈티지 ({score}점) · 안정적인 품질과 좋은 음용성"
    elif score >= 87:
        grade = "양호"
        desc = f"{region_label} {vintage} 양호 빈티지 ({score}점) · 비교적 일찍 열려 편하게 즐기기 좋음"
    else:
        grade = "보통"
        desc = f"{region_label} {vintage} 까다로운 빈티지 ({score}점) · 생산자 선별 및 가격 메리트 중시"

    window = _estimate_drink_window(chart_key, int(vintage), score)
    return VintageAssessment(
        region_key=chart_key,
        region_label=region_label,
        vintage=int(vintage),
        score=score,
        grade=grade,
        note=desc,
        drink_window=window,
    )


def chart_for(
    *,
    country: str | None = None,
    region: str | None = None,
    sub_region: str | None = None,
    wine_type: str | None = None,
) -> dict[str, Any] | None:
    """The regional vintage chart that applies to a wine (for the vintage comparison view)."""
    key = _resolve_chart_key(country=country, region=region, sub_region=sub_region, wine_type=wine_type)
    if not key or key not in VINTAGE_CHARTS:
        return None
    label, scores = VINTAGE_CHARTS[key]
    return {
        "key": key,
        "label": label,
        "points": [{"vintage": y, "score": s} for y, s in sorted(scores.items())],
    }


CHART_COUNTRY = {
    "bordeaux_left_red": "프랑스",
    "bordeaux_right_red": "프랑스",
    "bordeaux_sweet_white": "프랑스",
    "burgundy_red": "프랑스",
    "burgundy_white": "프랑스",
    "champagne": "프랑스",
    "rhone_north": "프랑스",
    "rhone_south": "프랑스",
    "loire_alsace_jura": "프랑스",
    "piedmont": "이탈리아",
    "tuscany": "이탈리아",
    "california_red": "미국",
    "california_white": "미국",
    "spain": "스페인",
    "germany_austria": "독일·오스트리아",
    "australia": "호주",
}


def all_charts() -> list[dict[str, Any]]:
    """Every regional chart, in display order (for the vintage chart table)."""
    return [
        {
            "key": key,
            "label": label,
            "country": CHART_COUNTRY.get(key, "기타"),
            "points": [{"vintage": y, "score": s} for y, s in sorted(scores.items())],
        }
        for key, (label, scores) in VINTAGE_CHARTS.items()
    ]
