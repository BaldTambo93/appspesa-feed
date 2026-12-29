"""Logica condivisa per i portali EBSN (Tigros e Coop Shop).

Tigros (https://www.tigros.it/tigros-spesa-online) e Coop Shop (https://www.coopshop.it)
usano lo stesso frontend Vue e la stessa API same-origin `/ebsn/api/...`:

  - Ricerca prodotti:  GET /ebsn/api/products?q=...&page=1&page_size=40&promo=true...
  - Localizzatore:     GET /ebsn/api/warehouse-locator/search?parent_latitude=..&parent_longitude=..&parent_distance=30000
  - Copertura comuni:  GET /ebsn/api/geo/homedelivery-list-simple?home_delivery_only=false

Note verificate sul browser reale:
  - senza login il sito mostra i prezzi solo per i prodotti in promozione; per questo la
    ricerca usa `promo=true` e scarta le schede senza prezzo (vengono conteggiate nel log).
    Se nel profilo Chrome dedicato e' presente un accesso manuale, l'API usa la sessione
    del browser (cookie + header X-Ebsn-*) e puo' restituire anche altri prezzi.
  - il CAP viene geolocalizzato con zippopotam.us (o, in fallback, con il CAP di un punto
    vendita del localizzatore). Per Coop verifichiamo che il comune sia tra quelli serviti
    da `homedelivery-list-simple`: in caso contrario il connettore segnala `CAP non coperto`
    e main.py lo salta senza bloccare gli altri supermercati.
"""

from __future__ import annotations

import asyncio
import json
import re
import urllib.parse
import urllib.request

from connectors.base import BaseConnector, CatalogCrawlError
from extraction import (
    absolute_url,
    clean_brand,
    compute_unit_price,
    discount_percent,
    fold,
    guess_category,
    normalize_space,
    parse_price,
    parse_quantity_label,
)
from models import CatalogOfferItem, build_item_id


EBSN_HEADERS = {
    "Accept": "application/json",
    "X-Ebsn-Client": "site",
    "X-Ebsn-Client-Redirect": "site",
    "X-Ebsn-Version": "1.56.2",
}

_KEEP_UPPER = {"UHT", "PET", "IGP", "DOP", "DOC", "DOCG", "BIO", "MAXI", "XXL", "KG", "ML", "CL", "LT", "GR", "PZ", "OK", "TV", "PC"}
_SMALL_WORDS = {
    "di", "del", "dello", "della", "dei", "degli", "delle", "da", "dal", "dallo", "dalla", "dai", "dagli", "dalle",
    "con", "e", "ed", "in", "a", "al", "allo", "alla", "ai", "agli", "alle", "per", "senza", "su", "sul", "sullo",
    "sulla", "sui", "sugli", "sulle", "la", "il", "lo", "le", "gli", "un", "uno", "una", "o", "oppure", "piu", "nel", "nella",
}


