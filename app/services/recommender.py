"""Explainable 0-100 Wine Buy Recommendation scoring engine (v3.0).

Transparent 4-pillar breakdown (100점 만점):
1. 가격 매력도 (최대 50점)
   - 배송·세금 포함 실구매가 ÷ 순수 해외 평균가(비비노/와인서처) 배수 기준:
       <= 1.00x : 50점 (배송·세금 포함인데도 해외 평균가 이하!)
       1.25x    : 40점 (한국 직구 기준 매우 저렴)
       1.50x    : 27점 (일반 직구 적정 가격대)
       1.85x    : 10점 (시세 대비 다소 비쌈)
       >= 2.10x :  2점 (가격 메리트 낮음)
   - 국내 실구매가(직접입력·도토리) 대비 12%/25% 이상 저렴하면 +1.5/+3점 (상한 50점 내)
   - 해외가가 아직 없으면 '잠정' 점수: 국내가 ÷ 1.9 를 해외가 추정치로 같은 곡선에 넣되
     중립 22점 쪽으로 60%만 반영(최대 약 39점) → 국내가만 있는 와인이 해외가 확인된
     와인보다 유리해지지 않음. 둘 다 없으면 중립 22점.
     (상점 세일은 보너스 항목에서 한 번만 반영)
   - 해외가가 없고 다른 추적 직구몰도 같은 와인을 팔면 '직구몰 비교': 그중 최저가 대비
     0.8배 이하 36점 · 같으면 26점 · 1.3배 이상 10점 (국내가가 있으면 위 잠정 점수와 평균).
     상한 36점이라 해외가가 확인된 와인보다 유리해지지 않음. 최근 90일 내 품절가도 포함,
     같은 빈티지가 없으면 ±2년 빈티지와 비교하되 60%만 반영.
   - 해외가 신뢰도: 비비노 빈티지 시세가 서로 맞으면 그대로, 보통이면 90%, 낮으면 65%만
     반영(중립 22점 쪽으로 당김). 해외가가 국내가의 90%를 넘으면 잘못 잡힌 값으로 보고 '낮음'.
2. 비비노 평가 (최대 25점)
   - 평점 + 리뷰 수 베이지안 보정(리뷰 적은 과대평가 방지)
3. 빈티지 차트 평가 (최대 15점)
   - 세부 산지 × 빈티지 차트 대조 점수 반영:
       97+점 (레전드)   : 15.0점
       94~96점 (그레이트): 13.0~14.5점
       91~93점 (우수)   : 10.5~12.0점
       87~90점 (양호)   :  7.5~9.5점
       <87점  (보통)    :  4.0~6.5점
       NV / 샴페인      : 10.0점 (중립)
       차트 미등록      :  8.5점 (중립)
4. 추가 보너스 (최대 10점 — 억지 기본점수 없음!)
   - 상점 자체 세일 할인율 (최대 5점: 20% 세일 = 5점)
   - 평론가 점수 보너스 (최대 3점: RP/JS/WS/WE 88+점 보유 시만 부여)
   - 추적 직구몰 중 최저가 보너스 (2점: 2개 이상 사이트 동시 판매 시 최저가)
"""

from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Any

EXPECTED_KR_IMPORT_MULTIPLIER = 1.50
# Korean retail is typically ~1.9x the overseas ex-tax average (tax ~46-68% + import margin).
DOMESTIC_TO_OVERSEAS = 1.9
NEUTRAL_PRICE_PTS = 22.0
# How much of an estimate-based price score is kept (the rest is pulled back to neutral)
ESTIMATE_WEIGHT = 0.6
# How much of the price score is kept for each overseas-benchmark confidence level
# (see enrichment._compute_robust_all_vintage_usd). Manual Wine-Searcher entries have none.
CONFIDENCE_WEIGHT = {"high": 1.0, "medium": 0.9, "single": 0.9, "low": 0.65}
# Korean retail is normally ~1.9x the overseas ex-tax price. A benchmark above 90% of the
# domestic price is implausible (wrong match, flat seller price) and is down-weighted.
IMPLAUSIBLE_VS_DOMESTIC = 0.9


