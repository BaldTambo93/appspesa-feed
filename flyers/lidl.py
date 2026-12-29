"""Estrattore volantini/offerte Lidl Italia (lidl.it)."""

from __future__ import annotations

import asyncio
import html as html_lib
import json
import re
from urllib.parse import urljoin

from connectors.base import CatalogCrawlError
from flyers.base_flyer import BaseFlyerExtractor, FlyerExtractionResult


class LidlFlyerExtractor(BaseFlyerExtractor):
    chain_id = "lidl"
    chain_label = "Lidl"
    homepage = "https://www.lidl.it/"
    default_subcategory = "Volantino Lidl"

    async def _offer_links(self, page) -> list[str]:
        links = await page.evaluate(
            """() => Array.from(document.querySelectorAll('a[href]'))
                .map(a => a.getAttribute('href') || '')
                .filter(h => /^\\/c\\/store\\/[a-z0-9-]+\\/a\\d+/.test(h))"""
        )
        unique: list[str] = []
        for href in links or []:
            href = str(href).split("?")[0].split("#")[0]
            if href and href not in unique:
                unique.append(href)
        if not unique:
            raw = await page.content()
            for m in re.finditer(r'href="(/c/store/[a-z0-9-]+/a\d+)[^"]*"', raw, re.I):
                href = m.group(1)
                if href not in unique:
                    unique.append(href)
        return unique

    async def extract(self, page) -> FlyerExtractionResult:
        try:
            await page.goto(self.homepage, wait_until="domcontentloaded", timeout=60000)
        except Exception as exc:
            raise CatalogCrawlError(f"lidl.it non raggiungibile ({type(exc).__name__}: {str(exc)[:140]})") from exc
        await asyncio.sleep(1.6)
        await self.try_accept_cookies(page)
        try:
            links = await self._offer_links(page)
        except Exception as exc:
            raise CatalogCrawlError(f"Lidl: lettura link offerte fallita ({type(exc).__name__}: {str(exc)[:120]})") from exc
        if not links:
            raise CatalogCrawlError("Lidl: nessuna pagina offerte trovata nella home")

        items_by_pid: dict[str, object] = {}
        pages_ok = 0
        page_errors: list[str] = []
        skipped_no_price = 0
        skipped_invalid = 0

        for href in links:
            url = urljoin("https://www.lidl.it", href)
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=60000)
                await asyncio.sleep(0.9)
                html = await page.content()
                title = await page.title()
            except Exception as exc:
                page_errors.append(f"{href}: {type(exc).__name__}")
                continue
            pages_ok += 1
            section = ""
            if title:
                section = re.split(r"\s*\|\s*", title.strip())[0].strip()

            raw_grid = re.findall(r'data-grid-data="([^"]+)"', html)
            for raw in raw_grid:
                try:
                    product = json.loads(html_lib.unescape(raw))
                except Exception:
                    skipped_invalid += 1
                    continue
                if not isinstance(product, dict):
                    continue
                pid = str(product.get("productId") or product.get("itemId") or "").strip()
                if not pid or pid in items_by_pid:
                    continue
                price_obj = product.get("price")
                if isinstance(price_obj, dict):
                    price_val = price_obj.get("price")
                    old_price = price_obj.get("oldPrice")
                    if old_price is None:
                        old_price = (price_obj.get("discount") or {}).get("deletedPrice")
                    unit_text = (price_obj.get("basePrice") or {}).get("text") or ""
                    packaging = (price_obj.get("packaging") or {}).get("text") or ""
                else:
                    price_val = price_obj
                    old_price = None
                    unit_text = ""
                    packaging = ""
                if self.price(price_val) is None:
                    skipped_no_price += 1
                    continue
                name = product.get("fullTitle") or product.get("title") or ""
                brand_obj = product.get("brand")
                brand = brand_obj.get("name") if isinstance(brand_obj, dict) else (brand_obj or "")
                image = product.get("image") or ""
                if isinstance(image, dict):
                    image = image.get("url") or ""
                canonical = product.get("canonicalUrl") or product.get("canonicalPath") or ""
                product_url = urljoin("https://www.lidl.it", str(canonical)) if canonical else url
                valid_until = self.iso_date(product.get("storeEndDate"))
                category, subcategory = self.guess_category(str(name), hint=section)
                item = self.build_item(
                    store_product_id=pid,
                    name=name,
                    price=price_val,
                    brand=brand,
                    category=category,
                    subcategory=subcategory or self.default_subcategory,
                    quantity_label=packaging,
                    unit_price_label=unit_text,
                    image_url=image,
                    product_url=product_url,
                    original_price=old_price,
                    promo_label="Offerta volantino" if self.price(old_price) else "",
                    is_promo=None,
                    valid_until=valid_until,
                )
                if item is not None:
                    items_by_pid[pid] = item
            await self.pause(0.2, 0.5)

        if pages_ok == 0:
            detail = "; ".join(page_errors[:3]) or "nessuna pagina caricata"
            raise CatalogCrawlError(f"Lidl: tutte le pagine offerte non raggiungibili ({detail})")

        items = list(items_by_pid.values())
        notes = [f"{len(links)} pagine offerte, {pages_ok} caricate"]
        if page_errors:
            notes.append(f"{len(page_errors)} pagine fallite")
        if skipped_no_price:
            notes.append(f"{skipped_no_price} prodotti senza prezzo visibile ignorati")
        if skipped_invalid:
            notes.append(f"{skipped_invalid} schede non valide ignorate")
        note = "; ".join(notes)
        if not items:
            return FlyerExtractionResult(items=[], status="vuoto", note=note)
        return FlyerExtractionResult(items=items, status="ok", note=note)
