"""Connettore Pam a Casa (pamacasa.pampanorama.it).

Flusso:
  - la home espone in `window.jsonInfo` l'elenco dei CAP in lista
    (`atHomeZipCodeItems`, non esaustivo: es. Milano 20121 non compare) e
    l'endpoint ufficiale di verifica copertura (`apiEndpointCheckAddress`).
  - setup_location():
      1. geolocalizza il CAP (zippopotam.us, come per EBSN);
      2. interroga l'API di copertura del sito con le coordinate del CAP
         (`GET .../coverage/checkaddress/<lat>,<lon>?tenant=pam`), la stessa
         usata dal sito quando si inserisce un indirizzo;
      3. se nessun negozio copre il CAP (es. 21021 Angera) solleva
         `LocationNotCoveredError`: main.py registra "CAP non coperto" e salta
         il connettore;
      4. altrimenti imposta il negozio con `/changeZipCode?zipCode=..&cityId=..&storeId=..`
         e segue il redirect allo storefront (`/spesa-consegna-domicilio/<cap_negozio>`).
         Per il CAP 20121 (Milano) il negozio che copre la zona e' PAM Forze Armate.
  - search_products(): apre `<storefront>/ricerca?search=<query>` (fino a 42
    schede prodotto per pagina, `section[class*="product_"]`, dati nei `data-*`
    di `div[data-id][data-price]`).
"""

from __future__ import annotations

import asyncio
import json
import re
import urllib.request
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
    parse_quantity_label,
)
from models import CatalogOfferItem, build_item_id


DEFAULT_COVERAGE_ENDPOINT = "https://api-fe.restore.shopping/tenants/v2/coverage/checkaddress/"


