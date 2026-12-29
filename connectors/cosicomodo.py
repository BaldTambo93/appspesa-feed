"""Connettore CosìComodo (www.cosicomodo.it).

CosìComodo e' il marketplace che riunisce piu' insegne (Famila, Il Gigante,
Emisfero, Dok, ...). Ogni insegna ha una pagina dedicata `/insegna` con il
selettore CAP/negozio (`input[name="capComuneInput"]`).

Flusso:
  - setup_location() prova in ordine le insegne configurate in `banners`
    (default: famila, ilgigante, emisfero, dok):
      * digita il CAP nel selettore, sceglie l'opzione `[role=option]` e preme "Cerca";
      * se compaiono i servizi ("RITIRO IN NEGOZIO" / "CONSEGNA A CASA") l'insegna
        copre il CAP: sceglie il ritiro, preme "PROCEDI" e memorizza l'URL del
        negozio (es. /familanord/cavaria);
      * altrimenti passa all'insegna successiva.
  - se nessuna insegna copre il CAP, setup_location() solleva
    `LocationNotCoveredError` (main.py registra "CAP non coperto" e salta il connettore).
  - search_products() apre `<url_negozio>/ricerca?q=<query>` e legge le schede
    `article[data-product]`, il cui attributo contiene un JSON con nome, marca,
    EAN, prezzi (listino/promo), sconti, categoria, immagini e URL.

Parametrico: per cambiare/aggiungere insegne si modifica `banners` (lista di slug,
es. ["famila", "ilgigante", "emisfero", "dok"]).
"""

from __future__ import annotations

import asyncio
import json
import re
from urllib.parse import quote_plus

from connectors.base import BaseConnector, CatalogCrawlError, LocationNotCoveredError
from connectors.category_utils import guess_category_safe
from extraction import (
    absolute_url,
    clean_brand,
    compute_unit_price,
    format_price_it,
    normalize_quantity_text,
    normalize_space,
    parse_price,
    parse_quantity_label,
)
from models import CatalogOfferItem, build_item_id


BANNER_LABELS = {
    "famila": "Famila",
    "ilgigante": "Il Gigante",
    "emisfero": "Emisfero",
    "dok": "Dok",
    "mercato": "Mercatò",
    "a&o": "A&O",
}

UNIT_MAP = {
    "LT": "L",
    "L": "L",
    "KG": "kg",
    "G": "g",
    "CL": "cl",
    "ML": "ml",
    "PCE": "pz",
    "PZ": "pz",
    "CONF": "conf",
}


