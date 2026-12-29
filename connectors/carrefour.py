"""Connettore Carrefour Italia - Spesa Online (www.carrefour.it/spesa-online).

Flusso verificato sul browser reale (Chrome via CDP):
  1. Si apre una pagina Carrefour (superando l'eventuale verifica Cloudflare in
     corso nella finestra Chrome; nessun bypass: il browser è un Chrome reale).
  2. Si clicca "Imposta metodo e indirizzo di consegna...", si digita il CAP in
     #sidebarAddressAutocomplete, si sceglie il suggerimento Google Places
     (es. "Angera, Varese, Italia"), si seleziona il metodo disponibile
     (per il CAP 21021: "Ritiro in negozio" / "Ritiro al Drive", nessuna consegna
     a domicilio) e il primo punto vendita proposto (per 21021: Gavirate, Via
     Ticino 82, 21026).
  3. La prenotazione della fascia oraria richiede login: si clicca "Scegli più
     tardi" e la barra conferma "Metodo di consegna selezionato: ...".
  4. Per ogni query si apre /search?q=...: il sito può reindirizzare a una pagina
     categoria; le schede sono <article class="product" data-pid="EAN"> con dati
     strutturati in data-product-json / data-option-product-price.

Se per il CAP non esiste alcun punto vendita/servizio, setup_location imposta
`cap_not_covered = True` e main.py salta il connettore con l'avviso "CAP non coperto".
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from urllib.parse import quote

from connectors.base import BaseConnector, CatalogCrawlError
from connectors.ebsn import geocode_cap, pretty_name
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
)
from models import CatalogOfferItem, build_item_id


class CarrefourConnector(BaseConnector):
    chain_id = "carrefour"
    chain_label = "Carrefour"
    base_url = "https://www.carrefour.it"
    homepage = "https://www.carrefour.it/spesa-online.html"
    default_name_template = "Carrefour - CAP {cap}"

    SELECTORS = {
        "store_trigger": "button.action.main-toggler",
        "cap_input": "#sidebarAddressAutocomplete",
        "pac_item": ".pac-item",
        "service_button": "button.select-service",
        "store_card": "p.store-card-toggle",
        "product_card": "article.product[data-pid]",
        "store_bar": ".store-selection-bar",
    }

    def manual_hint(self) -> str:
        return (
            f"Carrefour: nel browser Chrome clicca 'Imposta metodo e indirizzo di consegna...', "
            f"inserisci il CAP {self.cap}, scegli il suggerimento, seleziona il metodo disponibile "
            f"(Ritiro in negozio / Drive / Consegna), scegli il punto vendita e clicca 'Scegli più tardi' "
            f"se viene chiesto il login per la fascia oraria. Attendi che in alto compaia "
            f"'Metodo di consegna selezionato', poi torna qui."
        )

    # ------------------------------------------------------------------ #
    # Utility
    # ------------------------------------------------------------------ #
    async def _wait_past_challenge(self, page, timeout_s: float = 50.0) -> bool:
        """Attende che l'eventuale verifica Cloudflare del browser reale termini."""
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            await asyncio.sleep(1.0)
            try:
                state = await page.evaluate(
                    """() => {
                        const body = (document.body ? document.body.innerText : '') || '';
                        const head = body.slice(0, 400);
                        return {
                            title: document.title || '',
                            challenge: /just a moment|verifica di sicurezza|esecuzione della verifica|cf-chl|checking your browser/i.test((document.title || '') + ' ' + head),
                            ready: document.querySelectorAll('article.product[data-pid], .store-selection-bar button.action.main-toggler, .store-selection-bar, main, #maincontent').length > 0
                        };
                    }"""
                )
            except Exception:
                # navigazione in corso (redirect dopo la verifica)
                continue
            if state.get("challenge"):
                continue
            if state.get("ready"):
                return True
        try:
            state = await page.evaluate("() => ({title: document.title, challenge: /just a moment|verifica/i.test(document.title + ' ' + (document.body.innerText || '').slice(0, 200))})")
        except Exception:
            return False
        return not state.get("challenge")

    async def _modal_text(self, page) -> str:
        try:
            text = await page.evaluate(
                """() => {
                    const txt = e => (e.innerText || '').replace(/\\s+/g, ' ').trim();
                    const vis = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
                    const roots = Array.from(document.querySelectorAll('.storeSelectio-sidebar, .store-selection-component, .modal, [role=dialog]')).filter(vis);
                    if (roots.length) return roots.map(txt).join(' | ').slice(0, 2000);
                    return txt(document.body).slice(0, 2000);
                }"""
            )
        except Exception:
            return ""
        return normalize_space(text)

    async def check_location(self, page) -> bool:
        """Legge la barra di selezione: attiva se compare 'Metodo di consegna selezionato'."""
        try:
            bar = await page.evaluate(
                """() => {
                    const el = document.querySelector('.store-selection-bar');
                    return el ? (el.innerText || '').replace(/\\s+/g, ' ').trim() : '';
                }"""
            )
        except Exception:
            return False
        bar = normalize_space(bar)
        if "metodo di consegna selezionato" not in fold(bar):
            self._store_ready = False
            return False
        match = re.search(r"Metodo di consegna selezionato:\s*(.*?)(?:Prima disponibilità:|Modifica il metodo|$)", bar, flags=re.IGNORECASE)
        detail = normalize_space(match.group(1)) if match else bar
        detail = detail.strip(" :-")
        self.supermarket_name = f"Carrefour - {detail}" if detail else "Carrefour"
        self._store_ready = True
        return True

    async def _reset_site_state(self, page) -> bool:
        """Azzera la selezione del punto vendita Carrefour (cookie di sessione/store).

        Mantiene i cookie Cloudflare/consenso per non dover rieseguire la verifica
        anti-bot; rimuove sessione e store cosi' da tornare allo stato "Imposta metodo
        e indirizzo di consegna" e poter selezionare il CAP richiesto.
        """
        keep = {
            "cf_clearance", "__cf_bm", "__cfruid", "__cflb", "cf_ob_info", "cf_use_ob",
            "__cq_dnt", "dw_dnt", "OptanonConsent", "OptanonAlertBoxClosed",
        }
        cleared = 0
        try:
            cookies = await page.context.cookies()
            for cookie in cookies:
                domain = str(cookie.get("domain") or "")
                name = str(cookie.get("name") or "")
                if "carrefour.it" not in domain or name in keep or name.startswith("_cf"):
                    continue
                try:
                    await page.context.clear_cookies(name=name, domain=domain)
                    cleared += 1
                except Exception:
                    pass
            if cleared:
                self.logger.info(f"[carrefour] Stato punto vendita azzerato ({cleared} cookie) per selezionare il CAP {self.cap}...")
        except Exception as exc:
            self.logger.warn(f"[carrefour] Reset stato punto vendita non riuscito: {type(exc).__name__}: {exc}")
        return cleared > 0

    # ------------------------------------------------------------------ #
    # Setup CAP / punto vendita
    # ------------------------------------------------------------------ #
    async def setup_location(self, page, cap: str) -> bool:
        self.cap = str(cap).strip()
        self.skip_manual = False
        self.cap_not_covered = False
        self._store_ready = False
        try:
            self.logger.info(f"[carrefour] Apertura {self.homepage} e verifica CAP {self.cap}...")
            geo = await asyncio.to_thread(geocode_cap, self.cap)
            city = normalize_space((geo or {}).get("city") or "")
            await page.goto(self.homepage, wait_until="domcontentloaded", timeout=90000)
            if not await self._wait_past_challenge(page, 55.0):
                self.logger.issue(
                    self.chain_id,
                    "setup_location/verifica_cloudflare",
                    "Verifica Cloudflare non superata (o pagina non caricata) nella finestra Chrome reale",
                    selector=".store-selection-bar button.action.main-toggler",
                    url=page.url,
                )
                await self.save_debug_html(page, "setup_challenge")
                return False
            await self.human_pause(1.5, 2.5)
            await self.dismiss_cookie_banner(page)
            await self.human_pause(0.8, 1.4)

            if getattr(self, "force_relocation", False):
                # Multi-CAP: il browser condivide i cookie tra i CAP. Rimuoviamo la sessione
                # e lo store selezionato per tornare alla scelta di metodo/indirizzo e
                # selezionare il punto vendita del CAP richiesto.
                if await self._reset_site_state(page):
                    await page.goto(self.homepage, wait_until="domcontentloaded", timeout=90000)
                    if not await self._wait_past_challenge(page, 55.0):
                        self.logger.warn("[carrefour] Verifica Cloudflare non superata dopo il reset dello stato.")
                        return False
                    await self.human_pause(1.5, 2.5)
                    await self.dismiss_cookie_banner(page)
                    await self.human_pause(0.8, 1.4)

            if await self.check_location(page):
                if getattr(self, "force_relocation", False):
                    self.logger.warn(
                        f"[carrefour] Punto vendita ancora attivo dopo il reset ({self.supermarket_name}): "
                        f"potrebbe non corrispondere al CAP {self.cap}."
                    )
                else:
                    self.logger.info(f"[carrefour] Punto vendita già attivo: {self.supermarket_name}")
                    return True

            trigger = await self.wait_visible(page, self.SELECTORS["store_trigger"], 15000)
            if trigger is None:
                self.logger.issue(
                    self.chain_id,
                    "setup_location/pulsante_indirizzo",
                    "Pulsante 'Imposta metodo e indirizzo di consegna' non trovato",
                    selector=self.SELECTORS["store_trigger"],
                    url=page.url,
                )
                await self.save_debug_html(page, "setup_no_trigger")
                return False
            await self.human_pause(0.4, 0.9)
            await self.safe_click(trigger)

            cap_input = await self.wait_visible(page, self.SELECTORS["cap_input"], 8000)
            if cap_input is None:
                self.logger.issue(
                    self.chain_id,
                    "setup_location/campo_cap",
                    "Campo CAP (#sidebarAddressAutocomplete) non visibile nel pannello di consegna",
                    selector=self.SELECTORS["cap_input"],
                    url=page.url,
                )
                await self.save_debug_html(page, "setup_no_cap_input")
                return False
            await self.human_pause(0.4, 0.8)
            await self.safe_click(cap_input)
            try:
                await cap_input.fill("")
            except Exception:
                pass
            await self.human_type(cap_input, self.cap)

            pac = await self.wait_visible(page, self.SELECTORS["pac_item"], 10000)
            if pac is None:
                modal_text = await self._modal_text(page)
                if re.search(r"non coperto|non servito|nessun punto vendita|nessun risultato|non disponibil", fold(modal_text)):
                    self.cap_not_covered = True
                    self.skip_manual = True
                    self.logger.warn(f"[carrefour] CAP {self.cap} non coperto: nessun suggerimento/punto vendita trovato.")
                else:
                    self.logger.issue(
                        self.chain_id,
                        "setup_location/suggerimenti_cap",
                        "Suggerimenti indirizzo Google Places non comparsi dopo il CAP",
                        selector=self.SELECTORS["pac_item"],
                        url=page.url,
                    )
                    await self.save_debug_html(page, "setup_no_suggestions")
                return False

            # La lista contiene anche "Utilizza la mia posizione attuale" (button.pac-item.iamhere):
            # va ignorato e si sceglie il suggerimento del comune del CAP (es. "Angera, Varese, Italia").
            await self.human_pause(1.0, 1.8)
            clicked = False
            if city or self.cap:
                try:
                    # Preferisce il suggerimento con il CAP esatto; in mancanza sceglie una
                    # localita' specifica (es. "Brera, Milano, Italia") invece del generico
                    # "Milano, Italia", che non fa comparire i metodi di consegna.
                    picked = await page.evaluate(
                        """({city, cap}) => {
                            const vis = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
                            const fold = s => (s || '').toLowerCase().normalize('NFD').replace(/[\\u0300-\\u036f]/g, '');
                            const items = Array.from(document.querySelectorAll('li.pac-item, .pac-item'))
                                .filter(e => vis(e) && !e.classList.contains('iamhere') && !/utilizza la mia posizione/i.test(e.innerText || ''));
                            if (!items.length) return null;
                            const cityF = fold(city || '');
                            const capS = String(cap || '');
                            const score = el => {
                                const t = (el.innerText || '').replace(/\\s+/g, ' ').trim();
                                const f = fold(t);
                                let s = 0;
                                if (capS && f.includes(capS)) s += 100;
                                const hasCity = !!cityF && f.includes(cityF);
                                if (hasCity) {
                                    s += 20;
                                    const tokens = f.split(',').map(x => x.trim()).filter(Boolean);
                                    const generic = tokens.length <= 3 && tokens[0] === cityF && tokens[tokens.length - 1] === 'italia';
                                    if (!generic) s += 15;
                                }
                                if (f && !/italia$/.test(f)) s += 1;
                                return s;
                            };
                            let best = items[0];
                            let bestScore = score(best);
                            for (const el of items) {
                                const sc = score(el);
                                if (sc > bestScore) { best = el; bestScore = sc; }
                            }
                            const target = best.querySelector('.prediction') || best;
                            target.click();
                            return {text: (best.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 100), score: bestScore};
                        }""",
                        {"city": city, "cap": self.cap},
                    )
                    clicked = bool(picked)
                    if picked:
                        self.logger.info(f"[carrefour] Suggerimento selezionato: {picked.get('text')}")
                except Exception:
                    clicked = False
            if not clicked:
                self.logger.issue(
                    self.chain_id,
                    "setup_location/click_suggerimento",
                    "Impossibile selezionare il suggerimento indirizzo",
                    selector=self.SELECTORS["pac_item"],
                    url=page.url,
                )
                await self.save_debug_html(page, "setup_suggestion_click_failed")
                return False

            await self.human_pause(1.4, 2.3)

            service = await self.wait_visible(page, self.SELECTORS["service_button"], 11000)
            if service is None:
                modal_text = await self._modal_text(page)
                if re.search(r"non coperto|non servito|nessun punto vendita|non disponibil|nessun servizio|non ci sono|nessun risultato", fold(modal_text)):
                    self.cap_not_covered = True
                    self.skip_manual = True
                    self.logger.warn(f"[carrefour] CAP {self.cap} non coperto: nessun metodo di consegna/ritiro disponibile.")
                else:
                    self.logger.issue(
                        self.chain_id,
                        "setup_location/metodi_consegna",
                        "Pulsanti metodo di consegna/ritiro non comparsi dopo la scelta del CAP",
                        selector=self.SELECTORS["service_button"],
                        url=page.url,
                    )
                    await self.save_debug_html(page, "setup_no_services")
                return False

            picked = await page.evaluate(
                """() => {
                    const txt = e => (e.innerText || '').replace(/\\s+/g, ' ').trim();
                    const vis = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
                    const bs = Array.from(document.querySelectorAll('button.select-service')).filter(vis);
                    if (!bs.length) return null;
                    const b = bs.find(x => x.getAttribute('data-option-service') === 'pickup_in_store')
                        || bs.find(x => x.getAttribute('data-option-service') === 'drive')
                        || bs[0];
                    b.click();
                    return {service: b.getAttribute('data-option-service') || '', label: txt(b).slice(0, 50)};
                }"""
            )
            if not picked:
                self.logger.issue(
                    self.chain_id,
                    "setup_location/click_servizio",
                    "Impossibile cliccare il pulsante del metodo di consegna/ritiro",
                    selector=self.SELECTORS["service_button"],
                    url=page.url,
                )
                return False
            self.logger.info(f"[carrefour] Metodo selezionato per CAP {self.cap}: {picked.get('service')}")

            await self.human_pause(1.2, 2.0)

            card = await self.wait_visible(page, self.SELECTORS["store_card"], 12000)
            if card is None:
                if await self.check_location(page):
                    self.logger.info(f"[carrefour] Punto vendita attivo: {self.supermarket_name}")
                    return True
                modal_text = await self._modal_text(page)
                if re.search(r"non coperto|non servito|nessun punto vendita|non disponibil|nessun negozio|non ci sono", fold(modal_text)):
                    self.cap_not_covered = True
                    self.skip_manual = True
                    self.logger.warn(f"[carrefour] CAP {self.cap} non coperto: nessun punto vendita per il metodo selezionato.")
                else:
                    self.logger.issue(
                        self.chain_id,
                        "setup_location/lista_negozi",
                        "Elenco punti vendita non comparso dopo la scelta del metodo",
                        selector=self.SELECTORS["store_card"],
                        url=page.url,
                    )
                    await self.save_debug_html(page, "setup_no_store_cards")
                return False

            await self.human_pause(0.6, 1.2)
            card_info = await page.evaluate(
                """({method, cap, city}) => {
                    const vis = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
                    const fold = s => (s || '').toLowerCase().normalize('NFD').replace(/[\\u0300-\\u036f]/g, '');
                    const all = Array.from(document.querySelectorAll('p.store-card-toggle')).filter(vis);
                    if (!all.length) return null;
                    // Il primo elemento visibile puo' essere la card del metodo precedente
                    // (es. "delivery" gia' attiva): scegliamo una card del metodo selezionato.
                    const byMethod = method ? all.filter(e => (e.getAttribute('data-option-method-id') || '') === method) : [];
                    const pool = byMethod.length ? byMethod : all;
                    const el = pool.find(e => (e.getAttribute('data-option-cap') || '') === cap)
                        || pool.find(e => city && fold(e.getAttribute('data-option-city') || '') === fold(city))
                        || pool[0];
                    try { el.scrollIntoView({block: 'center'}); } catch (e) {}
                    el.click();
                    return {
                        storeId: el.getAttribute('data-option-selected-store-id') || el.getAttribute('data-option-store-id') || '',
                        method: el.getAttribute('data-option-method-id') || '',
                        cap: el.getAttribute('data-option-cap') || '',
                        city: el.getAttribute('data-option-city') || '',
                        label: (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 140)
                    };
                }""",
                {"method": (picked or {}).get("service") or "", "cap": self.cap, "city": city},
            )
            if not card_info:
                self.logger.issue(
                    self.chain_id,
                    "setup_location/click_negozio",
                    "Impossibile cliccare il punto vendita proposto",
                    selector=self.SELECTORS["store_card"],
                    url=page.url,
                )
                await self.save_debug_html(page, "setup_store_click_failed")
                return False
            self.logger.info(
                f"[carrefour] Punto vendita selezionato: {card_info.get('label')} "
                f"(id {card_info.get('storeId')}, metodo {card_info.get('method')}, cap {card_info.get('cap')}, {card_info.get('city')})"
            )

            await self.human_pause(1.2, 2.1)

            # La conferma della fascia oraria richiede login: si sceglie "Scegli più tardi"
            # DENTRO la scheda del punto vendita attivo (in pagina ci sono più schede/modali
            # con lo stesso pulsante: cliccare l'ultimo del DOM confermava un altro negozio).
            clicked_later = False
            for _ in range(10):
                if await self.check_location(page):
                    break
                clicked_later = bool(
                    await page.evaluate(
                        """() => {
                            const vis = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
                            const isLater = e => /scegli pi[uù] tardi/i.test(((e.innerText || e.value || '') + ''));
                            const pick = root => Array.from(root.querySelectorAll("button, a, input[type='submit']"))
                                .filter(e => vis(e) && isLater(e));
                            const active = document.querySelector('.store-card.active, .js-store-card.active, .store-card-wrapper.active, .carrefour-iper.active, .carrefour-market.active, .carrefour-express.active');
                            let els = active ? pick(active) : [];
                            if (!els.length) {
                                els = Array.from(document.querySelectorAll("button, a, input[type='submit']"))
                                    .filter(e => vis(e) && isLater(e));
                            }
                            if (els.length) { els[0].scrollIntoView({block: 'center'}); els[0].click(); return true; }
                            return false;
                        }"""
                    )
                )
                if clicked_later:
                    break
                await asyncio.sleep(1.0)
            if clicked_later:
                self.logger.info("[carrefour] Fascia oraria rimandata ('Scegli più tardi'): nessun login necessario per il punto vendita.")

            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                await asyncio.sleep(0.8)
                if await self.check_location(page):
                    self.logger.info(f"[carrefour] Punto vendita attivo: {self.supermarket_name}")
                    return True

            self.logger.issue(
                self.chain_id,
                "setup_location/conferma_metodo",
                "La barra non ha mostrato 'Metodo di consegna selezionato' dopo la scelta del punto vendita",
                selector=self.SELECTORS["store_bar"],
                url=page.url,
            )
            await self.save_debug_html(page, "setup_store_not_confirmed")
            return False

        except Exception as exc:
            self.logger.error(f"[carrefour] Errore in setup_location: {type(exc).__name__}: {exc}")
            self.skip_manual = True
            try:
                await self.save_debug_html(page, "setup_exception")
            except Exception:
                pass
            return False

    # ------------------------------------------------------------------ #
    # Ricerca prodotti
    # ------------------------------------------------------------------ #
    def _tile_to_item(self, raw: dict, query: str) -> CatalogOfferItem | None:
        pid = normalize_space(str(raw.get("pid") or ""))
        if not pid:
            return None
        try:
            pj = json.loads(raw.get("json") or "{}")
            if not isinstance(pj, dict):
                pj = {}
        except Exception:
            pj = {}
        try:
            price_obj = json.loads(raw.get("price") or "{}")
            if not isinstance(price_obj, dict):
                price_obj = {}
        except Exception:
            price_obj = {}

        sales = price_obj.get("sales") if isinstance(price_obj.get("sales"), dict) else {}
        listp = price_obj.get("list") if isinstance(price_obj.get("list"), dict) else {}

        current = parse_price(sales.get("value"))
        if current is None or current <= 0:
            current = parse_price(pj.get("price"))
        if current is None or current <= 0:
            return None

        original = None
        for candidate in (parse_price(listp.get("value")), parse_price(pj.get("price"))):
            if candidate is not None and candidate > current + 0.005:
                original = candidate
                break

        pct = discount_percent(original, current)
        if pct < 1:
            disc_attr = normalize_space(str(raw.get("discount") or "")).replace("%", "").replace("-", "").replace(",", ".")
            if disc_attr:
                try:
                    dv = float(disc_attr)
                    if 1 <= dv <= 90:
                        pct = int(round(dv))
                except ValueError:
                    pass

        tile_text = normalize_space(raw.get("text") or "")
        promo_info = normalize_space(str(raw.get("promo_info") or ""))
        is_promo = original is not None or pct >= 1 or (bool(promo_info) and promo_info not in ("{}", "[]")) or ("OFFERTA" in tile_text.upper())
        promo_label = f"-{pct}%" if pct >= 1 else ("Offerta" if is_promo else "")

        name_raw = normalize_space(pj.get("name") or "")
        if not name_raw:
            name_raw = tile_text[:120]
        name = pretty_name(name_raw)
        if not name:
            return None

        brand = clean_brand(pj.get("brand") or "", name)
        dim = normalize_space(str(pj.get("dimension52") or ""))
        quantity_label = parse_quantity_label(dim) or parse_quantity_label(name_raw)
        unit_price_label = compute_unit_price(current, quantity_label)
        if not unit_price_label and tile_text:
            m = re.search(r"Prezzo al\s+([a-zA-Z]+)\s*:\s*€?\s*([\d.,]+)", tile_text, flags=re.IGNORECASE)
            if m:
                unit_price_label = normalize_unit_price_label(f"{m.group(2)} €/{m.group(1)}")

        image_url = normalize_space(raw.get("img") or "")
        if image_url:
            image_url = absolute_url(self.base_url + "/", image_url)
        href = normalize_space(raw.get("href") or "")
        product_url = absolute_url(self.base_url + "/", href) if href else ""

        ean = pid if re.fullmatch(r"\d{8,14}", pid) else ""
        hint = normalize_space(str(pj.get("category") or "").replace("_", " ")) or None
        category = guess_category(query=query, name=name, hint=hint)

        return CatalogOfferItem(
            id=build_item_id(self.chain_id, pid, self.cap),
            storeProductId=pid,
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

    async def search_products(self, page, query: str, max_items: int = 40) -> list[CatalogOfferItem]:
        query = normalize_space(query)
        if not query:
            return []
        try:
            if not str(page.url or "").startswith(self.base_url):
                await page.goto(self.homepage, wait_until="domcontentloaded", timeout=90000)
                await self._wait_past_challenge(page, 50.0)
                await self.human_pause(1.5, 2.5)
                await self.dismiss_cookie_banner(page)

            url = f"{self.base_url}/search?q={quote(query, safe='')}"
            await page.goto(url, wait_until="domcontentloaded", timeout=90000)

            # Attende la fine dell'eventuale verifica Cloudflare e la comparsa delle schede
            state = {"n": 0, "challenge": True, "empty": False}
            deadline = time.monotonic() + 50.0
            while time.monotonic() < deadline:
                await asyncio.sleep(1.0)
                try:
                    state = await page.evaluate(
                        """() => {
                            const body = (document.body ? document.body.innerText : '') || '';
                            return {
                                title: document.title || '',
                                n: document.querySelectorAll('article.product[data-pid]').length,
                                challenge: /just a moment|verifica di sicurezza|esecuzione della verifica|cf-chl|checking your browser/i.test((document.title || '') + ' ' + body.slice(0, 400)),
                                empty: /nessun risultato|0 risultati|non abbiamo trovato|nessun prodotto/i.test(body.slice(0, 2500))
                            };
                        }"""
                    )
                except Exception:
                    continue
                if state.get("challenge"):
                    continue
                if state.get("n", 0) > 0 or state.get("empty"):
                    break

            await self.human_pause(0.6, 1.2)
            try:
                await self.dismiss_cookie_banner(page)
            except Exception:
                pass

            tiles_loc = await self.wait_visible(page, self.SELECTORS["product_card"], 12000)
            if tiles_loc is None:
                if state.get("empty"):
                    self.logger.info(f"[carrefour] '{query}': nessun risultato in pagina.")
                    return []
                if state.get("challenge"):
                    self.logger.issue(
                        self.chain_id,
                        "search_products/verifica_cloudflare",
                        f"Verifica Cloudflare non superata sulla ricerca '{query}'",
                        selector=self.SELECTORS["product_card"],
                        url=page.url,
                    )
                else:
                    self.logger.issue(
                        self.chain_id,
                        "search_products/griglia",
                        f"Nessuna scheda prodotto trovata per '{query}'",
                        selector=self.SELECTORS["product_card"],
                        url=page.url,
                    )
                await self.save_debug_html(page, f"search_no_cards_{query}")
                return []

            raw_tiles = await page.evaluate(
                """() => {
                    const vis = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
                    const tiles = Array.from(document.querySelectorAll('article.product[data-pid]')).filter(vis);
                    return tiles.map(el => {
                        const link = el.querySelector('a[href*="/p/"]') || el.querySelector('a[href]');
                        // Immagine prodotto: scarta marker/iconi promozionali (es. /promoIcon/marker-...svg).
                        let imgUrl = '';
                        let bestScore = -999;
                        const candidates = [];
                        for (const im of Array.from(el.querySelectorAll('img'))) {
                            let raw = im.getAttribute('data-src') || im.getAttribute('src') || im.getAttribute('srcset') || '';
                            if (raw && /,\\s/.test(raw) && /w=|\\dx/.test(raw)) raw = raw.split(',')[0];
                            raw = raw.trim().split(/\\s+/)[0] || '';
                            if (!raw) continue;
                            let score = 0;
                            if (/promoIcon|marker|badge|flag|icon|sprite|logo|picto/i.test(raw)) score -= 50;
                            if (/(\\/large\\/|\\/medium\\/|master-catalog|storefront-catalog|catalog-IT)/i.test(raw)) score += 20;
                            const cls = ((im.className || '') + ' ' + ((im.parentElement && im.parentElement.className) || '')).toString();
                            if (/product.*(image|img|picture)|tile.*image|product-image/i.test(cls)) score += 10;
                            if (score > bestScore) { bestScore = score; imgUrl = raw; }
                        }
                        for (const src of Array.from(el.querySelectorAll('source'))) {
                            if (imgUrl && bestScore > -10) break;
                            let raw = (src.getAttribute('data-srcset') || src.getAttribute('srcset') || '').trim().split(',')[0].trim().split(/\\s+/)[0] || '';
                            if (raw && !/promoIcon|marker|icon/i.test(raw)) { imgUrl = raw; break; }
                        }
                        return {
                            pid: el.getAttribute('data-pid') || '',
                            json: el.getAttribute('data-product-json') || '',
                            price: el.getAttribute('data-option-product-price') || '',
                            discount: el.getAttribute('data-option-product-discountpercentage') || '',
                            promo_info: el.getAttribute('data-option-product-promotion-info') || '',
                            href: link ? (link.getAttribute('href') || '') : '',
                            img: imgUrl,
                            text: (el.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 400)
                        };
                    });
                }"""
            )
            raw_tiles = raw_tiles if isinstance(raw_tiles, list) else []

            items: list[CatalogOfferItem] = []
            seen: set[str] = set()
            skipped = 0
            for raw in raw_tiles:
                if not isinstance(raw, dict):
                    skipped += 1
                    continue
                item = self._tile_to_item(raw, query)
                if item is None:
                    skipped += 1
                    continue
                if item.id in seen:
                    continue
                seen.add(item.id)
                items.append(item)
                if len(items) >= max_items:
                    break

            self.logger.info(
                f"[carrefour] '{query}': {len(items)} prodotti con prezzo ({len(raw_tiles)} schede esaminate, {skipped} senza prezzo ignorati)."
            )
            if not items and raw_tiles:
                self.logger.issue(
                    self.chain_id,
                    "search_products/estrazione",
                    f"Nessuna offerta valida estratta per '{query}' nonostante {len(raw_tiles)} schede trovate",
                    selector=self.SELECTORS["product_card"],
                    url=page.url,
                )
            return items[:max_items]

        except Exception as exc:
            self.logger.error(f"[carrefour] Errore ricerca '{query}': {type(exc).__name__}: {exc}")
            try:
                await self.save_debug_html(page, f"search_exception_{query}")
            except Exception:
                pass
            return []

    # ------------------------------------------------------------------ #
    # Full catalog: categorie dal menu e paginazione completa (infinite scroll)
    # ------------------------------------------------------------------ #
    async def discover_categories(self, page) -> list[dict]:
        """Legge dal menu Spesa Online le categorie di primo livello (/spesa-online/<slug>/)."""
        try:
            if not str(page.url or "").startswith(self.base_url) or "/spesa-online/" not in str(page.url or ""):
                await page.goto(self.homepage, wait_until="domcontentloaded", timeout=90000)
                await self._wait_past_challenge(page, 55.0)
                await self.human_pause(1.5, 2.5)
                await self.dismiss_cookie_banner(page)
                await self.human_pause(0.8, 1.4)
        except Exception as exc:
            self.logger.warn(f"[carrefour] discover_categories: home non raggiungibile ({type(exc).__name__}: {exc}).")
            return []
        raw = await page.evaluate(
            """() => {
                const out = [];
                const seen = new Set();
                document.querySelectorAll('a[href^="/spesa-online/"]').forEach(a => {
                    const href = a.getAttribute('href') || '';
                    const m = href.match(/^\\/spesa-online\\/([a-z0-9-]+)\\/$/);
                    if (!m || seen.has(m[1])) return;
                    const text = (a.innerText || a.textContent || '').replace(/\\s+/g, ' ').trim();
                    if (!text) return;
                    seen.add(m[1]);
                    out.push({slug: m[1], href: href, name: text});
                });
                return out;
            }"""
        )
        skip_slugs = {"lotteria", "prodotti-novita"}
        cats: list[dict] = []
        for entry in raw or []:
            slug = str(entry.get("slug") or "")
            if not slug or slug in skip_slugs:
                continue
            label = self.pretty_label(str(entry.get("name") or slug.replace("-", " ")))
            if not label:
                continue
            cats.append(
                self.build_category_info(
                    id=f"carrefour:{slug}",
                    name=label,
                    path=[label],
                    url=absolute_url(self.base_url, str(entry.get("href") or "")),
                    slug=slug,
                )
            )
        self.logger.info(f"[carrefour] Categorie di primo livello scoperte dal menu: {len(cats)}.")
        return cats

    async def _extract_tiles(self, page) -> list[dict]:
        raw = await page.evaluate(
            """() => {
                const vis = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
                const tiles = Array.from(document.querySelectorAll('article.product[data-pid]')).filter(vis);
                return tiles.map(el => {
                    const link = el.querySelector('a[href*="/p/"]') || el.querySelector('a[href]');
                    let imgUrl = '';
                    let bestScore = -999;
                    for (const im of Array.from(el.querySelectorAll('img'))) {
                        let raw = im.getAttribute('data-src') || im.getAttribute('src') || im.getAttribute('srcset') || '';
                        if (raw && /,\\s/.test(raw) && /w=|\\dx/.test(raw)) raw = raw.split(',')[0];
                        raw = raw.trim().split(/\\s+/)[0] || '';
                        if (!raw) continue;
                        let score = 0;
                        if (/promoIcon|marker|badge|flag|icon|sprite|logo|picto/i.test(raw)) score -= 50;
                        if (/(\\/large\\/|\\/medium\\/|master-catalog|storefront-catalog|catalog-IT)/i.test(raw)) score += 20;
                        const cls = ((im.className || '') + ' ' + ((im.parentElement && im.parentElement.className) || '')).toString();
                        if (/product.*(image|img|picture)|tile.*image|product-image/i.test(cls)) score += 10;
                        if (score > bestScore) { bestScore = score; imgUrl = raw; }
                    }
                    for (const src of Array.from(el.querySelectorAll('source'))) {
                        if (imgUrl && bestScore > -10) break;
                        let raw = (src.getAttribute('data-srcset') || src.getAttribute('srcset') || '').trim().split(',')[0].trim().split(/\\s+/)[0] || '';
                        if (raw && !/promoIcon|marker|icon/i.test(raw)) { imgUrl = raw; break; }
                    }
                    return {
                        pid: el.getAttribute('data-pid') || '',
                        json: el.getAttribute('data-product-json') || '',
                        price: el.getAttribute('data-option-product-price') || '',
                        discount: el.getAttribute('data-option-product-discountpercentage') || '',
                        promo_info: el.getAttribute('data-option-product-promotion-info') || '',
                        href: link ? (link.getAttribute('href') || '') : '',
                        img: imgUrl,
                        text: (el.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 400)
                    };
                });
            }"""
        )
        return raw if isinstance(raw, list) else []

    async def _fetch_grid_page(self, page, cgid: str, start: int, size: int = 100) -> dict:
        """Scarica una pagina della griglia categoria dalla stessa API AJAX usata dal sito.

        Ritorna anche `count` (totale prodotti dichiarato dal sito) e `lazy` (True se il server
        ha restituito solo le prime 10 schede complete + placeholder per le altre).
        """
        return await page.evaluate(
            """async ({cgid, start, sz}) => {
                const getCookie = name => { const m = document.cookie.match(new RegExp('(?:^|; )' + name + '=([^;]+)')); return m ? decodeURIComponent(m[1]) : ''; };
                let storeId = '';
                try { const c4 = getCookie('c4_store_info'); if (c4) storeId = c4.split('|')[0]; } catch (e) {}
                const params = new URLSearchParams();
                params.set('cgid', cgid); params.set('start', String(start)); params.set('sz', String(sz));
                if (storeId) params.set('storeId', storeId);
                const url = '/on/demandware.store/Sites-carrefour-IT-Site/it_IT/Search-UpdateGrid?' + params.toString();
                try {
                    const r = await fetch(url, {credentials: 'include', headers: {'X-Requested-With': 'XMLHttpRequest', 'Accept': 'text/html'}});
                    const html = await r.text();
                    const doc = new DOMParser().parseFromString(html, 'text/html');
                    const tiles = Array.from(doc.querySelectorAll('article.product[data-pid]')).map(el => {
                        const link = el.querySelector('a[href*="/p/"]') || el.querySelector('a[href]');
                        let imgUrl = '';
                        let bestScore = -999;
                        for (const im of Array.from(el.querySelectorAll('img'))) {
                            let raw = im.getAttribute('data-src') || im.getAttribute('src') || im.getAttribute('srcset') || '';
                            if (raw && /,\\s/.test(raw) && /w=|\\dx/.test(raw)) raw = raw.split(',')[0];
                            raw = raw.trim().split(/\\s+/)[0] || '';
                            if (!raw) continue;
                            let score = 0;
                            if (/promoIcon|marker|badge|flag|icon|sprite|logo|picto/i.test(raw)) score -= 50;
                            if (/(\\/large\\/|\\/medium\\/|master-catalog|storefront-catalog|catalog-IT)/i.test(raw)) score += 20;
                            const cls = ((im.className || '') + ' ' + ((im.parentElement && im.parentElement.className) || '')).toString();
                            if (/product.*(image|img|picture)|tile.*image|product-image/i.test(cls)) score += 10;
                            if (score > bestScore) { bestScore = score; imgUrl = raw; }
                        }
                        for (const src of Array.from(el.querySelectorAll('source'))) {
                            if (imgUrl && bestScore > -10) break;
                            let raw = (src.getAttribute('data-srcset') || src.getAttribute('srcset') || '').trim().split(',')[0].trim().split(/\\s+/)[0] || '';
                            if (raw && !/promoIcon|marker|icon/i.test(raw)) { imgUrl = raw; break; }
                        }
                        return {
                            pid: el.getAttribute('data-pid') || '', json: el.getAttribute('data-product-json') || '',
                            price: el.getAttribute('data-option-product-price') || '',
                            discount: el.getAttribute('data-option-product-discountpercentage') || '',
                            promo_info: el.getAttribute('data-option-product-promotion-info') || '',
                            href: link ? (link.getAttribute('href') || '') : '', img: imgUrl,
                            text: (el.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 400)
                        };
                    });
                    const itemCount = doc.querySelectorAll('.product-item').length;
                    let count = null;
                    const pc = doc.querySelector('[product-count]');
                    if (pc && pc.getAttribute('product-count') !== null) {
                        const v = parseInt(pc.getAttribute('product-count'), 10);
                        if (!isNaN(v)) count = v;
                    }
                    if (count === null) {
                        const mm = html.match(/product-count="(\\d+)"/);
                        if (mm) count = parseInt(mm[1], 10);
                    }
                    return {
                        status: r.status, tiles: tiles, count: count, itemCount: itemCount,
                        fullCount: tiles.length, lazy: itemCount > tiles.length,
                        storeId: storeId, htmlLen: html.length
                    };
                } catch (e) { return {status: 0, tiles: [], count: null, error: String(e)}; }
            }""",
            {"cgid": cgid, "start": start, "sz": size},
        )

    async def _ensure_carrefour_page(self, page) -> None:
        if not str(page.url or "").startswith(self.base_url):
            await page.goto(self.homepage, wait_until="domcontentloaded", timeout=90000)
            if not await self._wait_past_challenge(page, 55.0):
                raise CatalogCrawlError("verifica Cloudflare non superata su carrefour.it")
            await self.human_pause(1.0, 1.8)
            await self.dismiss_cookie_banner(page)

    def _tiles_to_items(self, tiles_by_pid: dict, category_info: dict) -> list[CatalogOfferItem]:
        items: list[CatalogOfferItem] = []
        seen: set[str] = set()
        for raw in tiles_by_pid.values():
            item = self._tile_to_item(raw, "")
            if item is None:
                continue
            sub_slug = ""
            try:
                pj = json.loads(raw.get("json") or "{}")
                if isinstance(pj, dict):
                    sub_slug = normalize_space(str(pj.get("category") or ""))
            except Exception:
                sub_slug = ""
            subcategory = re.sub(r"[_\-]+", " ", sub_slug).strip()
            if subcategory:
                subcategory = subcategory[:1].upper() + subcategory[1:]
            item = self.apply_category_context(
                item,
                category_info,
                category=category_info.get("category") or category_info.get("name") or None,
                subcategory=subcategory or None,
            )
            if item.id in seen:
                continue
            seen.add(item.id)
            items.append(item)
        return items

    async def crawl_category(self, page, category_info: dict) -> list[CatalogOfferItem]:
        """Scorre tutta la categoria: prima via API griglia (veloce), altrimenti scroll infinito DOM."""
        url = str(category_info.get("url") or "")
        cat_name = normalize_space(str(category_info.get("name") or category_info.get("category") or ""))
        slug = normalize_space(str(category_info.get("slug") or ""))
        if not slug and url:
            m = re.search(r"/spesa-online/([a-z0-9-]+)/", url)
            slug = m.group(1) if m else ""
        if not slug:
            return []
        try:
            await self._ensure_carrefour_page(page)
        except CatalogCrawlError:
            raise
        except Exception as exc:
            raise CatalogCrawlError(f"pagina Carrefour non disponibile ({type(exc).__name__}: {str(exc)[:140]})") from exc

        # 1) Via rapida: stessa API AJAX del componente "carica altri" (nessun DOM gigante).
        tiles_by_pid: dict[str, dict] = {}
        first = None
        api_ok = False
        for _ in range(2):
            first = await self._fetch_grid_page(page, slug, 0, 100)
            if isinstance(first, dict) and int(first.get("status") or 0) == 200:
                api_ok = True
                break
            await asyncio.sleep(1.5)
        pages = 0
        if api_ok and isinstance(first, dict):
            try:
                total = int(first.get("count")) if first.get("count") is not None else None
            except (TypeError, ValueError):
                total = None
            first_tiles = [t for t in (first.get("tiles") or []) if isinstance(t, dict)]
            # Categoria valida ma vuota (es. landing senza prodotti per questo store):
            # NON fare fallback sul DOM (raccoglierebbe caroselli di altre categorie).
            if total == 0 and not first_tiles:
                self.logger.info(f"[carrefour] Categoria '{cat_name}': 0 prodotti nel catalogo dello store.")
                return []
            pages = 1
            for t in first_tiles:
                pid = normalize_space(str(t.get("pid") or ""))
                if pid and pid not in tiles_by_pid:
                    tiles_by_pid[pid] = t
            # Se il server ha reso solo le prime 10 schede complete + placeholder (lazy tile),
            # richiedi le pagine successive da 10 elementi (senza placeholder) invece di 100.
            lazy_first = bool(first.get("lazy")) and len(first_tiles) < int(first.get("itemCount") or 0)
            req_size = max(1, len(first_tiles)) if lazy_first else 100
            start = len(first_tiles)
            stagnant = 0
            while (total is None or start < total) and pages < 2000:
                res = None
                status = 0
                for _ in range(2):
                    res = await self._fetch_grid_page(page, slug, start, req_size)
                    status = int((res or {}).get("status") or 0) if isinstance(res, dict) else 0
                    if status == 200:
                        break
                    await asyncio.sleep(1.5)
                if status != 200:
                    raise CatalogCrawlError(f"API griglia Carrefour fallita (HTTP {status}, start={start})")
                page_tiles = [t for t in ((res or {}).get("tiles") or []) if isinstance(t, dict)]
                if not page_tiles:
                    break
                grew = 0
                for t in page_tiles:
                    pid = normalize_space(str(t.get("pid") or ""))
                    if pid and pid not in tiles_by_pid:
                        tiles_by_pid[pid] = t
                        grew += 1
                pages += 1
                # Se anche la pagina ridotta fosse lazy, avanza solo delle schede complete.
                step = len(page_tiles)
                if isinstance(res, dict) and res.get("lazy"):
                    step = max(1, int(res.get("fullCount") or len(page_tiles)))
                start += step
                if grew == 0:
                    stagnant += 1
                    if stagnant >= 2:
                        break
                else:
                    stagnant = 0
                await self.human_pause(0.08, 0.22)
            if not tiles_by_pid:
                api_ok = False

        if api_ok:
            self.logger.info(
                f"[carrefour] Categoria '{cat_name}': griglia API, {len(tiles_by_pid)} schede in {pages} richieste."
            )
        else:
            # 2) Fallback: pagina categoria + scroll infinito nel DOM.
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=90000)
                if not await self._wait_past_challenge(page, 55.0):
                    raise CatalogCrawlError("verifica Cloudflare non superata sulla pagina categoria")
                await self.human_pause(1.2, 2.0)
                await self.dismiss_cookie_banner(page)
                await self.wait_visible(page, self.SELECTORS["product_card"], 15000)
                await self.human_pause(0.6, 1.2)
            except CatalogCrawlError:
                raise
            except Exception as exc:
                raise CatalogCrawlError(f"pagina categoria non caricata ({type(exc).__name__}: {str(exc)[:140]})") from exc

            tiles_by_pid = {}
            stagnant = 0
            loads = 0
            for _ in range(250):
                batch = await self._extract_tiles(page)
                grew = False
                for raw in batch:
                    pid = normalize_space(str(raw.get("pid") or ""))
                    if pid and pid not in tiles_by_pid:
                        tiles_by_pid[pid] = raw
                        grew = True
                await page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
                await page.wait_for_timeout(1800)
                after_scroll = await self._extract_tiles(page)
                for raw in after_scroll:
                    pid = normalize_space(str(raw.get("pid") or ""))
                    if pid and pid not in tiles_by_pid:
                        tiles_by_pid[pid] = raw
                        grew = True
                if not grew:
                    clicked = await page.evaluate(
                        """() => {
                            const vis = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
                            const zone = document.querySelector('.show-more-infinity, [data-component="loadMoreComponent"]');
                            const btn = zone ? Array.from(zone.querySelectorAll('button, a')).find(vis) : null;
                            if (btn) { try { btn.scrollIntoView({block: 'center'}); } catch (e) {} btn.click(); return true; }
                            return false;
                        }"""
                    )
                    if clicked:
                        loads += 1
                        await page.wait_for_timeout(1800)
                        for raw in await self._extract_tiles(page):
                            pid = normalize_space(str(raw.get("pid") or ""))
                            if pid and pid not in tiles_by_pid:
                                tiles_by_pid[pid] = raw
                                grew = True
                if grew:
                    stagnant = 0
                else:
                    stagnant += 1
                if stagnant >= 2:
                    break
            self.logger.info(
                f"[carrefour] Categoria '{cat_name}': fallback DOM, {len(tiles_by_pid)} schede ({loads} click 'mostra altri')."
            )

        items = self._tiles_to_items(tiles_by_pid, category_info)
        self.logger.info(
            f"[carrefour] Categoria '{cat_name}': {len(items)} prodotti con prezzo ({len(tiles_by_pid)} schede totali)."
        )
        return items