class PamConnector(BaseConnector):
    chain_id = "pam"
    chain_label = "Pam a Casa"
    supermarket_id = "pam"
    homepage = "https://pamacasa.pampanorama.it/"
    default_name_template = "Pam a Casa - CAP {cap}"
    SELECTORS = {
        "home_info": "window.jsonInfo && (window.jsonInfo.atHomeZipCodeItems || window.jsonInfo.apiEndpointCheckAddress)",
        "search_product_cards": "section[class*='product_']",
        "card_data": "div[data-id][data-price]",
        "card_link": "a[href*='/prodotto/']",
        "discount": ".discount",
    }

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._search_base = self.homepage

    # ------------------------------------------------------------------ #
    # Home: elenco CAP in lista + endpoint copertura
    # ------------------------------------------------------------------ #
    async def _read_home_info(self, page) -> dict | None:
        try:
            await page.wait_for_function(self.SELECTORS["home_info"], timeout=15000)
        except Exception:
            pass
        try:
            data = await page.evaluate(
                """() => {
                    const info = window.jsonInfo || {};
                    return {
                        zips: info.atHomeZipCodeItems || null,
                        endpoint: info.apiEndpointCheckAddress || '',
                        tenant: info.tenantSlug || 'pam',
                    };
                }"""
            )
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        zips = data.get("zips")
        covered: dict[str, str] = {}
        if isinstance(zips, dict):
            for city_id, items in zips.items():
                if not isinstance(items, list):
                    continue
                for entry in items:
                    if isinstance(entry, dict):
                        cap_value = normalize_space(str(entry.get("Id") or entry.get("Name") or ""))
                        if cap_value:
                            covered[cap_value] = str(city_id)
        return {
            "covered": covered,
            "endpoint": normalize_space(str(data.get("endpoint") or "")) or DEFAULT_COVERAGE_ENDPOINT,
            "tenant": normalize_space(str(data.get("tenant") or "")) or "pam",
        }

    @staticmethod
    def _coverage_request(url: str) -> object:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "AppSpesa-FeedBuilder/1.0 (local tool)",
                "Accept": "application/json",
                "Origin": "https://pamacasa.pampanorama.it",
                "Referer": "https://pamacasa.pampanorama.it/",
            },
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))

    async def _check_coverage(self, lat: float, lon: float, endpoint: str, tenant: str) -> list | None:
        """Verifica copertura tramite l'API ufficiale del sito. None se la richiesta fallisce."""
        url = f"{endpoint.rstrip('/')}/{lat},{lon}?tenant={quote_plus(tenant or 'pam')}"
        try:
            data = await asyncio.to_thread(self._coverage_request, url)
        except Exception as exc:
            self.logger.warn(
                f"[{self.chain_id}] Verifica copertura su coordinate non riuscita ({type(exc).__name__}: {exc})."
            )
            return None
        if isinstance(data, list):
            return data
        return []

    # ------------------------------------------------------------------ #
    # Negozio / copertura CAP
    # ------------------------------------------------------------------ #
    async def setup_location(self, page, cap: str) -> bool:
        self.cap = normalize_space(str(cap))
        self._store_ready = False
        self._search_base = self.homepage
        self.supermarket_name = self.default_name_template.format(chain_label=self.chain_label, cap=self.cap)

        try:
            await page.goto(self.homepage, wait_until="domcontentloaded", timeout=90000)
        except Exception as exc:
            self.logger.warn(f"[{self.chain_id}] Home non raggiungibile ({type(exc).__name__}: {exc}).")
            return False
        await self.dismiss_cookie_banner(page)
        await self.human_pause(1.0, 2.0)

        info = await self._read_home_info(page)
        if info is None:
            self.logger.issue(
                self.chain_id,
                "setup_location",
                "Dati copertura Pam a Casa (jsonInfo) non leggibili: verifica il selettore/JSON.",
                selector=self.SELECTORS["home_info"],
                url=page.url,
            )
            return False

        covered: dict[str, str] = info["covered"]
        city_id = covered.get(self.cap, "")
        geo = await asyncio.to_thread(geocode_cap, self.cap)

        selected: dict | None = None
        coverage_checked = False
        if geo:
            results = await self._check_coverage(geo["lat"], geo["lon"], info["endpoint"], info["tenant"])
            coverage_checked = results is not None
            if results:
                first = next(
                    (
                        entry for entry in results
                        if isinstance(entry, dict)
                        and isinstance(entry.get("store"), dict)
                        and entry["store"].get("id")
                    ),
                    None,
                )
                if first:
                    store = first.get("store") or {}
                    addr = first.get("address") or {}
                    selected = {
                        "store_id": store.get("id"),
                        "store_name": normalize_space(str(store.get("name") or "")),
                        "store_zip": normalize_space(str(store.get("zipCode") or "")),
                        "city_id": normalize_space(str(addr.get("cityId") or store.get("city") or city_id)),
                    }

        if selected is None and self.cap in covered:
            # Fallback: CAP presente nella lista statica della home.
            selected = {"store_id": "", "store_name": "", "store_zip": "", "city_id": city_id}

        if selected is None:
            if coverage_checked and geo:
                detail = f"nessun negozio copre le coordinate del CAP ({geo['lat']}, {geo['lon']}); CAP in lista: {len(covered)}"
            else:
                detail = "CAP assente dall'elenco della home e verifica copertura su coordinate non disponibile"
            self.logger.info(f"[{self.chain_id}] CAP {self.cap} non coperto da {self.chain_label}: {detail}.")
            raise LocationNotCoveredError(self.chain_label, self.cap, reason=detail)

        store_id = str(selected.get("store_id") or "")
        store_name = str(selected.get("store_name") or "")
        city_id = str(selected.get("city_id") or city_id or "")
        await self._select_store(page, self.cap, city_id, store_id)
        if store_name:
            self.supermarket_name = f"Pam a Casa - {store_name}"
        self._store_ready = True
        return True

    async def _select_store(self, page, cap: str, city_id: str, store_id: str) -> None:
        """Imposta il negozio tramite l'endpoint AJAX del form di consegna."""
        result = await page.evaluate(
            """async ({cap, cityId, storeId}) => {
                const url = '/changeZipCode?zipCode=' + encodeURIComponent(cap)
                    + '&cityId=' + encodeURIComponent(cityId) + '&storeId=' + encodeURIComponent(storeId);
                try {
                    const r = await fetch(url, {
                        headers: {'X-Requested-With': 'XMLHttpRequest', 'Accept': 'application/json, text/javascript, */*; q=0.01'},
                        credentials: 'include',
                    });
                    const text = await r.text();
                    return {status: r.status, text: text.slice(0, 600)};
                } catch (e) {
                    return {status: 0, text: '', error: String(e)};
                }
            }""",
            {"cap": cap, "cityId": city_id, "storeId": store_id},
        )
        status = int(result.get("status") or 0)
        text = str(result.get("text") or "")
        redirect = ""
        success = False
        if status == 200 and text:
            try:
                payload = json.loads(text)
                if isinstance(payload, dict):
                    success = bool(payload.get("success", True))
                    redirect = str(payload.get("redirect") or "")
            except Exception:
                match = re.search(r'"redirect"\s*:\s*"([^"]+)"', text)
                redirect = match.group(1).replace("\\/", "/") if match else ""
                success = "true" in text.lower()
        if status == 200 and success:
            self.logger.info(
                f"[{self.chain_id}] CAP {cap} impostato (cityId={city_id}, storeId={store_id}, risposta {status})."
            )
            if redirect and redirect not in ("/", self.homepage):
                target = absolute_url(self.homepage, redirect)
                try:
                    await page.goto(target, wait_until="domcontentloaded", timeout=90000)
                    await page.wait_for_timeout(2500)
                    self._search_base = page.url.split("?")[0].rstrip("/") or self.homepage
                except Exception as exc:
                    self.logger.warn(
                        f"[{self.chain_id}] Storefront Pam non raggiungibile ({type(exc).__name__}: {exc}): "
                        "uso la ricerca sulla home."
                    )
        else:
            self.logger.warn(
                f"[{self.chain_id}] Impostazione CAP {cap} non riuscita (HTTP {status}): "
                "le ricerche useranno il negozio predefinito della sessione."
            )

    # ------------------------------------------------------------------ #
    # Ricerca prodotti
    # ------------------------------------------------------------------ #
    async def search_products(self, page, query: str, max_items: int = 40) -> list[CatalogOfferItem]:
        query = normalize_space(query)
        if not query:
            return []
        base = (self._search_base or self.homepage).rstrip("/") + "/"
        url = f"{base}ricerca?search={quote_plus(query)}"
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=90000)
        except Exception as exc:
            self.logger.warn(f"[{self.chain_id}] Ricerca '{query}': navigazione fallita ({type(exc).__name__}: {exc}).")
            return []
        try:
            await page.wait_for_selector(self.SELECTORS["search_product_cards"], state="attached", timeout=15000)
        except Exception:
            pass
        await self.dismiss_cookie_banner(page)
        await self.human_pause(0.8, 1.6)

        cards = await page.evaluate(
            """() => {
                const out = [];
                document.querySelectorAll("section[class*='product_']").forEach(section => {
                    const data = section.querySelector('[data-id][data-price]');
                    if (!data) return;
                    const d = data.dataset || {};
                    const link = section.querySelector("a[href*='/prodotto/']");
                    const img = section.querySelector('img');
                    const disc = section.querySelector('.discount');
                    const brand = section.querySelector('.brand-name [itemprop="name"], [itemprop="brand"] [itemprop="name"]');
                    out.push({
                        id: d.id || '', name: d.name || '', brand: d.brand || (brand ? brand.textContent : ''),
                        price: d.price || '', old_price: d.oldPrice || '', meta: d.meta || '',
                        img: d.imgSrc || (img ? (img.currentSrc || img.src || img.getAttribute('data-original') || '') : ''),
                        href: link ? link.getAttribute('href') : '',
                        discount: disc ? (disc.textContent || '').replace(/\\s+/g, ' ').trim() : '',
                    });
                });
                return out;
            }"""
        )
        if not cards:
            self.logger.issue(
                self.chain_id,
                f"search:{query}",
                "Nessuna scheda prodotto trovata nella pagina di ricerca Pam a Casa.",
                selector=self.SELECTORS["search_product_cards"],
                url=page.url,
            )
            await self.save_debug_html(page, f"search_{self.cap}_{query}")
            return []

        items: list[CatalogOfferItem] = []
        seen: set[str] = set()
        for card in cards:
            pid = normalize_space(str(card.get("id") or ""))
            name = normalize_space(str(card.get("name") or ""))
            price = parse_price(card.get("price"))
            if not pid or not name or price is None or price <= 0:
                continue
            if pid in seen:
                continue
            seen.add(pid)

            image_url = str(card.get("img") or "").strip()
            ean_match = re.search(r"/(\d{13})\.(?:jpe?g|png|webp)(?:\?|$)", image_url, re.IGNORECASE)
            ean = ean_match.group(1) if ean_match else ""

            original = parse_price(card.get("old_price"))
            if original is not None and original <= price + 0.004:
                original = None
            promo_label = normalize_space(str(card.get("discount") or ""))
            promo_label = re.sub(r"\s+di sconto$", "", promo_label, flags=re.IGNORECASE)
            is_promo = original is not None or bool(promo_label)

            meta = normalize_space(str(card.get("meta") or ""))
            quantity_label = ""
            unit_price_label = ""
            if meta:
                parts = [p.strip() for p in meta.split(" - ") if p.strip()]
                if parts:
                    quantity_label = normalize_quantity_text(parts[0])
                if len(parts) > 1:
                    unit_price_label = normalize_unit_price_label(parts[1])
                    if not unit_price_label:
                        # Formato Pam: "1,85 € al litro" / "2,50 € al kg" / "1,20 € all'etto"
                        m_unit = re.search(
                            r"(\d+(?:[.,]\d+)?)\s*€?\s*(?:al|all['’]|/)\s*(litro|kg|etto|pezzo|pz)",
                            parts[1],
                            re.IGNORECASE,
                        )
                        if m_unit:
                            unit_map = {"litro": "L", "kg": "kg", "etto": "hg", "pezzo": "pz", "pz": "pz"}
                            unit_price_label = normalize_unit_price_label(
                                f"{m_unit.group(1)} €/{unit_map[m_unit.group(2).lower()]}"
                            )
            if not quantity_label:
                quantity_label = parse_quantity_label(name)
            if not unit_price_label:
                unit_price_label = compute_unit_price(price, quantity_label)

            item = CatalogOfferItem(
                id=build_item_id(self.supermarket_id, pid, self.cap),
                storeProductId=pid,
                ean=ean,
                name=name,
                brand=clean_brand(str(card.get("brand") or ""), name, title_case_upper=True),
                category=guess_category_safe(query, name),
                quantityLabel=quantity_label,
                unitPriceLabel=unit_price_label,
                imageUrl=image_url,
                supermarketId=self.supermarket_id,
                supermarketName=self.supermarket_name,
                cap=self.cap,
                price=price,
                originalPrice=original,
                isPromo=is_promo,
                promoLabel=promo_label if is_promo else "",
                productUrl=absolute_url(self.homepage, str(card.get("href") or "")),
            )
            items.append(item)
            if len(items) >= max_items:
                break
        return items

    # ------------------------------------------------------------------ #
    # Full catalog: scoperta categorie dal menu e paginazione completa
    # ------------------------------------------------------------------ #
    async def discover_categories(self, page) -> list[dict]:
        """Legge dal menu della home le categorie foglia (/slug_id) con il relativo percorso."""
        try:
            await page.goto(self.homepage, wait_until="domcontentloaded", timeout=90000)
            await page.wait_for_timeout(6000)
            await self.dismiss_cookie_banner(page)
            await self.human_pause(0.8, 1.5)
        except Exception as exc:
            self.logger.warn(f"[pam] discover_categories: home non raggiungibile ({type(exc).__name__}: {exc}).")
            return []
        raw = await page.evaluate(
            """() => {
                const out = [];
                const seen = new Set();
                const clean = s => (s || '').replace(/\\s+/g, ' ').trim();
                document.querySelectorAll('.main-navigation__item--side-content').forEach(side => {
                    let top = '';
                    let sub = '';
                    side.querySelectorAll('a[title], a.columns__item-cat3, a.columns__item-cat4, h4').forEach(el => {
                        const isLink = el.tagName === 'A';
                        const a = isLink ? el : el.closest('a');
                        const title = clean((isLink ? el.getAttribute('title') : '') || (el.innerText || el.textContent || ''));
                        if (el.tagName === 'H4') {
                            if (!top) top = title;
                            return;
                        }
                        if (!a) return;
                        const href = a.getAttribute('href') || '';
                        if (!/^\\/[^\\/]+_\\d+$/.test(href)) return;
                        if (a.classList.contains('columns__item-cat3')) {
                            sub = title;
                            const wrap = a.closest('.columns__item.grid-item');
                            const hasKids = !!(wrap && wrap.querySelector('.columns__item-cat4'));
                            if (!hasKids && !seen.has(href)) {
                                seen.add(href);
                                out.push({href: href, name: title, top: top, sub: ''});
                            }
                        } else if (a.classList.contains('columns__item-cat4')) {
                            if (!seen.has(href)) {
                                seen.add(href);
                                out.push({href: href, name: title, top: top, sub: sub});
                            }
                        } else if (a.querySelector('h4')) {
                            top = title || clean((a.querySelector('h4').innerText || ''));
                            sub = '';
                        }
                    });
                });
                return out;
            }"""
        )
        cats: list[dict] = []
        seen_ids: set[str] = set()
        for entry in raw or []:
            href = normalize_space(str(entry.get("href") or ""))
            name = normalize_space(str(entry.get("name") or ""))
            top = normalize_space(str(entry.get("top") or ""))
            sub = normalize_space(str(entry.get("sub") or ""))
            if not href or not name:
                continue
            cid = f"pam:{href}"
            if cid in seen_ids:
                continue
            seen_ids.add(cid)
            path = [p for p in (top, sub, name) if p]
            if len(path) >= 2 and path[-1] == path[-2]:
                path = path[:-1]
            cats.append(
                self.build_category_info(
                    id=cid,
                    name=name,
                    path=path or [name],
                    url=absolute_url(self.homepage, href),
                    href=href,
                )
            )
        self.logger.info(f"[pam] Categorie foglia scoperte dal menu: {len(cats)}.")
        return cats

    async def _extract_cards(self, page) -> list[dict]:
        raw = await page.evaluate(
            """() => {
                const out = [];
                document.querySelectorAll("section[class*='product_']").forEach(section => {
                    const data = section.querySelector('[data-id][data-price]');
                    if (!data) return;
                    const d = data.dataset || {};
                    const link = section.querySelector("a[href*='/prodotto/']");
                    const img = section.querySelector('img');
                    const disc = section.querySelector('.discount');
                    const brand = section.querySelector('.brand-name [itemprop="name"], [itemprop="brand"] [itemprop="name"]');
                    out.push({
                        id: d.id || '', name: d.name || '', brand: d.brand || (brand ? brand.textContent : ''),
                        price: d.price || '', old_price: d.oldPrice || '', meta: d.meta || '',
                        img: d.imgSrc || (img ? (img.currentSrc || img.src || img.getAttribute('data-original') || '') : ''),
                        href: link ? link.getAttribute('href') : '',
                        discount: disc ? (disc.textContent || '').replace(/\\s+/g, ' ').trim() : '',
                    });
                });
                return out;
            }"""
        )
        return raw if isinstance(raw, list) else []

    def _cards_to_items(self, cards: list[dict], category_info: dict | None = None) -> list[CatalogOfferItem]:
        items: list[CatalogOfferItem] = []
        seen: set[str] = set()
        for card in cards:
            pid = normalize_space(str(card.get("id") or ""))
            name = normalize_space(str(card.get("name") or ""))
            price = parse_price(card.get("price"))
            if not pid or not name or price is None or price <= 0 or pid in seen:
                continue
            seen.add(pid)
            image_url = str(card.get("img") or "").strip()
            ean_match = re.search(r"/(\d{13})\.(?:jpe?g|png|webp)(?:\?|$)", image_url, re.IGNORECASE)
            ean = ean_match.group(1) if ean_match else ""
            original = parse_price(card.get("old_price"))
            if original is not None and original <= price + 0.004:
                original = None
            promo_label = normalize_space(str(card.get("discount") or ""))
            promo_label = re.sub(r"\s+di sconto$", "", promo_label, flags=re.IGNORECASE)
            is_promo = original is not None or bool(promo_label)
            meta = normalize_space(str(card.get("meta") or ""))
            quantity_label = ""
            unit_price_label = ""
            if meta:
                parts = [p.strip() for p in meta.split(" - ") if p.strip()]
                if parts:
                    quantity_label = normalize_quantity_text(parts[0])
                if len(parts) > 1:
                    unit_price_label = normalize_unit_price_label(parts[1])
                    if not unit_price_label:
                        m_unit = re.search(
                            r"(\d+(?:[.,]\d+)?)\s*€?\s*(?:al|all['’]|/)\s*(litro|kg|etto|pezzo|pz)",
                            parts[1],
                            re.IGNORECASE,
                        )
                        if m_unit:
                            unit_map = {"litro": "L", "kg": "kg", "etto": "hg", "pezzo": "pz", "pz": "pz"}
                            unit_price_label = normalize_unit_price_label(
                                f"{m_unit.group(1)} €/{unit_map[m_unit.group(2).lower()]}"
                            )
            if not quantity_label:
                quantity_label = parse_quantity_label(name)
            if not unit_price_label:
                unit_price_label = compute_unit_price(price, quantity_label)
            item = CatalogOfferItem(
                id=build_item_id(self.supermarket_id, pid, self.cap),
                storeProductId=pid,
                ean=ean,
                name=name,
                brand=clean_brand(str(card.get("brand") or ""), name, title_case_upper=True),
                category=guess_category_safe("", name),
                quantityLabel=quantity_label,
                unitPriceLabel=unit_price_label,
                imageUrl=image_url,
                supermarketId=self.supermarket_id,
                supermarketName=self.supermarket_name,
                cap=self.cap,
                price=price,
                originalPrice=original,
                isPromo=is_promo,
                promoLabel=promo_label if is_promo else "",
                productUrl=absolute_url(self.homepage, str(card.get("href") or "")),
            )
            if category_info:
                item = self.apply_category_context(item, category_info)
            items.append(item)
        return items

    async def crawl_category(self, page, category_info: dict) -> list[CatalogOfferItem]:
        """Apre la pagina categoria e clicca 'carica altri' fino all'esaurimento dei prodotti."""
        url = str(category_info.get("url") or "")
        cat_name = normalize_space(str(category_info.get("name") or category_info.get("category") or ""))
        if not url:
            return []
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=60000)
            await page.wait_for_timeout(3500)
            cards_loc = await self.wait_visible(page, self.SELECTORS["search_product_cards"], 12000)
            await self.dismiss_cookie_banner(page)
            await self.human_pause(0.5, 1.0)
            if cards_loc is None:
                raise CatalogCrawlError("nessuna scheda prodotto caricata nella pagina categoria")
        except CatalogCrawlError:
            raise
        except Exception as exc:
            raise CatalogCrawlError(f"navigazione categoria fallita ({type(exc).__name__}: {str(exc)[:140]})") from exc

        cards_by_id: dict[str, dict] = {}
        clicks = 0
        stagnant = 0
        for _ in range(400):
            batch = await self._extract_cards(page)
            new_cards = 0
            for card in batch:
                pid = normalize_space(str(card.get("id") or ""))
                if pid and pid not in cards_by_id:
                    cards_by_id[pid] = card
                    new_cards += 1
            clicked = await page.evaluate(
                """() => {
                    const vis = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
                    const btn = Array.from(document.querySelectorAll('a.load-more-product, button.load-more-product, .load-more-wrap a, .load-more-wrap button'))
                        .find(e => vis(e));
                    if (btn) { try { btn.scrollIntoView({block: 'center'}); } catch (err) {} btn.click(); return true; }
                    return false;
                }"""
            )
            if not clicked:
                # Senza pulsante "carica altri": prova lo scroll (infinite scroll) una volta.
                await page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
                await asyncio.sleep(1.5)
                batch2 = await self._extract_cards(page)
                grew = False
                for card in batch2:
                    pid = normalize_space(str(card.get("id") or ""))
                    if pid and pid not in cards_by_id:
                        cards_by_id[pid] = card
                        grew = True
                if not grew:
                    break
                continue
            clicks += 1
            if new_cards == 0:
                stagnant += 1
            else:
                stagnant = 0
            if stagnant >= 3:
                break
            await asyncio.sleep(1.8)
        items = self._cards_to_items(list(cards_by_id.values()), category_info=category_info)
        self.logger.info(
            f"[pam] Categoria '{cat_name}': {len(items)} prodotti con prezzo "
            f"({len(cards_by_id)} schede, {clicks} click 'carica altri')."
        )
        return items
