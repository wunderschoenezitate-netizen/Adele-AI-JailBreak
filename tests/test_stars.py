"""Telegram Stars payment flow with a mocked Telegram API. Run: python3 -m unittest discover tests"""
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("BOT_TOKEN", "test-token")
os.environ.setdefault("PRIVATE_CHANNEL_ID", "-100123")
for name in ("PRICE_STARS", "PRICE_STARS_30", "PRICE_STARS_90", "PRICE_STARS_365"):
    os.environ.pop(name, None)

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

    def test_every_plan_offers_stars_with_its_own_price(self):
        for plan, amount in (("30", 320), ("90", 840), ("365", 3110)):
            bot.action("plan_" + plan, 5, self.db)
            self.assertIn("stars_" + plan, self.buttons())
            labels = [b["text"] for row in self.sent[-1][2]["inline_keyboard"] for b in row]
            self.assertTrue(any(f"{amount} ⭐" in label for label in labels), labels)

    def test_stars_are_offered_even_when_no_crypto_is_online(self):
        shkeeper_api.available_coins = lambda: []
        bot.action("plan_90", 5, self.db)
        self.assertEqual(self.buttons(), ["stars_90"])

    def invoice(self, plan):
        self.calls.clear()
        bot.action("stars_" + plan, 5, self.db)
        return next(c[1] for c in self.calls if c[0] == "createInvoiceLink")

    def test_30_day_invoice_is_a_subscription(self):
        data = self.invoice("30")
        self.assertEqual((data["currency"], data["subscription_period"], data["payload"]), ("XTR", 2592000, "adeleai-monthly-v1"))
        self.assertEqual(data["prices"], [{"label": "30 days", "amount": 320}])
        self.assertEqual(data["provider_token"], "")
        self.assertEqual(self.sent[-1][2]["inline_keyboard"][0][0]["url"], "https://t.me/$abc123")

    def test_90_and_365_day_invoices_are_one_time_payments(self):
        for plan, amount, days in (("90", 840, 90), ("365", 3110, 365)):
            data = self.invoice(plan)
            self.assertNotIn("subscription_period", data)
            self.assertEqual((data["currency"], data["payload"]), ("XTR", f"adeleai-stars-{plan}-v1"))
            self.assertEqual(data["prices"], [{"label": f"{days} days", "amount": amount}])
            self.assertIn("one-time payment", self.sent[-1][1])

    def test_invoice_failure_tells_the_user(self):
        self.fail_invoice = True
        bot.action("stars_90", 5, self.db)
        self.assertIn("not available right now", self.sent[-1][1])

    def test_pre_checkout_accepts_only_the_exact_invoice(self):
        def ask(**kw):
            self.calls.clear()
            q = {"id": "1", "invoice_payload": "adeleai-monthly-v1", "currency": "XTR", "total_amount": 320}
            q.update(kw)
            bot.handle({"pre_checkout_query": q}, self.db)
            return self.calls[-1][1]["ok"]
        self.assertTrue(ask())
        self.assertTrue(ask(invoice_payload="adeleai-stars-90-v1", total_amount=840))
        self.assertTrue(ask(invoice_payload="adeleai-stars-365-v1", total_amount=3110))
        self.assertFalse(ask(invoice_payload="adeleai-stars-90-v1", total_amount=320))  # price of another plan
        self.assertFalse(ask(total_amount=1))
        self.assertFalse(ask(currency="EUR"))
        self.assertFalse(ask(invoice_payload="other"))

    def pay(self, user, expires=None, payload="adeleai-monthly-v1", amount=320, **extra):
        payment = {"invoice_payload": payload, "currency": "XTR", "total_amount": amount}
        if expires is not None:
            payment["subscription_expiration_date"] = expires
        payment.update(extra)
        bot.handle({"message": {"chat": {"type": "private"}, "from": {"id": user}, "message_id": 9, "successful_payment": payment}}, self.db)

    def expires(self, user):
        row = self.db.execute("SELECT expires FROM subscriptions WHERE user_id=?", (user,)).fetchone()
        return row[0] if row else None

    def test_payment_grants_access_and_renewal_extends_it(self):
        first = int(time.time()) + 30 * 86400
        self.pay(7, first, is_first_recurring=True)
        self.assertEqual(self.expires(7), first)
        self.assertTrue(any("single-use invitation" in s[1] for s in self.sent))
        renewal = first + 30 * 86400
        self.pay(7, renewal, is_recurring=True)
        self.assertEqual(self.expires(7), renewal)

    def test_one_time_payments_grant_their_length_and_stack(self):
        before = int(time.time())
        self.pay(8, payload="adeleai-stars-90-v1", amount=840)
        self.assertTrue(before + 90 * 86400 <= self.expires(8) <= int(time.time()) + 90 * 86400)
        first = self.expires(8)
        self.pay(8, payload="adeleai-stars-365-v1", amount=3110)
        self.assertEqual(self.expires(8), first + 365 * 86400)

    def test_stars_payments_keep_their_charge_id(self):
        self.pay(7, int(time.time()) + 30 * 86400, telegram_payment_charge_id="CHG-1", is_first_recurring=True)
        self.pay(8, payload="adeleai-stars-90-v1", amount=840, telegram_payment_charge_id="CHG-2")
        self.with_trial(50)
        self.pay(9, payload="adeleai-stars-trial-v1", amount=50, telegram_payment_charge_id="CHG-3")
        rows = self.db.execute("SELECT charge_id, user_id, payload, amount FROM stars_payments ORDER BY charge_id").fetchall()
        self.assertEqual(rows, [("CHG-1", 7, "adeleai-monthly-v1", 320), ("CHG-2", 8, "adeleai-stars-90-v1", 840),
                                ("CHG-3", 9, "adeleai-stars-trial-v1", 50)])

    def test_wrong_amount_for_a_plan_grants_nothing(self):
        self.pay(9, payload="adeleai-stars-365-v1", amount=840)
        self.assertIsNone(self.expires(9))

    def test_foreign_payment_grants_nothing(self):
        self.pay(7, int(time.time()) + 86400, payload="other")
        self.assertIsNone(self.expires(7))

    def test_stars_purchase_earns_no_cash_commission(self):
        self.db.execute("INSERT INTO users (user_id, referrer_id) VALUES (7, 1)")
        self.db.commit()
        self.pay(7, int(time.time()) + 30 * 86400)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM commissions").fetchone()[0], 0)

    def test_admin_stats_command_and_zero_point(self):
        self.db.execute("INSERT OR REPLACE INTO settings VALUES ('admin_id', '999')")
        self.db.commit()
        def say(text, user=999):
            bot.handle({"message": {"chat": {"type": "private"}, "from": {"id": user}, "message_id": 1, "text": text}}, self.db)
            return self.sent[-1][1]
        self.assertIn("No orders yet", say("/stats"))
        self.assertIn("Zero point set", say("/stats reset"))
        self.assertIn("Since ", say("/stats"))
        self.assertNotIn("Zero point", say("/stats", user=5))  # not an admin: the command is not available

    def test_admin_lookup_commands(self):
        self.db.execute("INSERT OR REPLACE INTO settings VALUES ('admin_id', '999')")
        self.pay(7, int(time.time()) + 30 * 86400, telegram_payment_charge_id="CHG-LOOK-1")
        def say(text, user=999):
            bot.handle({"message": {"chat": {"type": "private"}, "from": {"id": user}, "message_id": 1, "text": text}}, self.db)
            return self.sent[-1][1]
        self.assertIn("CHG-LOOK-1", say("/orders"))
        self.assertIn("CHG-LOOK-1", say("/find CHG-LOOK"))
        self.assertIn("Usage", say("/find"))
        self.assertIn("No Shkeeper order", say("/check nope"))
        self.assertNotIn("CHG-LOOK-1", say("/orders", user=5))  # not an admin

    def with_trial(self, price=50):
        import payment_config
        self._trial = payment_config.STARS_TRIAL_PRICE
        payment_config.STARS_TRIAL_PRICE = price
        self.addCleanup(lambda: setattr(payment_config, "STARS_TRIAL_PRICE", self._trial))

    def test_trial_button_invoice_and_one_time_use(self):
        self.with_trial(50)
        bot.action("buy", 5, self.db)
        self.assertIn("trial", self.buttons())
        self.calls.clear()
        bot.action("trial", 5, self.db)
        data = next(c[1] for c in self.calls if c[0] == "createInvoiceLink")
        self.assertEqual((data["payload"], data["currency"], data["prices"]), ("adeleai-stars-trial-v1", "XTR", [{"label": "3 days", "amount": 50}]))
        self.assertNotIn("subscription_period", data)
        def ask(user=5, **kw):
            self.calls.clear()
            q = {"id": "1", "from": {"id": user}, "invoice_payload": "adeleai-stars-trial-v1", "currency": "XTR", "total_amount": 50}
            q.update(kw)
            bot.handle({"pre_checkout_query": q}, self.db)
            return self.calls[-1][1]["ok"]
        self.assertTrue(ask())
        self.assertFalse(ask(total_amount=49))
        before = int(time.time())
        self.pay(5, payload="adeleai-stars-trial-v1", amount=50)
        self.assertTrue(before + 3 * 86400 <= self.expires(5) <= int(time.time()) + 3 * 86400)
        self.assertFalse(ask())                 # the same user cannot buy it twice
        self.assertTrue(ask(user=6))
        bot.action("buy", 5, self.db)
        self.assertNotIn("trial", self.buttons())

    def test_plan_menu_names_only_the_coins_that_are_online(self):
        shkeeper_api.available_coins = lambda: ["BTC", "ETH"]
        bot.action("buy", 5, self.db)
        text = self.sent[-1][1]
        self.assertIn("Pay with Telegram Stars or with Bitcoin (BTC), Ethereum (ETH).", text)
        self.assertNotIn("Litecoin", text)
        shkeeper_api.available_coins = lambda: []
        bot.action("buy", 5, self.db)
        self.assertIn("Pay with Telegram Stars.", self.sent[-1][1])

    def test_trial_is_hidden_when_no_price_is_set(self):
        self.with_trial(0)
        bot.action("buy", 5, self.db)
        self.assertNotIn("trial", self.buttons())
        bot.action("trial", 5, self.db)
        self.assertIn("not available", self.sent[-1][1])

    def test_start_deep_links_from_the_website_open_the_stars_invoice(self):
        self.with_trial(50)
        def start(param, user=12):
            self.calls.clear()
            bot.handle({"message": {"chat": {"type": "private"}, "from": {"id": user}, "message_id": 1, "text": "/start " + param}}, self.db)
        start("stars_90")
        self.assertEqual(next(c[1] for c in self.calls if c[0] == "createInvoiceLink")["prices"][0]["amount"], 840)
        start("trial")
        self.assertEqual(next(c[1] for c in self.calls if c[0] == "createInvoiceLink")["payload"], "adeleai-stars-trial-v1")
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM users WHERE user_id=12").fetchone())

    def test_admin_proof_commands(self):
        self.db.execute("INSERT OR REPLACE INTO settings VALUES ('admin_id', '999')")
        self.db.commit()
        def say(text, user=999):
            bot.handle({"message": {"chat": {"type": "private"}, "from": {"id": user}, "message_id": 1, "text": text}}, self.db)
            return self.sent[-1][1]
        self.assertIn("Usage", say("/working Claude"))
        self.assertIn("Saved", say("/working Claude Sonnet | working | works with the long prompt"))
        self.assertIn("Claude Sonnet: working (works with the long prompt)", say("/working"))
        self.assertIn("Status must be", say("/working Claude Sonnet | fine"))
        self.assertEqual(say("/working remove Claude Sonnet"), "Removed.")
        self.assertIn("Saved as sample 1", say("/sample add First | hello world"))
        self.assertIn("1: First", say("/sample"))
        self.assertEqual(say("/sample remove 1"), "Removed.")
        n = len(self.sent)
        say("/working Nope | working", user=5)       # not an admin: nothing is stored
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM working_status").fetchone()[0], 0)

    def test_a_failing_background_task_does_not_stop_the_notifications(self):
        o = access.create_order(self.db, "telegram", "30", "BTC", tg_user=42,
                                invoice=lambda c, i, e: ("bc1qaddress0000000000000000000000000", "0.0001"))
        access.apply_callback(self.db, {"external_id": o["order_id"], "status": "PAID", "paid": True, "fiat": "EUR", "balance_fiat": "5"})
        def boom(db):
            raise RuntimeError("Crypto Pay is down")
        saved = bot.expire_members, bot.check_crypto_payments
        bot.expire_members = bot.check_crypto_payments = boom
        try:
            bot.run_background_tasks(self.db)
        finally:
            bot.expire_members, bot.check_crypto_payments = saved
        self.assertTrue(any(s[0] == 42 and "confirmed" in s[1] for s in self.sent))
        self.assertTrue(any("single-use invitation" in s[1] for s in self.sent if s[0] == 42))
        self.assertEqual(self.db.execute("SELECT notified FROM orders WHERE order_id=?", (o["order_id"],)).fetchone()[0], 1)

    def test_admin_commission_commands(self):
        self.db.execute("INSERT OR REPLACE INTO settings VALUES ('admin_id', '999')")
        self.db.execute("INSERT INTO commissions (referrer_id, buyer_id, source, cents, created, available_at) VALUES (1, 7, 's', 390, 1, 2)")
        self.db.commit()
        def say(text):
            bot.handle({"message": {"chat": {"type": "private"}, "from": {"id": 999}, "message_id": 1, "text": text}}, self.db)
            return self.sent[-1][1]
        self.assertIn("1: €3.90", say("/commissions"))
        self.assertIn("Usage", say("/payout"))
        self.assertIn("Marked €3.90 as paid for 1", say("/payout 1"))
        self.assertIn("No commissions are payable", say("/commissions"))
        self.assertIn("Nothing is payable", say("/payout 1"))

    def test_stars_purchase_counts_as_a_subscribed_member(self):
        self.db.execute("INSERT INTO users (user_id, referrer_id) VALUES (7, 1)")
        self.db.commit()
        self.pay(7, int(time.time()) + 30 * 86400)
        self.assertEqual(access.referral_stats(self.db, 1), (1, 1))


if __name__ == "__main__":
    unittest.main()
