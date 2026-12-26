import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from poe2trade.utils import parse_utils


class StashPriceTests(unittest.TestCase):
    def parse(self, buyout_only):
        listings = [
            {"price": None},
            {},
            {"price": {"amount": 5, "currency": "chaos", "type": "~b/o"}},
        ]
        entries = [
            {"listing": listing, "item": {"name": name, "baseType": "Topaz Ring"}}
            for listing, name in zip(listings, ["Null", "Missing", "Listed"])
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "Ring_raw.json"
            path.write_text(json.dumps({"result": entries}), encoding="utf-8")
            with patch.object(parse_utils, "buyout_only", buyout_only):
                return parse_utils.parse_item_json(str(path))

    def test_unpriced_items_keep_their_positions_and_blank_prices(self):
        rows = self.parse(False)
        self.assertEqual(rows["name"].tolist(), ["Null", "Missing", "Listed"])
        self.assertTrue(rows[["price", "currency"]].iloc[:2].isna().all().all())
        self.assertEqual(rows.iloc[2]["price"], 5)
        self.assertEqual(rows.iloc[2]["currency"], "chaos")

    def test_buyout_filter_still_requires_a_buyout(self):
        self.assertEqual(self.parse(True)["name"].tolist(), ["Listed"])
