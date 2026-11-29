import json
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

import app
import dashboard


def make_widget(tok, price, km="۱۲۰,۰۰۰", title="پراید 111 مدل 95 SE بدون رنگ"):
    """Generate sample list-card payload matching Divar's structure."""
    return {
        "widget_type": "POST_ROW",
        "data": {
            "@type": "type.googleapis.com/widgets.PostRowData",
            "title": title,
            "token": tok,
            "action": {
                "type": "VIEW_POST",
                "payload": {
                    "token": tok,
                    "web_info": {
                        "title": title,
                        "district_persian": "سجاد شهر",
                        "city_persian": "مشهد",
                    },
                },
            },
            "image_url": "https://x/y.webp",
            "bottom_description_text": "دقایقی پیش در سجاد شهر",
            "middle_description_text": f"{price:,} تومان",
            "image_count": 7,
            "top_description_text": f"{km} کیلومتر",
            "tracker_session_id": f"abc_{tok}_N",
            "layout_type": "GRID_ITEM",
        },
        "action_log": {
            "server_side_info": {
                "info": {
                    "post_token": tok,
                    "sort_date": "2026-10-09T20:05:08.153341Z",
                }
            }
        },
    }


DETAIL_JSON = {
    "sections": [
        {
            "section_name": "DESCRIPTION",
            "widgets": [
                {
                    "widget_type": "DESCRIPTION_ROW",
                    "data": {"text": "  دوگانه سوز\nسه چهار تیکه رنگ دارد  "},
                }
            ],
        },
        {
            "section_name": "LIST_DATA",
            "widgets": [
                {"widget_type": "UNEXPANDABLE_ROW", "data": {"title": "برند و مدل", "value": "پراید 132 SX"}},
                {"widget_type": "UNEXPANDABLE_ROW", "data": {"title": "گیربکس", "value": "دنده‌ای"}},
                {"widget_type": "UNEXPANDABLE_ROW", "data": {"title": "نوع سوخت", "value": "دوگانه‌سوز شرکتی"}},
                {"widget_type": "UNEXPANDABLE_ROW", "data": {"title": "مهلت بیمهٔ شخص ثالث", "value": "۸ ماه"}},
                {"widget_type": "UNEXPANDABLE_ROW", "data": {"title": "قیمت پایه", "value": "‏۵۷۵,۰۰۰,۰۰۰ تومان"}},
                {"widget_type": "UNEXPANDABLE_ROW", "data": {"title": "مایل به معاوضه", "value": "هستم"}},
                {"widget_type": "UNEXPANDABLE_ROW", "data": {"title": "نوع رنگ", "value": "سفید"}},
                {"widget_type": "UNEXPANDABLE_ROW", "data": {"title": "وضعیت لاستیک", "value": "نو"}},
                {"widget_type": "SCORE_ROW", "data": {"title": "موتور", "descriptive_score": "سالم"}},
                {"widget_type": "SCORE_ROW", "data": {"title": "وضعیت شاسی‌ها", "descriptive_score": "سالم و پلمپ"}},
                {"widget_type": "SCORE_ROW", "data": {"title": "بدنه", "descriptive_score": "بی‌خط و خش"}},
                {"widget_type": "SCORE_ROW", "data": {"title": "گیربکس", "descriptive_score": "سالم و پلمپ"}},
            ],
        },
        {
            "section_name": "MAP",
            "widgets": [
                {
                    "widget_type": "MAP_ROW",
                    "data": {
                        "location": {
                            "type": "EXACT",
                            "exact_data": {"point": {"latitude": 36.3, "longitude": 59.5}},
                        }
                    },
                }
            ],
        },
    ]
}


