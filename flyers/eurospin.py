"""Estrattore volantini/offerte Eurospin (eurospin.com / eurospin.it)."""

from __future__ import annotations

import asyncio
import re
from urllib.parse import urlencode

from connectors.base import CatalogCrawlError
from extraction import normalize_space, parse_price
from flyers.base_flyer import BaseFlyerExtractor, FlyerExtractionResult, strip_html


class EurospinFlyerExtractor(BaseFlyerExtractor):
    chain_id = "eurospin"
    chain_label = "Eurospin"
    homepage = "https://www.eurospin.com/it-it/volantino/"
    default_subcategory = "Volantino Eurospin"
    listing_url = "https://www.eurospin.com/it-it/prodotti/"
    offer_params = (
        ("by_typeOffer", "offerta"),
        ("by_typeOffer", "family"),
        ("by_typeOffer", "limitati"),
        ("by_typeOffer", "ribassati"),
    )
    promo_labels = {
        "offerta": "Offerta",
        "family": "Prezzo Family",
        "limitati": "Prezzi limitati",
        "ribassati": "Ribassati",
    }

    def _page_url(self, page_no: int, size: int = 100) -> str:
        params = [("page", str(page_no)), ("size", str(size)), *self.offer_params]
        return f"{self.listing_url}?{urlencode(params)}"

    def _parse_cards_html(self, html: str, seen_codes: set[str]) -> tuple[list, int, int]:
        """Parsa le schede prodotto presenti nell'HTML della pagina offerte."""
        items = []
        skipped_no_price = 0
        skipped_invalid = 0
        for m in re.finditer(r'<li[^>]*data-product-code="(\d+)"[^>]*>(.*?)</li>', html, re.S | re.I):
            full = m.group(0)
            open_end = full.find(">")
            open_tag = full[: open_end + 1] if open_end >= 0 else ""
            code = m.group(1)
            block = m.group(2)
            if code in seen_codes:
                continue
            promo_type = ""
            pm = re.search(r'data-promotion-type="([^"]+)"', open_tag, re.I)
            if pm:
                promo_type = normalize_space(pm.group(1)).lower()
            tm = re.search(r'<h3[^>]*product-card__title[^>]*>(.*?)</h3>', block, re.S | re.I)
            title = strip_html(tm.group(1)) if tm else ""
            if not title:
                skipped_invalid += 1
                continue
            bm = re.search(r'<p[^>]*product-card__brand[^>]*>(.*?)</p>', block, re.S | re.I)
            brand = strip_html(bm.group(1)) if bm else ""
            qm = re.search(r'<p[^>]*class="product-card__meta(?:\s[^"]*)?"[^>]*>(.*?)</p>', block, re.S | re.I)
            quantity = strip_html(qm.group(1)) if qm else ""
            um = re.search(r'product-card__meta-price-to-kg[^>]*>(.*?)</p>', block, re.S | re.I)
            unit_text = strip_html(um.group(1)) if um else ""
            current_values = [
                parse_price(strip_html(x))
                for x in re.findall(r'product-card__price-current[^>]*>(.*?)</span>', block, re.S | re.I)
            ]
            current_values = [v for v in current_values if v is not None and v > 0]
            if not current_values:
                skipped_no_price += 1
                continue
            price = current_values[0]
            old_candidates = [
                parse_price(strip_html(x))
                for x in re.findall(
                    r'product-card__price-(?:original|full)[^>]*>(.*?)</span>', block, re.S | re.I
                )
            ]
            old_candidates = [v for v in old_candidates if v is not None and v > price + 0.004]
            original = max(old_candidates) if old_candidates else None
            im = re.search(r'<img[^>]*product-card__img[^>]*src="([^"]+)"', block, re.I)
            if not im:
                im = re.search(r'<img[^>]*src="([^"]+)"', block, re.I)
            image = im.group(1) if im else ""
            lm = re.search(r'href="(https://www\.eurospin\.com/it-it/prodotti/[^"]+)"', block, re.I)
            product_url = lm.group(1) if lm else self.listing_url
            dm = re.search(r'product-card__badge-date-value[^>]*>(.*?)</span>', block, re.S | re.I)
            valid_until = self.iso_date(strip_html(dm.group(1))) if dm else ""
            promo_label = self.promo_labels.get(promo_type, "")
            if original is not None and not promo_label:
                promo_label = "Offerta"
            category, _ = self.guess_category(title, hint="")
            item = self.build_item(
                store_product_id=code,
                name=title,
                price=price,
                brand=brand,
                category=category,
                subcategory=self.default_subcategory,
                quantity_label=quantity,
                unit_price_label=unit_text,
                image_url=image,
                product_url=product_url,
                original_price=original,
                promo_label=promo_label,
                is_promo=bool(promo_type or original is not None),
                valid_until=valid_until,
            )
            if item is None:
                skipped_invalid += 1
                continue
            seen_codes.add(code)
            items.append(item)
        return items, skipped_no_price, skipped_invalid

    async def extract(self, page) -> FlyerExtractionResult:
        all_items = []
        seen_codes: set[str] = set()
        skipped_no_price = 0
        skipped_invalid = 0
        pages_loaded = 0
        last_error: Exception | None = None

        for page_no in range(1, 31):
            url = self._page_url(page_no)
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=60000)
                await asyncio.sleep(0.5)
                html = await page.content()
            except Exception as exc:
                last_error = exc
                break
            pages_loaded += 1
            cards, no_price, invalid = self._parse_cards_html(html, seen_codes)
            skipped_no_price += no_price
            skipped_invalid += invalid
            if not cards:
                break
            all_items.extend(cards)
            await self.pause(0.2, 0.45)

        if pages_loaded == 0 and last_error is not None:
            raise CatalogCrawlError(
                f"eurospin.com non raggiungibile ({type(last_error).__name__}: {str(last_error)[:140]})"
            )
        notes = [f"{pages_loaded} pagine offerte caricate"]
        if skipped_no_price:
            notes.append(f"{skipped_no_price} prodotti senza prezzo visibile ignorati")
        if skipped_invalid:
            notes.append(f"{skipped_invalid} schede non valide ignorate")
        note = "; ".join(notes)
        if not all_items:
            return FlyerExtractionResult(items=[], status="vuoto", note=note)
        return FlyerExtractionResult(items=all_items, status="ok", note=note)