# Peer comparison (no overseas price): this offer vs the cheapest OTHER tracked direct-import
# store for the same wine. Capped well below a verified overseas price's 50 points.
PEER_MAX_PTS = 36.0
# Compared with a neighbouring vintage (±2 years) of the same wine: this share of the score is kept
NEAR_VINTAGE_WEIGHT = 0.6


def _peer_points(ratio: float) -> float:
    """Price points for landed / cheapest-other-store ratio (0.8 or less -> 36, 1.0 -> 26, 1.3+ -> 10)."""
    if ratio <= 0.80:
        return PEER_MAX_PTS
    if ratio <= 1.00:
        return PEER_MAX_PTS - (ratio - 0.80) / 0.20 * 10.0
    if ratio <= 1.30:
        return 26.0 - (ratio - 1.00) / 0.30 * 14.0
    return 10.0


def _ratio_points(ratio: float) -> float:
    """Price points (0-50) for landed / overseas-benchmark ratio."""
    if ratio <= 1.00:
        return 50.0
    if ratio <= 1.25:
        return 50.0 - (ratio - 1.00) * 40.0  # 1.00->50, 1.25->40
    if ratio <= 1.50:
        return 40.0 - (ratio - 1.25) * 52.0  # 1.25->40, 1.50->27
    if ratio <= 1.85:
        return 27.0 - (ratio - 1.50) * 48.6  # 1.50->27, 1.85->10
    return max(2.0, 10.0 - (ratio - 1.85) * 16.0)


