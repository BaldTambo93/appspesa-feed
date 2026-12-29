"""Connettore HeyConad (spesaonline.conad.it).

Flusso:
  1. Apre la pagina di ingresso e inserisce il CAP nel campo indirizzo (Google Places).
  2. Sceglie "Ordina e ritira" -> seleziona il punto vendita più vicino (il primo con il CAP).
  3. Per ogni query apre /search?query=... e legge le schede prodotto renderizzate dal server.

La conferma del punto vendita è protetta dal sito (reCAPTCHA Enterprise + browser proof):
il connettore NON tenta alcun bypass. Se la conferma viene bloccata, `setup_location`
ritorna False e main.py chiede all'utente di completare la scelta nel browser visibile.
Anche senza punto vendita selezionato la pagina /search?query=... risponde, ma alcuni
prodotti non hanno prezzo: vengono saltati e conteggiati nel log.
"""

from __future__ import annotations

import asyncio
import re
import time
from urllib.parse import quote

from connectors.base import BaseConnector, CatalogCrawlError
from extraction import (
    absolute_url,
    clean_brand,
    compute_unit_price,
    discount_percent,
    guess_category,
    normalize_quantity_text,
    normalize_space,
    normalize_unit_price_label,
    parse_price,
    parse_quantity_label,
)
from models import CatalogOfferItem, build_item_id


