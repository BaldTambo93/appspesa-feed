"""Test di regressione per lo schema CatalogOfferItem (schemaVersion 2)."""

from __future__ import annotations

import unittest

from models import CatalogOfferItem, build_item_id


class CatalogOfferItemTest(unittest.TestCase):
    def test_backward_compatible_defaults(self):
        item = CatalogOfferItem.model_validate(
            {
                "id": "conad-123-21021",
                "storeProductId": "123",
                "name": "Latte intero",
                "supermarketId": "conad",
                "supermarketName": "Conad",
                "cap": "21021",
                "price": 1.29,
            }
        )
        self.assertEqual(item.channelType, "online_and_store")
        self.assertTrue(item.supportsOnlineCart)
        self.assertEqual(item.validUntil, "")
        self.assertEqual(item.subcategory, "")

    def test_flyer_fields(self):
        item = CatalogOfferItem(
            id=build_item_id("lidl", "999", "21021"),
            storeProductId="999",
            name="Offerta volantino",
            supermarketId="lidl",
            supermarketName="Lidl",
            cap="21021",
            price=1.99,
            originalPrice=2.99,
            isPromo=True,
            channelType="flyer_only",
            supportsOnlineCart=False,
            validUntil="2027-01-06",
        )
        dumped = item.model_dump()
        self.assertEqual(dumped["channelType"], "flyer_only")
        self.assertFalse(dumped["supportsOnlineCart"])
        self.assertEqual(dumped["validUntil"], "2027-01-06")
        self.assertEqual(dumped["originalPrice"], 2.99)
        self.assertEqual(item.id, "lidl-999-21021")

    def test_original_price_not_above_price_is_dropped(self):
        item = CatalogOfferItem(
            id="lidl-1-21021",
            storeProductId="1",
            name="Test",
            supermarketId="lidl",
            supermarketName="Lidl",
            cap="21021",
            price=2.0,
            originalPrice=1.5,
        )
        self.assertIsNone(item.originalPrice)

    def test_price_string_coercion(self):
        item = CatalogOfferItem(
            id="eurospin-1-21021",
            storeProductId="1",
            name="Test",
            supermarketId="eurospin",
            supermarketName="Eurospin",
            cap="21021",
            price="1,49 €",
        )
        self.assertEqual(item.price, 1.49)


if __name__ == "__main__":
    unittest.main()