class TestApp(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "test.db")
        self.orig_db_path = app.DB_PATH
        self.orig_token = app.TOKEN
        self.orig_chat = app.CHAT
        self.orig_bale = app.bale
        self.orig_detail_req = app.detail_request
        self.orig_detail_delay = app.DETAIL_DELAY
        self.orig_heartbeat = app.HEARTBEAT

        app.DB_PATH = self.db_path
        app.TOKEN = "dummy_token"
        app.CHAT = "1"
        app.DETAIL_DELAY = 0
        app.HEARTBEAT = os.path.join(self.temp_dir, "heartbeat")

        self.sent_messages = []
        app.bale = lambda m, **kw: self.sent_messages.append((m, kw)) or {"message_id": 1}

        app.init_db()
        self.db = app.connect()

    def tearDown(self):
        self.db.close()
        app.DB_PATH = self.orig_db_path
        app.TOKEN = self.orig_token
        app.CHAT = self.orig_chat
        app.bale = self.orig_bale
        app.detail_request = self.orig_detail_req
        app.DETAIL_DELAY = self.orig_detail_delay
        app.HEARTBEAT = self.orig_heartbeat
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def P(self, *ws):
        return {w["data"]["token"]: app.parse(w, "Pride") for w in ws}

    def unsent_count(self):
        return self.db.execute("SELECT count(*) FROM ads WHERE is_alert_sent=0").fetchone()[0]

    def test_parse_card(self):
        w = make_widget("A1", 600_000_000)
        p = app.parse(w, "Pride")
        self.assertEqual(p["price"], 600_000_000)
        self.assertEqual(p["mileage"], 120_000)
        self.assertEqual(p["year_jalali"], 1395)
        self.assertEqual(p["city"], "مشهد")
        self.assertEqual(p["district"], "سجاد شهر")
        self.assertEqual(p["image_count"], 7)

    def test_lifecycle_and_alerts(self):
        # Empty DB baseline: first cycle records ads silently without spamming alerts
        app.apply(self.db, self.P(make_widget("A1", 600_000_000)), True)
        self.assertEqual(self.unsent_count(), 0)

        # New ad appears in second cycle -> alert queued
        app.apply(self.db, self.P(make_widget("A1", 600_000_000), make_widget("B2", 700_000_000)), True)
        self.assertEqual(self.unsent_count(), 1)

        app.send_alerts(self.db)
        self.assertEqual(len(self.sent_messages), 1)
        self.assertIn("آگهی جدید", self.sent_messages[0][1]["text"])
        self.assertIn("🔗 https://divar.ir/v/B2", self.sent_messages[0][1]["text"])
        self.assertEqual(self.unsent_count(), 0)

        # Price update on tracked ad
        app.apply(self.db, self.P(make_widget("A1", 550_000_000), make_widget("B2", 700_000_000, km="۹۰,۰۰۰")), True)
        self.assertEqual(self.unsent_count(), 1)
        app.send_alerts(self.db)
        self.assertIn("تغییرات", self.sent_messages[-1][1]["text"])

        # Change track_status to watch_list and observe mileage tracking
        self.db.execute("UPDATE ads SET track_status='watch_list' WHERE token='B2'")
        app.apply(self.db, self.P(make_widget("A1", 550_000_000), make_widget("B2", 700_000_000, km="۸۰,۰۰۰")), True)
        self.assertEqual(self.unsent_count(), 1)
        pending = self.db.execute("SELECT pending_change FROM ads WHERE token='B2'").fetchone()[0]
        self.assertIn("mileage", pending)

    def test_deletion_and_revival(self):
        app.apply(self.db, self.P(make_widget("A1", 600_000_000)), True)
        self.db.execute("UPDATE ads SET track_status='black_list' WHERE token='A1'")

        # Incomplete cycle doesn't increment misses
        app.apply(self.db, {}, False)
        self.assertEqual(self.db.execute("SELECT misses FROM ads WHERE token='A1'").fetchone()[0], 0)

        # 5 consecutive misses mark ad deleted
        for _ in range(app.MISS_LIMIT):
            app.apply(self.db, {}, True)
        r = self.db.execute("SELECT is_deleted, is_alert_sent FROM ads WHERE token='A1'").fetchone()
        self.assertEqual(tuple(r), (1, 1))

        # Ad reappears -> revived
        app.apply(self.db, self.P(make_widget("A1", 600_000_000)), True)
        self.assertEqual(self.db.execute("SELECT is_deleted FROM ads WHERE token='A1'").fetchone()[0], 0)

    def test_bale_token_validation(self):
        app.bale = self.orig_bale
        app.TOKEN = ""
        with self.assertRaises(ValueError):
            app.bale("sendMessage", chat_id=1, text="test")

    def test_bale_error_sanitization(self):
        app.bale = self.orig_bale
        app.TOKEN = "secret123456"

        class DummyResponse:
            status_code = 400
            def json(self):
                return {"ok": False, "description": f"Failed with bot{app.TOKEN} and secret123456"}

        orig_client = app._bale
        try:
            class DummyClient:
                def post(self, url, **kw):
                    return DummyResponse()
            app._bale = DummyClient()
            with self.assertRaises(RuntimeError) as ctx:
                app.bale("sendMessage", chat_id=1, text="hi")
            self.assertNotIn("secret123456", str(ctx.exception))
            self.assertIn("***", str(ctx.exception))
        finally:
            app._bale = orig_client

    def test_callback_truncation_utf8(self):
        long_persian = "بزرگراه شهید قاسم سلیمانی و میدان جانبازان و شهید کلاهدوز"
        kb = app.list_keyboard(["B2"], 1, 5, "cheap", 1, long_persian)
        for row in kb["inline_keyboard"]:
            for btn in row:
                cb_data = btn.get("callback_data", "")
                self.assertLessEqual(len(cb_data.encode("utf-8")), 64)
                # Ensure decodable without UnicodeDecodeError
                cb_data.encode("utf-8").decode("utf-8")

    def test_dashboard_routes(self):
        app.apply(self.db, self.P(make_widget("B2", 700_000_000)), True)
        client = dashboard.make_app(app.connect, app.STATUSES).test_client()

        res = client.get("/")
        self.assertEqual(res.status_code, 200)
        self.assertIn("Divar", res.get_data(as_text=True))

        # Status update
        res = client.post("/status/B2", json={"status": "watch_list"})
        self.assertEqual(res.status_code, 204)
        self.assertEqual(self.db.execute("SELECT track_status FROM ads WHERE token='B2'").fetchone()[0], "watch_list")

        # Invalid status
        res = client.post("/status/B2", json={"status": "invalid_status"})
        self.assertEqual(res.status_code, 400)

        # Note update
        res = client.post("/note/B2", json={"note": "Great condition"})
        self.assertEqual(res.status_code, 204)
        self.assertEqual(self.db.execute("SELECT note FROM ads WHERE token='B2'").fetchone()[0], "Great condition")

    def test_detail_parsing(self):
        d = app.detail_parse(DETAIL_JSON)
        self.assertEqual(d["description"], "دوگانه سوز\nسه چهار تیکه رنگ دارد")
        self.assertEqual(d["gearbox"], "دنده‌ای")
        self.assertEqual(d["fuel_type"], "دوگانه‌سوز شرکتی")
        self.assertEqual(d["insurance"], "۸ ماه")
        self.assertEqual(d["base_price"], 575_000_000)
        self.assertEqual(d["engine_status"], "سالم")
        self.assertEqual(d["chassis_status"], "سالم و پلمپ")
        self.assertEqual(d["color"], "سفید")
        self.assertIn("وضعیت لاستیک", d["extra_specs"])


if __name__ == "__main__":
    unittest.main()
