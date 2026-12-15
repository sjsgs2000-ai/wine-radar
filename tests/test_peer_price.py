from app.services.normalizer import peer_match_key
from app.services.recommender import PEER_MAX_PTS, _peer_points, evaluate_offer

PAUILLAC = "Bordeaux Pauillac France"


def test_peer_key_same_bottle_different_wording():
    a = peer_match_key("Chateau Lynch-Bages 2010", 2010, 750, PAUILLAC)
    b = peer_match_key("Château Lynch-Bages Pauillac 2010", 2010, 750, PAUILLAC)
    c = peer_match_key("CHÂTEAU LYNCH BAGES Grand Cru Classé 2010 Rouge", 2010, 750, PAUILLAC)
    assert a == b == c


def test_peer_key_keeps_distinct_wines_apart():
    grand_vin = peer_match_key("Chateau Lynch-Bages 2010", 2010, 750, PAUILLAC)
    assert peer_match_key("Echo de Lynch-Bages 2010", 2010, 750, PAUILLAC) != grand_vin
    assert peer_match_key("Chateau Lynch-Bages 2011", 2011, 750, PAUILLAC) != grand_vin
    assert peer_match_key("Chateau Lynch-Bages 2010", 2010, 1500, PAUILLAC) != grand_vin
    assert peer_match_key("Chateau Lynch-Bages Blanc 2010", 2010, 750, PAUILLAC) != grand_vin
    barolo = peer_match_key("Giacomo Conterno Barolo 2019", 2019, 750, "Piedmont Barolo Italy")
    barbaresco = peer_match_key("Giacomo Conterno Barbaresco 2019", 2019, 750, "Piedmont Barbaresco Italy")
    assert barolo != barbaresco
    assert peer_match_key("Chateau Margaux", 2015, 750, "Bordeaux Margaux France") is None  # too little left


def test_peer_curve():
    assert _peer_points(0.7) == PEER_MAX_PTS
    assert _peer_points(1.0) == 26.0
    assert abs(_peer_points(1.3) - 12.0) < 1e-9
    assert _peer_points(2.0) == 10.0
    assert _peer_points(0.9) > _peer_points(1.0) > _peer_points(1.1)


def test_peer_used_only_without_overseas_price():
    cheaper = evaluate_offer(landed_krw=80_000, benchmark_krw=None, peer_krw=100_000, peer_store="B몰")
    assert cheaper.price_basis == "peer"
    assert cheaper.peer_min_krw == 100_000 and cheaper.peer_store == "B몰"
    assert cheaper.provisional
    assert "B몰" in cheaper.reason and "저렴" in cheaper.reason

    pricier = evaluate_offer(landed_krw=120_000, benchmark_krw=None, peer_krw=100_000)
    assert pricier.price_score < cheaper.price_score

    verified = evaluate_offer(landed_krw=80_000, benchmark_krw=80_000, peer_krw=100_000)
    assert verified.price_basis == "overseas"
    assert verified.peer_min_krw is None
    assert verified.price_score > cheaper.price_score  # peer score never beats a verified one


def test_neighbouring_vintage_counts_less():
    same = evaluate_offer(landed_krw=80_000, benchmark_krw=None, peer_krw=100_000)
    near = evaluate_offer(landed_krw=80_000, benchmark_krw=None, peer_krw=100_000, peer_vintage=2019)
    assert 22.0 < near.price_score < same.price_score
    assert near.peer_vintage == 2019 and "2019 빈티지" in near.reason


def test_no_peer_falls_back():
    r = evaluate_offer(landed_krw=80_000, benchmark_krw=None)
    assert r.price_basis == "none" and r.price_score == 22.0
    d = evaluate_offer(landed_krw=80_000, benchmark_krw=None, domestic_krw=150_000)
    assert d.price_basis == "domestic"
