"""Base collector interface and RawOffer transfer object."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field

from app.config import StoreConfig


@dataclass
class RawOffer:
    store_code: str
    external_id: str
    raw_title: str
    url: str
    currency: str
    list_price_fx: float
    regular_price_fx: float | None = None
    in_stock: bool = True
    image_url: str | None = None
    vendor: str | None = None
    raw_type: str | None = None
    body_text: str | None = None
    tags: list[str] = field(default_factory=list)


class BaseCollector(ABC):
    def __init__(self, config: StoreConfig) -> None:
        self.config = config

    @abstractmethod
    async def fetch_offers(self, max_items: int = 60) -> list[RawOffer]:
        """Collect raw offers from the store."""
