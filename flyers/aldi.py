"""Estrattore volantini/offerte ALDI Italia (aldi.it)."""

from __future__ import annotations

import asyncio
import re
from datetime import date, datetime, timedelta
from urllib.parse import urljoin

from connectors.base import CatalogCrawlError
from extraction import normalize_space
from flyers.base_flyer import BaseFlyerExtractor, FlyerExtractionResult


class AldiFlyerExtractor(BaseFlyerExtractor):
    chain_id = "aldi"
    chain_label = "ALDI"
    homepage = "https://www.aldi.it/"
    default_subcategory = "Volantino ALDI"

    async def _special_pages(self, page) -> list[tuple[str, str]]:
        """Ritorna [(data ISO, url)] delle pagine 'Speciali della settimana' attuali/future."""
        links = await page.evaluate(
            """() => Array.from(document.querySelectorAll('a[href]'))
                .map(a => a.getAttribute('href') || '')
                .filter(h => /\\/speciali-della-settimana\\/\\d{4}-\\d{2}-\\d{2}$/.test(h))"""
        )
        unique: dict[str, str] = {}
        for href in links or []:
            href = str(href).split("?")[0].split("#")[0]
            m = re.search(r"/speciali-della-settimana/(\d{4}-\d{2}-\d{2})", href)
            if not m:
                continue
            d = m.group(1)
            if d not in unique:
                unique[d] = urljoin("https://www.aldi.it", href)
        today = datetime.now().date()
        out: list[tuple[str, str]] = []
        for d in sorted(unique):
            try:
                dd = date.fromisoformat(d)
            except ValueError:
                continue
            # includiamo le offerte in corso (iniziate ieri) e quelle future ravvicinate
            if dd < today - timedelta(days=1) or dd > today + timedelta(days=30):
                continue
            out.append((d, unique[d]))
        if not out:
            # fallback: pagina della settimana corrente (lunedi') e di oggi
            monday = today - timedelta(days=today.weekday())
            for dd in (monday, today):
                iso = dd.isoformat()
                url = f"https://www.aldi.it/speciali-della-settimana/{iso}"
                if all(iso != x[0] for x in out):
                    out.append((iso, url))
        return out

    async def extract(self, page) -> FlyerExtractionResult:
        try:
            await page.goto(self.homepage, wait_until="domcontentloaded", timeout=60000)
        except Exception as exc:
            raise CatalogCrawlError(f"aldi.it non raggiungibile ({type(exc).__name__}: {str(exc)[:140]})") from exc
        await asyncio.sleep(2.5)
        await self.try_accept_cookies(page)
        try:
            pages_to_crawl = await self._special_pages(page)
        except Exception as exc:
            raise CatalogCrawlError(f"ALDI: lettura pagine offerte fallita ({type(exc).__name__}: {str(exc)[:120]})") from exc
        if not pages_to_crawl:
            raise CatalogCrawlError("ALDI: nessuna pagina 'Speciali della settimana' trovata")

        items_by_sku: dict[str, object] = {}
        skipped_no_price = 0
        pages_ok = 0
        page_errors: list[str] = []

        for date_iso, url in pages_to_crawl:
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=60000)
                await asyncio.sleep(2.2)
                await self.try_accept_cookies(page)
                try:
                    await page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
                    await asyncio.sleep(1.0)
                    await page.evaluate("() => window.scrollTo(0, 0)")
                except Exception:
                    pass
                raw_tiles = await page.evaluate(
                    r"""() => Array.from(document.querySelectorAll('[data-test="product-tile"]')).map(el => {
                        const q = (sel) => el.querySelector(sel);
                        const txt = (sel) => { const e = q(sel); return e ? (e.innerText || e.textContent || '').replace(/\s+/g, ' ').trim() : ''; };
                        const link = q('a[href*="/prodotto/"]');
                        const priceBox = q('[data-test="product-tile__price"]');
                        const priceEl = priceBox ? priceBox.querySelector('.base-price__regular') : null;
                        const oldCandidates = priceBox ? Array.from(priceBox.querySelectorAll('s, del, [class*="old"], [class*="previous"], [class*="was"], [class*="uvp"]')).map(e => (e.innerText || e.textContent || '').replace(/\s+/g, ' ').trim()) : [];
                        const img = q('.product-tile__picture img') || q('img.base-image');
                        return {
                            href: link ? (link.getAttribute('href') || '') : '',
                            name: txt('[data-test="product-tile__name"]') || el.getAttribute('title') || '',
                            brand: txt('[data-test="product-tile__brandname"]'),
                            price: priceEl ? (priceEl.innerText || priceEl.textContent || '').replace(/\s+/g, ' ').trim() : '',
                            old: oldCandidates,
                            comparison: txt('[data-test="product-tile__comparison-price"]'),
                            unitMeasure: txt('[data-test="product-tile__unit-of-measurement"]'),
                            priceBoxText: priceBox ? (priceBox.innerText || priceBox.textContent || '').replace(/\s+/g, ' ').trim() : '',
                            image: img ? (img.currentSrc || img.getAttribute('src') || '') : '',
                            badge: txt('.product-tile__badges') || txt('[data-test="product-tile__on-sale-label"]'),
                        };
                    })"""
                )
            except Exception as exc:
                page_errors.append(f"{date_iso}: {type(exc).__name__}")
                continue
            pages_ok += 1
            for raw in raw_tiles or []:
                if not isinstance(raw, dict):
                    continue
                href = normalize_space(str(raw.get("href") or ""))
                if not href:
                    continue
                m = re.search(r"-(\d{8,})(?:/)?$", href)
                sku = m.group(1) if m else ""
                if not sku or sku in items_by_sku:
                    continue
                name = normalize_space(str(raw.get("name") or ""))
                if not name:
                    continue
                price = self.price(raw.get("price"))
                if price is None:
                    skipped_no_price += 1
                    continue
                old_vals = []
                for o in raw.get("old") or []:
                    v = self.price(o)
                    if v is not None and v > price + 0.004:
                        old_vals.append(v)
                original = max(old_vals) if old_vals else None
                unit_text = " ".join(
                    x for x in (str(raw.get("unitMeasure") or ""), str(raw.get("comparison") or "")) if x
                )
                if not unit_text:
                    pb = normalize_space(str(raw.get("priceBoxText") or ""))
                    um = re.search(r"/\s*(?:1\s*)?(kg|g|l|ml|100\s*g)\b", pb, re.I)
                    if um:
                        unit_text = pb
                image = normalize_space(str(raw.get("image") or ""))
                if image.startswith("data:"):
                    image = ""
                badge = normalize_space(str(raw.get("badge") or ""))
                valid_until = ""
                if "fino" in badge.lower():
                    valid_until = self.valid_until_from_text(badge)
                category, _ = self.guess_category(name, hint="")
                item = self.build_item(
                    store_product_id=sku,
                    name=name,
                    price=price,
                    brand=str(raw.get("brand") or ""),
                    category=category,
                    subcategory=f"{self.default_subcategory} {date_iso}",
                    unit_price_label=unit_text,
                    image_url=image,
                    product_url=urljoin("https://www.aldi.it", href),
                    original_price=original,
                    promo_label="Offerta volantino" if original is not None else (badge or ""),
                    is_promo=bool(original is not None or "offerta" in badge.lower()),
                    valid_until=valid_until,
                )
                if item is None:
                    continue
                items_by_sku[sku] = item
            await self.pause(0.3, 0.7)

        if pages_ok == 0:
            raise CatalogCrawlError(
                "ALDI: pagine offerte non caricabili (" + ("; ".join(page_errors[:3]) or "timeout") + ")"
            )
        items = list(items_by_sku.values())
        notes = [f"{pages_ok}/{len(pages_to_crawl)} pagine offerte caricate"]
        if page_errors:
            notes.append(f"{len(page_errors)} pagine fallite")
        if skipped_no_price:
            notes.append(f"{skipped_no_price} prodotti senza prezzo visibile ignorati")
        note = "; ".join(notes)
        if not items:
            return FlyerExtractionResult(items=[], status="vuoto", note=note)
        return FlyerExtractionResult(items=items, status="ok", note=note)
