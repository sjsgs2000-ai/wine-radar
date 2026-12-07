"""Integration tests for WineRadar FastAPI endpoints."""

from fastapi.testclient import TestClient

import app.config as cfg
import app.database as db
from app.main import app


def test_tax_calculate_endpoint_and_health(tmp_path, monkeypatch):
    test_db = tmp_path / "test_wine.db"
    monkeypatch.setattr(cfg, "DATABASE_PATH", test_db)
    monkeypatch.setattr(db, "DATABASE_PATH", test_db)
    db.init_db(test_db)

    client = TestClient(app)

    res_health = client.get("/api/health")
    assert res_health.status_code == 200
    assert res_health.json()["status"] == "ok"

    res_calc = client.post(
        "/api/tax/calculate",
        json={
            "price_fx": 90,
            "currency": "EUR",
            "bottles": 1,
            "volume_ml_per_bottle": 750,
            "intl_shipping_fx": 20,
            "pricing_mode": "ex_tax",
            "fta_eligible": True,
            "card_fee_rate": 0.01,
            "winesearcher_usd": 140,
            "vivino_rating": 4.4,
        },
    )
    assert res_calc.status_code == 200
    body = res_calc.json()
    assert body["is_small_duty_exempt"] is True
    assert body["customs_duty_krw"] == 0
    assert body["vat_krw"] == 0
    assert body["evaluation"] is not None
    assert body["evaluation"]["buy_grade"] in ("S", "A", "B", "C")
