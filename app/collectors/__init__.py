"""Store collectors package and platform factory."""

from app.collectors.base import BaseCollector, RawOffer
from app.collectors.cafe24 import Cafe24Collector
from app.collectors.hiddenwine import HiddenWineCollector
from app.collectors.imweb import ImwebCollector
from app.collectors.purpler import PurplerCollector
from app.collectors.shopify import ShopifyCollector, TownWineCollector
from app.collectors.woocommerce import WCellarCollector
from app.config import STORES, StoreConfig


def get_collector(store_code: str) -> BaseCollector:
    cfg: StoreConfig = STORES[store_code]
    if store_code == "townwine":
        return TownWineCollector(cfg)
    if cfg.platform == "woocommerce":
        return WCellarCollector(cfg)
    if cfg.platform == "hiddenwine":
        return HiddenWineCollector(cfg)
    if cfg.platform == "cafe24":
        return Cafe24Collector(cfg)
    if cfg.platform == "purpler":
        return PurplerCollector(cfg)
    if cfg.platform == "imweb":
        return ImwebCollector(cfg)
    return ShopifyCollector(cfg)


__all__ = [
    "BaseCollector",
    "RawOffer",
    "ShopifyCollector",
    "TownWineCollector",
    "WCellarCollector",
    "HiddenWineCollector",
    "Cafe24Collector",
    "ImwebCollector",
    "PurplerCollector",
    "get_collector",
]