@dataclass
class RecommendationResult:
    buy_score: float
    buy_grade: str  # S | A | B | C
    ws_ratio: float | None
    savings_vs_import_krw: int | None
    savings_vs_domestic_krw: int | None
    price_score: float
    vivino_score: float
    vintage_chart_score: float
    critic_deal_score: float
    bonus_detail: dict[str, Any]
    reason: str
    provisional: bool = False  # no overseas benchmark yet: price pillar is an estimate
    price_confidence: str | None = None  # high | medium | low for the overseas benchmark
    # What the price pillar was measured against: overseas | peer | domestic | none
    price_basis: str = "none"
    peer_min_krw: int | None = None
    peer_store: str | None = None
    peer_vintage: int | None = None  # set when compared with a neighbouring vintage

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _score_price_value(
    landed_krw: int,
    benchmark_krw: int | None,
    domestic_krw: int | None = None,
    discount_pct: float = 0.0,
    benchmark_confidence: str | None = None,
    peer_krw: int | None = None,
    peer_store: str | None = None,
    peer_vintage: int | None = None,
) -> tuple[float, float | None, int | None, int | None, str]:
    """Return (score_0_to_50, ws_ratio, savings_vs_import, savings_vs_domestic, note)."""
    savings_domestic = (domestic_krw - landed_krw) if (domestic_krw and domestic_krw > 0 and landed_krw > 0) else None

    if (not benchmark_krw or benchmark_krw <= 0) and peer_krw and peer_krw > 0 and landed_krw > 0:
        # No overseas price, but another tracked store sells the same wine: compare with it.
        peer_ratio = landed_krw / peer_krw
        pts = _peer_points(peer_ratio)
        if peer_vintage:
            # Only a neighbouring vintage to compare with: count it partly
            pts = NEUTRAL_PRICE_PTS + (pts - NEUTRAL_PRICE_PTS) * NEAR_VINTAGE_WEIGHT
        diff = peer_krw - landed_krw
        where = f"{peer_store} " if peer_store else "다른 직구몰 "
        if peer_vintage:
            where += f"{peer_vintage} 빈티지 "
        if diff > 0:
            note = f"직구몰 비교: {where}최저가보다 {diff:,}원 저렴 ({-diff / peer_krw * 100:+.0f}%)"
        elif diff == 0:
            note = f"직구몰 비교: {where}최저가와 같음"
        else:
            note = f"직구몰 비교: {where}최저가보다 {abs(diff):,}원 비쌈 ({-diff / peer_krw * 100:+.0f}%)"
        if savings_domestic is not None and domestic_krw:
            # Blend in the domestic-price estimate (same weighting as the domestic-only case)
            est_ratio = landed_krw / (domestic_krw / DOMESTIC_TO_OVERSEAS)
            dom_pts = NEUTRAL_PRICE_PTS + (_ratio_points(est_ratio) - NEUTRAL_PRICE_PTS) * ESTIMATE_WEIGHT
            pts = (pts + dom_pts) / 2
            note += (
                f" · 국내가보다 {savings_domestic:,}원 저렴"
                if savings_domestic >= 0
                else f" · 국내가보다 {abs(savings_domestic):,}원 비쌈"
            )
        return round(min(PEER_MAX_PTS, pts), 1), None, None, savings_domestic, note + " · 해외가 확인 전"

    if not benchmark_krw or benchmark_krw <= 0 or landed_krw <= 0:
        # No overseas price yet. A domestic price is turned into an overseas estimate and
        # scored on the SAME curve, but only partly (pulled toward neutral), so a wine with
        # just a Korean price can never outrank one whose overseas price is verified.
        if savings_domestic is not None and domestic_krw:
            est_overseas = domestic_krw / DOMESTIC_TO_OVERSEAS
            est_ratio = landed_krw / est_overseas
            curve = _ratio_points(est_ratio)
            pts = NEUTRAL_PRICE_PTS + (curve - NEUTRAL_PRICE_PTS) * ESTIMATE_WEIGHT
            save_pct = (savings_domestic / domestic_krw) * 100.0
            sign = f"{savings_domestic:,}원 절약" if savings_domestic >= 0 else f"{abs(savings_domestic):,}원 비쌈"
            return (
                round(pts, 1),
                None,
                None,
                savings_domestic,
                f"잠정: 국내 구입가 대비 {sign} ({save_pct:+.0f}%) · 해외가 확인 중",
            )
        # Neutral price score; the store's own sale is credited once, in the bonus pillar
        return NEUTRAL_PRICE_PTS, None, None, savings_domestic, "잠정: 해외 평균가 확인 중 (가격 점수 중립 22점)"

    ratio = round(landed_krw / benchmark_krw, 3)
    expected_import_krw = int(round(benchmark_krw * EXPECTED_KR_IMPORT_MULTIPLIER))
    savings = expected_import_krw - landed_krw
    pts = _ratio_points(ratio)

    if ratio <= 1.00:
        note = f"해외 평균가 대비 {ratio:.2f}배 (배송·세금 포함인데도 해외가 이하)"
    elif ratio <= 1.25:
        note = f"해외 평균가 대비 {ratio:.2f}배 (직구 예상가 대비 {savings:,}원 절약)"
    elif ratio <= 1.50:
        note = f"해외 평균가 대비 {ratio:.2f}배 (합리적 직구 가격대)"
    elif ratio <= 1.85:
        note = f"해외 평균가 대비 {ratio:.2f}배 (시세 대비 다소 높음)"
    else:
        note = f"해외 평균가 대비 {ratio:.2f}배 (가격 메리트 낮음)"

    conf = benchmark_confidence
    if domestic_krw and domestic_krw > 0 and benchmark_krw > domestic_krw * IMPLAUSIBLE_VS_DOMESTIC:
        conf = "low"
        note += " · 해외가가 국내가에 가깝게 잡혀 신뢰도 낮음"
    weight = CONFIDENCE_WEIGHT.get(conf or "", 1.0)
    if weight < 1.0:
        pts = NEUTRAL_PRICE_PTS + (pts - NEUTRAL_PRICE_PTS) * weight
        if conf == "low" and "신뢰도 낮음" not in note:
            note += " · 해외가 시세 편차 커서 신뢰도 낮음"

    # Domestic price verification boost (up to +3 pts within 50 cap when significantly cheaper than KR domestic)
    if savings_domestic is not None and domestic_krw and domestic_krw > 0:
        dom_save_pct = (savings_domestic / domestic_krw) * 100.0
        if dom_save_pct >= 25:
            pts = min(50.0, pts + 3.0)
            note += f" · 국내가 대비 {savings_domestic:,}원 절약"
        elif dom_save_pct >= 12:
            pts = min(50.0, pts + 1.5)
            note += f" · 국내가 대비 {savings_domestic:,}원 절약"
        elif dom_save_pct <= -10:
            pts = max(2.0, pts - 3.0)
            note += f" · 국내가보다 {abs(savings_domestic):,}원 비쌈"

    return round(max(0.0, min(50.0, pts)), 1), ratio, savings, savings_domestic, note


