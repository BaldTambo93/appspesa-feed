"""TEMPLATE per aggiungere un nuovo supermercato italiano con store online.

Esempi di catene con e-commerce: Carrefour, Tigros, Coop, Bennet, Pam, Eurospin, MD, Lidl...
Ogni sito ha flussi diversi (CAP, indirizzo, negozio, login facoltativo): l'importante è
NON aggirare CAPTCHA/anti-bot e NON inserire credenziali nel codice. Se il sito blocca
l'automazione, `setup_location` deve ritornare False: main.py mostrerà `manual_hint()`
e lascerà che l'utente completi la scelta nel browser visibile (il profilo browser è
persistente, quindi cookie e sessione restano salvati tra un avvio e l'altro).

Passi rapidi:
  1. Copia questo file in connectors/<catena>.py e rinomina la classe.
  2. Imposta chain_id (minuscolo), chain_label, homepage, default_name_template.
  3. Aggiorna SELECTORS con i selettori reali del sito (controllali con DevTools).
  4. Implementa setup_location(): imposta CAP/negozio e ritorna True se pronto.
     Usa self.wait_visible(...), self.safe_click(...), self.human_pause(),
     self.human_type(...). Se un selettore non viene trovato chiama
     self.logger.issue(self.chain_id, "<step>", "<problema>", selector="...", url=page.url)
     e salva l'HTML con await self.save_debug_html(page, "<tag>").
  5. Implementa search_products(): naviga la ricerca, estrai i dati (DOM o API JSON usata
     dal frontend) e costruisci CatalogOfferItem. Per i campi derivati usa extraction.py:
     parse_price, normalize_unit_price_label, parse_quantity_label, compute_unit_price,
     guess_category, clean_brand, discount_percent, absolute_url.
  6. Registra la classe in connectors/__init__.py (CONNECTORS["<catena>"] = Classe).
  7. Aggiungi "<catena>" a enabled_connectors in config.json e lancia `python main.py`.
"""

from __future__ import annotations

from connectors.base import BaseConnector
from extraction import (
    absolute_url,
    clean_brand,
    compute_unit_price,
    discount_percent,
    guess_category,
    normalize_space,
    normalize_unit_price_label,
    parse_price,
    parse_quantity_label,
)
from models import CatalogOfferItem, build_item_id


