"""Unit & integration tests for WineRadar v3.0 features (Vintage Chart, Sub-Regions, Domestic Prices, Alerts)."""

from datetime import datetime, timezone

from fastapi.testclient import TestClient

import app.config as cfg
import app.database as db
from app.main import app
from app.services.alerts import detect_and_record_alerts, get_alert_settings, save_alert_settings
from app.services.domestic_prices import _parse_wine21_tasting_only, is_cuvee_compatible
from app.services.enrichment import _compute_robust_all_vintage_usd, _extract_single_match_usd_price
from app.services.normalizer import make_wine_key, normalize_wine
from app.services.recommender import evaluate_offer
from app.services.vintage_chart import evaluate_vintage


def test_vintage_chart_scores_legend_vs_weak():
    bordeaux_2016 = evaluate_vintage(
        vintage=2016,
        country="France",
        region="Bordeaux",
        sub_region="보르도 좌안 · 포이약 (Pauillac)",
        wine_type="Red",
    )
    bordeaux_2013 = evaluate_vintage(
        vintage=2013,
        country="France",
        region="Bordeaux",
        sub_region="보르도 좌안 · 포이약 (Pauillac)",
        wine_type="Red",
    )
    champ_nv = evaluate_vintage(vintage=None, is_nv=True, region="Champagne")

    assert bordeaux_2016.score == 99
    assert bordeaux_2016.grade == "레전드"
    assert bordeaux_2016.drink_window is not None
    assert bordeaux_2013.score == 81
    assert bordeaux_2013.grade == "보통"
    assert champ_nv.grade == "NV"


def test_normalizer_sub_region_grapes_and_no_key_collision():
    n1 = normalize_wine("도멘 아르망 루소 쥬브레 샹베르탱 1er Cru 2019")
    n2 = normalize_wine("도멘 아르망 루소 쥬브레 샹베르탱 그랑크뤼 샹베르탱 2019")
    assert n1.country == "France" and n1.region == "Burgundy"
    assert n1.sub_region == "Gevrey-Chambertin"
    assert n1.grapes and "피노 누아" in n1.grapes
    assert n1.style_acidity is not None and n1.style_tannin is not None
    assert make_wine_key("Domaine X Meursault 1er Cru Perrieres Blanc", 2019) != make_wine_key(
        "Domaine X Meursault 1er Cru Genevrieres Blanc", 2019
    )
    assert n1.wine_key != n2.wine_key


def test_recommender_factors_vintage_chart_and_domestic_savings():
    legend = evaluate_offer(
        landed_krw=220000,
        benchmark_krw=210000,
        domestic_krw=390000,
        vivino_rating=4.5,
        vivino_ratings_count=800,
        vintage_score=99,
        vintage_grade="레전드",
    )
    weak = evaluate_offer(
        landed_krw=220000,
        benchmark_krw=210000,
        domestic_krw=390000,
        vivino_rating=4.5,
        vivino_ratings_count=800,
        vintage_score=81,
        vintage_grade="보통",
    )
    assert legend.vintage_chart_score > weak.vintage_chart_score
    assert legend.buy_score > weak.buy_score
    assert legend.savings_vs_domestic_krw == 170000