class CosicomodoConnector(BaseConnector):
    chain_id = "cosicomodo"
    chain_label = "CosìComodo"
    supermarket_id = "cosicomodo"
    homepage = "https://www.cosicomodo.it/"
    default_name_template = "CosìComodo - CAP {cap}"
    # Insegne provate in ordine finche' una copre il CAP.
    banners: list[str] = ["famila", "ilgigante", "emisfero", "dok"]
    SELECTORS = {
        "cap_input": "input[name='capComuneInput']",
        "cap_option": "[role='option']",
        "search_button": "button:has-text('Cerca')",
        "service_buttons": "RITIRO IN NEGOZIO / CONSEGNA A CASA",
        "proceed_button": "PROCEDI",
        "search_input": "#q",
        "result_card": "article[data-product]",
    }

    def __init__(self, *args, banners: list[str] | None = None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        if banners:
            self.banners = [str(b).strip().strip("/").lower() for b in banners if str(b).strip()]
        self.banner = ""
        self._store_url = ""
        self._store_label = ""

    # ------------------------------------------------------------------ #
    # Utility di pagina
    # ------------------------------------------------------------------ #
    async def _accept_cookies(self, page) -> None:
        try:
            await page.evaluate(
                """() => {
                    const txt = e => (e.innerText || '').replace(/\\s+/g, ' ').trim();
                    const vis = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
                    const btn = Array.from(document.querySelectorAll('button, a')).find(e =>
                        vis(e) && /^(accetta|accetta tutti|accetta e chiudi|accetta tutti i cookie)$/i.test(txt(e)));
                    if (btn) btn.click();
                }"""
            )
        except Exception:
            pass

    async def _click_visible_by_text(self, page, pattern: str) -> bool:
        try:
            return bool(
                await page.evaluate(
                    """(pattern) => {
                        const re = new RegExp(pattern, 'i');
                        const txt = e => (e.innerText || '').replace(/\\s+/g, ' ').trim();
                        const vis = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
                        const els = Array.from(document.querySelectorAll('button, a')).filter(e => vis(e) && re.test(txt(e)));
                        if (!els.length) return false;
                        els[0].click();
                        return true;
                    }""",
                    pattern,
                )
            )
        except Exception:
            return False

    async def _visible_texts(self, page, selector: str) -> list[str]:
        try:
            return await page.evaluate(
                """(sel) => Array.from(document.querySelectorAll(sel))
                    .filter(e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length))
                    .map(e => (e.innerText || '').replace(/\\s+/g, ' ').trim())
                    .filter(Boolean)""",
                selector,
            )
        except Exception:
            return []

    # ------------------------------------------------------------------ #
    # Negozio / copertura CAP
    # ------------------------------------------------------------------ #
    async def setup_location(self, page, cap: str) -> bool:
        self.cap = normalize_space(str(cap))
        self._store_ready = False
        self.supermarket_name = self.default_name_template.format(chain_label=self.chain_label, cap=self.cap)
        tried: list[str] = []

        for banner in self.banners:
            tried.append(banner)
            label = BANNER_LABELS.get(banner, banner.replace("ilgigante", "Il Gigante").title())
            self.logger.info(f"[{self.chain_id}] Provo l'insegna '{label}' per il CAP {self.cap}...")
            try:
                ready = await self._try_banner(page, banner, label)
            except Exception as exc:
                self.logger.warn(f"[{self.chain_id}] Insegna '{label}': errore ({type(exc).__name__}: {exc}).")
                ready = False
            if ready:
                return True
            self.logger.info(f"[{self.chain_id}] Insegna '{label}': CAP {self.cap} non coperto o negozio non selezionabile.")

        raise LocationNotCoveredError(
            self.chain_label,
            self.cap,
            reason=f"nessuna insegna tra {', '.join(tried)} copre il CAP",
        )

    async def _open_store_selector(self, page, banner: str):
        """Apre la pagina con il selettore CAP/negozio dell'insegna, anche se un negozio
        e' gia' memorizzato in sessione (in tal caso /<insegna> reindirizza allo storefront)."""
        await page.goto(f"{self.homepage}{banner}", wait_until="domcontentloaded", timeout=90000)
        await page.wait_for_timeout(3500)
        await self._accept_cookies(page)
        await page.wait_for_timeout(600)
        input_loc = page.locator(f"{self.SELECTORS['cap_input']} >> visible=true").first
        try:
            await input_loc.wait_for(state="visible", timeout=6000)
            return input_loc
        except Exception:
            pass
        selector_url = f"{self.homepage}{banner}/global/homedeliverystoreselector?redirectUrl=/{banner}"
        try:
            await page.goto(selector_url, wait_until="domcontentloaded", timeout=90000)
        except Exception:
            return None
        await page.wait_for_timeout(3000)
        await self._accept_cookies(page)
        await page.wait_for_timeout(600)
        try:
            await input_loc.wait_for(state="visible", timeout=12000)
            return input_loc
        except Exception:
            return None

    async def _try_banner(self, page, banner: str, label: str) -> bool:
        input_loc = await self._open_store_selector(page, banner)
        if input_loc is None:
            return False

        await input_loc.click()
        await input_loc.fill("")
        await self.human_type(input_loc, self.cap, min_delay_ms=70, max_delay_ms=140)

        option_clicked = False
        for _ in range(8):
            await page.wait_for_timeout(700)
            options = await self._visible_texts(page, self.SELECTORS["cap_option"])
            if any(self.cap in t for t in options):
                try:
                    await page.locator(f"{self.SELECTORS['cap_option']} >> visible=true", has_text=self.cap).first.click(timeout=4000)
                    option_clicked = True
                    break
                except Exception:
                    # fallback: click via DOM sull'opzione che contiene il CAP
                    option_clicked = await self._click_visible_by_text(page, re.escape(self.cap))
                    if option_clicked:
                        break
        if not option_clicked:
            return False

        await page.wait_for_timeout(900)
        try:
            await page.locator(f"{self.SELECTORS['search_button']} >> visible=true").first.click(timeout=5000)
        except Exception:
            if not await self._click_visible_by_text(page, r"^cerca$"):
                return False

        # Attende che compaiano i servizi disponibili per il CAP.
        services_text = ""
        for _ in range(12):
            await page.wait_for_timeout(1000)
            texts = await self._visible_texts(page, "button, a")
            joined = " | ".join(texts)
            if re.search(r"RITIRO IN NEGOZIO|CONSEGNA A CASA", joined, re.IGNORECASE):
                services_text = joined
                break
        if not services_text:
            return False

        # Preferisce il ritiro in negozio, altrimenti la consegna a casa.
        preferred = "RITIRO IN NEGOZIO" if re.search(r"RITIRO IN NEGOZIO", services_text, re.IGNORECASE) else "CONSEGNA A CASA"
        if not await self._click_visible_by_text(page, preferred):
            return False

        # Attende e preme PROCEDI.
        proceed = False
        for _ in range(10):
            await page.wait_for_timeout(700)
            if await self._click_visible_by_text(page, r"^procedi$"):
                proceed = True
                break
        if not proceed:
            return False

        # Attende il caricamento della pagina negozio (input di ricerca visibile).
        store_ready = False
        for _ in range(15):
            await page.wait_for_timeout(800)
            try:
                if await page.locator(f"{self.SELECTORS['search_input']} >> visible=true").count() > 0:
                    store_ready = True
                    break
            except Exception:
                pass
        if not store_ready:
            return False

        self._store_url = page.url.split("?")[0].rstrip("/")
        slug = self._store_url.rsplit("/", 1)[-1]
        store_label = (await self._store_label_from_page(page)) or slug.replace("-", " ").title()
        self.banner = banner
        self._store_label = store_label
        self.supermarket_name = f"CosìComodo {label} - {store_label}"
        self._store_ready = True
        self.logger.info(f"[{self.chain_id}] Negozio selezionato: {self.supermarket_name} ({self._store_url}).")
        return True

    async def _store_label_from_page(self, page) -> str:
        try:
            label = await page.evaluate(
                """() => {
                    const text = (document.body.innerText || '').replace(/\\u00a0/g, ' ');
                    const m = text.match(/(?:Ritiro a|Consegna a|Ritiro presso|Consegna presso)\\s*:?\\s*([^\\n]{1,60})/i);
                    if (!m) return '';
                    return m[1].split(/Orario|Vedi|Reparti|\\|/i)[0].replace(/\\s+/g, ' ').trim();
                }"""
            )
            label = normalize_space(str(label or ""))
            if label and len(label) <= 45:
                return label.title() if label.isupper() else label
        except Exception:
            pass
        return ""

    # ------------------------------------------------------------------ #
    # Ricerca prodotti
    # ------------------------------------------------------------------ #
    async def search_products(self, page, query: str, max_items: int = 40) -> list[CatalogOfferItem]:
        query = normalize_space(query)
        if not query:
            return []
        if not self._store_url:
            self.logger.issue(
                self.chain_id,
                f"search:{query}",
                "Nessun negozio CosìComodo selezionato: impossibile cercare i prodotti.",
                url=page.url,
            )
            return []

        url = f"{self._store_url}/ricerca?q={quote_plus(query)}"
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=90000)
        except Exception as exc:
            self.logger.warn(f"[{self.chain_id}] Ricerca '{query}': navigazione fallita ({type(exc).__name__}: {exc}).")
            return []
        await self._accept_cookies(page)

        cards: list[dict] = []
        for _ in range(15):
            await page.wait_for_timeout(1000)
            cards = await self._read_cards(page)
            if len(cards) >= min(max_items, 20):
                break

        # Prova a caricare altre schede se la pagina offre un pulsante "Mostra/Carica altri".
        for _ in range(3):
            if len(cards) >= max_items:
                break
            if not await self._click_visible_by_text(page, r"(mostra|carica|vedi)\s+(altri|altri prodotti|tutti)"):
                break
            await page.wait_for_timeout(2500)
            cards = await self._read_cards(page)

        if not cards:
            self.logger.issue(
                self.chain_id,
                f"search:{query}",
                "Nessuna scheda prodotto trovata nella pagina di ricerca CosìComodo.",
                selector=self.SELECTORS["result_card"],
                url=page.url,
            )
            await self.save_debug_html(page, f"search_{query}")
            return []

        items: list[CatalogOfferItem] = []
        seen: set[str] = set()
        for card in cards:
            try:
                product = json.loads(card.get("product") or "{}")
            except Exception:
                continue
            if not isinstance(product, dict):
                continue
            item = self._product_to_item(product, card.get("href") or "", query)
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
                """() => {
                    const out = [];
                    document.querySelectorAll('article[data-product]').forEach(a => {
                        const cls = (a.className || '').toString();
                        if (/recommendation/i.test(cls)) return;  // salta i consigliati
                        const link = a.querySelector('a[href]');
                        const img = a.querySelector('img');
                        out.push({
                            product: a.getAttribute('data-product') || '',
                            href: link ? link.getAttribute('href') : '',
                            img: img ? (img.currentSrc || img.getAttribute('src') || img.getAttribute('data-src') || '') : '',
                        });
                    });
                    return out;
                }"""
            ) or []
        except Exception:
            return []

    # ------------------------------------------------------------------ #
    # Normalizzazione prodotto
    # ------------------------------------------------------------------ #
    @staticmethod
    def _pick_image(product: dict) -> str:
        for entry in product.get("productImages") or []:
            if not isinstance(entry, dict):
                continue
            value = str(entry.get("value") or "")
            urls = re.findall(r"https?://[^\s,}]+", value)
            if not urls:
                continue
            for u in urls:
                if any(size in u for size in ("300x300", "500x500", "400x400", "600x600")):
                    return u
            return urls[0]
        for badge in product.get("bollini") or []:
            if isinstance(badge, dict) and badge.get("image"):
                return str(badge["image"])
        return ""

    def _product_to_item(self, product: dict, href: str, query: str) -> CatalogOfferItem | None:
        name = normalize_space(str(product.get("name") or product.get("description") or ""))
        code = normalize_space(str(product.get("code") or ""))
        if not code:
            m = re.search(r"/p/([^/?#]+)", href or str(product.get("url") or ""))
            code = m.group(1) if m else ""
        if not name or not code:
            return None

        price_obj = product.get("price") if isinstance(product.get("price"), dict) else {}
        disc_obj = product.get("discountedPrice") if isinstance(product.get("discountedPrice"), dict) else {}
        best_obj = product.get("bestPrice") if isinstance(product.get("bestPrice"), dict) else {}
        list_price = parse_price(price_obj.get("value"))
        disc_price = parse_price(disc_obj.get("value"))
        best_price = parse_price(best_obj.get("value"))

        current = None
        for candidate in (best_price, disc_price, list_price):
            if candidate is not None and candidate > 0:
                current = candidate
                break
        if current is None:
            return None
        original = list_price if (list_price is not None and list_price > current + 0.004) else None

        stickers = product.get("stickers") if isinstance(product.get("stickers"), list) else []
        discounts = product.get("jsonDiscounts") if isinstance(product.get("jsonDiscounts"), list) else []
        promo_label = ""
        for sticker in stickers:
            if isinstance(sticker, dict) and normalize_space(str(sticker.get("label") or "")):
                promo_label = normalize_space(str(sticker.get("label")))
                break
        if not promo_label:
            for disc in discounts:
                if isinstance(disc, dict):
                    promo_label = normalize_space(str(disc.get("discountLabel") or disc.get("marketingDescription") or ""))
                    if promo_label:
                        break
        is_promo = bool(product.get("flagPromo")) or bool(stickers) or bool(discounts) or original is not None
        if is_promo and not promo_label:
            promo_label = "Promo"

        quantity_label = parse_quantity_label(name) or parse_quantity_label(str(product.get("description") or ""))
        if not quantity_label:
            quantity_label = normalize_quantity_text(name if re.search(r"\d", name) else "")

        unit_price_label = ""
        ref_obj = disc_obj if disc_obj.get("priceReferenceUnit") is not None else price_obj
        ref_price = parse_price(ref_obj.get("priceReferenceUnit"))
        ref_unit_raw = str(ref_obj.get("referenceUnitMeasure") or "").strip().upper()
        unit = UNIT_MAP.get(ref_unit_raw, "")
        if ref_price is not None and ref_price > 0 and unit and ref_unit_raw != "PCE":
            unit_price_label = f"{format_price_it(ref_price)} €/{unit}"
        elif ref_price is not None and ref_price > 0 and ref_unit_raw == "PCE":
            unit_price_label = f"{format_price_it(ref_price)} €/pz"
        if not unit_price_label:
            unit_price_label = compute_unit_price(current, quantity_label)

        image_url = self._pick_image(product)
        product_url = absolute_url(self.homepage, href or str(product.get("url") or ""))
        brand = clean_brand(str(product.get("marca") or ""), name, title_case_upper=True)
        category = guess_category_safe(query, name, str(product.get("leafCategoryName") or ""))

        return CatalogOfferItem(
            id=build_item_id(self.supermarket_id, code, self.cap),
            storeProductId=code,
            ean=code if re.fullmatch(r"\d{8,14}", code) else "",
            name=name,
            brand=brand,
            category=category,
            quantityLabel=quantity_label,
            unitPriceLabel=unit_price_label,
            imageUrl=image_url,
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
    # Full catalog: reparti dal menu negozio e paginazione completa
    # ------------------------------------------------------------------ #
    @staticmethod
    def _slug_label(slug: str) -> str:
        from urllib.parse import unquote

        text = unquote(str(slug or "")).replace("-", " ").replace("_", " ")
        text = normalize_space(text)
        return text[:1].upper() + text[1:] if text else ""

    async def discover_categories(self, page) -> list[dict]:
        """Legge dalla pagina /reparti del negozio i link categoria (/reparti/<dept>/<sub>/c/<id>)."""
        base = (self._store_url or "").rstrip("/")
        if not base:
            self.logger.warn("[cosicomodo] discover_categories: nessun negozio selezionato.")
            return []
        try:
            await page.goto(f"{base}/reparti", wait_until="domcontentloaded", timeout=90000)
            await page.wait_for_timeout(4500)
            await self._accept_cookies(page)
            await page.wait_for_timeout(800)
        except Exception as exc:
            self.logger.warn(f"[cosicomodo] discover_categories: pagina reparti non raggiungibile ({type(exc).__name__}: {exc}).")
            return []
        raw = await page.evaluate(
            """() => {
                const out = [];
                const seen = new Set();
                document.querySelectorAll('a[href]').forEach(a => {
                    const href = a.getAttribute('href') || '';
                    if (!/\\/reparti\\/.+\\/c\\/\\d+$/.test(href) || seen.has(href)) return;
                    seen.add(href);
                    const text = (a.innerText || a.textContent || '').replace(/\\s+/g, ' ').trim();
                    out.push({href: href, text: text});
                });
                return out;
            }"""
        )
        cats: list[dict] = []
        for entry in raw or []:
            href = str(entry.get("href") or "")
            m = re.search(r"/reparti/(.+?)/c/(\d+)$", href)
            if not m:
                continue
            segments = [s for s in m.group(1).split("/") if s]
            cid = m.group(2)
            if not segments:
                continue
            labels = [self._slug_label(s) for s in segments]
            anchor_text = normalize_space(str(entry.get("text") or ""))
            if anchor_text:
                labels[-1] = anchor_text
            labels = [l for l in labels if l]
            if not labels:
                continue
            cats.append(
                self.build_category_info(
                    id=f"cosicomodo:{cid}",
                    name=labels[-1],
                    path=labels,
                    url=absolute_url(self.homepage, href),
                    code=cid,
                )
            )
        self.logger.info(f"[cosicomodo] Categorie foglia scoperte da /reparti: {len(cats)}.")
        return cats

    async def crawl_category(self, page, category_info: dict) -> list[CatalogOfferItem]:
        """Scorre la pagina categoria del negozio (infinite scroll / 'carica altri') fino all'esaurimento."""
        url = str(category_info.get("url") or "")
        cat_name = normalize_space(str(category_info.get("name") or category_info.get("category") or ""))
        if not url:
            return []
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=60000)
            await page.wait_for_timeout(4000)
            await self._accept_cookies(page)
        except Exception as exc:
            raise CatalogCrawlError(f"navigazione categoria fallita ({type(exc).__name__}: {str(exc)[:140]})") from exc

        cards_by_key: dict[str, dict] = {}
        clicks = 0
        stagnant = 0
        for _ in range(400):
            batch = await self._read_cards(page)
            new_cards = 0
            for card in batch:
                key = ""
                try:
                    product = json.loads(card.get("product") or "{}")
                    if isinstance(product, dict):
                        key = normalize_space(str(product.get("code") or ""))
                except Exception:
                    key = ""
                if not key:
                    key = str(card.get("href") or "") or str(card.get("product") or "")[:80]
                if key and key not in cards_by_key:
                    cards_by_key[key] = card
                    new_cards += 1

            clicked = await self._click_visible_by_text(page, r"(carica|mostra|vedi)\s+(altri|altri prodotti|tutti)")
            if not clicked:
                clicked = bool(
                    await page.evaluate(
                        """() => {
                            const vis = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
                            const zone = document.querySelector('[class*="loadMore"], [class*="load-more"]');
                            if (!zone) return false;
                            const btn = Array.from(zone.querySelectorAll('button, a')).find(vis);
                            if (btn) { try { btn.scrollIntoView({block: 'center'}); } catch (e) {} btn.click(); return true; }
                            return false;
                        }"""
                    )
                )
            if clicked:
                clicks += 1
                if new_cards == 0:
                    stagnant += 1
                else:
                    stagnant = 0
                if stagnant >= 3:
                    break
                await page.wait_for_timeout(2000)
            else:
                await page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
                await asyncio.sleep(1.6)
                if new_cards == 0:
                    stagnant += 1
                else:
                    stagnant = 0
                if stagnant >= 3:
                    break

        if not cards_by_key:
            raise CatalogCrawlError("nessuna scheda prodotto caricata nella pagina categoria")
        items: list[CatalogOfferItem] = []
        seen: set[str] = set()
        for card in cards_by_key.values():
            try:
                product = json.loads(card.get("product") or "{}")
            except Exception:
                continue
            if not isinstance(product, dict):
                continue
            item = self._product_to_item(product, card.get("href") or "", "")
            if item is None:
                continue
            item = self.apply_category_context(item, category_info)
            if item.id in seen:
                continue
            seen.add(item.id)
            items.append(item)
        self.logger.info(
            f"[cosicomodo] Categoria '{cat_name}': {len(items)} prodotti con prezzo "
            f"({len(cards_by_key)} schede, {clicks} click 'carica altri')."
        )
        return items
