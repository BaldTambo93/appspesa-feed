"""Estrattore MD (mdspa.it).

La pagina ufficiale `/volantino/` rimanda a uno sfogliatore/PDF (DoveConviene/
immagini) senza schede prodotto strutturate con prezzo. L'estrattore verifica la
pagina e segnala il limite nel report finale senza inventare prezzi.
"""

from __future__ import annotations

import asyncio

from connectors.base import CatalogCrawlError
from flyers.base_flyer import BaseFlyerExtractor, FlyerExtractionResult


class MdFlyerExtractor(BaseFlyerExtractor):
    chain_id = "md"
    chain_label = "MD"
    homepage = "https://www.mdspa.it/volantino/"
    default_subcategory = "Volantino MD"

    async def extract(self, page) -> FlyerExtractionResult:
        try:
            await page.goto(self.homepage, wait_until="domcontentloaded", timeout=60000)
        except Exception as exc:
            raise CatalogCrawlError(
                f"mdspa.it non raggiungibile ({type(exc).__name__}: {str(exc)[:140]})"
            ) from exc
        await asyncio.sleep(2.0)
        await self.try_accept_cookies(page)
        html = (await page.content()).lower()
        has_viewer = any(k in html for k in ("doveconviene", "sfogliatore", "sfoglia", "volantino"))
        if has_viewer:
            note = (
                "Volantino disponibile solo come sfogliatore/PDF (DoveConviene/immagini): "
                "nessuna scheda prodotto strutturata con prezzo sul sito"
            )
        else:
            note = "Nessuna vetrina prodotti con prezzi strutturati trovata nella pagina volantino ufficiale"
        return FlyerExtractionResult(items=[], status="solo_immagini_pdf", note=note)
