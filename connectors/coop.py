"""Connettore Coop Shop (www.coopshop.it).

Coop Shop usa la stessa piattaforma EBSN di Tigros (vedi connectors/ebsn.py):
  - CAP geolocalizzato -> verifica che il comune sia tra quelli serviti
    (/ebsn/api/geo/homedelivery-list-simple?home_delivery_only=false);
  - se il comune non è coperto (es. CAP 21021 Angera non è nell'elenco Coop e non
    ha punti vendita in citta'), setup_location imposta `cap_not_covered = True` e
    main.py salta il connettore con l'avviso "CAP non coperto", senza bloccare gli
    altri supermercati; per CAP 20121 (Milano) il connettore trova i punti vendita
    Coop in citta' (es. Coop Corso Lodi) e attiva il negozio;
  - se il CAP è coperto, individua il punto vendita Coop più vicino con
    /ebsn/api/warehouse-locator/search e cerca i prodotti con /ebsn/api/products.

Nota prezzi: da ospite l'API Coop Shop non restituisce prezzi ordinari (solo eventuali
promozioni). Per prezzi completi serve un accesso manuale dell'utente nel profilo Chrome
dedicato (`browser_profile_chrome`), che il connettore riutilizza automaticamente.
"""

from __future__ import annotations

from connectors.ebsn import EbsnConnector
from models import CatalogOfferItem


class CoopConnector(EbsnConnector):
    chain_id = "coop"
    chain_label = "Coop"
    base_url = "https://www.coopshop.it"
    homepage = "https://www.coopshop.it/"
    default_name_template = "Coop - CAP {cap}"
    prices_require_login = True
    # Copertura: comuni della lista "spesa a domicilio" oppure punto vendita Coop/CoopDrive
    # nella stessa citta' del CAP (es. 20121 Milano ha Coop Corso Lodi, Palmanova, Baggio;
    # 21021 Angera resta non coperto perche' non ha punti vendita in citta').
    coverage_mode = "home_delivery_cities_or_local_store"