class ConadConnector(BaseConnector):
    chain_id = "conad"
    chain_label = "Conad"
    homepage = "https://spesaonline.conad.it/"
    default_name_template = "Conad Online - CAP {cap}"

    # Se un selettore smette di funzionare, aggiornalo qui.
    SELECTORS = {
        "entry_address_input": "#googleInputEntrypageLine1",
        "address_suggestion": ".pac-container-custom .pac-item",
        "onboarding_pickup_button": "#modal-onboarding button[onclick*=\"ORDER_AND_COLLECT\"]",
        "onboarding_modal": "#modal-onboarding",
        "store_card": "#modal-onboarding .section-ordina-e-ritira .component-card-negozio",
        "store_cards_container": "#modal-onboarding .section-ordina-e-ritira .lista-negozi-section ul",
        "confirm_store_button": "#modal-onboarding .btn-conferma-pdv button",
        "search_results_container": ".product-results",
        "search_result_card": ".product-results .component-ProductCard",
    }

    def manual_hint(self) -> str:
        return (
            f"Conad: il sito ha bloccato la conferma automatica del negozio (protezione anti-bot).\n"
            f"Nel browser aperto completa a mano la scelta del punto vendita per il CAP {self.cap}:\n"
            f"  1) nella pagina di ingresso inserisci il CAP {self.cap} e scegli il suggerimento;\n"
            f"  2) clicca 'Seleziona' su 'Ordina e ritira';\n"
            f"  3) scegli il negozio e clicca 'Conferma il negozio'.\n"
            f"Se il sito mostra una verifica, completala manualmente. Poi torna qui."
        )

    # ------------------------------------------------------------------ #
    # Stato punto vendita
    # ------------------------------------------------------------------ #
    async def _read_store(self, page) -> dict | None:
        try:
            data = await page.evaluate(
                """() => {
                    try {
                        const s = window.pointOfService;
                        if (!s) return null;
                        if (!(s.name || s.storeType || s.address || s.formattedAddress)) return null;
                        return JSON.parse(JSON.stringify(s));
                    } catch (e) { return null; }
                }"""
            )
        except Exception:
            return None
        return data if isinstance(data, dict) else None

    def _format_store_name(self, store: dict) -> str:
        def tc(value) -> str:
            return normalize_space(value).title() if isinstance(value, str) else ""

        addr = store.get("address") if isinstance(store.get("address"), dict) else {}
        street = tc(addr.get("line1") or store.get("line1") or "")
        city = tc(addr.get("town") or store.get("town") or "")
        store_type = normalize_space(store.get("storeType") or store.get("insegna") or "") or "Conad"
        store_type = store_type[:1].upper() + store_type[1:]
        if street:
            name = f"{store_type} {street}"
            if city:
                name += f" - {city}"
            return name
        return f"{store_type} Online - CAP {self.cap}"

    async def check_location(self, page) -> bool:
        store = await self._read_store(page)
        if store:
            self.supermarket_name = self._format_store_name(store)
            self._store_ready = True
            return True
        self._store_ready = False
        return False

    # ------------------------------------------------------------------ #
    # Setup CAP / punto vendita
    # ------------------------------------------------------------------ #
    async def _reset_site_state(self, page) -> None:
        """Azzera la selezione del punto vendita (cookie/localStorage Conad) per riselezionare il CAP."""
        try:
            cookies = await page.context.cookies()
            cleared = 0
            for cookie in cookies:
                domain = str(cookie.get("domain") or "")
                if "conad.it" not in domain:
                    continue
                try:
                    await page.context.clear_cookies(name=cookie["name"], domain=domain)
                    cleared += 1
                except Exception:
                    pass
            try:
                await page.evaluate("() => { try { localStorage.clear(); sessionStorage.clear(); } catch (e) {} }")
            except Exception:
                pass
            if cleared:
                self.logger.info(f"[conad] Stato punto vendita azzerato ({cleared} cookie) per selezionare il CAP {self.cap}...")
        except Exception as exc:
            self.logger.warn(f"[conad] Reset stato punto vendita non riuscito: {type(exc).__name__}: {exc}")

    async def setup_location(self, page, cap: str) -> bool:
        self.cap = str(cap).strip()
        self.skip_manual = False
        self._store_ready = False
        protection: dict = {"blocked": False, "status": None}

        def _on_response(resp) -> None:
            try:
                if "/api/common/protection.json" in resp.url and resp.status >= 400:
                    protection["blocked"] = True
                    protection["status"] = resp.status
            except Exception:
                pass

        try:
            page.on("response", _on_response)
        except Exception:
            pass

        try:
            self.logger.info(f"[conad] Apertura {self.homepage} e verifica CAP {self.cap}...")
            resp = await page.goto(self.homepage, wait_until="domcontentloaded", timeout=60000)
            await self.human_pause(2.0, 3.2)

            if resp is not None and resp.status >= 400:
                extra = " (tipico della modalità headless: usa headless=false)" if resp.status == 406 else ""
                self.logger.issue(
                    self.chain_id,
                    "setup_location/homepage",
                    f"La homepage ha risposto HTTP {resp.status}{extra}",
                    selector=self.SELECTORS["entry_address_input"],
                    url=page.url,
                )
                self.skip_manual = self.headless
                await self.save_debug_html(page, "homepage_http_error")
                return False

            await self.dismiss_cookie_banner(page)
            await self.human_pause(0.6, 1.4)

            if getattr(self, "force_relocation", False):
                # Multi-CAP: il browser condivide i cookie tra i CAP, quindi azzeriamo lo
                # stato del punto vendita per far ricomparire il campo indirizzo di ingresso.
                await self._reset_site_state(page)
                try:
                    await page.goto(self.homepage, wait_until="domcontentloaded", timeout=60000)
                    await self.human_pause(2.2, 3.4)
                    await self.dismiss_cookie_banner(page)
                    await self.human_pause(0.6, 1.4)
                except Exception as exc:
                    self.logger.warn(f"[conad] Ricaricamento homepage dopo reset non riuscito: {type(exc).__name__}: {exc}")

            if await self.check_location(page):
                if getattr(self, "force_relocation", False):
                    self.logger.warn(
                        f"[conad] Punto vendita ancora attivo dopo il reset ({self.supermarket_name}): "
                        f"potrebbe non corrispondere al CAP {self.cap}."
                    )
                else:
                    self.logger.info(f"[conad] Punto vendita già attivo: {self.supermarket_name}")
                    return True

            # --- Campo indirizzo / CAP -------------------------------------
            address_input = await self.wait_visible(page, self.SELECTORS["entry_address_input"], 8000)
            if address_input is None:
                self.logger.issue(
                    self.chain_id,
                    "setup_location/campo_indirizzo",
                    "Campo indirizzo CAP non trovato nella pagina di ingresso",
                    selector=self.SELECTORS["entry_address_input"],
                    url=page.url,
                )
                await self.save_debug_html(page, "setup_no_address_input")
                return False

            await self.safe_click(address_input)
            await self.human_pause(0.3, 0.7)
            try:
                await address_input.fill("")
            except Exception:
                pass
            await self.human_type(address_input, self.cap)

            suggestion = await self.wait_visible(page, self.SELECTORS["address_suggestion"], 10000)
            if suggestion is None:
                self.logger.issue(
                    self.chain_id,
                    "setup_location/suggerimenti_indirizzo",
                    "Nessun suggerimento indirizzo comparso dopo il CAP (Google Places non caricato, CAP non valido o selettore cambiato)",
                    selector=self.SELECTORS["address_suggestion"],
                    url=page.url,
                )
                await self.save_debug_html(page, "setup_no_suggestions")
                return False

            await self.human_pause(1.1, 1.9)
            chosen = False
            try:
                items = page.locator(f"{self.SELECTORS['address_suggestion']} >> visible=true")
                count = await items.count()
                target = None
                # Preferisce il suggerimento che contiene il CAP (es. "21021 Angera, VA, Italia").
                for i in range(count):
                    text = normalize_space(await items.nth(i).inner_text())
                    if self.cap in text:
                        target = items.nth(i)
                        break
                if target is None and count:
                    target = items.first
                if target is not None:
                    try:
                        await target.click(timeout=6000)
                        chosen = True
                    except Exception:
                        # Il dropdown di Google Places può spostarsi durante l'animazione:
                        # riprova sul testo interno e, in ultima istanza, da tastiera.
                        try:
                            await target.locator(".pac-item-query").first.click(timeout=3000)
                            chosen = True
                        except Exception:
                            try:
                                await address_input.press("ArrowDown")
                                await address_input.press("Enter")
                                chosen = True
                            except Exception:
                                chosen = False
            except Exception:
                chosen = False
            if not chosen:
                self.logger.issue(
                    self.chain_id,
                    "setup_location/selezione_suggerimento",
                    "Impossibile cliccare il suggerimento indirizzo",
                    selector=self.SELECTORS["address_suggestion"],
                    url=page.url,
                )
                await self.save_debug_html(page, "setup_suggestion_click_failed")
                return False

            await self.human_pause(1.4, 2.4)

            # --- "Ordina e ritira" -> pulsante Seleziona -------------------
            pickup_btn = await self.wait_visible(page, self.SELECTORS["onboarding_pickup_button"], 6000)
            if pickup_btn is None:
                # A volte il click sul suggerimento non apre il modal al primo colpo:
                # riprova con il tasto Invio nel campo indirizzo (voce già evidenziata).
                try:
                    await address_input.press("Enter")
                except Exception:
                    pass
                pickup_btn = await self.wait_visible(page, self.SELECTORS["onboarding_pickup_button"], 8000)
            if pickup_btn is None:
                clicked_js = False
                try:
                    clicked_js = await page.evaluate(
                        """() => {
                            const b = Array.from(document.querySelectorAll('#modal-onboarding button'))
                                .find(x => x.offsetParent && /Seleziona/i.test(x.innerText || ''));
                            if (b) { b.click(); return true; }
                            return false;
                        }"""
                    )
                except Exception:
                    clicked_js = False
                if not clicked_js:
                    self.logger.issue(
                        self.chain_id,
                        "setup_location/pulsante_ritiro",
                        "Pulsante 'Seleziona' di 'Ordina e ritira' non trovato nel modal di onboarding",
                        selector=self.SELECTORS["onboarding_pickup_button"],
                        url=page.url,
                    )
                    await self.save_debug_html(page, "setup_no_pickup_button")
                    return False
            else:
                await self.human_pause(0.4, 0.9)
                await self.safe_click(pickup_btn)

            # --- Lista punti vendita ---------------------------------------
            store_card = await self.wait_visible(page, self.SELECTORS["store_card"], 16000)
            if store_card is None:
                self.logger.issue(
                    self.chain_id,
                    "setup_location/lista_negozi",
                    f"Nessun punto vendita trovato per il CAP {self.cap} (CAP non coperto o selettore card negozio cambiato)",
                    selector=self.SELECTORS["store_card"],
                    url=page.url,
                )
                await self.save_debug_html(page, "setup_no_stores")
                return False

            await self.human_pause(0.8, 1.6)
            selected_idx = 0
            selected_label = ""
            try:
                cards = page.locator(f"{self.SELECTORS['store_card']} >> visible=true")
                count = await cards.count()
                for i in range(count):
                    text = normalize_space(await cards.nth(i).inner_text())
                    if i == 0:
                        selected_label = text[:170]
                    if self.cap in text:
                        selected_idx = i
                        selected_label = text[:170]
                        break
                self.logger.info(f"[conad] Punto vendita selezionato: {selected_label}")
                clicked_card = await self.safe_click(cards.nth(selected_idx))
            except Exception:
                clicked_card = False
            if not clicked_card:
                self.logger.issue(
                    self.chain_id,
                    "setup_location/click_negozio",
                    "Impossibile cliccare la card del punto vendita",
                    selector=self.SELECTORS["store_card"],
                    url=page.url,
                )
                return False

            await self.human_pause(0.8, 1.6)
            confirm = await self.wait_visible(page, self.SELECTORS["confirm_store_button"], 5000)
            if confirm is None:
                self.logger.issue(
                    self.chain_id,
                    "setup_location/conferma_negozio",
                    "Pulsante 'Conferma il negozio' non trovato dopo la selezione del punto vendita",
                    selector=self.SELECTORS["confirm_store_button"],
                    url=page.url,
                )
                await self.save_debug_html(page, "setup_no_confirm_button")
                return False

            await self.safe_click(confirm)

            # La conferma chiama una funzione protetta (reCAPTCHA/browser proof).
            deadline = time.monotonic() + 14.0
            while time.monotonic() < deadline:
                await asyncio.sleep(0.8)
                try:
                    if await self.check_location(page):
                        self.logger.info(f"[conad] Punto vendita confermato: {self.supermarket_name}")
                        return True
                except Exception:
                    # navigazione in corso
                    continue

            if protection["blocked"]:
                self.logger.warn(
                    "[conad] Conferma del punto vendita bloccata dalla protezione anti-bot del sito "
                    f"(HTTP {protection['status']}). Nessun bypass tentato: serve la conferma manuale nel browser."
                )
            else:
                self.logger.issue(
                    self.chain_id,
                    "setup_location/conferma_negozio",
                    "Conferma del punto vendita non completata: il sito non ha attivato il negozio. "
                    "Se il pulsante è stato cliccato, verificare se il flusso di conferma o il rilevamento "
                    "del negozio (window.pointOfService) sono cambiati.",
                    selector=self.SELECTORS["confirm_store_button"],
                    url=page.url,
                )
                await self.save_debug_html(page, "setup_confirm_failed")
            return False

        except Exception as exc:
            self.logger.error(f"[conad] Errore durante setup_location: {type(exc).__name__}: {exc}")
            await self.save_debug_html(page, "setup_exception")
            return False

    # ------------------------------------------------------------------ #
    # Ricerca prodotti
    # ------------------------------------------------------------------ #
    async def search_products(self, page, query: str, max_items: int = 40) -> list[CatalogOfferItem]:
        query = normalize_space(query)
        if not query:
            return []
        url = f"{self.homepage}search?query={quote(query, safe='')}"
        try:
            resp = await page.goto(url, wait_until="domcontentloaded", timeout=60000)
            await self.human_pause(1.2, 2.2)
            if resp is not None and resp.status >= 400:
                self.logger.issue(
                    self.chain_id,
                    "search_products/navigazione",
                    f"La pagina di ricerca per '{query}' ha risposto HTTP {resp.status}",
                    selector=self.SELECTORS["search_results_container"],
                    url=page.url,
                )
                return []

            await self.dismiss_cookie_banner(page)

            cards_found = await self.wait_visible(page, self.SELECTORS["search_result_card"], 15000)
            if cards_found is None:
                # Può essere una ricerca senza risultati: controlla il contenitore risultati.
                container = await self.wait_visible(page, self.SELECTORS["search_results_container"], 3000)
                body_text = ""
                try:
                    body_text = normalize_space(await page.locator("body").inner_text())[:400]
                except Exception:
                    pass
                if container is None or re.search(r"nessun risultato|0 risultati", body_text, re.I):
                    self.logger.info(f"[conad] '{query}': nessun prodotto in pagina.")
                else:
                    self.logger.issue(
                        self.chain_id,
                        "search_products/griglia",
                        f"Nessuna scheda prodotto trovata per '{query}' (selettore griglia risultati da verificare)",
                        selector=self.SELECTORS["search_result_card"],
                        url=page.url,
                    )
                    await self.save_debug_html(page, f"search_no_cards_{query}")
                return []

            raw_cards = await self._extract_raw_cards(page)
        except Exception as exc:
            self.logger.error(f"[conad] Errore ricerca '{query}': {type(exc).__name__}: {exc}")
            await self.save_debug_html(page, f"search_exception_{query}")
            return []

        items: list[CatalogOfferItem] = []
        skipped_no_price = 0
        seen_ids: set[str] = set()
        base_url = self.homepage.rstrip("/")

        for raw in raw_cards:
            dp = raw.get("dp") or {}
            if not isinstance(dp, dict):
                dp = {}
            name = normalize_space(raw.get("name") or dp.get("nome") or "")
            href = normalize_space(raw.get("href") or "")
            product_id = normalize_space(str(dp.get("code") or raw.get("productId") or ""))
            if not product_id and href:
                m = re.search(r"--(\d+)(?:$|[?#])", href)
                if m:
                    product_id = m.group(1)
            if not name or not product_id:
                continue

            price = self._resolve_price(raw, dp)
            if price is None or price <= 0:
                skipped_no_price += 1
                continue

            original_price = self._resolve_original_price(raw, dp, price)
            badges = [normalize_space(b) for b in (raw.get("badges") or []) if normalize_space(b)]
            badges = list(dict.fromkeys(b for b in badges if len(b) <= 60))

            is_promo, promo_label = self._promo_fields(price, original_price, badges, dp)

            brand = clean_brand(raw.get("brand") or dp.get("marchio"), name, title_case_upper=True)
            card_qty = normalize_quantity_text(raw.get("quantity") or "")
            name_qty = parse_quantity_label(name)
            if re.search(r"\d\s*[xX×]\s*\d", name) and name_qty:
                quantity_label = name_qty
            else:
                quantity_label = card_qty or name_qty
            unit_price_label = normalize_unit_price_label(raw.get("unitPrice") or "")
            if not unit_price_label:
                unit_price_label = compute_unit_price(price, quantity_label)

            hint = dp.get("categoriaSecondoLivello") or dp.get("categoriaTerzoLivello") or ""
            category = guess_category(query=query, name=name, hint=hint or None)

            image_url = absolute_url(base_url, raw.get("img") or dp.get("defaultImgSrc") or "")
            product_url = absolute_url(base_url, href)
            ean = normalize_space(str(dp.get("ean") or dp.get("barcode") or dp.get("gtin") or ""))
            item_id = build_item_id(self.chain_id, product_id, self.cap)
            if item_id in seen_ids:
                continue
            seen_ids.add(item_id)

            items.append(
                CatalogOfferItem(
                    id=item_id,
                    storeProductId=product_id,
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
                    price=price,
                    originalPrice=original_price,
                    isPromo=is_promo,
                    promoLabel=promo_label,
                    productUrl=product_url,
                )
            )
            if len(items) >= max_items:
                break

        if skipped_no_price:
            note = " (punto vendita non selezionato o prodotti non disponibili per il negozio)" if not self._store_ready else ""
            self.logger.warn(f"[conad] '{query}': {skipped_no_price} prodotti senza prezzo ignorati{note}.")
        if not items and raw_cards:
            self.logger.issue(
                self.chain_id,
                "search_products/estrazione",
                f"Nessuna offerta valida estratta per '{query}' nonostante {len(raw_cards)} schede trovate (prezzi assenti o parsing da aggiornare)",
                selector=self.SELECTORS["search_result_card"],
                url=page.url,
            )
        if len(raw_cards) >= 40 and max_items > 40:
            self.logger.info("[conad] La pagina di ricerca mostra 40 prodotti: max_items > 40 viene limitato a 40 per query.")
        return items

    @staticmethod
    def _resolve_price(raw: dict, dp: dict) -> float | None:
        for key in ("priceText",):
            price = parse_price(raw.get(key))
            if price is not None and price > 0:
                return price
        for key in ("discountedPrice", "promoPrice", "price", "sellingPrice", "finalPrice"):
            value = dp.get(key)
            if isinstance(value, (int, float)) or (isinstance(value, str) and value.strip()):
                price = parse_price(value)
                if price is not None and price > 0:
                    return price
        base = parse_price(dp.get("basePrice"))
        if base is not None and base > 0:
            return base
        return None

    @staticmethod
    def _resolve_original_price(raw: dict, dp: dict, current: float) -> float | None:
        candidates: list = [raw.get("oldText")]
        for key in ("fullPrice", "oldPrice", "originalPrice", "listPrice", "priceBefore", "prezzoBarrato"):
            if key in dp:
                candidates.append(dp.get(key))
        # basePrice è spesso il prezzo pieno quando il prodotto è in promozione
        if "basePrice" in dp:
            candidates.append(dp.get("basePrice"))
        for candidate in candidates:
            value = parse_price(candidate)
            if value is not None and value > current + 0.005:
                return value
        return None

    @staticmethod
    def _promo_fields(price: float, original_price: float | None, badges: list[str], dp: dict) -> tuple[bool, str]:
        folded_badges = [b.lower() for b in badges]
        discountish = [
            b for b, fb in zip(badges, folded_badges)
            if re.search(r"%|sconto|sottocosto|offerta|promo|3x2|2x1|2x2|1\+1|risparm|barrat", fb)
        ]
        pct = discount_percent(original_price, price)
        promo_label = ""
        is_promo = False

        if original_price is not None:
            is_promo = True
            pct_badge = next((b for b in discountish if "%" in b), "")
            promo_label = pct_badge or (f"-{pct}%" if pct >= 1 else (discountish[0] if discountish else "Promozione"))

        # Eventuali campi promo espliciti nel JSON della card
        if not is_promo:
            for key in ("percentualeSconto", "discountPercent", "scontoPercent"):
                if dp.get(key) not in (None, "", 0, "0"):
                    is_promo = True
                    val = normalize_space(str(dp.get(key))).replace("%", "").replace(",", ".")
                    try:
                        promo_label = f"-{int(round(float(val)))}%"
                    except ValueError:
                        promo_label = "-" + normalize_space(str(dp.get(key)))
                    break
        if not is_promo and discountish:
            is_promo = True
            promo_label = discountish[0]
        if not is_promo and badges:
            # Es. badge "Bassi e Fissi": iniziativa di prezzo, non sconto con prezzo barrato.
            promo_label = badges[0]
        return is_promo, promo_label

    async def _extract_raw_cards(self, page) -> list[dict]:
        raw = await page.evaluate(
            """() => {
                const txt = e => (e ? (e.innerText || e.textContent || '') : '').replace(/\\s+/g, ' ').trim();
                // Solo la griglia dei risultati (evita eventuali caroselli "in evidenza").
                const resultsRoot = document.querySelector('.product-results');
                const cards = Array.from((resultsRoot || document).querySelectorAll('.component-ProductCard, [data-product]'));
                const seen = new Set();
                const out = [];
                for (const el of cards) {
                    if (seen.has(el)) continue;
                    seen.add(el);
                    let dp = null;
                    const attr = el.getAttribute('data-product');
                    if (attr) {
                        try { dp = JSON.parse(attr); } catch (e) { dp = null; }
                    }
                    const linkEl = el.querySelector('a.product[href], a[href*="/p/"]');
                    const href = linkEl ? (linkEl.getAttribute('href') || '') : '';
                    // Immagine prodotto: esclude i badge promozionali (es. logo Bassi e Fissi).
                    const imgEl = el.querySelector('.product-img img') || Array.from(el.querySelectorAll('img'))
                        .find(i => !i.closest('.promo-badges, .badges-container, .taglio-prezzo, .card-bottom'));
                    const img = imgEl ? (imgEl.getAttribute('data-src') || imgEl.getAttribute('src') || '') : '';
                    const name = (dp && dp.nome) ? dp.nome : txt(el.querySelector('h3, .product-description'));
                    const brandEl = el.querySelector('.product-brand, .marchio');
                    const brand = (dp && dp.marchio) ? dp.marchio : txt(brandEl);
                    const quantity = txt(el.querySelector('.product-quantity'));
                    const unitPrice = txt(el.querySelector('.product-price-kg'));
                    const priceEl = el.querySelector('.product-price-red') || el.querySelector('.product-price');
                    const priceText = txt(priceEl);

                    // Prezzo barrato / originale (solo elementi visibili fuori dal widget quantità)
                    let oldText = '';
                    const oldSelectors = [
                        '.product-price-original', '.price-original', '.price-old', '.old-price',
                        '[class*="product-price-old"]', '[class*="old-price"]', '[class*="price-old"]',
                        '[class*="sconto-old"]', '[class*="barrato"]', '[class*="prezzo-originale"]',
                        '[class~="old"]', 'del', 's'
                    ];
                    for (const sel of oldSelectors) {
                        for (const node of el.querySelectorAll(sel)) {
                            if (!node || !node.offsetParent) continue;
                            if (node.closest('.add-quantity, .var-weight, .alert, .card-bottom, .feedback-overlay-pcard')) continue;
                            const t = txt(node);
                            if (t && /\\d/.test(t)) { oldText = t; break; }
                        }
                        if (oldText) break;
                    }

                    // Badge promozionali (testo o alt delle immagini)
                    const badges = [];
                    for (const node of el.querySelectorAll('.promo-badges img, .badges-container img')) {
                        const alt = (node.getAttribute('alt') || '').trim();
                        if (alt) badges.push(alt);
                    }
                    for (const node of el.querySelectorAll('.promo-badges :not(img), .badges-container :not(img), .taglio-prezzo .uk-badge, .taglio-prezzo .label, .price-promo-label, .promo-label')) {
                        const t = txt(node);
                        if (t && t.length <= 60) badges.push(t);
                    }
                    const uniqBadges = Array.from(new Set(badges));
                    out.push({
                        dp, href, img, name, brand, quantity, unitPrice, priceText, oldText,
                        badges: uniqBadges,
                        productId: (dp && (dp.code || dp.id)) ? String(dp.code || dp.id) : '',
                    });
                }
                return out;
            }"""
        )
        return raw if isinstance(raw, list) else []

    # ------------------------------------------------------------------ #
    # Full catalog: scoperta categorie e scansione completa
    # ------------------------------------------------------------------ #
    async def discover_categories(self, page) -> list[dict]:
        """Legge dal menu della home i reparti di primo livello (/c/<slug>--<codice>)."""
        try:
            await page.goto(self.homepage, wait_until="domcontentloaded", timeout=60000)
            await self.human_pause(1.5, 2.5)
            await self.dismiss_cookie_banner(page)
        except Exception as exc:
            self.logger.warn(f"[conad] discover_categories: home non raggiungibile ({type(exc).__name__}: {exc}).")
            return []
        anchors = await page.evaluate(
            """() => {
                const out = [];
                const seen = new Set();
                document.querySelectorAll('a[href^="/c/"]').forEach(a => {
                    const href = a.getAttribute('href') || '';
                    const m = href.match(/^\\/c\\/([^?#]+?)--(\\d+)$/);
                    if (!m) return;
                    const text = (a.innerText || a.textContent || '').replace(/\\s+/g, ' ').trim();
                    if (!text || seen.has(href)) return;
                    seen.add(href);
                    out.push({href: href, name: text, code: m[2]});
                });
                return out;
            }"""
        )
        cats: list[dict] = []
        seen_codes: set[str] = set()
        for a in anchors or []:
            code = str(a.get("code") or "")
            # Solo i reparti di primo livello (codice a 2 cifre): la pagina /c/<slug>--<codice>
            # elenca tutti i prodotti del reparto, con categoria 1/2/3 livello nel JSON della card.
            if len(code) != 2 or code in seen_codes:
                continue
            seen_codes.add(code)
            name = normalize_space(str(a.get("name") or ""))
            if not name:
                continue
            cats.append(
                self.build_category_info(
                    id=f"conad:{code}",
                    name=name,
                    path=[name],
                    url=absolute_url(self.homepage, str(a.get("href") or "")),
                    code=code,
                )
            )
        self.logger.info(f"[conad] Categorie scoperte dal menu: {len(cats)} reparti.")
        return cats

    async def crawl_category(self, page, category_info: dict) -> list[CatalogOfferItem]:
        """Scorre tutte le pagine della categoria (pagina /c/<slug>--<codice> + eventuale paginazione)."""
        url = str(category_info.get("url") or "")
        cat_name = normalize_space(str(category_info.get("name") or category_info.get("category") or ""))
        if not url:
            return []
        goto_error = ""
        for attempt in range(2):
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=45000)
                goto_error = ""
                break
            except Exception as exc:
                goto_error = f"{type(exc).__name__}: {str(exc)[:140]}"
                if attempt == 0:
                    await asyncio.sleep(1.5)
        if goto_error:
            raise CatalogCrawlError(f"navigazione categoria fallita ({goto_error})")
        await self.human_pause(1.0, 1.8)
        await self.dismiss_cookie_banner(page)

        raw_cards: list[dict] = []
        seen_raw: set[str] = set()
        pages = 0
        max_pages = 200
        while pages < max_pages:
            pages += 1
            if pages == 1:
                await self.wait_visible(page, self.SELECTORS["search_result_card"], 15000)
            else:
                await self.wait_visible(page, self.SELECTORS["search_result_card"], 6000)
            batch = await self._extract_raw_cards(page)
            new_batch = 0
            for raw in batch:
                dp = raw.get("dp") if isinstance(raw.get("dp"), dict) else {}
                pid = str(dp.get("code") or raw.get("productId") or raw.get("href") or "")
                if not pid or pid in seen_raw:
                    continue
                seen_raw.add(pid)
                raw_cards.append(raw)
                new_batch += 1
            if new_batch == 0:
                break
            # Paginazione classica (se presente): clicca la pagina successiva.
            clicked_next = await page.evaluate(
                """() => {
                    const root = document.querySelector('.component-Pagination');
                    if (!root) return false;
                    const next = root.querySelector('li.uk-pagination-next:not(.uk-disabled) a, li.uk-pagination-next:not(.uk-disabled) button, a[aria-label*="uccessiv" i], button[aria-label*="uccessiv" i]');
                    if (next && (next.offsetWidth || next.offsetHeight || next.getClientRects().length)) { next.click(); return true; }
                    return false;
                }"""
            )
            if not clicked_next:
                break
            await self.human_pause(1.4, 2.4)

        if not raw_cards:
            self.logger.warn(f"[conad] Categoria '{cat_name}': nessuna scheda prodotto trovata in pagina.")
            return []
        items = self._build_catalog_items(raw_cards, category_info)
        self.logger.info(
            f"[conad] Categoria '{cat_name}': {len(raw_cards)} schede in {pages} pagina/e, {len(items)} prodotti con prezzo."
        )
        return items

    def _build_catalog_items(self, raw_cards: list[dict], category_info: dict) -> list[CatalogOfferItem]:
        """Converte le schede della categoria in CatalogOfferItem con category/subcategory reali."""
        items: list[CatalogOfferItem] = []
        seen: set[str] = set()
        base_url = self.homepage.rstrip("/")
        cat_top = normalize_space(str(category_info.get("category") or ""))
        cat_sub = normalize_space(str(category_info.get("subcategory") or ""))
        for raw in raw_cards:
            dp = raw.get("dp") if isinstance(raw.get("dp"), dict) else {}
            name = normalize_space(raw.get("name") or dp.get("nome") or "")
            href = normalize_space(raw.get("href") or "")
            product_id = normalize_space(str(dp.get("code") or raw.get("productId") or ""))
            if not product_id and href:
                m = re.search(r"--(\d+)(?:$|[?#])", href)
                if m:
                    product_id = m.group(1)
            if not name or not product_id:
                continue
            price = self._resolve_price(raw, dp)
            if price is None or price <= 0:
                continue
            original_price = self._resolve_original_price(raw, dp, price)
            badges = [normalize_space(b) for b in (raw.get("badges") or []) if normalize_space(b)]
            badges = list(dict.fromkeys(b for b in badges if len(b) <= 60))
            is_promo, promo_label = self._promo_fields(price, original_price, badges, dp)
            brand = clean_brand(raw.get("brand") or dp.get("marchio"), name, title_case_upper=True)
            card_qty = normalize_quantity_text(raw.get("quantity") or "")
            name_qty = parse_quantity_label(name)
            if re.search(r"\d\s*[xX×]\s*\d", name) and name_qty:
                quantity_label = name_qty
            else:
                quantity_label = card_qty or name_qty
            unit_price_label = normalize_unit_price_label(raw.get("unitPrice") or "")
            if not unit_price_label:
                unit_price_label = compute_unit_price(price, quantity_label)

            # Categorie reali dal menu Conad (presenti nel JSON della scheda).
            cat1 = normalize_space(dp.get("categoriaPrimoLivello") or "")
            cat2 = normalize_space(dp.get("categoriaSecondoLivello") or "")
            cat3 = normalize_space(dp.get("categoriaTerzoLivello") or "")
            category = cat1 or cat_top or normalize_space(str(category_info.get("name") or ""))
            sub_parts = [p for p in (cat2, cat3) if p]
            subcategory = " > ".join(sub_parts) if sub_parts else cat_sub

            item_id = build_item_id(self.chain_id, product_id, self.cap)
            if item_id in seen:
                continue
            seen.add(item_id)
            items.append(
                CatalogOfferItem(
                    id=item_id,
                    storeProductId=product_id,
                    ean=normalize_space(str(dp.get("ean") or dp.get("barcode") or dp.get("gtin") or "")),
                    name=name,
                    brand=brand,
                    category=category,
                    subcategory=subcategory,
                    quantityLabel=quantity_label,
                    unitPriceLabel=unit_price_label,
                    imageUrl=absolute_url(base_url, raw.get("img") or dp.get("defaultImgSrc") or ""),
                    supermarketId=self.chain_id,
                    supermarketName=self.supermarket_name,
                    cap=self.cap,
                    price=price,
                    originalPrice=original_price,
                    isPromo=is_promo,
                    promoLabel=promo_label,
                    productUrl=absolute_url(base_url, href),
                )
            )
        return items
