"""Connettore Esselunga a Casa (spesaonline.esselunga.it).

Flusso:
  1. Apre la home del supermercato e verifica l'indirizzo (CAP + via) tramite il modal
     "VERIFICA INDIRIZZO"; sceglie il servizio "Esselunga a casa" (consegna) e attende
     che il punto vendita risulti attivo nell'header.
  2. Per ogni query digita nel campo di ricerca del sito e intercetta la risposta JSON
     della ricerca (la stessa che alimenta la griglia risultati). Per i risultati oltre
     la prima pagina usa la stessa API dal contesto della pagina; in ultima istanza
     legge le schede prodotto direttamente dal DOM.

La scelta del servizio in modalità ospite è protetta da reCAPTCHA (azione
"power_guest_session"): il connettore NON tenta alcun bypass. Se il sito non attiva il
punto vendita, `setup_location` ritorna False e main.py chiede di completare la verifica
nel browser visibile (eventualmente accedendo con un account e "Ricordami").
Senza punto vendita attivo la ricerca funziona comunque, ma i prezzi potrebbero non
essere quelli specifici del CAP: il log lo segnala.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from urllib.parse import quote

from connectors.base import BaseConnector, CatalogCrawlError
from extraction import (
    absolute_url,
    clean_brand,
    compute_unit_price,
    discount_percent,
    fold,
    guess_category,
    normalize_space,
    normalize_unit_price_label,
    parse_price,
    parse_quantity_label,
    slugify,
)
from models import CatalogOfferItem, build_item_id


def _to_float(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            f = float(value)
        except (TypeError, ValueError):
            return None
        if f != f:
            return None
        return f
    return parse_price(value)


class EsselungaConnector(BaseConnector):
    chain_id = "esselunga"
    chain_label = "Esselunga"
    base_url = "https://spesaonline.esselunga.it"
    homepage = "https://spesaonline.esselunga.it/commerce/nav/supermercato/home"
    default_name_template = "Esselunga a Casa - CAP {cap}"
    page_path = "supermercato"
    search_api = "/commerce/resources/search/facet"

    # Se un selettore smette di funzionare, aggiornalo qui.
    SELECTORS = {
        "search_input": "#searchTextBox",
        "postcode_input": "#postcode",
        "street_input": "#streetCtrl",
        "street_options": "#streetPanel li[role='option']",
        "service_home_button": "button[aria-label='Esselunga a casa']",
        "services_container": ".services-available",
        "product_card": ".el-product-card-c",
    }

    def manual_hint(self) -> str:
        return (
            f"Esselunga: la selezione automatica del punto vendita non è andata a buon fine\n"
            f"(il sito può richiedere una verifica reCAPTCHA o un accesso).\n"
            f"Nel browser aperto completa a mano:\n"
            f"  1) clicca 'VERIFICA INDIRIZZO' in alto, inserisci il CAP {self.cap} e scegli una via;\n"
            f"  2) clicca 'CERCA' e poi 'Consegna con ESSELUNGA A CASA' (oppure il servizio che preferisci);\n"
            f"  3) se compare una verifica o un login, completali manualmente (con 'Ricordami' resti collegato\n"
            f"     anche ai prossimi avvii perché il profilo browser è salvato);\n"
            f"  4) attendi che in alto compaia l'indirizzo di consegna, poi torna qui."
        )

    # ------------------------------------------------------------------ #
    # Stato punto vendita
    # ------------------------------------------------------------------ #
    async def check_location(self, page) -> bool:
        try:
            data = await page.evaluate(
                """() => {
                    const txt = e => (e.innerText || '').replace(/\\s+/g, ' ').trim();
                    const vis = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
                    const nodes = Array.from(document.querySelectorAll('button, a')).filter(e =>
                        vis(e) && !e.closest('.remodal-wrapper, .remodal, [role="dialog"], .modal, .uk-modal, .uk-offcanvas')
                    );
                    const labels = nodes.map(txt).filter(t =>
                        /^(Consegna|Ritiro|Ritira|Clicca e Vai)\\b/i.test(t) &&
                        !/Restrizioni/i.test(t) &&
                        t.length <= 90 && /\\d/.test(t)
                    );
                    return {label: labels[0] || null, url: location.href};
                }"""
            )
        except Exception:
            return False
        label = normalize_space((data or {}).get("label") or "")
        if not label:
            self._store_ready = False
            return False
        clean = re.sub(r"^(Consegna|Ritiro|Ritira|Clicca e Vai)\s+", "", label, flags=re.IGNORECASE).strip()
        self.supermarket_name = f"Esselunga a Casa - {clean}" if clean else "Esselunga a Casa"
        self._store_ready = True
        return True

    async def _reset_site_state(self, page) -> None:
        """Azzera la sessione/negozio Esselunga (cookie) per riselezionare il CAP.

        Mantiene solo i cookie di consenso; la homepage torna allo stato iniziale
        con il pulsante "VERIFICA INDIRIZZO" e il flusso di setup normale.
        """
        keep = {"didomi_dcs", "euconsent-v2", "OptanonConsent", "OptanonAlertBoxClosed", "CookieConsent"}
        cleared = 0
        try:
            cookies = await page.context.cookies()
            for cookie in cookies:
                domain = str(cookie.get("domain") or "")
                name = str(cookie.get("name") or "")
                if "esselunga.it" not in domain or name in keep:
                    continue
                try:
                    await page.context.clear_cookies(name=name, domain=domain)
                    cleared += 1
                except Exception:
                    pass
            if cleared:
                self.logger.info(f"[esselunga] Stato punto vendita azzerato ({cleared} cookie) per selezionare il CAP {self.cap}...")
        except Exception as exc:
            self.logger.warn(f"[esselunga] Reset stato punto vendita non riuscito: {type(exc).__name__}: {exc}")

    # ------------------------------------------------------------------ #
    # Setup CAP / indirizzo / punto vendita
    # ------------------------------------------------------------------ #
    async def setup_location(self, page, cap: str) -> bool:
        self.cap = str(cap).strip()
        self.skip_manual = False
        self._store_ready = False
        try:
            self.logger.info(f"[esselunga] Apertura {self.homepage} e verifica CAP {self.cap}...")
            resp = await page.goto(self.homepage, wait_until="domcontentloaded", timeout=90000)
            await self.human_pause(2.5, 4.0)

            if resp is not None and resp.status >= 400:
                self.logger.issue(
                    self.chain_id,
                    "setup_location/homepage",
                    f"La homepage ha risposto HTTP {resp.status}",
                    selector=self.SELECTORS["search_input"],
                    url=page.url,
                )
                self.skip_manual = self.headless
                await self.save_debug_html(page, "homepage_http_error")
                return False

            await self.dismiss_cookie_banner(page)
            await self.human_pause(1.0, 1.8)

            if getattr(self, "force_relocation", False):
                # Multi-CAP: il browser condivide i cookie tra i CAP; azzeriamo la sessione
                # per far ricomparire "VERIFICA INDIRIZZO" e selezionare il CAP richiesto.
                await self._reset_site_state(page)
                try:
                    await page.goto(self.homepage, wait_until="domcontentloaded", timeout=90000)
                    await self.human_pause(2.5, 4.0)
                    await self.dismiss_cookie_banner(page)
                    await self.human_pause(1.0, 1.8)
                except Exception as exc:
                    self.logger.warn(f"[esselunga] Ricaricamento homepage dopo reset non riuscito: {type(exc).__name__}: {exc}")

            if await self.check_location(page):
                if getattr(self, "force_relocation", False):
                    self.logger.warn(
                        f"[esselunga] Punto vendita ancora attivo dopo il reset ({self.supermarket_name}): "
                        f"potrebbe non corrispondere al CAP {self.cap}."
                    )
                else:
                    self.logger.info(f"[esselunga] Punto vendita già attivo: {self.supermarket_name}")
                    return True

            # 1) Apre il modal "VERIFICA INDIRIZZO"
            clicked_verify = None
            try:
                clicked_verify = await page.evaluate(
                    """() => {
                        const els = Array.from(document.querySelectorAll('button, a')).filter(e =>
                            (e.offsetWidth || e.offsetHeight) && /(VERIFICA|AGGIUNGI)\\s+INDIRIZZO/i.test(e.innerText || '')
                        );
                        if (els.length) {
                            els[0].click();
                            return (els[0].innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 60);
                        }
                        return null;
                    }"""
                )
            except Exception:
                clicked_verify = None
            if not clicked_verify:
                self.logger.issue(
                    self.chain_id,
                    "setup_location/pulsante_indirizzo",
                    "Pulsante 'VERIFICA INDIRIZZO' non trovato nell'header",
                    selector="button:has-text('VERIFICA INDIRIZZO')",
                    url=page.url,
                )
                await self.save_debug_html(page, "setup_no_verify_button")
                return False

            postcode = await self.wait_visible(page, self.SELECTORS["postcode_input"], 7000)
            if postcode is None:
                self.logger.issue(
                    self.chain_id,
                    "setup_location/campo_cap",
                    "Campo CAP (#postcode) non comparso nel modal di verifica indirizzo",
                    selector=self.SELECTORS["postcode_input"],
                    url=page.url,
                )
                await self.save_debug_html(page, "setup_no_postcode")
                return False

            await self.safe_click(postcode)
            await self.human_pause(0.3, 0.7)
            await postcode.fill("")
            await self.human_type(postcode, self.cap)
            await self.human_pause(1.2, 2.0)

            # 2) Via: il sito propone le vie del CAP; ne scegliamo una qualsiasi.
            street = await self.wait_visible(page, self.SELECTORS["street_input"], 6000)
            if street is None:
                self.logger.issue(
                    self.chain_id,
                    "setup_location/campo_via",
                    "Campo via (#streetCtrl) non trovato nel modal di verifica indirizzo",
                    selector=self.SELECTORS["street_input"],
                    url=page.url,
                )
                await self.save_debug_html(page, "setup_no_street")
                return False

            await self.safe_click(street)
            await self.human_pause(0.5, 1.0)
            option_sel = self.SELECTORS["street_options"]
            option = await self.wait_visible(page, option_sel, 2200)
            if option is None:
                await self.human_type(street, "via")
                option = await self.wait_visible(page, option_sel, 5000)
            if option is None:
                try:
                    await street.fill("")
                    await self.human_type(street, "a")
                except Exception:
                    pass
                option = await self.wait_visible(page, option_sel, 5000)
            if option is None:
                self.logger.issue(
                    self.chain_id,
                    "setup_location/suggerimenti_via",
                    f"Nessun suggerimento via comparso per il CAP {self.cap} (CAP non coperto o selettore opzioni cambiato)",
                    selector=option_sel,
                    url=page.url,
                )
                await self.save_debug_html(page, "setup_no_street_options")
                return False

            await self.human_pause(0.3, 0.8)
            await self.safe_click(option)
            await self.human_pause(0.8, 1.5)

            # 3) CERCA -> elenco servizi disponibili per il CAP
            clicked_search = False
            try:
                clicked_search = await page.evaluate(
                    """() => {
                        const btns = Array.from(document.querySelectorAll('.remodal-wrapper button')).filter(b => {
                            if (!b.offsetParent) return false;
                            const t = ((b.innerText || '') + ' ' + (b.getAttribute('aria-label') || '')).toLowerCase();
                            return t.includes('cerca');
                        });
                        if (btns.length) { btns[btns.length - 1].click(); return true; }
                        return false;
                    }"""
                )
            except Exception:
                clicked_search = False
            if not clicked_search:
                try:
                    await street.press("Enter")
                except Exception:
                    self.logger.issue(
                        self.chain_id,
                        "setup_location/pulsante_cerca",
                        "Pulsante CERCA del modal indirizzo non trovato",
                        selector=".remodal-wrapper button:has-text('Cerca')",
                        url=page.url,
                    )
                    await self.save_debug_html(page, "setup_no_search_button")
                    return False

            service = await self.wait_visible(page, self.SELECTORS["service_home_button"], 13000)
            service_label = "Esselunga a casa"
            if service is None:
                other = await self.wait_visible(page, f"{self.SELECTORS['services_container']} button", 2500)
                if other is None:
                    modal_text = ""
                    try:
                        modal = page.locator(".remodal-wrapper >> visible=true")
                        if await modal.count() > 0:
                            modal_text = normalize_space(await modal.first.inner_text())[:2500]
                        else:
                            modal_text = normalize_space(await page.locator("body").inner_text())[:2500]
                    except Exception:
                        pass
                    if re.search(
                        r"non (?:è )?copert|non (?:è )?attiv|non disponibil|nessun servizio|servizio non|non riusciamo",
                        fold(modal_text),
                    ):
                        self.logger.warn(
                            f"[esselunga] Il CAP {self.cap} non risulta coperto da nessun servizio Esselunga (o tutti i servizi sono momentaneamente non disponibili)."
                        )
                        self.skip_manual = True
                    else:
                        self.logger.issue(
                            self.chain_id,
                            "setup_location/servizi_disponibili",
                            "Pulsanti dei servizi disponibili non comparsi dopo la verifica indirizzo",
                            selector=self.SELECTORS["service_home_button"],
                            url=page.url,
                        )
                        await self.save_debug_html(page, "setup_no_services")
                    return False
                service = other
                try:
                    service_label = normalize_space(await other.inner_text())[:60]
                except Exception:
                    service_label = "servizio disponibile"

            await self.human_pause(0.5, 1.0)
            self.logger.info(f"[esselunga] Servizio selezionato: {service_label}")
            await self.safe_click(service)

            # 4) Attende che il servizio attivi il punto vendita (può ricaricare la home)
            deadline = time.monotonic() + 24.0
            while time.monotonic() < deadline:
                await asyncio.sleep(1.0)
                try:
                    if await self.check_location(page):
                        self.logger.info(f"[esselunga] Punto vendita attivo: {self.supermarket_name}")
                        return True
                except Exception:
                    # navigazione in corso
                    continue

            self.logger.warn(
                "[esselunga] La scelta del servizio non ha attivato il punto vendita: possibile verifica "
                "reCAPTCHA/anti-bot del sito (nessun bypass tentato). Se nell'header compare già l'indirizzo "
                "di consegna, aggiornare il rilevamento in EsselungaConnector.check_location()."
            )
            await self.save_debug_html(page, "setup_service_not_activated")
            return False

        except Exception as exc:
            self.logger.error(f"[esselunga] Errore durante setup_location: {type(exc).__name__}: {exc}")
            # Errore di rete/timeout: non ha senso bloccare il run in attesa di input manuale.
            self.skip_manual = True
            try:
                await self.save_debug_html(page, "setup_exception")
            except Exception:
                pass
            return False

    # ------------------------------------------------------------------ #
    # Ricerca prodotti
    # ------------------------------------------------------------------ #
    def _search_url(self, query: str) -> str:
        return f"{self.base_url}/commerce/nav/supermercato/store/ricerca/{quote(query, safe='')}"

    async def _fetch_facet(self, page, query: str, start: int, length: int) -> tuple[int, list[dict], int | None]:
        """Chiama la stessa API JSON usata dal frontend, dal contesto della pagina."""
        try:
            result = await page.evaluate(
                """async ({query, start, length, pagePath, api}) => {
                    try {
                        const r = await fetch(api, {
                            method: 'POST',
                            credentials: 'include',
                            headers: {
                                'Content-Type': 'application/json',
                                'Accept': 'application/json, text/plain, */*',
                                'X-PAGE-PATH': pagePath
                            },
                            body: JSON.stringify({
                                query: query, start: start, length: length,
                                isLargeQuerySearch: true, filters: [], rmtCookieAllowed: false
                            })
                        });
                        let data = null;
                        try { data = await r.json(); } catch (e) { data = null; }
                        return {status: r.status, data: data};
                    } catch (e) {
                        return {status: 0, error: String(e)};
                    }
                }""",
                {"query": query, "start": start, "length": length, "pagePath": self.page_path, "api": self.search_api},
            )
        except Exception:
            return 0, [], None
        if not isinstance(result, dict):
            return 0, [], None
        status = int(result.get("status") or 0)
        data = result.get("data")
        if status == 200 and isinstance(data, dict):
            disp = data.get("displayables") if isinstance(data.get("displayables"), dict) else {}
            entities = disp.get("entities") if isinstance(disp.get("entities"), list) else []
            row_count = disp.get("rowCount")
            try:
                row_count = int(row_count) if row_count is not None else None
            except (TypeError, ValueError):
                row_count = None
            return status, entities, row_count
        return status, [], None

    async def search_products(self, page, query: str, max_items: int = 40) -> list[CatalogOfferItem]:
        query = normalize_space(query)
        if not query:
            return []
        try:
            # Se la pagina non è quella del sito, riparte dalla home.
            if not str(page.url or "").startswith(self.base_url):
                await page.goto(self.homepage, wait_until="domcontentloaded", timeout=90000)
                await self.human_pause(2.5, 4.0)
                await self.dismiss_cookie_banner(page)

            entities: list[dict] = []
            row_count: int | None = None
            got_via_ui = False

            # 1) Ricerca dalla UI del sito, intercettando la risposta JSON della griglia.
            box = await self.wait_visible(page, self.SELECTORS["search_input"], 8000)
            if box is not None:
                try:
                    await self.safe_click(box)
                    await box.fill("")
                    await self.human_pause(0.2, 0.5)
                    await self.human_type(box, query)
                    await self.human_pause(0.3, 0.8)

                    q_lower = query.casefold()

                    def _is_facet_response(resp) -> bool:
                        if resp.request.method != "POST":
                            return False
                        if not resp.url.split("?")[0].endswith(self.search_api):
                            return False
                        try:
                            body = json.loads(resp.request.post_data or "{}")
                            return normalize_space(str(body.get("query", ""))).casefold() == q_lower and int(body.get("start", 0)) == 0
                        except Exception:
                            return True

                    async with page.expect_response(_is_facet_response, timeout=30000) as response_info:
                        await box.press("Enter")
                    response = await response_info.value
                    try:
                        data = await response.json()
                    except Exception:
                        data = None
                    if isinstance(data, dict):
                        disp = data.get("displayables") if isinstance(data.get("displayables"), dict) else {}
                        ents = disp.get("entities") if isinstance(disp.get("entities"), list) else []
                        entities = ents or []
                        rc = disp.get("rowCount")
                        try:
                            row_count = int(rc) if rc is not None else None
                        except (TypeError, ValueError):
                            row_count = None
                        got_via_ui = True
                except Exception as exc:
                    self.logger.issue(
                        self.chain_id,
                        "search_products/risposta_ricerca",
                        f"Risposta di ricerca non intercettata dalla UI per '{query}' ({type(exc).__name__}); uso il fallback API.",
                        selector=self.SELECTORS["search_input"],
                        url=page.url,
                    )
            else:
                self.logger.issue(
                    self.chain_id,
                    "search_products/campo_ricerca",
                    "Campo di ricerca #searchTextBox non trovato",
                    selector=self.SELECTORS["search_input"],
                    url=page.url,
                )

            await self.human_pause(0.7, 1.4)

            # 2) Fallback / paginazione tramite la stessa API della ricerca (nel contesto della pagina).
            if not entities:
                status, ents, rc = await self._fetch_facet(page, query, 0, min(20, max_items))
                if status == 200 and ents:
                    entities = ents
                    row_count = rc
                    got_via_ui = True  # dati ottenuti comunque dall'API della ricerca
                elif status not in (200, 204):
                    self.logger.issue(
                        self.chain_id,
                        "search_products/api_ricerca",
                        f"API ricerca non raggiungibile dal contesto pagina (HTTP {status}) per '{query}'",
                        selector=f"fetch POST {self.search_api}",
                        url=page.url,
                    )

            if entities:
                while len(entities) < max_items and (row_count is None or len(entities) < row_count):
                    start = len(entities)
                    chunk = min(20, max_items - len(entities))
                    status, ents, rc = await self._fetch_facet(page, query, start, chunk)
                    if rc is not None:
                        row_count = rc
                    if status != 200 or not ents:
                        if status not in (200, 204):
                            self.logger.issue(
                                self.chain_id,
                                "search_products/api_paginazione",
                                f"Paginazione API ricerca fallita (HTTP {status}, start={start}) per '{query}'",
                                selector=f"fetch POST {self.search_api}",
                                url=page.url,
                            )
                        break
                    entities.extend(ents)
                    if len(ents) < chunk:
                        break
                    await self.human_pause(0.4, 0.9)

            items: list[CatalogOfferItem] = []
            skipped = 0
            if entities:
                seen_codes: set[str] = set()
                for entity in entities:
                    if not isinstance(entity, dict):
                        continue
                    if entity.get("outOfStock") is True:
                        skipped += 1
                        continue
                    item = self._entity_to_item(entity, query)
                    if item is None:
                        skipped += 1
                        continue
                    if item.id in seen_codes:
                        continue
                    seen_codes.add(item.id)
                    items.append(item)
                    if len(items) >= max_items:
                        break
                if skipped:
                    self.logger.info(f"[esselunga] '{query}': {skipped} prodotti non validi/esauriti ignorati.")

            if not items:
                # Se la UI/API ha risposto con zero risultati è una ricerca vuota legittima.
                if got_via_ui and row_count == 0:
                    self.logger.info(f"[esselunga] '{query}': nessun risultato.")
                    return []
                if not entities:
                    # 3) Ultimo fallback: parsing diretto delle schede prodotto dal DOM.
                    items = await self._dom_fallback_search(page, query, max_items)
            return items

        except Exception as exc:
            self.logger.error(f"[esselunga] Errore ricerca '{query}': {type(exc).__name__}: {exc}")
            await self.save_debug_html(page, f"search_exception_{query}")
            return []

    # ------------------------------------------------------------------ #
    # Conversione entità API -> CatalogOfferItem
    # ------------------------------------------------------------------ #
    def _entity_to_item(self, entity: dict, query: str) -> CatalogOfferItem | None:
        code = normalize_space(str(entity.get("code") or entity.get("productId") or ""))
        name = normalize_space(entity.get("description") or entity.get("name") or "")
        if not code or not name:
            return None

        price_full = _to_float(entity.get("price"))
        price_disc = _to_float(entity.get("discountedPrice"))
        current = price_disc if (price_disc is not None and price_disc > 0) else price_full
        if current is None or current <= 0:
            return None
        current = round(current, 2)

        original: float | None = None
        if price_full is not None and price_full > current + 0.005:
            original = round(price_full, 2)

        promotions = entity.get("promotionsDetail")
        promotions = promotions if isinstance(promotions, list) else []
        promo_texts: list[str] = []
        for promo in promotions:
            if isinstance(promo, dict):
                text = normalize_space(promo.get("description") or promo.get("promoDescription") or promo.get("promoType") or "")
            elif isinstance(promo, str):
                text = normalize_space(promo)
            else:
                text = ""
            if text:
                promo_texts.append(text)

        promo_message = ""
        values = entity.get("values")
        if isinstance(values, list):
            for value in values:
                if isinstance(value, dict) and str(value.get("messageType") or "").upper() == "PROMO":
                    promo_message = normalize_space(value.get("text") or "")
                    if promo_message:
                        break

        pct = discount_percent(original, current)
        is_promo = original is not None or bool(promo_texts) or bool(promo_message)
        if pct >= 1:
            promo_label = f"-{pct}%"
            if any("sottocosto" in fold(t) for t in promo_texts):
                promo_label = f"Sottocosto {promo_label}"
        elif promo_texts:
            promo_label = promo_texts[0][:80]
        elif promo_message:
            promo_label = "Promozione"
        else:
            promo_label = ""

        brand = clean_brand(entity.get("brand"), name)
        quantity_label = parse_quantity_label(name)
        unit_price_label = normalize_unit_price_label(entity.get("label") or "")
        if not unit_price_label:
            unit_price_label = normalize_unit_price_label(entity.get("fullUnitPriceLabel") or "")
        if not unit_price_label:
            unit_price_label = compute_unit_price(current, quantity_label)

        image_url = normalize_space(entity.get("imageURL") or "")
        if not image_url:
            images = entity.get("images")
            if isinstance(images, list) and images and isinstance(images[0], dict):
                image_url = normalize_space(images[0].get("big") or images[0].get("medium") or images[0].get("small") or "")

        slug = normalize_space(entity.get("sanitizeDescription") or "") or slugify(name)
        product_url = f"{self.base_url}/commerce/nav/supermercato/store/prodotto/{code}/{slug}"
        ean = normalize_space(str(entity.get("barcode") or ""))
        category = guess_category(query=query, name=name)

        return CatalogOfferItem(
            id=build_item_id(self.chain_id, code, self.cap),
            storeProductId=code,
            ean=ean,
            name=name,
            brand=brand,
            category=category,
            quantityLabel=quantity_label,
            unitPriceLabel=unit_price_label,
            imageUrl=image_url,
            supermarketId=self.chain_id,
            supermarketName=self.supermarket_name,
            cap=self.cap,
            price=current,
            originalPrice=original,
            isPromo=is_promo,
            promoLabel=promo_label,
            productUrl=product_url,
        )

    # ------------------------------------------------------------------ #
    # Fallback: parsing diretto delle schede prodotto dal DOM
    # ------------------------------------------------------------------ #
    async def _dom_fallback_search(self, page, query: str, max_items: int) -> list[CatalogOfferItem]:
        try:
            if "/ricerca/" not in str(page.url or ""):
                box = await self.wait_visible(page, self.SELECTORS["search_input"], 4000)
                if box is not None:
                    try:
                        await self.safe_click(box)
                        await box.fill("")
                        await self.human_type(box, query)
                        await box.press("Enter")
                    except Exception:
                        pass
                else:
                    try:
                        await page.goto(self._search_url(query), wait_until="domcontentloaded", timeout=60000)
                    except Exception:
                        pass
                await self.human_pause(2.2, 3.5)

            cards = await self.wait_visible(page, self.SELECTORS["product_card"], 12000)
            if cards is None:
                self.logger.issue(
                    self.chain_id,
                    "search_products/fallback_dom",
                    f"Nessuna scheda prodotto visibile per '{query}' (né API né DOM hanno restituito risultati)",
                    selector=self.SELECTORS["product_card"],
                    url=page.url,
                )
                await self.save_debug_html(page, f"search_no_cards_{query}")
                return []

            self.logger.issue(
                self.chain_id,
                "search_products/fallback_dom",
                f"Ricerca '{query}' ottenuta tramite parsing DOM di fallback: verificare i selettori se i prezzi risultano incompleti.",
                selector=self.SELECTORS["product_card"],
                url=page.url,
            )
            raw_cards = await page.evaluate(
                """() => {
                    const txt = e => (e ? (e.innerText || e.textContent || '') : '').replace(/\\s+/g, ' ').trim();
                    const vis = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
                    const cards = Array.from(document.querySelectorAll('.el-product-card-c')).filter(vis);
                    return cards.map(el => {
                        const a = el.querySelector('h3 a[href]') || el.querySelector('a[href*="/prodotto/"]');
                        const name = (a && (a.getAttribute('title') || txt(a))) || txt(el.querySelector('h3'));
                        const href = a ? (a.getAttribute('href') || '') : '';
                        const imgEl = el.querySelector('img');
                        const img = imgEl ? (imgEl.getAttribute('src') || imgEl.getAttribute('data-src') || '') : '';
                        const idm = (el.id || '').match(/^\\d+$/) || href.match(/prodotto\\/(\\d+)/);
                        const priceCands = [];
                        for (const n of el.querySelectorAll('[class*="price"], [class*="prezzo"]')) {
                            if (!vis(n)) continue;
                            const t = txt(n);
                            if (/^(€\\s*)?\\d+[.,]\\d{2}\\s*€?$/.test(t)) priceCands.push(t);
                        }
                        const amounts = txt(el).match(/\\d+[.,]\\d{2}\\s*€|€\\s*\\d+[.,]\\d{2}/g) || [];
                        return {
                            id: idm ? String(idm[1] || idm[0]) : '',
                            name: name,
                            href: href,
                            img: img,
                            priceCands: Array.from(new Set(priceCands)),
                            amounts: Array.from(new Set(amounts))
                        };
                    });
                }"""
            )
        except Exception as exc:
            self.logger.error(f"[esselunga] Errore nel fallback DOM per '{query}': {type(exc).__name__}: {exc}")
            return []

        items: list[CatalogOfferItem] = []
        seen: set[str] = set()
        for raw in raw_cards if isinstance(raw_cards, list) else []:
            try:
                code = normalize_space(str(raw.get("id") or ""))
                name = normalize_space(raw.get("name") or "")
                if not code or not name:
                    continue
                price_values = [parse_price(p) for p in (raw.get("priceCands") or [])]
                price_values = sorted({p for p in price_values if p is not None and p > 0})
                original: float | None = None
                if len(price_values) >= 2:
                    current = price_values[0]
                    if price_values[-1] > current + 0.005:
                        original = price_values[-1]
                elif price_values:
                    current = price_values[0]
                else:
                    amounts = [parse_price(p) for p in (raw.get("amounts") or [])]
                    amounts = [p for p in amounts if p is not None and p > 0]
                    if not amounts:
                        continue
                    current = min(amounts)
                if not current or current <= 0:
                    continue
                item_id = build_item_id(self.chain_id, code, self.cap)
                if item_id in seen:
                    continue
                seen.add(item_id)

                quantity_label = parse_quantity_label(name)
                pct = discount_percent(original, current)
                promo_label = f"-{pct}%" if pct >= 1 else ("Promozione" if original else "")
                href = normalize_space(raw.get("href") or "")
                product_url = absolute_url(self.base_url, href) if href else (
                    f"{self.base_url}/commerce/nav/supermercato/store/prodotto/{code}/{slugify(name)}"
                )
                items.append(
                    CatalogOfferItem(
                        id=item_id,
                        storeProductId=code,
                        ean="",
                        name=name,
                        brand=clean_brand("", name),
                        category=guess_category(query=query, name=name),
                        quantityLabel=quantity_label,
                        unitPriceLabel=compute_unit_price(current, quantity_label),
                        imageUrl=normalize_space(raw.get("img") or ""),
                        supermarketId=self.chain_id,
                        supermarketName=self.supermarket_name,
                        cap=self.cap,
                        price=current,
                        originalPrice=original,
                        isPromo=original is not None,
                        promoLabel=promo_label,
                        productUrl=product_url,
                    )
                )
                if len(items) >= max_items:
                    break
            except Exception:
                continue
        if not items:
            self.logger.issue(
                self.chain_id,
                "search_products/fallback_dom_parsing",
                f"Nessuna offerta valida ottenuta dal parsing DOM per '{query}'",
                selector=self.SELECTORS["product_card"],
                url=page.url,
            )
        return items

    # ------------------------------------------------------------------ #
    # Full catalog: scoperta categorie e scansione completa
    # ------------------------------------------------------------------ #
    _MENU_BLOCKLIST = re.compile(
        r"(buone-feste|menu-delle-feste|specialita-di-natale|casa-in-festa|idee-regalo|aspettando|"
        r"ultime-occasioni|i-nostri-marchi|esselunga|naturama|^bio$|natura-matura|equilibrio|"
        r"esselunga-top|cucina-esselunga|elisenda|sushi|sfarinati|per-chi-ama|offerte|promozioni|"
        r"premio|concorso|collezione|bollini|raccolta|volantino|speciale|regalo|feste|natale|epifania|novit|"
        # Menu trasversali/marche che duplicano prodotti gia' presenti nei reparti:
        r"biologic|vegetarian|vegan|senza-glutine|senza-lattosio|top-brand|^smart$|fidaty|"
        r"^catalogo$|buono-acquisto|le-grazie|cassette-frutta|scolastic|saldo|outlet|"
        r"black-friday|cyber|pasqua|halloween|estate|inverno|primavera|autunno|festa|regal)",
        re.IGNORECASE,
    )

    async def _menu_links(self, page) -> list[dict]:
        raw = await page.evaluate(
            """() => {
                const seen = new Set();
                const out = [];
                document.querySelectorAll('a[href*="/commerce/nav/supermercato/store/menu/"]').forEach(a => {
                    const href = a.getAttribute('href') || '';
                    const m = href.match(/\\/store\\/menu\\/(\\d+)\\/([^/?#]+)/);
                    if (!m || seen.has(m[1])) return;
                    const text = (a.innerText || a.textContent || '').replace(/\\s+/g, ' ').trim();
                    if (!text) return;
                    const vis = !!(a.offsetWidth || a.offsetHeight || a.getClientRects().length);
                    seen.add(m[1]);
                    out.push({id: m[1], slug: m[2], name: text, href: href, vis: vis});
                });
                return out;
            }"""
        )
        return [x for x in (raw or []) if isinstance(x, dict)]

    async def discover_categories(self, page) -> list[dict]:
        """Scopre i reparti (menu di primo livello) e le relative sottocategorie dal menu Esselunga."""
        try:
            cur = str(page.url or "")
            if not cur.startswith(self.base_url) or "/store/home" not in cur:
                await page.goto(self.homepage, wait_until="domcontentloaded", timeout=90000)
                await self.human_pause(2.5, 4.0)
                await self.dismiss_cookie_banner(page)
                await self.human_pause(1.0, 1.8)
        except Exception as exc:
            self.logger.warn(f"[esselunga] discover_categories: home non raggiungibile ({type(exc).__name__}: {exc}).")
            return []
        links = await self._menu_links(page)
        tops: list[dict] = []
        seen_top: set[str] = set()
        for link in links:
            tid = str(link.get("id") or "")
            slug = str(link.get("slug") or "")
            if not tid or tid in seen_top or self._MENU_BLOCKLIST.search(slug):
                continue
            seen_top.add(tid)
            tops.append(link)
        self.logger.info(f"[esselunga] Reparti di primo livello trovati nel menu: {len(tops)}.")

        filters = [fold(str(f)) for f in (getattr(self, "category_filter", None) or []) if str(f).strip()]
        selected_tops = tops
        if filters:
            matched = [t for t in tops if any(f in fold(f"{t.get('name')} {t.get('slug')}") for f in filters)]
            if matched:
                selected_tops = matched
        out: list[dict] = []
        for top in selected_tops:
            top_label = self.pretty_label(str(top.get("name") or top.get("slug") or ""))
            top_url = absolute_url(self.base_url, str(top.get("href") or ""))
            children: list[dict] = []
            menu_ok = False
            for attempt in range(2):
                try:
                    await page.goto(top_url, wait_until="domcontentloaded", timeout=45000)
                    menu_ok = True
                    break
                except Exception as exc:
                    if attempt == 0:
                        await asyncio.sleep(2.0)
                    else:
                        self.logger.warn(f"[esselunga] Reparto '{top_label}': apertura menu fallita ({type(exc).__name__}: {str(exc)[:140]}).")
            if not menu_ok:
                # Rete/menu non raggiungibile: non generiamo una categoria fittizia, verra' riscoperta al prossimo run.
                continue
            try:
                await self.human_pause(1.6, 2.6)
                child_links = await self._menu_links(page)
                for ch in child_links:
                    cid = str(ch.get("id") or "")
                    if not cid or cid == str(top.get("id")):
                        continue
                    if self._MENU_BLOCKLIST.search(str(ch.get("slug") or "")):
                        continue
                    if any(str(c.get("id")) == cid for c in children):
                        continue
                    children.append(ch)
            except Exception as exc:
                self.logger.warn(f"[esselunga] Reparto '{top_label}': lettura menu fallita ({type(exc).__name__}: {exc}).")
                continue
            if children:
                for ch in children:
                    child_label = self.pretty_label(str(ch.get("name") or ch.get("slug") or ""))
                    out.append(
                        self.build_category_info(
                            id=f"esselunga:{ch.get('id')}",
                            name=child_label,
                            path=[top_label, child_label],
                            url=absolute_url(self.base_url, str(ch.get("href") or "")),
                            parent_id=str(top.get("id") or ""),
                            level="child",
                        )
                    )
            else:
                out.append(
                    self.build_category_info(
                        id=f"esselunga:{top.get('id')}",
                        name=top_label,
                        path=[top_label],
                        url=top_url,
                        level="top",
                    )
                )
        self.logger.info(f"[esselunga] Categorie/sottocategorie da scansionare: {len(out)}.")
        return out

    async def crawl_category(self, page, category_info: dict) -> list[CatalogOfferItem]:
        """Scorre tutte le pagine della categoria tramite l'API productset (20 elementi per pagina)."""
        url = str(category_info.get("url") or "")
        cat_name = normalize_space(str(category_info.get("name") or category_info.get("category") or ""))
        if not url:
            return []
        captured: dict = {}

        async def _capture(resp) -> None:
            try:
                if "body" in captured or "data" in captured:
                    return
                if resp.request.method != "POST" or not resp.url.split("?")[0].endswith("/commerce/resources/displayable/productset"):
                    return
                body = json.loads(resp.request.post_data or "{}")
                data = await resp.json()
                captured["body"] = body
                captured["data"] = data
            except Exception:
                pass

        def _on_response(resp) -> None:
            try:
                if resp.request.method == "POST" and resp.url.split("?")[0].endswith("/commerce/resources/displayable/productset") and "body" not in captured:
                    asyncio.create_task(_capture(resp))
            except Exception:
                pass

        page.on("response", _on_response)
        goto_error = ""
        try:
            for attempt in range(2):
                try:
                    await page.goto(url, wait_until="domcontentloaded", timeout=45000)
                    goto_error = ""
                    break
                except Exception as exc:
                    goto_error = f"{type(exc).__name__}: {exc}"
                    if attempt == 0:
                        await asyncio.sleep(2.5)
            if goto_error:
                raise CatalogCrawlError(f"navigazione categoria fallita ({goto_error[:180]})")
            for _ in range(40):
                if "data" in captured:
                    break
                await asyncio.sleep(0.5)
        except CatalogCrawlError:
            page.remove_listener("response", _on_response)
            raise
        except Exception as exc:
            page.remove_listener("response", _on_response)
            raise CatalogCrawlError(f"navigazione categoria fallita ({type(exc).__name__}: {str(exc)[:180]})") from exc

        try:
            if "data" not in captured:
                await self.save_debug_html(page, f"crawl_no_productset_{slugify(cat_name)}")
                raise CatalogCrawlError("risposta API productset non intercettata aprendo la pagina categoria")

            req_body = dict(captured.get("body") or {})
            data = captured.get("data") or {}
            entities: list[dict] = [e for e in (data.get("entities") or []) if isinstance(e, dict)]
            try:
                row_count = int(data.get("rowCount") or len(entities))
            except (TypeError, ValueError):
                row_count = len(entities)
            page_size = int(req_body.get("length") or 20) or 20
            pages = 1

            # Paginazione completa tramite la stessa API del frontend (start/length).
            while len(entities) < row_count and pages < 500:
                start = len(entities)
                body = {**req_body, "start": start, "length": page_size}
                res = None
                status = 0
                for attempt in range(2):
                    res = await page.evaluate(
                        """async ({body, pagePath}) => {
                            try {
                                const r = await fetch('/commerce/resources/displayable/productset', {
                                    method: 'POST', credentials: 'include',
                                    headers: {'Content-Type': 'application/json', 'Accept': 'application/json, text/plain, */*', 'X-PAGE-PATH': pagePath},
                                    body: JSON.stringify(body)
                                });
                                let j = null;
                                try { j = await r.json(); } catch (e) { j = null; }
                                return {status: r.status, data: j};
                            } catch (e) { return {status: 0, error: String(e)}; }
                        }""",
                        {"body": body, "pagePath": self.page_path},
                    )
                    status = int((res or {}).get("status") or 0)
                    if status == 200:
                        break
                    await asyncio.sleep(2.0)
                page_data = (res or {}).get("data") if isinstance(res, dict) else None
                page_entities = [e for e in ((page_data or {}).get("entities") or []) if isinstance(e, dict)] if isinstance(page_data, dict) else []
                if status != 200:
                    raise CatalogCrawlError(f"paginazione productset fallita (HTTP {status}, start={start})")
                if not page_entities:
                    break
                entities.extend(page_entities)
                pages += 1
                try:
                    row_count = int((page_data or {}).get("rowCount") or row_count)
                except (TypeError, ValueError):
                    pass
                await self.human_pause(0.35, 0.8)

            items: list[CatalogOfferItem] = []
            seen: set[str] = set()
            skipped = 0
            for entity in entities:
                if not isinstance(entity, dict):
                    skipped += 1
                    continue
                if entity.get("outOfStock") is True:
                    skipped += 1
                    continue
                item = self._entity_to_item(entity, "")
                if item is None:
                    skipped += 1
                    continue
                item = self.apply_category_context(item, category_info)
                if item.id in seen:
                    continue
                seen.add(item.id)
                items.append(item)
            self.logger.info(
                f"[esselunga] Categoria '{cat_name}': {len(items)} prodotti con prezzo su {len(entities)} "
                f"(rowCount={row_count}, {pages} pagine API, {skipped} ignorati)."
            )
            return items
        finally:
            try:
                page.remove_listener("response", _on_response)
            except Exception:
                pass
