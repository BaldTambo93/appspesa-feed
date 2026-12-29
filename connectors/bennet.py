"""Connettore Bennet Drive (www.bennet.com).

Bennet espone il catalogo online con prezzi e disponibilita' legati al punto
vendita Bennet Drive selezionato. Il sito e' protetto da Akamai (curl viene
bloccato) e va usato nel Chrome reale via CDP.

Flusso:
  - setup_location():
      1. geolocalizza il CAP (zippopotam.us, come per EBSN) e chiede a Bennet i
         punti vendita piu' vicini: GET `/pos/nearestList?latitude=..&longitude=..`
         (fallback: ricerca nel storefinder con Google Places);
      2. se non ci sono punti vendita raggiungibili solleva `LocationNotCoveredError`;
      3. seleziona il punto vendita piu' vicino con POST `/pos/select` (body JSON
         con l'id negozio, header CSRF token) e ricarica la home verificando
         `data-store` nell'header (`.js-posselection`).
  - search_products():
      apre `/search?text=<query>`: le schede sono `article.hit.js-article` con
      prezzo, prezzo promozionale (`data-discountprice`), prezzo barrato, unita',
      badge promo, immagine e URL nei `data-*`; lo scroll in fondo carica altre
      20 schede per volta (infinite scroll).
"""

from __future__ import annotations

import asyncio
import re
from urllib.parse import quote_plus

from connectors.base import BaseConnector, CatalogCrawlError, LocationNotCoveredError
from connectors.category_utils import guess_category_safe
from connectors.ebsn import geocode_cap
from extraction import (
    absolute_url,
    clean_brand,
    compute_unit_price,
    normalize_quantity_text,
    normalize_space,
    normalize_unit_price_label,
    parse_price,
)
from models import CatalogOfferItem, build_item_id


