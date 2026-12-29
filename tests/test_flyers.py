"""Test unitari per il motore volantini (senza browser/rete)."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from connectors.base import RunLogger
from flyers.base_flyer import BaseFlyerExtractor
from flyers.eurospin import EurospinFlyerExtractor
from flyers.registry import get_flyer_extractor, resolve_flyer_chain_ids


class BaseFlyerHelpersTest(unittest.TestCase):
    def test_iso_date_formats(self):
        self.assertEqual(BaseFlyerExtractor.iso_date("2026-12-31"), "2026-12-31")
        self.assertEqual(BaseFlyerExtractor.iso_date("31/12/2026"), "2026-12-31")
        self.assertEqual(BaseFlyerExtractor.iso_date("06.01.2027"), "2027-01-06")
        self.assertEqual(BaseFlyerExtractor.iso_date(1799276399), "2027-01-06")
        self.assertEqual(BaseFlyerExtractor.iso_date("non una data"), "")

    def test_valid_until_from_range(self):
        text = "da mar 29.12.2026 a mer 06.01.2027"
        self.assertEqual(BaseFlyerExtractor.valid_until_from_text(text), "2027-01-06")
        self.assertEqual(BaseFlyerExtractor.valid_until_from_text("Fino al 31/12/2026"), "2026-12-31")

    def test_unit_price_formats(self):
        self.assertEqual(BaseFlyerExtractor.unit_price_label("1 kg = 4.64 €"), "4,64 €/kg")
        self.assertEqual(BaseFlyerExtractor.unit_price_label("1 kg (sgocc.) = 2.79 €"), "2,79 €/kg")
        self.assertEqual(BaseFlyerExtractor.unit_price_label("300 g (6,30 €/1 kg)"), "6,30 €/kg")
        self.assertEqual(BaseFlyerExtractor.unit_price_label("1 kg 7,98 €"), "7,98 €/kg")
        self.assertEqual(BaseFlyerExtractor.unit_price_label("8,90€/Kg"), "8,90 €/kg")

    def test_flyer_category_rules_avoid_substring_bug(self):
        logger = RunLogger(Path(tempfile.gettempdir()) / "flyer_test.log")
        extractor = EurospinFlyerExtractor(logger, cap="21021")
        # "piante" non deve finire in Caffe per la substring "te"
        cat, sub = extractor.guess_category("Bulbi", hint="Fiori e Piante")
        self.assertEqual(cat, "Casa e persona")
        self.assertEqual(sub, "Fiori e Piante")
        cat, _ = extractor.guess_category("Pesto alla genovese", hint="Volantino Eurospin")
        self.assertEqual(cat, "Dispensa")
        cat, _ = extractor.guess_category("Petto di pollo", hint="Carne e Pesce")
        self.assertEqual(cat, "Carni e salumi")

    def test_build_item_sets_flyer_fields_and_skips_invalid_price(self):
        logger = RunLogger(Path(tempfile.gettempdir()) / "flyer_test.log")
        extractor = EurospinFlyerExtractor(logger, cap="20121")
        item = extractor.build_item(
            store_product_id="158846",
            name="Arachidi ricoperte gusto chili",
            price="0,89 €",
            original_price="0,99 €",
            brand="MISTER SIBAMBA",
            category="Dispensa",
            quantity_label="100 g",
            unit_price_label="8,90€/Kg",
            valid_until="31/12/2026",
        )
        self.assertIsNotNone(item)
        assert item is not None
        self.assertEqual(item.id, "eurospin-158846-20121")
        self.assertEqual(item.channelType, "flyer_only")
        self.assertFalse(item.supportsOnlineCart)
        self.assertEqual(item.validUntil, "2026-12-31")
        self.assertEqual(item.unitPriceLabel, "8,90 €/kg")
        self.assertEqual(item.quantityLabel, "100 g")
        self.assertEqual(item.originalPrice, 0.99)
        self.assertTrue(item.isPromo)

        # senza prezzo valido non deve produrre item
        bad = extractor.build_item(store_product_id="x", name="Senza prezzo", price="")
        self.assertIsNone(bad)


class EurospinParserTest(unittest.TestCase):
    HTML = """
    <li class="product-card" data-product-code="158846" data-promotion-type="ribassati">
      <span class="product-card__badge-date">Fino al <span class="product-card__badge-date-value">31/12/2026</span></span>
      <a href="https://www.eurospin.com/it-it/prodotti/arachidi-15884601/"><img class="product-card__img" src="https://example.test/a.jpg"/></a>
      <h3 class="product-card__title">Arachidi ricoperte gusto chili</h3>
      <p class="product-card__brand">MISTER SIBAMBA</p>
      <p class="product-card__meta m-0"> 100g </p>
      <p class="product-card__meta-price-to-kg m-0"> 8,90€/Kg </p>
      <span class="product-card__price-current product-card__price-current--promo">0,89€</span>
      <span class="product-card__price-original">0,99€</span>
    </li>
    <li class="product-card" data-product-code="999" data-promotion-type="offerta">
      <h3 class="product-card__title">Prodotto senza prezzo</h3>
      <span class="product-card__price-current"></span>
    </li>
    """

    def test_parse_cards_and_skip_no_price(self):
        logger = RunLogger(Path(tempfile.gettempdir()) / "flyer_test.log")
        extractor = EurospinFlyerExtractor(logger, cap="21021")
        items, skipped_no_price, skipped_invalid = extractor._parse_cards_html(self.HTML, set())
        self.assertEqual(len(items), 1)
        self.assertEqual(skipped_no_price, 1)
        self.assertEqual(skipped_invalid, 0)
        item = items[0]
        self.assertEqual(item.id, "eurospin-158846-21021")
        self.assertEqual(item.price, 0.89)
        self.assertEqual(item.originalPrice, 0.99)
        self.assertEqual(item.validUntil, "2026-12-31")
        self.assertEqual(item.imageUrl, "https://example.test/a.jpg")
        self.assertEqual(item.category, "Ortofrutta")
        self.assertEqual(item.subcategory, "Volantino Eurospin")


class RegistryTest(unittest.TestCase):
    def test_all_expected_flyers_registered(self):
        for name in ("lidl", "eurospin", "penny", "ins", "md", "aldi"):
            self.assertIsNotNone(get_flyer_extractor(name), name)
        self.assertEqual(
            resolve_flyer_chain_ids(["lidl", "eurospin", "lidl", "unknown"]),
            ["lidl", "eurospin"],
        )


if __name__ == "__main__":
    unittest.main()
