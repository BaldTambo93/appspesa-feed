"""Registro dei connettori supermercato disponibili.

Per aggiungere una nuova catena:
  1. copia connectors/template_new_store.py in connectors/<catena>.py
  2. implementa setup_location() e search_products()
  3. importa la classe qui sotto e aggiungila a CONNECTORS
  4. aggiungi "<catena>" a enabled_connectors in config.json
"""

from __future__ import annotations

from connectors.base import BaseConnector, CatalogCrawlError, LocationNotCoveredError, RunLogger
from connectors.bennet import BennetConnector
from connectors.carrefour import CarrefourConnector
from connectors.conad import ConadConnector
from connectors.coop import CoopConnector
from connectors.cosicomodo import CosicomodoConnector
from connectors.esselunga import EsselungaConnector
from connectors.pam import PamConnector
from connectors.tigros import TigrosConnector

CONNECTORS: dict[str, type[BaseConnector]] = {
    "conad": ConadConnector,
    "esselunga": EsselungaConnector,
    "tigros": TigrosConnector,
    "carrefour": CarrefourConnector,
    "coop": CoopConnector,
    "bennet": BennetConnector,
    "cosicomodo": CosicomodoConnector,
    "pam": PamConnector,
}

__all__ = ["BaseConnector", "CatalogCrawlError", "LocationNotCoveredError", "RunLogger", "CONNECTORS", "get_connector"]


def get_connector(name: str) -> type[BaseConnector] | None:
    """Ritorna la classe del connettore richiesto (o None se sconosciuto)."""
    return CONNECTORS.get((name or "").strip().lower())
