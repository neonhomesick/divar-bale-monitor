import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone

import analyze


class TestAnalyze(unittest.TestCase):
    def test_norm(self):
        # Persian digits to ASCII, ZWNJ to space, unify yeh/kaf
        self.assertEqual(analyze.norm("پراید ۱۱۱ مدل ۹۵"), "پراید 111 مدل 95")
        self.assertEqual(analyze.norm("يک خودرو\u200cی خوب"), "یک خودرو ی خوب")

    def test_guess_year(self):
        # Extract 2-digit / 4-digit years within range
        self.assertEqual(analyze.guess_year("پراید مدل 95 سفید"), 1395)
        self.assertEqual(analyze.guess_year("پراید ۹۲ دوگانه"), 1392)
        self.assertEqual(analyze.guess_year("پراید 1390 بی رنگ"), 1390)
        # Ambiguous candidate years or out-of-range should return None
        self.assertIsNone(analyze.guess_year("پراید 90 و 95 دوگانه"))
        self.assertIsNone(analyze.guess_year("پراید مدل 1370"))  # below YEAR_MIN (1380)

    def test_variant(self):
        # Pride trim extraction
        self.assertEqual(analyze.variant("پراید 111 SE سفید", "Pride"), "111")
        self.assertEqual(analyze.variant("پراید 131 sx بی رنگ", "Pride"), "131")
        # Ensure mileage is not mistaken for trim
        self.assertIsNone(analyze.variant("پراید مدل ۹۵ کارکرد 111 هزار کیلومتر", "Pride"))
        # Tiba variant extraction
        self.assertEqual(analyze.variant("تیبا 2 هاچبک سفید", "Tiba"), "2")
        self.assertEqual(analyze.variant("تیبا ۱ صندوقدار sx", "Tiba"), "1")

    def test_title_flags(self):
        # Warning flags in ad titles
        flags = analyze.title_flags("پراید تصادفی شاسی ضربه خورده")
        keys = [f["k"] for f in flags]
        self.assertIn("repair", keys)

        flags = analyze.title_flags("پراید دوگانه دستی cng")
        keys = [f["k"] for f in flags]
        self.assertIn("cng", keys)

    def test_verdict(self):
        # Value verdict based on z-score
        self.assertEqual(analyze.verdict(-1.2), "great")
        self.assertEqual(analyze.verdict(-0.6), "good")
        self.assertEqual(analyze.verdict(0.0), "fair")
        self.assertEqual(analyze.verdict(0.8), "pricey")
        self.assertEqual(analyze.verdict(1.5), "over")

    def test_huber_fit_and_empty_data(self):
        # Empty cohort
        m = analyze.fit_brand([], 1405)
        self.assertFalse(m["ok"])

        # Insufficient data (< MIN_FIT which is 15)
        few_samples = [{"brand": "Pride", "year_jalali": 1395, "mileage": 100_000, "price": 500_000_000} for _ in range(5)]
        m = analyze.fit_brand(few_samples, 1405)
        self.assertFalse(m["ok"])

        # Sufficient synthetic data with varying age and mileage
        good_samples = [
            {"brand": "Pride", "year_jalali": 1390 + (i % 6), "mileage": 10_000 * i, "price": 400_000_000 + 15_000_000 * (i % 6) - 500_000 * i}
            for i in range(25)
        ]
        m = analyze.fit_brand(good_samples, 1405)
        self.assertTrue(m["ok"])
        self.assertIn("sigma", m)
        self.assertGreater(m["sigma"], 0)

    def test_analyze_db(self):
        # Create in-memory database with test ads
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("""
            CREATE TABLE ads (
                token TEXT PRIMARY KEY, brand TEXT, title TEXT, price INTEGER,
                mileage INTEGER, year_jalali INTEGER, city TEXT, district TEXT,
                seller_type TEXT, image_count INTEGER, created_at TEXT,
                first_seen TEXT, last_seen TEXT, track_status TEXT, is_deleted INTEGER,
                list_seen INTEGER
            )
        """)
        # Insert watch_list ads with varied year and mileage
        for i in range(25):
            conn.execute("""
                INSERT INTO ads (token, brand, title, price, mileage, year_jalali, city, track_status, is_deleted, list_seen, created_at, first_seen, last_seen)
                VALUES (?, 'Pride', 'پراید 111 مدل 95', ?, ?, ?, 'مشهد', 'watch_list', 0, 1, '2026-11-20T10:00:00Z', '2026-11-20T10:00:00Z', '2026-11-20T10:00:00Z')
            """, (f"tok_{i}", 400_000_000 + 15_000_000 * (i % 6) - 500_000 * i, 10_000 * i, 1390 + (i % 6)))

        rep = analyze.analyze(conn, new_hours=48)
        self.assertIn("models", rep)
        self.assertIn("ranked", rep)
        self.assertIn("Pride", rep["models"])
        self.assertTrue(rep["models"]["Pride"]["ok"])
        self.assertGreater(len(rep["ranked"]), 0)


if __name__ == "__main__":
    unittest.main()