def test_cuvee_compatibility_and_vivino_all_vintage_median():
    # Reject Riserva / Rosé / Special Selection / Second-wine cross-matches
    assert not is_cuvee_compatible(
        "Poggio di Sotto Brunello di Montalcino 2019",
        "Poggio di Sotto Brunello di Montalcino Riserva 2019",
    )
    assert not is_cuvee_compatible(
        "Taittinger Comtes de Champagne Brut Rose 2008",
        "Taittinger Comtes de Champagne Blanc de Blancs 2008",
    )
    assert not is_cuvee_compatible(
        "Caymus Special Selection Cabernet Sauvignon",
        "Caymus Cabernet Sauvignon",
    )
    assert is_cuvee_compatible(
        "Chateau Pontet-Canet Pauillac 2016",
        "Château Pontet-Canet Pauillac (Grand Cru Classé) 2020",
    )

    # Vivino bottle_quantity=12 is merchant stock/MOQ, NOT a 12-bottle total price!
    fx = {"USD": 1350.0}
    m_item = {
        "vintage": {"year": 2020},
        "price": {"amount": 189.95, "unit_amount": 0, "bottle_quantity": 12, "currency": {"code": "USD"}, "bottle_type": {"volume_ml": 750}},
    }
    assert _extract_single_match_usd_price(m_item, fx) == 189.95

    # All-vintage median ignores rare collector old-vintage spikes ($392 for 2008) when evaluating 2022 release
    vintages = [
        {"vintage": {"year": 2008}, "price": {"amount": 392.0, "unit_amount": 0, "currency": {"code": "USD"}, "bottle_type": {"volume_ml": 750}}},
        {"vintage": {"year": 2022}, "price": {"amount": 85.0, "unit_amount": 0, "currency": {"code": "USD"}, "bottle_type": {"volume_ml": 750}}},
        {"vintage": {"year": 2023}, "price": {"amount": 82.0, "unit_amount": 0, "currency": {"code": "USD"}, "bottle_type": {"volume_ml": 750}}},
        {"vintage": {"year": 2024}, "price": {"amount": 79.99, "unit_amount": 0, "currency": {"code": "USD"}, "bottle_type": {"volume_ml": 750}}},
    ]
    med_usd, basis, conf = _compute_robust_all_vintage_usd(vintages, target_vintage=2022, fx_rates=fx)
    # exact 2022 quote agrees with its neighbours (2023, 2024) -> used as-is, high confidence
    assert med_usd == 85.0 and conf == "high"
    assert "2022 빈티지 시세" in basis

    # Wine21 tasting-only parser must NEVER populate domestic price fields
    sample_html = """
    <p class="wine-price"><strong>1,800,000원</strong>( 750ml )</p>
    <div class="wine-components"><ul>
      <li><p class="wine-c-txt">당도</p><div class="filter-grade"><a class='on'></a><a></a><a></a><a></a><a></a></div></li>
      <li><p class="wine-c-txt">바디</p><div class="filter-grade"><a class='on'></a><a class='on'></a><a class='on'></a><a class='on'></a><a></a></div></li>
    </ul></div>
    """
    info = _parse_wine21_tasting_only(sample_html)
    assert info.domestic_price_avg_krw is None
    assert info.domestic_price_min_krw is None
    assert info.style_sweetness == 1
    assert info.style_body == 4


def test_alerts_and_domestic_price_api_flow(tmp_path, monkeypatch):
    test_db = tmp_path / "test_v3.db"
    monkeypatch.setattr(cfg, "DATABASE_PATH", test_db)
    monkeypatch.setattr(db, "DATABASE_PATH", test_db)
    db.init_db(test_db)

    now = datetime.now(timezone.utc).isoformat()
    with db.get_conn(test_db) as conn:
        wcur = conn.execute(
            """
            INSERT INTO wines (wine_key, canonical_name, english_name, vintage, wine_type,
                               region, sub_region, country, vintage_score, vintage_grade, updated_at)
            VALUES ('pontet-canet-2016', '샤또 퐁테 카네 2016', 'Chateau Pontet-Canet 2016',
                    2016, 'Red', 'Bordeaux', '보르도 좌안 · 포이약 (Pauillac)', 'France', 99, '레전드', ?)
            """,
            (now,),
        )
        wid = int(wcur.lastrowid)
        ocur = conn.execute(
            """
            INSERT INTO offers (store_code, external_id, wine_id, raw_title, url, currency,
                                list_price_fx, in_stock, is_group_buy, pricing_mode,
                                landed_krw, buy_score, buy_grade, first_seen_at, last_seen_at)
            VALUES ('townwine', 'tw-1', ?, 'Pontet-Canet 2016', 'https://town.wine/p/1', 'HKD',
                    1200, 1, 1, 'ddp', 220000, 88.0, 'S', ?, ?)
            """,
            (wid, now, now),
        )
        oid = int(ocur.lastrowid)

    # Simulate price drop from 260,000 -> 220,000 and detect alerts
    prev_state = {("townwine", "tw-1"): {"landed_krw": 260000, "in_stock": True}}
    created = detect_and_record_alerts(prev_state)
    assert any(a["alert_type"] == "price_drop" for a in created)

    client = TestClient(app)

    # Check alerts endpoint
    r_al = client.get("/api/alerts")
    assert r_al.status_code == 200
    assert r_al.json()["unread_count"] >= 1

    # Report domestic Korean purchase price sighting
    r_dom = client.post(
        f"/api/wines/{wid}/domestic-price",
        json={"channel_name": "코스트코", "price_krw": 360000, "note": "할인 행사"},
    )
    assert r_dom.status_code == 200
    assert r_dom.json()["domestic_street_krw"] == 360000

    # Verify offer detail reflects domestic price & savings
    r_det = client.get(f"/api/offers/{oid}")
    assert r_det.status_code == 200
    det = r_det.json()
    assert det["domestic_street_krw"] == 360000
    assert det["savings_vs_domestic_krw"] == 360000 - det["landed_krw"]
    assert det["savings_vs_domestic_krw"] > 100000
    assert len(det["domestic_reports"]) == 1

    # Alert settings roundtrip
    save_alert_settings({"min_drop_pct": 5.0})
    assert get_alert_settings()["min_drop_pct"] == 5.0
