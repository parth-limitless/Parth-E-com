import sqlite3
import unittest
from unittest.mock import patch

import sku_cleaner


class TestSkuCleaner(unittest.TestCase):
    def test_rules_single_and_pack(self):
        self.assertEqual(sku_cleaner.clean_by_rules("garlic pickle200gm(p1)"), "Garlic Pickle - 200g")
        self.assertEqual(sku_cleaner.clean_by_rules("Garlic Pickle 200gm (Pack of 3)"), "Garlic Pickle - 200g (Pack of 3)")
        self.assertEqual(sku_cleaner.clean_by_rules("SN-SCHEZWAN-250"), "Schezwan Sauce - 250g")
        self.assertEqual(sku_cleaner.clean_by_rules("red_chilli_oil2x_450gm"), "2x Spicychilli Oil - 450g")
        self.assertEqual(
            sku_cleaner.clean_by_rules(
                "Sweet Lemon Pickle 200gm (Pack of 3)",
                "Spice Nest Sweet Lemon Pickle| Tangy Sweet Lime Achar| Made with Fresh Lime Sugar & Spices Lemon Pickle (3 x 200 g)",
            ),
            "Lemon Pickle - 200g (Pack of 3)",
        )
        self.assertEqual(
            sku_cleaner.clean_by_rules(
                "Sweet Mango Pickle 1Kg (Pack of 1)",
                "Spice Nest Sweet Mango Pickle | Authentic Indian Achar | Handmade with Fresh Mangoes Mango Pickle (1 kg)",
            ),
            "Mango Pickle - 1 Kg",
        )
        self.assertEqual(sku_cleaner.clean_by_rules("370gm strawberry jam by spice nest"), "Strawberry Jam - 370g")
        self.assertEqual(sku_cleaner.clean_by_rules("Garlic pickle combo 700g (500g+200g)"), "Garlic Pickle Combo - 700g")
        self.assertEqual(sku_cleaner.clean_by_rules("Red, green, soya combo 220g"), "Red Green Soya Sauce - 220g")

    def test_process_cache_and_mocked_qwen(self):
        conn = sqlite3.connect(":memory:")
        rows = [
            ("SN-SCHEZWAN-250", ""),  # rule hit
            ("ouzXnoAN", "Mystery Combo 500g"),  # unknown -> Qwen OK
            ("bad_sku_1", "Garlic Pickle 500gm With Mix pickle 200gm Combo"),  # unknown -> Qwen WRONG -> auto-fixed
            ("rand_99", "Unknown Box"),  # unknown -> Qwen UNSURE -> needs review
        ]

        with patch.object(
            sku_cleaner,
            "clean_with_qwen",
            return_value=[
                "Garlic Pickle - 500g",
                "Garlic Pickle - 500g",
                "UNKNOWN: rand_99",
            ],
        ) as mock_clean, patch.object(
            sku_cleaner,
            "qa_check_with_qwen",
            return_value=[
                {"id": 1, "status": "OK", "correct_sku": "Garlic Pickle - 500g", "reason": ""},
                {
                    "id": 2,
                    "status": "WRONG",
                    "correct_sku": "Mix Pickle - 200g + Garlic Pickle - 500g",
                    "reason": "Missing Mix Pickle",
                },
                {"id": 3, "status": "UNSURE", "correct_sku": "UNKNOWN: rand_99", "reason": "No product"},
            ],
        ) as mock_qa:
            summary1 = sku_cleaner.process_listings_skus(conn, rows)
            self.assertEqual(summary1["total"], 4)
            self.assertEqual(summary1["already_known"], 0)
            self.assertEqual(summary1["newly_cleaned"], 3)
            self.assertEqual(summary1["auto_fixed"], 1)
            self.assertEqual(summary1["needs_review"], 1)
            mock_clean.assert_called_once()
            mock_qa.assert_called_once()

            # Second run: all 4 should be cache hits, zero LLM calls
            mock_clean.reset_mock()
            mock_qa.reset_mock()
            summary2 = sku_cleaner.process_listings_skus(conn, rows)
            self.assertEqual(summary2["already_known"], 4)
            self.assertEqual(summary2["newly_cleaned"], 0)
            mock_clean.assert_not_called()
            mock_qa.assert_not_called()

        # Verify DB statuses
        statuses = dict(conn.execute("SELECT raw_sku, status FROM sku_map").fetchall())
        self.assertEqual(statuses["SN-SCHEZWAN-250"], "OK")
        self.assertEqual(statuses["ouzXnoAN"], "OK")
        self.assertEqual(statuses["bad_sku_1"], "AUTO_FIXED")
        self.assertEqual(statuses["rand_99"], "NEEDS_REVIEW")


if __name__ == "__main__":
    unittest.main()