def geocode_cap(cap: str) -> dict | None:
    """CAP -> comune e coordinate (zippopotam.us, servizio pubblico senza chiave)."""
    cap = re.sub(r"\D", "", str(cap or ""))
    if len(cap) != 5:
        return None
    url = f"https://api.zippopotam.us/it/{urllib.parse.quote(cap)}"
    req = urllib.request.Request(url, headers={"User-Agent": "AppSpesa-FeedBuilder/1.0 (local tool)", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception:
        return None
    places = data.get("places") if isinstance(data, dict) else None
    if not places:
        return None
    place = places[0]
    try:
        lat = float(place.get("latitude"))
        lon = float(place.get("longitude"))
    except (TypeError, ValueError):
        return None
    return {
        "city": normalize_space(place.get("place name") or ""),
        "places": [normalize_space(p.get("place name") or "") for p in places if isinstance(p, dict) and normalize_space(p.get("place name") or "")],
        "lat": lat,
        "lon": lon,
        "region": normalize_space(place.get("state") or ""),
    }


def strip_html(text: str) -> str:
    return normalize_space(re.sub(r"<[^>]+>", " ", str(text or "")))


def pretty_name(text: str) -> str:
    """Rende leggibili i nomi tutti in maiuscolo ('LATTE UHT ...' -> 'Latte UHT ...')."""
    raw = normalize_space(text)
    if not raw:
        return ""
    letters = [c for c in raw if c.isalpha()]
    if not letters:
        return raw
    upper_ratio = sum(1 for c in letters if c.isupper()) / len(letters)
    if upper_ratio < 0.6:
        return raw
    out: list[str] = []
    for idx, word in enumerate(raw.split(" ")):
        core = re.sub(r"[^\w%]", "", word).upper()
        if core in _KEEP_UPPER:
            out.append(word.upper())
        elif any(ch.isdigit() for ch in word):
            out.append(word)
        elif idx > 0 and core.lower() in _SMALL_WORDS:
            out.append(word.lower())
        elif word.isupper():
            out.append(word[:1].upper() + word[1:].lower())
        else:
            out.append(word)
    return " ".join(out)


class EbsnConnector(BaseConnector):
    """Base per Tigros e Coop Shop (stessa piattaforma EBSN)."""

    base_url: str = ""
    homepage: str = ""
    coverage_mode: str = "warehouse"  # "warehouse" (Tigros) | "home_delivery_cities" (Coop)

    def manual_hint(self) -> str:
        return (
            f"{self.chain_label}: nel browser Chrome apri {self.homepage}, se necessario accedi con il tuo account, "
            f"imposta il punto vendita/indirizzo per il CAP {self.cap} e attendi il caricamento della pagina. "
            "Poi torna qui e premi INVIO."
        )

    # ------------------------------------------------------------------ #
    # API EBSN dal contesto della pagina (cookie/sessione del browser)
    # ------------------------------------------------------------------ #
    async def _api_get(self, page, path: str, params: dict | None = None) -> tuple[int, dict | None]:
        url = self.base_url.rstrip("/") + path
        if params:
            url += "?" + urllib.parse.urlencode(params, doseq=True)
        try:
            result = await page.evaluate(
                """async ({url, headers}) => {
                    const h = Object.assign({}, headers);
                    try {
                        const s = window.sessionStorage.getItem('X-Ebsn-Session');
                        if (s) h['X-Ebsn-Session'] = s;
                        const a = window.sessionStorage.getItem('X-Ebsn-Account');
                        if (a) h['X-Ebsn-Account'] = a;
                    } catch (e) {}
                    try {
                        const r = await fetch(url, {method: 'GET', headers: h, credentials: 'include'});
                        try {
                            const sh = r.headers.get('X-Ebsn-Session');
                            if (sh) window.sessionStorage.setItem('X-Ebsn-Session', sh);
                        } catch (e) {}
                        let data = null;
                        try { data = await r.json(); } catch (e) { data = null; }
                        return {status: r.status, data: data};
                    } catch (e) {
                        return {status: 0, data: null, error: String(e)};
                    }
                }""",
                {"url": url, "headers": EBSN_HEADERS},
            )
        except Exception:
            return 0, None
        if not isinstance(result, dict):
            return 0, None
        status = int(result.get("status") or 0)
        data = result.get("data") if isinstance(result.get("data"), dict) else None
        return status, data

    async def _ensure_site(self, page) -> None:
        current = str(page.url or "")
        if current.startswith(self.base_url):
            return
        try:
            await page.goto(self.homepage, wait_until="domcontentloaded", timeout=90000)
        except Exception:
            pass
        await self.human_pause(2.5, 4.0)
        await self.dismiss_cookie_banner(page)
        await self.human_pause(0.8, 1.5)

    async def _warehouses_near(self, page, lat: float, lon: float, distance_m: int = 30000) -> list[dict]:
        status, data = await self._api_get(
            page,
            "/ebsn/api/warehouse-locator/search",
            {"parent_latitude": lat, "parent_longitude": lon, "parent_distance": distance_m},
        )
        if status != 200 or not isinstance(data, dict):
            return []
        dd = data.get("data") if isinstance(data.get("data"), dict) else {}
        ws = dd.get("warehouses")
        return [w for w in ws if isinstance(w, dict)] if isinstance(ws, list) else []

    async def _all_warehouses(self, page) -> list[dict]:
        status, data = await self._api_get(page, "/ebsn/api/warehouse-locator/search", None)
        if status != 200 or not isinstance(data, dict):
            return []
        dd = data.get("data") if isinstance(data.get("data"), dict) else {}
        ws = dd.get("warehouses")
        return [w for w in ws if isinstance(w, dict)] if isinstance(ws, list) else []

    async def _home_delivery_cities(self, page) -> list[dict]:
        status, data = await self._api_get(page, "/ebsn/api/geo/homedelivery-list-simple", {"home_delivery_only": "false"})
        if status != 200 or not isinstance(data, dict):
            return []
        dd = data.get("data") if isinstance(data.get("data"), dict) else {}
        results = dd.get("results")
        return [c for c in results if isinstance(c, dict)] if isinstance(results, list) else []

    # ------------------------------------------------------------------ #
    # CAP / punto vendita
    # ------------------------------------------------------------------ #
    @staticmethod
    def _warehouse_has_service(warehouse: dict) -> bool:
        meta = warehouse.get("metaData") if isinstance(warehouse.get("metaData"), dict) else {}
        services = meta.get("warehouse_service") if isinstance(meta.get("warehouse_service"), dict) else {}
        return any(bool(v) for v in services.values()) if services else False

    def _format_warehouse(self, warehouse: dict) -> str:
        addr = warehouse.get("address") if isinstance(warehouse.get("address"), dict) else {}
        name = normalize_space(warehouse.get("name") or addr.get("addressName") or "").title()
        street = normalize_space(addr.get("address1") or "")
        city = normalize_space(addr.get("city") or "").title()
        province = normalize_space(addr.get("province") or "").upper()
        label = f"{self.chain_label} {name}".strip()
        if street:
            label += f" - {street}"
        if city:
            label += f", {city}"
        if province:
            label += f" ({province})"
        return label

    async def setup_location(self, page, cap: str) -> bool:
        self.cap = str(cap).strip()
        self.skip_manual = False
        self.cap_not_covered = False
        self._store_ready = False
        self.selected_warehouse = None
        try:
            self.logger.info(f"[{self.chain_id}] Apertura {self.homepage} e verifica copertura CAP {self.cap}...")
            await self._ensure_site(page)

            geo = await asyncio.to_thread(geocode_cap, self.cap)
            if geo is None:
                # Fallback: cerca un punto vendita il cui CAP coincide esattamente.
                for warehouse in await self._all_warehouses(page):
                    addr = warehouse.get("address") if isinstance(warehouse.get("address"), dict) else {}
                    if normalize_space(str(addr.get("postalcode") or "")).strip() == self.cap:
                        try:
                            geo = {"city": normalize_space(addr.get("city") or ""), "places": [normalize_space(addr.get("city") or "")], "lat": float(addr.get("latitude")), "lon": float(addr.get("longitude")), "region": ""}
                        except (TypeError, ValueError):
                            geo = None
                        break
            if geo is None:
                self.cap_not_covered = True
                self.skip_manual = True
                self.logger.warn(f"[{self.chain_id}] CAP {self.cap} non coperto: CAP non valido o non geolocalizzabile.")
                return False

            warehouses = await self._warehouses_near(page, geo["lat"], geo["lon"], 30000)
            if not warehouses:
                self.cap_not_covered = True
                self.skip_manual = True
                self.logger.warn(
                    f"[{self.chain_id}] CAP {self.cap} non coperto: nessun punto vendita {self.chain_label} entro 30 km da {geo['city']}."
                )
                return False

            if self.coverage_mode in ("home_delivery_cities", "home_delivery_cities_or_local_store"):
                cities = await self._home_delivery_cities(page)
                city_names = {fold(geo["city"])} | {fold(name) for name in (geo.get("places") or [])}
                covered = any(fold(str(c.get("cityName") or "")) in city_names for c in cities)
                if not covered and self.coverage_mode == "home_delivery_cities_or_local_store":
                    # Alcune citta' (es. Milano) non sono nella lista "spesa a domicilio" ma
                    # hanno punti vendita Coop/CoopDrive in citta' che coprono il CAP.
                    local = [
                        w for w in warehouses
                        if fold(str((w.get("address") if isinstance(w.get("address"), dict) else {}).get("city") or "")) in city_names
                    ]
                    if local:
                        covered = True
                        warehouses = local + [w for w in warehouses if w not in local]
                        self.logger.info(
                            f"[{self.chain_id}] CAP {self.cap}: {geo['city']} non e' nella lista spesa a domicilio, "
                            f"ma ci sono {len(local)} punti vendita {self.chain_label} in citta' (es. {local[0].get('name')})."
                        )
                if not covered:
                    self.cap_not_covered = True
                    self.skip_manual = True
                    self.logger.warn(
                        f"[{self.chain_id}] CAP {self.cap} non coperto: {geo['city']} non è tra i comuni serviti da {self.chain_label} "
                        f"({len(cities)} comuni nella lista ufficiale)."
                    )
                    return False

            valid = [w for w in warehouses if self._warehouse_has_service(w)] or warehouses
            chosen = next(
                (w for w in valid if normalize_space(str((w.get("address") or {}).get("postalcode") or "")).strip() == self.cap),
                valid[0],
            )
            self.selected_warehouse = chosen
            self.supermarket_name = self._format_warehouse(chosen)
            self._store_ready = True
            self.logger.info(
                f"[{self.chain_id}] Punto vendita per CAP {self.cap}: {self.supermarket_name} "
                "(individuato sul localizzatore ufficiale; la ricerca usa l'API pubblica del sito)."
            )
            return True

        except Exception as exc:
            self.logger.error(f"[{self.chain_id}] Errore in setup_location: {type(exc).__name__}: {exc}")
            try:
                await self.save_debug_html(page, "setup_exception")
            except Exception:
                pass
            return False

    async def check_location(self, page) -> bool:
        return self._store_ready

    # ------------------------------------------------------------------ #
    # Ricerca prodotti
    # ------------------------------------------------------------------ #
    def _product_to_item(self, product: dict, query: str) -> CatalogOfferItem | None:
        pid = normalize_space(str(product.get("productId") or product.get("id") or ""))
        if not pid:
            return None
        raw_name = normalize_space(product.get("name") or "")
        descr = normalize_space(product.get("description") or "")
        if not raw_name and not descr:
            return None

        promo = product.get("warehousePromo") if isinstance(product.get("warehousePromo"), dict) else {}
        view = promo.get("view") if isinstance(promo.get("view"), dict) else {}
        price_full = parse_price(product.get("price"))
        price_display = parse_price(product.get("priceDisplay"))
        price_std = parse_price(product.get("priceStandardDisplay"))
        body_val = parse_price(strip_html(view.get("body") or ""))
        bubble_val = parse_price(strip_html(view.get("bubble") or ""))

        current = None
        for candidate in (price_display, body_val, price_full):
            if candidate is not None and candidate > 0:
                current = candidate
                break
        if current is None or current <= 0:
            return None

        original = None
        for candidate in (price_full, price_std, bubble_val):
            if candidate is not None and candidate > current + 0.005:
                original = candidate
                break

        pct = 0
        disc_raw = promo.get("discountPerc")
        disc_val = None
        if isinstance(disc_raw, (int, float)):
            disc_val = float(disc_raw)
        elif isinstance(disc_raw, str):
            disc_val = parse_price(disc_raw.replace("%", ""))
        if disc_val is not None and disc_val > 0:
            pct = int(round(disc_val))
        if pct <= 0 and original is not None:
            pct = discount_percent(original, current)
        if pct > 90:
            pct = discount_percent(original, current) if original else 0

        is_promo = original is not None or pct >= 1 or bool(promo)
        promo_label = f"-{pct}%" if pct >= 1 else ("Promozione" if is_promo else "")

        name = pretty_name(raw_name) if raw_name else pretty_name(descr)
        if descr and raw_name and fold(descr) not in fold(name):
            name = normalize_space(f"{name} {pretty_name(descr)}")
        if not name:
            return None

        brand_raw = normalize_space(product.get("shortDescr") or (product.get("vendor") or {}).get("name") or "")
        brand_raw = re.sub(r"\s+\d+(?:[.,]\d+)?\s*(?:g|kg|gr|ml|l|cl|lt|pz|pz\.)\b.*$", "", brand_raw, flags=re.IGNORECASE).strip()
        brand = clean_brand(brand_raw, name, title_case_upper=True)

        quantity_label = parse_quantity_label(descr) or parse_quantity_label(raw_name)
        unit_price_label = compute_unit_price(current, quantity_label)

        image_url = normalize_space(product.get("mediaURLMedium") or product.get("mediaURL") or "")
        if image_url.startswith("/"):
            image_url = absolute_url(self.base_url + "/", image_url)

        item_url = normalize_space(product.get("itemUrl") or "")
        slug = normalize_space(product.get("slug") or "")
        if item_url:
            product_url = absolute_url(self.base_url + "/", item_url)
        elif slug:
            product_url = f"{self.base_url}/product/{slug}"
        else:
            product_url = ""

        ean = normalize_space(str(product.get("barcode") or ""))
        category = guess_category(query=query, name=name)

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
        if not query or not self._store_ready:
            return []
        try:
            await self._ensure_site(page)
            items: list[CatalogOfferItem] = []
            seen: set[str] = set()
            scanned = 0
            skipped = 0
            page_no = 1
            total_pages = 1
            while page_no <= 4 and page_no <= total_pages and len(items) < max_items:
                status, data = await self._api_get(
                    page,
                    "/ebsn/api/products",
                    {
                        "category_id": "",
                        "q": query,
                        "page": page_no,
                        "page_size": 40,
                        "sort": "",
                        "promo": "true",
                        "new_product": "false",
                    },
                )
                if status != 200 or not isinstance(data, dict):
                    self.logger.issue(
                        self.chain_id,
                        "search_products/api_prodotti",
                        f"API prodotti EBSN non raggiungibile (HTTP {status}) per '{query}'",
                        selector="GET /ebsn/api/products?q=...&promo=true",
                        url=page.url,
                    )
                    break
                dd = data.get("data") if isinstance(data.get("data"), dict) else {}
                products = dd.get("products") if isinstance(dd.get("products"), list) else []
                pg = dd.get("page") if isinstance(dd.get("page"), dict) else {}
                try:
                    total_pages = max(1, int(pg.get("totPages") or 1))
                except (TypeError, ValueError):
                    total_pages = 1
                if not products:
                    break
                for product in products:
                    scanned += 1
                    if not isinstance(product, dict):
                        skipped += 1
                        continue
                    item = self._product_to_item(product, query)
                    if item is None:
                        skipped += 1
                        continue
                    if item.id in seen:
                        continue
                    seen.add(item.id)
                    items.append(item)
                    if len(items) >= max_items:
                        break
                if len(products) < 40:
                    break
                page_no += 1
                if len(items) < max_items:
                    await self.human_pause(0.4, 0.9)

            if items:
                self.logger.info(
                    f"[{self.chain_id}] '{query}': {len(items)} prodotti con prezzo "
                    f"({scanned} schede esaminate, {skipped} senza prezzo ignorati)."
                )
            else:
                self.logger.warn(
                    f"[{self.chain_id}] '{query}': nessun prodotto con prezzo visibile da ospite "
                    f"({scanned} schede esaminate; il sito mostra i prezzi solo per le offerte o dopo accesso)."
                )
            return items[:max_items]
        except Exception as exc:
            self.logger.error(f"[{self.chain_id}] Errore ricerca '{query}': {type(exc).__name__}: {exc}")
            try:
                await self.save_debug_html(page, f"search_exception_{query}")
            except Exception:
                pass
            return []

    # ------------------------------------------------------------------ #
    # Full catalog: albero categorie EBSN e paginazione completa
    # ------------------------------------------------------------------ #
    _CAMPAIGN_ROOTS = re.compile(
        r"(sconta la consegna|natale|buone feste|black friday|cyber monday|offerte|promozioni|"
        r"premio|concorso|speciale|collezione|bollini|raccolta)",
        re.IGNORECASE,
    )

    async def discover_categories(self, page) -> list[dict]:
        """Legge l'albero categorie dal menu EBSN (/ebsn/api/category) e ritorna le categorie foglia."""
        try:
            await self._ensure_site(page)
        except Exception:
            pass
        status, payload = await self._api_get(
            page, "/ebsn/api/category", {"filtered": "true", "depth": "3", "hash": "w0d0t0"}
        )
        if status != 200 or not isinstance(payload, dict):
            self.logger.issue(
                self.chain_id,
                "discover_categories/api",
                f"API categorie EBSN non raggiungibile (HTTP {status})",
                selector="GET /ebsn/api/category?filtered=true&depth=3",
                url=page.url,
            )
            return []
        roots = (payload.get("data") or {}).get("categories") if isinstance(payload.get("data"), dict) else None
        leaves: list[dict] = []

        def walk(nodes, path: list[str]) -> None:
            for node in nodes or []:
                if not isinstance(node, dict):
                    continue
                name = normalize_space(str(node.get("name") or ""))
                if not name:
                    continue
                new_path = path + [name]
                kids = node.get("categories") if isinstance(node.get("categories"), list) else []
                if kids:
                    walk(kids, new_path)
                else:
                    leaves.append({"node": node, "path": new_path})

        walk(roots if isinstance(roots, list) else [], [])

        cats: list[dict] = []
        seen: set[str] = set()
        for leaf in leaves:
            node = leaf["node"]
            path = leaf["path"]
            if not path or self._CAMPAIGN_ROOTS.search(path[0]):
                continue
            cid = str(node.get("categoryId") or node.get("id") or "").strip()
            if not cid or cid in seen:
                continue
            seen.add(cid)
            pretty_path = [self.pretty_label(p) for p in path]
            cats.append(
                self.build_category_info(
                    id=f"{self.chain_id}:{cid}",
                    name=pretty_path[-1],
                    path=pretty_path,
                    url=absolute_url(self.base_url + "/", str(node.get("itemUrl") or "")),
                    category_id=cid,
                    slug=str(node.get("slug") or ""),
                )
            )
        self.logger.info(f"[{self.chain_id}] Categorie foglia scoperte dal menu EBSN: {len(cats)}.")
        return cats

    async def crawl_category(self, page, category_info: dict) -> list[CatalogOfferItem]:
        """Scorre tutte le pagine della categoria via /ebsn/api/products?category_id=... (40 per pagina)."""
        cid = str(category_info.get("category_id") or "").strip()
        if not cid:
            raw_id = str(category_info.get("id") or "")
            cid = raw_id.split(":")[-1] if ":" in raw_id else raw_id
        cat_name = normalize_space(str(category_info.get("name") or category_info.get("category") or ""))
        if not cid:
            return []
        try:
            await self._ensure_site(page)
        except Exception:
            pass
        items: list[CatalogOfferItem] = []
        seen: set[str] = set()
        scanned = 0
        skipped = 0
        page_no = 0
        total_pages = 1
        max_pages = 500
        while page_no < total_pages and page_no < max_pages:
            page_no += 1
            status, payload = await self._api_get(
                page,
                "/ebsn/api/products",
                {
                    "category_id": cid,
                    "q": "",
                    "page": page_no,
                    "page_size": 40,
                    "sort": "",
                    "promo": "false",
                    "new_product": "false",
                },
            )
            if status != 200 or not isinstance(payload, dict):
                raise CatalogCrawlError(f"API prodotti EBSN non raggiungibile (HTTP {status}, pagina {page_no})")
            dd = payload.get("data") if isinstance(payload.get("data"), dict) else {}
            products = dd.get("products") if isinstance(dd.get("products"), list) else []
            pg = dd.get("page") if isinstance(dd.get("page"), dict) else {}
            try:
                total_pages = max(1, int(pg.get("totPages") or 1))
            except (TypeError, ValueError):
                total_pages = 1
            if not products:
                break
            for product in products:
                scanned += 1
                if not isinstance(product, dict):
                    skipped += 1
                    continue
                item = self._product_to_item(product, "")
                if item is None:
                    skipped += 1
                    continue
                item = self.apply_category_context(item, category_info)
                if item.id in seen:
                    continue
                seen.add(item.id)
                items.append(item)
            if page_no < total_pages:
                await self.human_pause(0.25, 0.6)
        self.last_crawl_stats = {"scanned": scanned, "priced": len(items), "skipped": skipped}
        self.logger.info(
            f"[{self.chain_id}] Categoria '{cat_name}': {len(items)} prodotti con prezzo "
            f"({scanned} schede esaminate, {page_no}/{total_pages} pagine, {skipped} senza prezzo ignorati)."
        )
        return items