class TemplateStoreConnector(BaseConnector):
    # --- Identità del connettore ---------------------------------------- #
    chain_id = "template"                                  # es. "carrefour"
    chain_label = "Template Store"                         # es. "Carrefour"
    base_url = "https://www.example-supermercato.it"
    homepage = "https://www.example-supermercato.it/spesa-online"
    default_name_template = "{chain_label} - CAP {cap}"
    # page_path = "supermercato"  # utile se il sito usa un header tipo X-PAGE-PATH

    # Selettori principali: tenerli tutti qui semplifica gli aggiornamenti.
    SELECTORS = {
        "cookie_reject": "button:has-text('Rifiuta')",
        "entry_cap_input": "input[name='cap']",
        "entry_submit": "button:has-text('Cerca')",
        "store_card": "[data-store-id]",
        "search_input": "input[type='search']",
        "product_card": "[data-product-id]",
        "product_name": "h3, .product-title",
        "product_price": ".price, [class*='price']",
    }

    # ------------------------------------------------------------------ #
    # Setup CAP / punto vendita
    # ------------------------------------------------------------------ #
    async def setup_location(self, page, cap: str) -> bool:
        """Apre il sito, imposta CAP/negozio e ritorna True se il contesto è pronto.

        Deve essere idempotente: se il negozio è già attivo (sessione salvata nel
        profilo browser) ritorna True senza rifare tutto.
        """
        self.cap = str(cap).strip()
        self.skip_manual = False
        try:
            await page.goto(self.homepage, wait_until="domcontentloaded", timeout=60000)
            await self.human_pause(2.0, 3.5)
            await self.dismiss_cookie_banner(page)

            # TODO 1: capire se il negozio è già attivo (es. nome negozio in header /
            # variabile JS / localStorage) e in tal caso aggiornare self.supermarket_name
            # e ritornare True.

            # TODO 2: inserire il CAP e selezionare il suggerimento / negozio.
            cap_input = await self.wait_visible(page, self.SELECTORS["entry_cap_input"], 8000)
            if cap_input is None:
                self.logger.issue(
                    self.chain_id,
                    "setup_location/campo_cap",
                    "Campo CAP non trovato nella pagina di ingresso",
                    selector=self.SELECTORS["entry_cap_input"],
                    url=page.url,
                )
                await self.save_debug_html(page, "setup_no_cap_input")
                return False

            await self.safe_click(cap_input)
            await cap_input.fill("")
            await self.human_type(cap_input, self.cap)
            await self.human_pause(1.0, 2.0)

            # TODO 3: selezionare il punto vendita / confermare.
            # Esempio: scegliere la card che contiene il CAP e cliccare "Conferma".
            store_card = await self.wait_visible(page, self.SELECTORS["store_card"], 12000)
            if store_card is None:
                self.logger.issue(
                    self.chain_id,
                    "setup_location/negozio",
                    f"Nessun punto vendita trovato per il CAP {self.cap}",
                    selector=self.SELECTORS["store_card"],
                    url=page.url,
                )
                await self.save_debug_html(page, "setup_no_store")
                return False

            await self.safe_click(store_card)
            await self.human_pause(1.0, 2.0)

            # TODO 4: verificare che il negozio sia attivo e valorizzare
            # self.supermarket_name (es. "Carrefour Market Via Roma - Angera") e
            # self._store_ready = True; ritornare True.
            # Se il sito blocca l'automazione (CAPTCHA, anti-bot, login) ritornare False:
            # ci pensa main.py a chiedere l'intervento manuale nel browser visibile.
            self.supermarket_name = f"{self.chain_label} - CAP {self.cap}"
            self._store_ready = False
            return False

        except Exception as exc:
            self.logger.error(f"[{self.chain_id}] Errore in setup_location: {type(exc).__name__}: {exc}")
            await self.save_debug_html(page, "setup_exception")
            return False

    # ------------------------------------------------------------------ #
    # Ricerca prodotti
    # ------------------------------------------------------------------ #
    async def search_products(self, page, query: str, max_items: int = 40) -> list[CatalogOfferItem]:
        """Cerca `query` sul sito e ritorna una lista di CatalogOfferItem."""
        query = normalize_space(query)
        if not query:
            return []
        items: list[CatalogOfferItem] = []
        try:
            # TODO 1: navigare la pagina di ricerca, ad esempio:
            # await page.goto(f"{self.base_url}/ricerca?q={quote(query)}", wait_until="domcontentloaded")
            # oppure digitare nel campo di ricerca del sito:
            # box = await self.wait_visible(page, self.SELECTORS["search_input"], 8000)
            # await self.safe_click(box); await box.fill(""); await self.human_type(box, query)
            # await box.press("Enter")
            await self.human_pause(1.5, 2.8)

            # TODO 2: attendere le schede prodotto.
            card = await self.wait_visible(page, self.SELECTORS["product_card"], 12000)
            if card is None:
                self.logger.issue(
                    self.chain_id,
                    "search_products/griglia",
                    f"Nessuna scheda prodotto trovata per '{query}'",
                    selector=self.SELECTORS["product_card"],
                    url=page.url,
                )
                await self.save_debug_html(page, f"search_no_cards_{query}")
                return []

            # TODO 3: estrarre i dati. Consigliato un unico page.evaluate() che ritorna
            # una lista di dict (nome, prezzo, prezzo originale, formato, immagine, link,
            # id prodotto, marca, categoria, ean), poi normalizzare in Python.
            raw_cards = await page.evaluate(
                """(sels) => {
                    const txt = e => (e ? (e.innerText || e.textContent || '') : '').replace(/\\s+/g, ' ').trim();
                    return Array.from(document.querySelectorAll(sels.product_card)).map(el => ({
                        id: el.getAttribute('data-product-id') || '',
                        name: txt(el.querySelector(sels.product_name)),
                        priceText: txt(el.querySelector(sels.product_price)),
                        href: (el.querySelector('a[href]') || {}).getAttribute ? el.querySelector('a[href]').getAttribute('href') : '',
                        img: (() => { const i = el.querySelector('img'); return i ? (i.getAttribute('src') || i.getAttribute('data-src') || '') : ''; })()
                    }));
                }""",
                self.SELECTORS,
            )

            for raw in raw_cards if isinstance(raw_cards, list) else []:
                product_id = normalize_space(str(raw.get("id") or ""))
                name = normalize_space(raw.get("name") or "")
                price = parse_price(raw.get("priceText"))
                if not product_id or not name or price is None or price <= 0:
                    continue

                # Esempio: prezzo barrato e promo (adattare all'estrattore reale).
                original_price = None
                pct = discount_percent(original_price, price)
                quantity_label = parse_quantity_label(name)

                items.append(
                    CatalogOfferItem(
                        id=build_item_id(self.chain_id, product_id, self.cap),
                        storeProductId=product_id,
                        ean="",  # compilare se il sito espone il barcode
                        name=name,
                        brand=clean_brand(raw.get("brand"), name),
                        category=guess_category(query=query, name=name, hint=raw.get("category")),
                        quantityLabel=quantity_label,
                        unitPriceLabel=normalize_unit_price_label(raw.get("unitPrice") or "")
                        or compute_unit_price(price, quantity_label),
                        imageUrl=absolute_url(self.base_url, raw.get("img") or ""),
                        supermarketId=self.chain_id,
                        supermarketName=self.supermarket_name,
                        cap=self.cap,
                        price=price,
                        originalPrice=original_price,
                        isPromo=original_price is not None,
                        promoLabel=f"-{pct}%" if pct >= 1 else "",
                        productUrl=absolute_url(self.base_url, raw.get("href") or ""),
                    )
                )
                if len(items) >= max_items:
                    break

            # Nota: se la pagina è molto dinamica o espone un'API JSON (come Esselunga),
            # conviene intercettare la risposta con page.expect_response(...) e leggere
            # i campi strutturati; il DOM resta un buon fallback.
            return items

        except Exception as exc:
            self.logger.error(f"[{self.chain_id}] Errore ricerca '{query}': {type(exc).__name__}: {exc}")
            await self.save_debug_html(page, f"search_exception_{query}")
            return []
