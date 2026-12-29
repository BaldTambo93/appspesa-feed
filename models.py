"""Schema unico normalizzato per il price feed di AppSpesa."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator


def utc_now_iso() -> str:
    """Timestamp ISO-8601 in UTC, es. 2026-12-27T10:00:00Z."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def build_item_id(chain_id: str, store_product_id: str, cap: str) -> str:
    """ID univoco nel formato {chainId}-{storeProductId}-{cap}."""
    return f"{chain_id}-{store_product_id}-{cap}"


class CatalogOfferItem(BaseModel):
    """Singola offerta di catalogo, indipendente dal supermercato di origine."""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    id: str
    storeProductId: str
    ean: str = ""
    name: str
    brand: str = "Marca del supermercato"
    category: str = "Altro"
    # Sottocategoria reale dal menu del supermercato (full_catalog); vuota in queries_only.
    subcategory: str = ""
    quantityLabel: str = ""
    unitPriceLabel: str = ""
    imageUrl: str = ""
    supermarketId: str
    supermarketName: str
    cap: str
    price: float = Field(ge=0)
    originalPrice: Optional[float] = None
    isPromo: bool = False
    promoLabel: str = ""
    productUrl: str = ""
    # Canale di origine: "online_and_store" per gli e-commerce, "flyer_only" per volantini/discount.
    channelType: str = "online_and_store"
    # True se il prodotto e' acquistabile con carrello online; False per volantini/discount.
    supportsOnlineCart: bool = True
    # Scadenza dell'offerta a volantino in formato ISO YYYY-MM-DD (vuota se non disponibile).
    validUntil: str = ""
    updatedAt: str = Field(default_factory=utc_now_iso)

    @field_validator("price", "originalPrice", mode="before")
    @classmethod
    def _coerce_price(cls, value):
        if value is None or value == "":
            return None
        if isinstance(value, str):
            value = value.replace("€", "").replace(" ", "").replace(",", ".")
        try:
            return round(float(value), 2)
        except (TypeError, ValueError):
            return None

    @field_validator("originalPrice")
    @classmethod
    def _original_must_be_higher(cls, value, info):
        """Il prezzo barrato ha senso solo se maggiore del prezzo attuale."""
        price = info.data.get("price")
        if value is not None and price is not None and value <= price + 0.004:
            return None
        return value

    @field_validator("name", "brand", "category", "subcategory", "promoLabel", "ean", "quantityLabel", "unitPriceLabel", "channelType", "validUntil", "productUrl", "imageUrl")
    @classmethod
    def _clean_strings(cls, value, info):
        value = (value or "").strip() if isinstance(value, str) else ""
        if info.field_name == "brand" and not value:
            return "Marca del supermercato"
        if info.field_name == "category" and not value:
            return "Altro"
        if info.field_name == "channelType" and not value:
            return "online_and_store"
        return value
