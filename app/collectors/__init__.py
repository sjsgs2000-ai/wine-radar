"""Store collectors package."""

from app.collectors.base import BaseCollector, RawOffer
from app.collectors.shopify import ShopifyCollector, TownWineCollector
from app.collectors.woocommerce import WCellarCollector
from app.config import STORES, StoreConfig


def get_collector(store_code: str) -> BaseCollector:
    cfg: StoreConfig = STORES[store_code]
    if store_code == "townwine":
        return TownWineCollector(cfg)
    if cfg.platform == "woocommerce":
        return WCellarCollector(cfg)
    return ShopifyCollector(cfg)


__all__ = [
    "BaseCollector",
    "RawOffer",
    "ShopifyCollector",
    "TownWineCollector",
    "WCellarCollector",
    "get_collector",
]
