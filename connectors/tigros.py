"""Connettore Tigros Spesa Online (www.tigros.it/tigros-spesa-online).

Tigros usa la piattaforma EBSN (vedi connectors/ebsn.py):
  - CAP geolocalizzato -> /ebsn/api/warehouse-locator/search (punti vendita entro 30 km)
  - per il CAP 21021 il punto vendita più vicino è Tigros Angera (Via Milano 36, 21021 Angera)
    con servizio Tigros Drive; in alternativa Ispra, Pisano Alto Vergante, Besozzo...
  - ricerca prodotti: /ebsn/api/products?q=...&promo=true; da ospite il sito espone il prezzo
    solo per i prodotti in promozione (o dopo un accesso manuale nel profilo Chrome).

Se nessun punto vendita Tigros è raggiungibile dal CAP, setup_location imposta
`cap_not_covered = True`: main.py registra "CAP non coperto" e salta il connettore.
"""

from __future__ import annotations

from connectors.ebsn import EbsnConnector
from models import CatalogOfferItem


class TigrosConnector(EbsnConnector):
    chain_id = "tigros"
    chain_label = "Tigros"
    base_url = "https://www.tigros.it"
    homepage = "https://www.tigros.it/tigros-spesa-online"
    default_name_template = "Tigros - CAP {cap}"
    coverage_mode = "warehouse"
