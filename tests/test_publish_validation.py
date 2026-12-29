"""Test per la validazione pre-pubblicazione del feed."""

from __future__ import annotations

import gzip
import json
import tempfile
import unittest
from pathlib import Path

import main as app_main
from connectors.base import RunLogger


def _make_item(i: int) -> dict:
    return {
        "id": f"lidl-{i}-21021",
        "storeProductId": str(i),
        "name": f"Prodotto {i}",
        "supermarketId": "lidl",
        "cap": "21021",
        "price": 1.5,
        "channelType": "flyer_only",
        "supportsOnlineCart": False,
        "validUntil": "2027-01-06",
    }


def _make_feed(n: int = 5) -> dict:
    return {
        "schemaVersion": 2,
        "generatedAt": "2026-12-29T10:00:00Z",
        "mode": "full_catalog",
        "caps": ["21021"],
        "cap": "21021",
        "totalItems": n,
        "items": [_make_item(i) for i in range(n)],
    }


class PublishValidationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.gz = self.dir / "price_feed.json.gz"
        self.logger = RunLogger(self.dir / "log.txt", self.dir / "issues.json")
        self.cfg = {
            "output_gz_file": str(self.gz),
            "publish_branch": "feed-data-test",
            "publish_min_items": 2,
            "publish_max_drop_percent": 30.0,
            "publish_allow_shrink": False,
        }

    def tearDown(self):
        self.tmp.cleanup()

    def _write_gz(self, feed: dict):
        with gzip.open(self.gz, "wb") as fh:
            fh.write(json.dumps(feed, separators=(",", ":")).encode("utf-8"))

    def test_valid_feed_passes(self):
        feed = _make_feed(5)
        self._write_gz(feed)
        self.assertTrue(app_main.validate_feed_for_publish(feed, self.cfg, self.logger, self.dir))

    def test_duplicate_id_fails(self):
        feed = _make_feed(5)
        feed["items"][1]["id"] = feed["items"][0]["id"]
        self._write_gz(feed)
        self.assertFalse(app_main.validate_feed_for_publish(feed, self.cfg, self.logger, self.dir))

    def test_invalid_channel_and_valid_until_fail(self):
        feed = _make_feed(5)
        feed["items"][0]["channelType"] = "boh"
        feed["items"][1]["validUntil"] = "31/12/2026"
        self._write_gz(feed)
        self.assertFalse(app_main.validate_feed_for_publish(feed, self.cfg, self.logger, self.dir))

    def test_below_min_items_fails(self):
        feed = _make_feed(1)
        self._write_gz(feed)
        self.assertFalse(app_main.validate_feed_for_publish(feed, self.cfg, self.logger, self.dir))

    def test_missing_or_invalid_gzip_fails(self):
        feed = _make_feed(5)
        # file mancante
        self.assertFalse(app_main.validate_feed_for_publish(feed, self.cfg, self.logger, self.dir))
        # file non gzip
        self.gz.write_bytes(b"not a gzip")
        self.assertFalse(app_main.validate_feed_for_publish(feed, self.cfg, self.logger, self.dir))


if __name__ == "__main__":
    unittest.main()