def _score_vivino(rating: float | None, count: int | None) -> tuple[float, str]:
    """Return (score_0_to_25, note) using Bayesian confidence weighting."""
    if not rating or rating <= 0:
        # Same points as the Bayesian prior (3.90): an unrated wine is "unknown", not "bad".
        return 11.5, "비비노 평점 확인 전 (중립 11.5점)"

    n = max(0, int(count or 0))
    m = 35.0
    prior = 3.90
    if n > 0:
        bayesian_rating = (n * rating + m * prior) / (n + m)
    else:
        bayesian_rating = rating * 0.85 + prior * 0.15

    pts = ((bayesian_rating - 3.3) / (4.6 - 3.3)) * 25.0
    pts = round(max(2.0, min(25.0, pts)), 1)

    cnt_str = f" ({n:,}명)" if n > 0 else ""
    if rating >= 4.4:
        note = f"비비노 ★{rating:.1f}{cnt_str} 최상위 평점"
    elif rating >= 4.1:
        note = f"비비노 ★{rating:.1f}{cnt_str} 우수 평점"
    else:
        note = f"비비노 ★{rating:.1f}{cnt_str}"
    return pts, note


def _score_vintage_chart(
    vintage_score: int | None,
    vintage_grade: str | None = None,
    is_nv: bool = False,
) -> tuple[float, str]:
    """Return (score_0_to_15, note) based on regional vintage chart score."""
    if is_nv or vintage_grade == "NV":
        return 10.0, "NV 하우스 블렌딩 (중립 10점)"
    if not vintage_score:
        return 8.5, "빈티지 차트 미등록 (기본 8.5점)"

    vs = int(vintage_score)
    if vs >= 97:
        pts = 15.0
    elif vs >= 94:
        pts = 13.0 + (vs - 94) * 0.65
    elif vs >= 91:
        pts = 10.5 + (vs - 91) * 0.75
    elif vs >= 87:
        pts = 7.5 + (vs - 87) * 0.65
    else:
        pts = max(3.5, 7.5 - (87 - vs) * 0.5)

    pts = round(max(3.5, min(15.0, pts)), 1)
    g_str = vintage_grade or ("그레이트" if vs >= 94 else "우수" if vs >= 91 else "양호")
    return pts, f"빈티지 차트 {vs}점 ({g_str})"


def _score_bonus(
    *,
    rp_score: int | None = None,
    js_score: int | None = None,
    ws_critic_score: int | None = None,
    we_score: int | None = None,
    ws_score: int | None = None,
    discount_pct: float = 0.0,
    is_best_store_price: bool = False,
    is_label_damaged: bool = False,
) -> tuple[float, dict[str, Any], str]:
    """Return (score_0_to_10, breakdown_dict, note) with zero hidden baseline points."""
    sale_pts = round(min(5.0, max(0.0, discount_pct) * 0.25), 1)

    critic_vals = [s for s in (rp_score, js_score, ws_critic_score, we_score, ws_score) if s and s >= 88]
    if critic_vals:
        best_critic = max(critic_vals)
        critic_pts = round(min(3.0, max(0.5, (best_critic - 88) * 0.3)), 1)
    else:
        best_critic = None
        critic_pts = 0.0

    best_store_pts = 2.0 if is_best_store_price else 0.0

    notes: list[str] = []
    if discount_pct >= 5:
        notes.append(f"상점 {discount_pct:.0f}% 세일 (+{sale_pts})")
    if best_critic:
        notes.append(f"평론가 최고 {best_critic}점 (+{critic_pts})")
    if is_best_store_price:
        notes.append("추적 직구몰 최저가 (+2.0)")
    if is_label_damaged:
        notes.append("라벨 손상 특가 유의")

    total = round(min(10.0, sale_pts + critic_pts + best_store_pts), 1)
    detail = {
        "sale_pts": sale_pts,
        "critic_pts": critic_pts,
        "best_store_pts": best_store_pts,
        "best_critic": best_critic,
        "discount_pct": round(discount_pct, 1),
    }
    return total, detail, " · ".join(notes)