class BennetConnector(BaseConnector):
    chain_id = "bennet"
    chain_label = "Bennet"
    supermarket_id = "bennet"
    homepage = "https://www.bennet.com/"
    default_name_template = "Bennet - CAP {cap}"
    SELECTORS = {
        "pos_header": ".js-posselection",
        "storefinder_input": "#searchStoreInput",
        "storefinder_list": ".storefinder__list .store",
        "search_cards": "article.hit.js-article",
    }

    # ------------------------------------------------------------------ #
    # Negozio / copertura CAP
    # ------------------------------------------------------------------ #
    async def setup_location(self, page, cap: str) -> bool:
        self.cap = normalize_space(str(cap))
        self._store_ready = False
        self.supermarket_name = self.default_name_template.format(chain_label=self.chain_label, cap=self.cap)

        try:
            await page.goto(self.homepage, wait_until="domcontentloaded", timeout=90000)
        except Exception as exc:
            self.logger.warn(f"[{self.chain_id}] Home non raggiungibile ({type(exc).__name__}: {exc}).")
            return False
        await self.dismiss_cookie_banner(page)
        await self.human_pause(0.8, 1.6)

        store: dict | None = None
        api_answered = False
        geo = await asyncio.to_thread(geocode_cap, self.cap)
        if geo:
            api_answered, store = await self._nearest_store_api(page, geo.get("lat"), geo.get("lon"))
            if store:
                store.setdefault("source", "api")
        if store is None and not api_answered:
            # Fallback: ricerca del CAP nello storefinder (Google Places) e lettura della lista.
            store = await self._nearest_store_ui(page)
        if not store or not store.get("id"):
            self.logger.info(f"[{self.chain_id}] Nessun punto vendita Bennet Drive trovato per il CAP {self.cap}.")
            raise LocationNotCoveredError(
                self.chain_label,
                self.cap,
                reason="nessun punto vendita Bennet Drive raggiungibile per il CAP",
            )

        store_id = normalize_space(str(store.get("id") or ""))
        store_name = normalize_space(str(store.get("name") or "")) or store_id
        selected = await self._select_store(page, store_id)
        if selected:
            self.supermarket_name = f"Bennet Drive - {store_name}"
            self._store_ready = True
            self.logger.info(
                f"[{self.chain_id}] Punto vendita selezionato: {self.supermarket_name} (id {store_id})."
            )
            return True

        # La selezione non e' andata a buon fine: segnala il selettore ma prosegui con il
        # punto vendita della sessione (evita di bloccare tutto il feed).
        self.logger.issue(
            self.chain_id,
            "setup_location",
            f"Selezione del punto vendita Bennet {store_name} (id {store_id}) non confermata nell'header.",
            selector=self.SELECTORS["pos_header"],
            url=page.url,
        )
        self.supermarket_name = f"Bennet Drive - {store_name}"
        return False

    async def _nearest_store_api(self, page, lat, lon) -> tuple[bool, dict | None]:
        """Interroga /pos/nearestList. Ritorna (richiesta_riuscita, negozio|None)."""
        if lat is None or lon is None:
            return False, None
        result = await page.evaluate(
            """async ({lat, lon}) => {
                try {
                    const url = '/pos/nearestList?latitude=' + encodeURIComponent(lat) + '&longitude=' + encodeURIComponent(lon);
                    const r = await fetch(url, {
                        headers: {'X-Requested-With': 'XMLHttpRequest', 'Accept': 'application/json'},
                        credentials: 'include',
                    });
                    const text = await r.text();
                    let data = null;
                    try { data = JSON.parse(text); } catch (e) {}
                    return {status: r.status, data, text: text.slice(0, 300)};
                } catch (e) {
                    return {status: 0, data: null, error: String(e)};
                }
            }""",
            {"lat": lat, "lon": lon},
        )
        if not isinstance(result, dict) or result.get("status") != 200 or result.get("data") is None:
            return False, None
        data = result.get("data")
        stores: list = []
        if isinstance(data, list):
            stores = data
        elif isinstance(data, dict):
            for key in ("stores", "pos", "points", "results", "data", "nearestList"):
                value = data.get(key)
                if isinstance(value, list):
                    stores = value
                    break
        for item in stores:
            if not isinstance(item, dict):
                continue
            store_id = normalize_space(str(item.get("name") or item.get("id") or item.get("storeId") or ""))
            if not store_id:
                continue
            return True, {
                "id": store_id,
                "name": self._format_store_name(item),
                "raw": item,
            }
        return True, None

    @staticmethod
    def _format_store_name(item: dict) -> str:
        desc = normalize_space(str(item.get("description") or item.get("displayName") or ""))
        addr = item.get("address") if isinstance(item.get("address"), dict) else {}
        city = ""
        prov_code = ""
        if isinstance(addr, dict):
            city = normalize_space(str(addr.get("city") or addr.get("town") or addr.get("locality") or ""))
            province = addr.get("province")
            if isinstance(province, dict):
                prov_code = normalize_space(str(province.get("provinceCode") or province.get("code") or province.get("name") or ""))
            elif isinstance(province, str):
                prov_code = normalize_space(province)
        name = desc if desc and not re.fullmatch(r"[\d\s]+", desc) else (city or "")
        if not name:
            name = str(item.get("name") or "").strip()
        if prov_code and name and f"({prov_code})" not in name:
            name = f"{name} ({prov_code})"
        return name

    async def _nearest_store_ui(self, page) -> dict | None:
        """Fallback: cerca il CAP nello storefinder e legge il primo punto vendita."""
        try:
            await page.goto("https://www.bennet.com/storefinder", wait_until="domcontentloaded", timeout=90000)
        except Exception:
            return None
        await page.wait_for_timeout(8000)
        await self.dismiss_cookie_banner(page)
        await page.wait_for_timeout(1200)
        try:
            await page.evaluate(
                """() => { const el = document.querySelector('#searchStoreInput'); if (el) { el.focus(); el.click(); } }"""
            )
            await page.keyboard.type(self.cap, delay=160)
            await page.wait_for_timeout(5000)
            await page.keyboard.press("ArrowDown")
            await page.wait_for_timeout(350)
            await page.keyboard.press("Enter")
        except Exception:
            return None
        data = None
        for _ in range(15):
            await page.wait_for_timeout(1000)
            data = await page.evaluate(
                """() => {
                    const vis = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
                    const stores = Array.from(document.querySelectorAll('.storefinder__list .store'))
                        .filter(e => vis(e) && (e.innerText || '').trim());
                    if (!stores.length) return null;
                    const s = stores[0];
                    return {
                        id: s.id || '',
                        name: s.getAttribute('data-description') || ((s.querySelector('.visually-heading') || {}).innerText || '').trim(),
                        lat: s.getAttribute('data-lat'), lng: s.getAttribute('data-lng'),
                        count: stores.length,
                    };
                }"""
            )
            if data and data.get("id"):
                return data
        return None

    async def _select_store(self, page, store_id: str) -> bool:
        """POST /pos/select e verifica che l'header mostri il nuovo punto vendita."""
        result = await page.evaluate(
            """async (storeId) => {
                const token = document.documentElement.getAttribute('data-csrftoken') || '';
                try {
                    const r = await fetch('/pos/select', {
                        method: 'POST',
                        headers: {
                            'X-Requested-With': 'XMLHttpRequest',
                            'Content-Type': 'application/json',
                            'CSRFToken': token,
                            'Cookie': token,
                        },
                        credentials: 'include',
                        body: JSON.stringify(storeId),
                    });
                    const text = await r.text();
                    return {status: r.status, text: text.slice(0, 220)};
                } catch (e) {
                    return {status: 0, text: '', error: String(e)};
                }
            }""",
            store_id,
        )
        self.logger.info(
            f"[{self.chain_id}] /pos/select id={store_id}: HTTP {result.get('status')} -> {(result.get('text') or result.get('error') or '')[:80]}"
        )
        try:
            await page.goto(self.homepage, wait_until="domcontentloaded", timeout=90000)
            await page.wait_for_timeout(2500)
        except Exception:
            pass
        current = ""
        try:
            current = await page.evaluate(
                """() => { const el = document.querySelector('.js-posselection'); return el ? (el.getAttribute('data-store') || '') : ''; }"""
            )
        except Exception:
            pass
        return normalize_space(str(current or "")) == store_id

    # ------------------------------------------------------------------ #
    # Ricerca prodotti
    # ------------------------------------------------------------------ #
    async def search_products(self, page, query: str, max_items: int = 40) -> list[CatalogOfferItem]:
        query = normalize_space(query)
        if not query:
            return []
        url = f"https://www.bennet.com/search?text={quote_plus(query)}"
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=90000)
        except Exception as exc:
            self.logger.warn(f"[{self.chain_id}] Ricerca '{query}': navigazione fallita ({type(exc).__name__}: {exc}).")
            return []
        await self.dismiss_cookie_banner(page)
        try:
            await page.wait_for_selector(self.SELECTORS["search_cards"], state="attached", timeout=15000)
        except Exception:
            pass
        await self.human_pause(0.6, 1.2)

        # Infinite scroll: carica altre schede finche' non ne abbiamo abbastanza.
        last_count = -1
        for _ in range(6):
            cards = await self._read_cards(page)
            if len(cards) >= max_items:
                break
            if len(cards) == last_count:
                # nessun nuovo caricamento dopo lo scroll: prova ancora una volta e poi esci
                pass
            last_count = len(cards)
            try:
                await page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
            except Exception:
                break
            await page.wait_for_timeout(2600)
        cards = await self._read_cards(page)

        if not cards:
            self.logger.issue(
                self.chain_id,
                f"search:{query}",
                "Nessuna scheda prodotto trovata nella pagina di ricerca Bennet.",
                selector=self.SELECTORS["search_cards"],
                url=page.url,
            )
            await self.save_debug_html(page, f"search_{query}")
            return []

        items: list[CatalogOfferItem] = []
        seen: set[str] = set()
        for card in cards:
            item = self._card_to_item(card, query)
            if item is None or item.id in seen:
                continue
            seen.add(item.id)
            items.append(item)
            if len(items) >= max_items:
                break
        return items

    async def _read_cards(self, page) -> list[dict]:
        try:
            return await page.evaluate(
                """() => Array.from(document.querySelectorAll('article.hit.js-article')).map(a => {
                    const d = a.dataset || {};
                    const q = sel => { const e = a.querySelector(sel); return e ? (e.textContent || '').replace(/\\s+/g, ' ').trim() : ''; };
                    const img = a.querySelector('img.js-article-image, .hit__image img');
                    const link = a.querySelector('a.hit__pdp[href]') || a.querySelector('a[href]');
                    return {
                        code: d.code || '', name: d.name || '', brand: d.brand || '',
                        price: d.price || '', discountprice: d.discountprice || '',
                        priceperunit: d.priceperunit || '', category: d.category || '',
                        gtm1: d.gtmCategory1 || '', gtm2: d.gtmCategory2 || '', gtm3: d.gtmCategory3 || '',
                        stock: d.stock || '', url: d.gtmUrl || '',
                        current: q('.hit__price .current'), original: q('.hit__price .original'),
                        sizing: q('.hit__sizing'), promo: q('.hit__promo .promo-item__fidelity strong') || q('.hit__promo .promo-item__fidelity'),
                        title: q('.hit__title'),
                        img: img ? (img.currentSrc || img.getAttribute('src') || img.getAttribute('data-src') || '') : '',
                        href: link ? link.getAttribute('href') : '',
                    };
                })"""
            ) or []
        except Exception:
            return []

    def _card_to_item(self, card: dict, query: str) -> CatalogOfferItem | None:
        pid = normalize_space(str(card.get("code") or ""))
        name = normalize_space(str(card.get("name") or card.get("title") or ""))
        if not pid or not name:
            return None
        list_price = parse_price(card.get("price"))
        promo_price = parse_price(card.get("discountprice"))
        current = None
        original = None
        if promo_price is not None and list_price is not None and list_price > promo_price + 0.004:
            current = promo_price
            original = list_price
        else:
            current = list_price if list_price is not None else promo_price
            orig_text = parse_price(card.get("original"))
            if orig_text is not None and current is not None and orig_text > current + 0.004:
                original = orig_text
        if current is None or current <= 0:
            return None

        promo_text = normalize_space(str(card.get("promo") or ""))
        is_promo = original is not None or bool(promo_text) or promo_price is not None
        promo_label = promo_text if promo_text else ("Promo" if is_promo else "")

        sizing = normalize_space(str(card.get("sizing") or ""))
        parts = [p.strip() for p in sizing.split(" - ") if p.strip()]
        quantity_label = normalize_quantity_text(parts[0]) if parts else ""
        unit_price_label = ""
        for part in reversed(parts[1:]):
            if "/" in part or "€ /" in part or "€/" in part:
                unit_price_label = normalize_unit_price_label(part)
                if unit_price_label:
                    break
        if not unit_price_label:
            unit_price_label = compute_unit_price(current, quantity_label)

        product_url = absolute_url("https://www.bennet.com", str(card.get("url") or card.get("href") or ""))
        return CatalogOfferItem(
            id=build_item_id(self.supermarket_id, pid, self.cap),
            storeProductId=pid,
            name=name,
            brand=clean_brand(str(card.get("brand") or ""), name, title_case_upper=True),
            category=guess_category_safe(query, name, str(card.get("category") or "")),
            quantityLabel=quantity_label,
            unitPriceLabel=unit_price_label,
            imageUrl=str(card.get("img") or ""),
            supermarketId=self.supermarket_id,
            supermarketName=self.supermarket_name,
            cap=self.cap,
            price=current,
            originalPrice=original,
            isPromo=is_promo,
            promoLabel=promo_label if is_promo else "",
            productUrl=product_url,
        )

    # ------------------------------------------------------------------ #
    # Full catalog: categorie foglia del mega-menu e infinite scroll completo
    # ------------------------------------------------------------------ #
    async def discover_categories(self, page) -> list[dict]:
        """Legge dal mega-menu Bennet le categorie foglia /Categories/<...>/c/<id> con il loro percorso."""
        try:
            await page.goto(self.homepage, wait_until="domcontentloaded", timeout=90000)
            await page.wait_for_timeout(7500)
            await self.dismiss_cookie_banner(page)
            await page.wait_for_timeout(1200)
        except Exception as exc:
            self.logger.warn(f"[bennet] discover_categories: home non raggiungibile ({type(exc).__name__}: {exc}).")
            return []
        raw = await page.evaluate(
            """() => {
                const out = [];
                const seen = new Set();
                document.querySelectorAll('a[href^="/Categories/"]').forEach(a => {
                    const href = a.getAttribute('href') || '';
                    const m = href.match(/^\\/Categories\\/(.+?)\\/c\\/(\\d+)$/);
                    if (!m || seen.has(href)) return;
                    seen.add(href);
                    out.push({href: href, path: m[1], code: m[2]});
                });
                return out;
            }"""
        )
        entries: list[dict] = []
        seen_href: set[str] = set()
        for entry in raw or []:
            href = str(entry.get("href") or "")
            raw_path = str(entry.get("path") or "").strip("/")
            code = str(entry.get("code") or "")
            if not href or not code or not raw_path or href in seen_href:
                continue
            segments = [s for s in raw_path.split("/") if s]
            if not segments:
                continue
            labels = [self.pretty_label(seg.replace("-", " ")) for seg in segments]
            labels = [l for l in labels if l]
            if not labels or labels[0].casefold().startswith("speciale feste"):
                continue
            seen_href.add(href)
            entries.append({"href": href, "code": code, "raw_path": raw_path.upper(), "labels": labels})

        # Il mega-menu Bennet elenca sia i reparti padri sia i sottoreparti: teniamo solo le
        # categorie foglia (il cui percorso non e' prefisso di un'altra categoria), evitando
        # di riscaricare piu' volte gli stessi prodotti nei reparti padre.
        raw_paths = [e["raw_path"] for e in entries]
        leaves: list[dict] = []
        for e in entries:
            prefix = e["raw_path"] + "/"
            if any(other != e["raw_path"] and other.startswith(prefix) for other in raw_paths):
                continue
            leaves.append(e)

        cats: list[dict] = []
        for e in leaves:
            labels = e["labels"]
            cats.append(
                self.build_category_info(
                    id=f"bennet:{e['code']}",
                    name=labels[-1],
                    path=labels,
                    url=absolute_url("https://www.bennet.com", e["href"]),
                    code=e["code"],
                    slug_path="/".join(labels),
                )
            )
        self.logger.info(
            f"[bennet] Categorie foglia scoperte dal menu: {len(cats)} (da {len(entries)} link, {len(entries) - len(leaves)} reparti padre esclusi)."
        )
        return cats

    async def crawl_category(self, page, category_info: dict) -> list[CatalogOfferItem]:
        """Apre la categoria Bennet e scorre l'infinite scroll fino all'ultimo prodotto."""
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
                goto_error = f"{type(exc).__name__}: {str(exc)[:160]}"
                if attempt == 0:
                    await asyncio.sleep(2.0)
        if goto_error:
            raise CatalogCrawlError(f"navigazione categoria fallita ({goto_error})")
        try:
            await page.wait_for_timeout(3200)
            await self.dismiss_cookie_banner(page)
            try:
                await page.wait_for_selector(self.SELECTORS["search_cards"], state="attached", timeout=10000)
            except Exception:
                pass
            await self.human_pause(0.4, 0.8)
        except Exception as exc:
            raise CatalogCrawlError(f"pagina categoria non pronta ({type(exc).__name__}: {str(exc)[:140]})") from exc

        cards_by_code: dict[str, dict] = {}
        stagnant = 0
        scrolls = 0
        for _ in range(300):
            batch = await self._read_cards(page)
            grew = False
            for card in batch:
                code = normalize_space(str(card.get("code") or ""))
                if code and code not in cards_by_code:
                    cards_by_code[code] = card
                    grew = True
            try:
                prev_count = await page.evaluate("() => document.querySelectorAll('article.hit.js-article').length")
                await page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
            except Exception as exc:
                raise CatalogCrawlError(f"scroll categoria fallito ({type(exc).__name__}: {str(exc)[:120]})") from exc
            # Attende il caricamento in modo adattivo (max ~2.4s) invece di un'attesa fissa.
            loaded_more = False
            for _ in range(6):
                await asyncio.sleep(0.4)
                try:
                    now_count = await page.evaluate("() => document.querySelectorAll('article.hit.js-article').length")
                except Exception:
                    now_count = prev_count
                if now_count > prev_count:
                    loaded_more = True
                    break
            scrolls += 1
            if grew or loaded_more:
                stagnant = 0
            else:
                stagnant += 1
            if stagnant >= 2:
                break

        items: list[CatalogOfferItem] = []
        seen: set[str] = set()
        for card in cards_by_code.values():
            item = self._card_to_item(card, "")
            if item is None:
                continue
            gtm1 = normalize_space(str(card.get("gtm1") or "")).replace("-", " ")
            gtm2 = normalize_space(str(card.get("gtm2") or "")).replace("-", " ")
            gtm3 = normalize_space(str(card.get("gtm3") or "")).replace("-", " ")
            category = self.pretty_label(gtm1) if gtm1 else ""
            sub_parts = [self.pretty_label(g) for g in (gtm2, gtm3) if g]
            subcategory = " > ".join(sub_parts) if sub_parts else ""
            item = self.apply_category_context(
                item,
                category_info,
                category=category or None,
                subcategory=subcategory or None,
            )
            if item.id in seen:
                continue
            seen.add(item.id)
            items.append(item)
        self.logger.info(
            f"[bennet] Categoria '{cat_name}': {len(items)} prodotti con prezzo "
            f"({len(cards_by_code)} schede, {scrolls} scroll)."
        )
        return items
