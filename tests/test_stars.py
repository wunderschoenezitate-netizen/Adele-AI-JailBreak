"""Telegram Stars payment flow with a mocked Telegram API. Run: python3 -m unittest discover tests"""
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("BOT_TOKEN", "test-token")
os.environ.setdefault("PRIVATE_CHANNEL_ID", "-100123")
os.environ["PRICE_STARS"] = "500"

import access  # noqa: E402
import bot  # noqa: E402
import shkeeper_api  # noqa: E402


class StarsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = access.connect(os.path.join(self.tmp.name, "s.sqlite3"))
        for ddl in ("settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)", "support_pending (user_id INTEGER PRIMARY KEY)",
                    "admin_post_mode (user_id INTEGER PRIMARY KEY)", "support_messages (message_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL)"):
            self.db.execute("CREATE TABLE IF NOT EXISTS " + ddl)
        access.init_db(self.db)
        self.sent, self.calls = [], []
        self._send, self._api = bot.send, bot.api
        self._coins, self._crypto = shkeeper_api.available_coins, bot.CRYPTO_TOKEN
        bot.send = lambda chat, text, markup=None: self.sent.append((chat, text, markup))
        bot.api = self.fake_api
        shkeeper_api.available_coins = lambda: ["BTC"]
        bot.CRYPTO_TOKEN = ""
        self.fail_invoice = False

    def tearDown(self):
        bot.send, bot.api = self._send, self._api
        shkeeper_api.available_coins, bot.CRYPTO_TOKEN = self._coins, self._crypto
        self.db.close()
        self.tmp.cleanup()

    def fake_api(self, method, **data):
        self.calls.append((method, data))
        if method == "createInvoiceLink":
            if self.fail_invoice:
                raise RuntimeError("createInvoiceLink: {'ok': False}")
            return "https://t.me/$abc123"
        if method == "createChatInviteLink":
            return {"invite_link": "https://t.me/+invite"}
        return {}

    def buttons(self):
        return [b["callback_data"] for row in self.sent[-1][2]["inline_keyboard"] for b in row if "callback_data" in b]

    def test_only_the_30_day_plan_offers_stars(self):
        bot.action("plan_30", 5, self.db)
        self.assertIn("stars_30", self.buttons())
        bot.action("plan_90", 5, self.db)
        self.assertNotIn("stars_30", self.buttons())
        self.assertFalse([b for b in self.buttons() if b.startswith("stars_")])

    def test_stars_are_offered_even_when_no_crypto_is_online(self):
        shkeeper_api.available_coins = lambda: []
        bot.action("plan_30", 5, self.db)
        self.assertEqual(self.buttons(), ["stars_30"])
        bot.action("plan_90", 5, self.db)
        self.assertIn("being set up", self.sent[-1][1])

    def test_invoice_is_a_30_day_stars_subscription(self):
        bot.action("stars_30", 5, self.db)
        method, data = next(c for c in self.calls if c[0] == "createInvoiceLink")
        self.assertEqual((data["currency"], data["subscription_period"], data["payload"]), ("XTR", 2592000, "adeleai-monthly-v1"))
        self.assertEqual(data["prices"], [{"label": "30 days", "amount": 500}])
        self.assertEqual(data["provider_token"], "")
        self.assertEqual(self.sent[-1][2]["inline_keyboard"][0][0]["url"], "https://t.me/$abc123")

    def test_invoice_failure_tells_the_user(self):
        self.fail_invoice = True
        bot.action("stars_30", 5, self.db)
        self.assertIn("not available right now", self.sent[-1][1])

    def test_pre_checkout_accepts_only_the_exact_invoice(self):
        def ask(**kw):
            self.calls.clear()
            q = {"id": "1", "invoice_payload": "adeleai-monthly-v1", "currency": "XTR", "total_amount": 500}
            q.update(kw)
            bot.handle({"pre_checkout_query": q}, self.db)
            return self.calls[-1][1]["ok"]
        self.assertTrue(ask())
        self.assertFalse(ask(total_amount=1))
        self.assertFalse(ask(currency="EUR"))
        self.assertFalse(ask(invoice_payload="other"))

    def pay(self, user, expires, **extra):
        payment = {"invoice_payload": "adeleai-monthly-v1", "currency": "XTR", "total_amount": 500,
                   "subscription_expiration_date": expires}
        payment.update(extra)
        bot.handle({"message": {"chat": {"type": "private"}, "from": {"id": user}, "message_id": 9, "successful_payment": payment}}, self.db)

    def test_payment_grants_access_and_renewal_extends_it(self):
        first = int(time.time()) + 30 * 86400
        self.pay(7, first, is_first_recurring=True)
        self.assertEqual(self.db.execute("SELECT expires FROM subscriptions WHERE user_id=7").fetchone()[0], first)
        self.assertTrue(any("single-use invitation" in s[1] for s in self.sent))
        renewal = first + 30 * 86400
        self.pay(7, renewal, is_recurring=True)
        self.assertEqual(self.db.execute("SELECT expires FROM subscriptions WHERE user_id=7").fetchone()[0], renewal)

    def test_foreign_payment_grants_nothing(self):
        self.pay(7, int(time.time()) + 86400, invoice_payload="other")
        self.assertIsNone(self.db.execute("SELECT expires FROM subscriptions WHERE user_id=7").fetchone())

    def test_stars_purchase_counts_for_the_referrer_reward(self):
        self.db.execute("INSERT INTO users (user_id, referrer_id) VALUES (7, 1)")
        self.db.commit()
        self.pay(7, int(time.time()) + 30 * 86400)
        self.assertEqual(access.referral_stats(self.db, 1), (1, 1))


if __name__ == "__main__":
    unittest.main()
