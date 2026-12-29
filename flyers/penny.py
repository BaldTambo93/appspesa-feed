"""Estrattore volantini/offerte PENNY Italia (penny.it)."""

from __future__ import annotations

import asyncio
import re
from urllib.parse import urljoin

from connectors.base import CatalogCrawlError
from extraction import normalize_space
from flyers.base_flyer import BaseFlyerExtractor, FlyerExtractionResult


class PennyFlyerExtractor(BaseFlyerExtractor):
    chain_id = "penny"
    chain_label = "PENNY"
    homepage = "https://www.penny.it/"
    offers_url = "https://www.penny.it/offerte"
    default_subcategory = "Volantino PENNY"

    async def extract(self, page) -> FlyerExtractionResult:
        try:
            await page.goto(self.offers_url, wait_until="domcontentloaded", timeout=60000)
        except Exception as exc:
            raise CatalogCrawlError(f"penny.it non raggiungibile ({type(exc).__name__}: {str(exc)[:140]})") from exc
        await asyncio.sleep(2.0)
        await self.try_accept_cookies(page)
        # scroll progressivo per far caricare le immagini lazy
        try:
            for _ in range(8):
                await page.evaluate("() => window.scrollBy(0, Math.max(500, window.innerHeight * 0.8))")
                await asyncio.sleep(0.35)
            await asyncio.sleep(0.8)
            await page.evaluate("() => window.scrollTo(0, 0)")
        except Exception:
            pass

        raw_items = await page.evaluate(
            r"""() => Array.from(document.querySelectorAll('[data-test="product-tile"]')).map(el => {
                const q = (sel) => el.querySelector(sel);
                const txt = (sel) => { const e = q(sel); return e ? (e.innerText || e.textContent || '').replace(/\s+/g, ' ').trim() : ''; };
                const img = Array.from(el.querySelectorAll('img')).find(i => {
                    const u = i.currentSrc || i.getAttribute('src') || '';
                    return u.startsWith('http') && !/assets-eu-01|exclamation|badge/i.test(u);
                }) || q('img.ecom-ws-product-image');
                let imgUrl = img ? (img.currentSrc || img.getAttribute('src') || img.getAttribute('data-src') || '') : '';
                if (!imgUrl || imgUrl.startsWith('data:')) imgUrl = '';
                const priceEl = q('[data-test="product-price"] .ecom-ws-product-price-value__main') || q('.ecom-ws-product-price-value__main');
                const oldCandidates = Array.from(el.querySelectorAll('s, del, [class*="strike"]')).map(e => (e.getAttribute('aria-label') || e.innerText || '').replace(/\s+/g, ' ').trim());
                const link = el.querySelector('a[href*="/prodotto/"]');
                return {
                    slug: el.getAttribute('data-product-slug') || '',
                    name: txt('[data-test="product-title"]') || el.getAttribute('data-teaser-name') || '',
                    price: priceEl ? (priceEl.innerText || priceEl.textContent || '').trim() : '',
                    old: oldCandidates,
                    unit: txt('[data-test="product-price-type-label"]'),
                    desc: txt('[data-test="product-information-piece-description"]'),
                    image: imgUrl,
                    href: link ? (link.getAttribute('href') || '') : '',
                    validity: txt('[data-test="product-price-validity"]'),
                    badge: txt('[data-test="product-badge-text"]'),
                };
            })"""
        )
        if not raw_items:
            return FlyerExtractionResult(
                items=[],
                status="vuoto",
                note="nessuna scheda prodotto trovata nella pagina Offerte PENNY",
            )

        items = []
        seen: set[str] = set()
        skipped_no_price = 0
        for raw in raw_items:
            if not isinstance(raw, dict):
                continue
            slug = normalize_space(str(raw.get("slug") or ""))
            name = normalize_space(str(raw.get("name") or ""))
            if not name:
                continue
            m = re.search(r"(\d+)$", slug)
            pid = m.group(1) if m else slug
            if not pid or pid in seen:
                continue
            price = self.price(raw.get("price"))
            if price is None:
                skipped_no_price += 1
                continue
            old_values = []
            for old_raw in raw.get("old") or []:
                v = self.price(old_raw)
                if v is not None and v > price + 0.004:
                    old_values.append(v)
            original = max(old_values) if old_values else None
            validity = normalize_space(str(raw.get("validity") or ""))
            valid_until = self.valid_until_from_text(validity)
            href = normalize_space(str(raw.get("href") or ""))
            product_url = urljoin("https://www.penny.it", href) if href else self.offers_url
            badge = normalize_space(str(raw.get("badge") or ""))
            category, _ = self.guess_category(name, hint="")
            item = self.build_item(
                store_product_id=pid,
                name=name,
                price=price,
                category=category,
                subcategory=self.default_subcategory,
                quantity_label=str(raw.get("desc") or ""),
                unit_price_label=str(raw.get("unit") or ""),
                image_url=str(raw.get("image") or ""),
                product_url=product_url,
                original_price=original,
                promo_label=badge or ("Offerta volantino" if original is not None else ""),
                is_promo=bool(original is not None or badge),
                valid_until=valid_until,
            )
            if item is None:
                continue
            seen.add(pid)
            items.append(item)

        notes = [f"{len(raw_items)} schede nella pagina Offerte"]
        if skipped_no_price:
            notes.append(f"{skipped_no_price} prodotti senza prezzo visibile ignorati")
        note = "; ".join(notes)
        if not items:
            return FlyerExtractionResult(items=[], status="vuoto", note=note)
        return FlyerExtractionResult(items=items, status="ok", note=note)
