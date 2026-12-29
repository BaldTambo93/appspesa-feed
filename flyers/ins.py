"""Estrattore iN's Mercato (insmercato.it).

Il volantino iN's Mercato e' pubblicato tramite un visualizzatore FlowPaper
(`insmercato-cdn.it/insmercato/volantino`) composto da pagine immagine/PDF:
la pagina non espone dati prodotto strutturati (nome/prezzo/unità). Per non
inventare prezzi, l'estrattore verifica la pagina ufficiale e segnala il limite
nel report finale senza produrre offerte.
"""

from __future__ import annotations

import asyncio

from connectors.base import CatalogCrawlError
from flyers.base_flyer import BaseFlyerExtractor, FlyerExtractionResult


class InsFlyerExtractor(BaseFlyerExtractor):
    chain_id = "ins"
    chain_label = "iN's Mercato"
    homepage = "https://www.insmercato.it/volantino/"
    default_subcategory = "Volantino iN's Mercato"

    async def extract(self, page) -> FlyerExtractionResult:
        try:
            await page.goto(self.homepage, wait_until="domcontentloaded", timeout=60000)
        except Exception as exc:
            raise CatalogCrawlError(
                f"insmercato.it non raggiungibile ({type(exc).__name__}: {str(exc)[:140]})"
            ) from exc
        await asyncio.sleep(2.0)
        await self.try_accept_cookies(page)
        html = (await page.content()).lower()
        has_flowpaper = "flowpaper" in html or "insmercato-cdn.it/insmercato/volantino" in html
        has_pdf_viewer = "volantino" in html and (".pdf" in html or "sfoglia" in html or "insmercato-cdn.it" in html)
        if has_flowpaper or has_pdf_viewer:
            note = (
                "Volantino digitale solo sfogliatore immagini/PDF (FlowPaper su insmercato-cdn.it): "
                "nessun dato prodotto strutturato con prezzi disponibile sul sito"
            )
        else:
            note = (
                "Nessuna vetrina prodotti con prezzi strutturati trovata nella pagina volantino ufficiale "
                "(contenuto solo grafico/sfogliabile)"
            )
        return FlyerExtractionResult(items=[], status="solo_immagini_pdf", note=note)