def evaluate_offer(
    *,
    landed_krw: int,
    benchmark_krw: int | None,
    domestic_krw: int | None = None,
    vivino_rating: float | None = None,
    vivino_ratings_count: int | None = None,
    vintage_score: int | None = None,
    vintage_grade: str | None = None,
    is_nv: bool = False,
    rp_score: int | None = None,
    js_score: int | None = None,
    ws_critic_score: int | None = None,
    we_score: int | None = None,
    ws_score: int | None = None,
    discount_pct: float = 0.0,
    is_best_store_price: bool = False,
    is_label_damaged: bool = False,
    in_stock: bool = True,
    benchmark_confidence: str | None = None,
    peer_krw: int | None = None,
    peer_store: str | None = None,
    peer_vintage: int | None = None,
) -> RecommendationResult:
    """Calculate overall 0-100 Buy Score and grade (S/A/B/C)."""
    price_pts, ws_ratio, savings, savings_dom, price_note = _score_price_value(
        landed_krw, benchmark_krw, domestic_krw=domestic_krw, discount_pct=discount_pct,
        benchmark_confidence=benchmark_confidence, peer_krw=peer_krw, peer_store=peer_store,
        peer_vintage=peer_vintage,
    )
    has_benchmark = bool(benchmark_krw and benchmark_krw > 0)
    if has_benchmark:
        price_basis = "overseas"
    elif peer_krw and peer_krw > 0:
        price_basis = "peer"
    elif domestic_krw and domestic_krw > 0:
        price_basis = "domestic"
    else:
        price_basis = "none"
    vivino_pts, vivino_note = _score_vivino(vivino_rating, vivino_ratings_count)
    vint_pts, vint_note = _score_vintage_chart(
        vintage_score, vintage_grade=vintage_grade, is_nv=is_nv
    )
    bonus_pts, bonus_detail, bonus_note = _score_bonus(
        rp_score=rp_score,
        js_score=js_score,
        ws_critic_score=ws_critic_score,
        we_score=we_score,
        ws_score=ws_score,
        discount_pct=discount_pct,
        is_best_store_price=is_best_store_price,
        is_label_damaged=is_label_damaged,
    )

    total = round(min(100.0, price_pts + vivino_pts + vint_pts + bonus_pts), 1)

    if total >= 80.0:
        grade = "S"
    elif total >= 65.0:
        grade = "A"
    elif total >= 48.0:
        grade = "B"
    else:
        grade = "C"

    reason_parts = [price_note, vivino_note, vint_note]
    if bonus_note:
        reason_parts.append(bonus_note)
    if not in_stock:
        reason_parts.append("현재 품절")

    return RecommendationResult(
        buy_score=total,
        buy_grade=grade,
        ws_ratio=ws_ratio,
        savings_vs_import_krw=savings,
        savings_vs_domestic_krw=savings_dom,
        price_score=price_pts,
        vivino_score=vivino_pts,
        vintage_chart_score=vint_pts,
        critic_deal_score=bonus_pts,
        bonus_detail=bonus_detail,
        reason=" · ".join(reason_parts),
        provisional=not (benchmark_krw and benchmark_krw > 0),
        price_confidence=(
            None
            if not (benchmark_krw and benchmark_krw > 0)
            else "low"
            if "신뢰도 낮음" in price_note
            else benchmark_confidence
        ),
        price_basis=price_basis,
        peer_min_krw=peer_krw if price_basis == "peer" else None,
        peer_store=peer_store if price_basis == "peer" else None,
        peer_vintage=peer_vintage if price_basis == "peer" else None,
    )
