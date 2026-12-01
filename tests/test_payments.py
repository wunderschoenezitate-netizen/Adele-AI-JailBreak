"""Pure-logic tests for orders, callbacks and the website callback endpoint. Run: python3 -m unittest discover tests"""
import hashlib
import hmac
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import access  # noqa: E402
import payment_config as cfg  # noqa: E402
import shkeeper_api  # noqa: E402

# Generated with shkeeper/services/webhook_hmac.py (commit e6a4128) for secret "test-api-key", ts 1767225600.
VECTOR_BODY = b'{"balance_fiat":"13","external_id":"AD-0123456789ABCDEF","fiat":"EUR","paid":true,"status":"PAID"}'
VECTOR_TS = "1767225600"
VECTOR_SIG = "a22ed78d0cfe4b0144e34c96ce6aa67dc2146fe9a10aee5f703d2669401b4aac"


def fake_invoice(crypto, order_id, eur):
    return "bc1qexampleaddressexampleaddress000000", "0.00012345"


def failing_invoice(crypto, order_id, eur):
    raise shkeeper_api.ShkeeperError("BTC payment gateway is unavailable")


def paid(order_id, balance="13", status="PAID", fiat="EUR", is_paid=True):
    return {"external_id": order_id, "status": status, "paid": is_paid, "fiat": fiat, "balance_fiat": balance,
            "crypto": "BTC", "transactions": []}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = access.connect(os.path.join(self.tmp.name, "t.sqlite3"))
        access.init_db(self.db)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def order(self, channel="web", plan="90", **kw):
        return access.create_order(self.db, channel, plan, "BTC", invoice=fake_invoice, **kw)


class SignatureTests(unittest.TestCase):
    def test_vector_from_shkeeper_code(self):
        self.assertTrue(shkeeper_api.verify_signature("test-api-key", VECTOR_BODY, VECTOR_TS, VECTOR_SIG,
                                                      now=int(VECTOR_TS) + 10))

    def test_any_of_several_wallet_keys(self):
        now = int(VECTOR_TS)
        self.assertTrue(shkeeper_api.verify_any(["other-wallet-key", "test-api-key"], VECTOR_BODY, VECTOR_TS, VECTOR_SIG, now=now))
        self.assertFalse(shkeeper_api.verify_any(["a", "b"], VECTOR_BODY, VECTOR_TS, VECTOR_SIG, now=now))
        self.assertFalse(shkeeper_api.verify_any([], VECTOR_BODY, VECTOR_TS, VECTOR_SIG, now=now))

    def test_rejects_tampered_body_wrong_key_old_and_malformed(self):
        now = int(VECTOR_TS)
        self.assertFalse(shkeeper_api.verify_signature("test-api-key", VECTOR_BODY + b" ", VECTOR_TS, VECTOR_SIG, now=now))
        self.assertFalse(shkeeper_api.verify_signature("other", VECTOR_BODY, VECTOR_TS, VECTOR_SIG, now=now))
        self.assertFalse(shkeeper_api.verify_signature("test-api-key", VECTOR_BODY, VECTOR_TS, VECTOR_SIG, now=now + 301))
        self.assertFalse(shkeeper_api.verify_signature("test-api-key", VECTOR_BODY, "abc", VECTOR_SIG, now=now))
        self.assertFalse(shkeeper_api.verify_signature("test-api-key", VECTOR_BODY, VECTOR_TS, VECTOR_SIG[:-1], now=now))
        self.assertFalse(shkeeper_api.verify_signature("", VECTOR_BODY, VECTOR_TS, VECTOR_SIG, now=now))


class OrderTests(Base):
    def test_plan_prices(self):
        self.assertEqual(cfg.PLANS, {"30": ("5", 30), "90": ("13", 90), "365": ("48", 365)})
        o = self.order(plan="365")
        self.assertEqual((o["eur"], o["days"], o["status"]), ("48", 365, "PENDING"))
        self.assertRegex(o["order_id"], access.ORDER_ID_RE)
        self.assertEqual(access.order_by_token(self.db, o["token"])["order_id"], o["order_id"])

    def test_rejects_bad_input(self):
        with self.assertRaises(ValueError):
            access.create_order(self.db, "web", "7", "BTC", invoice=fake_invoice)
        with self.assertRaises(ValueError):
            access.create_order(self.db, "web", "30", "DOGE", invoice=fake_invoice)
        self.assertIsNone(access.order_by_token(self.db, "../../etc"))

    def test_failed_invoice_marks_order(self):
        with self.assertRaises(shkeeper_api.ShkeeperError):
            access.create_order(self.db, "web", "30", "BTC", invoice=failing_invoice)
        self.assertEqual(self.db.execute("SELECT status FROM orders").fetchone()[0], "FAILED")


class CallbackTests(Base):
    def keys(self):
        return self.db.execute("SELECT COUNT(*) FROM keys").fetchone()[0]

    def test_web_order_paid_once(self):
        o = self.order()
        self.assertEqual(access.apply_callback(self.db, paid(o["order_id"])), "paid")
        self.assertEqual(access.apply_callback(self.db, paid(o["order_id"], status="OVERPAID", balance="20")),
                         "duplicate: already paid")
        self.assertEqual(self.keys(), 1)
        after = access.order(self.db, o["order_id"])
        self.assertEqual(after["status"], "PAID")
        self.assertRegex(after["key"], access.KEY_RE)

    def test_telegram_order_extends_subscription_once(self):
        now = 1_800_000_000
        o = access.create_order(self.db, "telegram", "30", "BTC", tg_user=42, invoice=fake_invoice, now=now)
        access.apply_callback(self.db, paid(o["order_id"], balance="5"), now=now)
        access.apply_callback(self.db, paid(o["order_id"], balance="5"), now=now + 60)
        self.assertEqual(self.db.execute("SELECT expires FROM subscriptions WHERE user_id=42").fetchone()[0],
                         now + 30 * 86400)
        self.assertEqual(self.keys(), 0)
        self.assertEqual(access.pending_notifications(self.db, "tg_user"), [(o["order_id"], 42, None, 30)])
        access.mark_notified(self.db, o["order_id"])
        self.assertEqual(access.pending_notifications(self.db, "tg_user"), [])

    def test_unconfirmed_and_partial_do_not_grant(self):
        o = self.order()
        self.assertEqual(access.apply_callback(self.db, {"external_id": o["order_id"], "status": "unconfirmed"}),
                         "seen unconfirmed transaction")
        access.apply_callback(self.db, paid(o["order_id"], balance="6", status="PARTIAL", is_paid=False))
        self.assertEqual(access.order(self.db, o["order_id"])["status"], "PARTIAL")
        self.assertEqual(self.keys(), 0)
        self.assertEqual(access.apply_callback(self.db, paid(o["order_id"])), "paid")

    def test_mismatches_go_to_review(self):
        o = self.order()
        self.assertEqual(access.apply_callback(self.db, paid(o["order_id"], fiat="USD")), "review: fiat mismatch")
        o2 = self.order()
        self.assertEqual(access.apply_callback(self.db, paid(o2["order_id"], balance="1")),
                         "review: paid status below minimum ratio")
        o3 = self.order()
        self.assertEqual(access.apply_callback(self.db, paid(o3["order_id"], balance="NaN")), "review: invalid balance_fiat")
        self.assertEqual(self.keys(), 0)

    def test_late_payment_after_quote_expiry_still_grants(self):
        o = access.create_order(self.db, "web", "30", "BTC", invoice=fake_invoice, now=1000)
        self.assertEqual(access.apply_callback(self.db, paid(o["order_id"], balance="5"), now=1000 + 86400), "paid")

    def test_foreign_and_malformed(self):
        self.assertTrue(access.apply_callback(self.db, {"external_id": "107", "status": "PAID"}).startswith("ignored"))
        self.assertTrue(access.apply_callback(self.db, {"external_id": "AD-0000000000000000"}).startswith("ignored"))
        self.assertTrue(access.apply_callback(self.db, []).startswith("ignored"))

    def test_key_redeems_once(self):
        o = self.order()
        access.apply_callback(self.db, paid(o["order_id"]))
        key = access.order(self.db, o["order_id"])["key"]
        self.assertIsNone(access.redeem_key(self.db, 7, key, now=2000))
        self.assertEqual(access.redeem_key(self.db, 8, key), "❌ This key was already used.")
        self.assertEqual(self.db.execute("SELECT expires FROM subscriptions WHERE user_id=7").fetchone()[0],
                         2000 + 90 * 86400)


class ReferralTests(Base):
    NOW = 1_800_000_000

    def refer(self, referrer, uid):
        self.db.execute("INSERT OR IGNORE INTO users (user_id, referrer_id) VALUES (?, ?)", (uid, referrer))

    def qualify(self, uid, now=None):
        with self.db:
            return access.referral_qualify(self.db, uid, now or self.NOW)

    def test_a_member_is_counted_once(self):
        self.refer(1, 100)
        self.assertTrue(self.qualify(100))
        self.assertFalse(self.qualify(100))
        self.assertEqual(access.referral_stats(self.db, 1), (1, 1))

    def test_started_and_subscribed_are_counted_separately(self):
        for uid in range(100, 105):
            self.refer(1, uid)
        for uid in (100, 101):
            self.qualify(uid)
        self.assertEqual(access.referral_stats(self.db, 1), (5, 2))

    def test_no_free_days_for_the_referrer(self):
        for uid in range(100, 130):
            self.refer(1, uid)
            self.qualify(uid)
        self.assertEqual(access.referral_stats(self.db, 1), (30, 30))
        self.assertIsNone(self.db.execute("SELECT expires FROM subscriptions WHERE user_id=1").fetchone())

    def test_no_referrer_self_referral_and_unknown_user_do_nothing(self):
        self.db.execute("INSERT INTO users (user_id, referrer_id) VALUES (5, NULL)")
        self.db.execute("INSERT INTO users (user_id, referrer_id) VALUES (6, 6)")
        self.assertFalse(self.qualify(5))
        self.assertFalse(self.qualify(6))
        self.assertFalse(self.qualify(999))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM referral_qualified").fetchone()[0], 0)

    def test_redeeming_a_key_and_paying_in_telegram_both_count(self):
        self.refer(1, 50)
        o = self.order()
        access.apply_callback(self.db, paid(o["order_id"]), now=self.NOW)
        key = access.order(self.db, o["order_id"])["key"]
        self.assertIsNone(access.redeem_key(self.db, 50, key, now=self.NOW))
        self.assertEqual(access.referral_stats(self.db, 1), (1, 1))
        self.refer(1, 51)
        o2 = access.create_order(self.db, "telegram", "30", "BTC", tg_user=51, invoice=fake_invoice, now=self.NOW)
        access.apply_callback(self.db, paid(o2["order_id"], balance="5"), now=self.NOW)
        self.assertEqual(access.referral_stats(self.db, 1), (2, 2))


class AffiliateTests(Base):
    NOW = 1_800_000_000

    def setUp(self):
        super().setUp()
        self._cfg = (cfg.AFFILIATE_PERCENT, cfg.AFFILIATE_FIRST_ONLY, cfg.AFFILIATE_HOLD_DAYS)
        from decimal import Decimal
        cfg.AFFILIATE_PERCENT, cfg.AFFILIATE_FIRST_ONLY, cfg.AFFILIATE_HOLD_DAYS = Decimal(30), True, 7
        self.db.execute("INSERT INTO users (user_id, referrer_id) VALUES (50, 1)")
        self.db.commit()

    def tearDown(self):
        cfg.AFFILIATE_PERCENT, cfg.AFFILIATE_FIRST_ONLY, cfg.AFFILIATE_HOLD_DAYS = self._cfg
        super().tearDown()

    def accrue(self, buyer, source, eur, now=None):
        with self.db:
            return access.accrue_commission(self.db, buyer, source, eur, now or self.NOW)

    def test_commission_is_thirty_percent_in_exact_cents(self):
        self.assertEqual(self.accrue(50, "a", "5"), 150)
        for uid, eur, cents in ((51, "13", 390), (52, "48", 1440), (53, "4.99", 150)):
            self.db.execute("INSERT INTO users (user_id, referrer_id) VALUES (?, 1)", (uid,))
            self.assertEqual(self.accrue(uid, f"s{uid}", eur), cents)
        self.assertEqual(access.money(1440), "€14.40")
        self.assertEqual(access.money(5), "€0.05")

    def test_only_the_first_purchase_earns_unless_configured_otherwise(self):
        self.assertEqual(self.accrue(50, "a", "5"), 150)
        self.assertEqual(self.accrue(50, "b", "13"), 0)
        cfg.AFFILIATE_FIRST_ONLY = False
        self.assertEqual(self.accrue(50, "b", "13"), 390)

    def test_same_purchase_is_booked_once(self):
        cfg.AFFILIATE_FIRST_ONLY = False
        self.assertEqual(self.accrue(50, "a", "5"), 150)
        self.assertEqual(self.accrue(50, "a", "5"), 0)
        self.assertEqual(access.commission_stats(self.db, 1, self.NOW)["earned"], 150)

    def test_nothing_without_referrer_self_referral_bad_price_or_zero_percent(self):
        self.db.execute("INSERT INTO users (user_id, referrer_id) VALUES (60, NULL)")
        self.db.execute("INSERT INTO users (user_id, referrer_id) VALUES (61, 61)")
        self.assertEqual(self.accrue(60, "x", "5"), 0)
        self.assertEqual(self.accrue(61, "y", "5"), 0)
        self.assertEqual(self.accrue(999, "z", "5"), 0)
        for bad in (None, "", "abc", "0", "-5", "NaN"):
            self.assertEqual(self.accrue(50, "bad" + str(bad), bad), 0, bad)
        from decimal import Decimal
        cfg.AFFILIATE_PERCENT = Decimal(0)
        self.assertEqual(self.accrue(50, "off", "5"), 0)

    def test_hold_period_then_payable_then_paid_once(self):
        self.accrue(50, "a", "5")
        day = 86400
        self.assertEqual(access.commission_stats(self.db, 1, self.NOW + 6 * day), {"earned": 150, "paid": 0, "payable": 0, "pending": 150})
        self.assertEqual(access.commission_balances(self.db, self.NOW + 6 * day), [])
        late = self.NOW + 7 * day
        self.assertEqual(access.commission_stats(self.db, 1, late), {"earned": 150, "paid": 0, "payable": 150, "pending": 0})
        self.assertEqual(access.commission_balances(self.db, late), [(1, 150)])
        self.assertEqual(access.pay_out(self.db, 1, late), 150)
        self.assertEqual(access.pay_out(self.db, 1, late + 5), 0)
        self.assertEqual(access.commission_stats(self.db, 1, late + 5), {"earned": 150, "paid": 150, "payable": 0, "pending": 0})

    def test_telegram_order_pays_commission_on_the_callback(self):
        o = access.create_order(self.db, "telegram", "90", "BTC", tg_user=50, invoice=fake_invoice, now=self.NOW)
        access.apply_callback(self.db, paid(o["order_id"], balance="13"), now=self.NOW)
        access.apply_callback(self.db, paid(o["order_id"], balance="13"), now=self.NOW + 30)
        self.assertEqual(access.commission_stats(self.db, 1, self.NOW)["earned"], 390)

    def test_web_or_discord_key_pays_when_redeemed_by_the_referred_user(self):
        o = self.order(plan="30")
        access.apply_callback(self.db, paid(o["order_id"], balance="5"), now=self.NOW)
        self.assertEqual(access.commission_stats(self.db, 1, self.NOW)["earned"], 0)  # paid, not redeemed yet
        self.assertIsNone(access.redeem_key(self.db, 50, access.order(self.db, o["order_id"])["key"], now=self.NOW))
        self.assertEqual(access.commission_stats(self.db, 1, self.NOW)["earned"], 150)

    def test_keys_made_by_hand_or_with_other_lengths_earn_nothing(self):
        self.db.execute("INSERT INTO keys (key, days) VALUES ('ADL-AAAA-BBBB-CCCC', 30)")
        self.db.execute("INSERT INTO keys (key, days, order_id) VALUES ('ADL-DDDD-EEEE-FFFF', 7, 'X')")
        self.db.commit()
        self.assertIsNone(access.redeem_key(self.db, 50, "ADL-AAAA-BBBB-CCCC"))
        self.db.execute("INSERT INTO users (user_id, referrer_id) VALUES (51, 1)")
        self.assertIsNone(access.redeem_key(self.db, 51, "ADL-DDDD-EEEE-FFFF"))
        self.assertEqual(access.commission_stats(self.db, 1)["earned"], 0)


class StatsTests(Base):
    def test_counts_start_at_the_zero_point(self):
        old = access.create_order(self.db, "web", "30", "BTC", invoice=fake_invoice, now=1000)
        access.apply_callback(self.db, paid(old["order_id"], balance="5"), now=1000)
        since, channels, _ = access.order_funnel(self.db, now=2000)
        self.assertEqual((since, channels["web"]["orders"], channels["web"]["paid"]), (0, 1, 1))
        access.reset_stats(self.db, now=1500)
        self.assertEqual(access.order_funnel(self.db, now=2000)[1], {})
        new = access.create_order(self.db, "discord", "90", "LTC", invoice=fake_invoice, now=1600)
        access.apply_callback(self.db, paid(new["order_id"], balance="13"), now=1700)
        since, channels, _ = access.order_funnel(self.db, now=2000)
        self.assertEqual(since, 1500)
        self.assertEqual(list(channels), ["discord"])
        self.assertEqual((channels["discord"]["paid"], str(channels["discord"]["revenue"])), (1, "13"))

    def test_open_and_abandoned_are_split_by_the_price_window(self):
        access.reset_stats(self.db, now=0)
        access.create_order(self.db, "web", "30", "BTC", invoice=fake_invoice, now=1000)
        access.create_order(self.db, "web", "30", "BTC", invoice=fake_invoice, now=1000 + cfg.ORDER_TTL + 10)
        _, channels, _ = access.order_funnel(self.db, now=1000 + cfg.ORDER_TTL + 20)
        self.assertEqual((channels["web"]["open"], channels["web"]["abandoned"]), (1, 1))


class ProofTests(Base):
    def test_set_update_remove_and_order(self):
        self.assertIsNone(access.set_working(self.db, "Claude Sonnet", "working", "note", now=1000))
        self.assertIsNone(access.set_working(self.db, "Gemini", "Patched", now=2000))
        self.assertIsNone(access.set_working(self.db, "GPT", "partial", now=3000))
        self.assertEqual([r[0] for r in access.working_rows(self.db)], ["Claude Sonnet", "GPT", "Gemini"])
        self.assertIsNone(access.set_working(self.db, "Gemini", "working", now=5000))  # update keeps one row, new date
        rows = {r[0]: r for r in access.working_rows(self.db)}
        self.assertEqual((rows["Gemini"][1], rows["Gemini"][3]), ("working", 5000))
        self.assertEqual(len(rows), 3)
        self.assertTrue(access.remove_working(self.db, "GPT"))
        self.assertFalse(access.remove_working(self.db, "GPT"))

    def test_bad_input_is_rejected(self):
        self.assertIn("Status", access.set_working(self.db, "Model", "great"))
        self.assertIn("Model name", access.set_working(self.db, "", "working"))
        self.assertIn("Model name", access.set_working(self.db, "x" * 61, "working"))
        self.assertIn("Note", access.set_working(self.db, "Model", "working", "n" * 161))
        self.assertEqual(access.working_rows(self.db), [])
        self.assertIsNone(access.add_sample(self.db, "", "body")[0])
        self.assertIsNone(access.add_sample(self.db, "Title", "b" * 1501)[0])

    def test_samples_newest_first_limited_to_three(self):
        ids = [access.add_sample(self.db, f"T{i}", f"body {i}", now=100 + i)[0] for i in range(5)]
        self.assertEqual([r[1] for r in access.sample_rows(self.db)], ["T4", "T3", "T2"])
        self.assertTrue(access.remove_sample(self.db, ids[4]))
        self.assertEqual([r[1] for r in access.sample_rows(self.db)], ["T3", "T2", "T1"])


class TrialTests(Base):
    def setUp(self):
        super().setUp()
        self._price = cfg.STARS_TRIAL_PRICE

    def tearDown(self):
        cfg.STARS_TRIAL_PRICE = self._price
        super().tearDown()

    def test_trial_is_off_until_a_price_is_set_and_once_per_user(self):
        cfg.STARS_TRIAL_PRICE = 0
        self.assertFalse(access.trial_available(self.db, 5))
        cfg.STARS_TRIAL_PRICE = 50
        self.assertTrue(access.trial_available(self.db, 5))
        with self.db:
            expires = access.grant_trial(self.db, 5, now=1000)
        self.assertEqual(expires, 1000 + cfg.TRIAL_DAYS * 86400)
        self.assertFalse(access.trial_available(self.db, 5))
        self.assertTrue(access.trial_available(self.db, 6))


class LookupTests(Base):
    def setUp(self):
        super().setUp()
        import lookup
        self.lookup = lookup
        self.path = os.path.join(self.tmp.name, "t.sqlite3")
        self.db.execute("CREATE TABLE ltc_orders (order_id TEXT PRIMARY KEY, discord_user INTEGER NOT NULL, days INTEGER NOT NULL, eur TEXT NOT NULL, ltc_amount TEXT NOT NULL, idx INTEGER NOT NULL, address TEXT NOT NULL, status TEXT NOT NULL, created INTEGER NOT NULL, expires INTEGER NOT NULL, key TEXT)")
        self.db.execute("INSERT INTO ltc_orders VALUES ('LTC-AB12CD34', 77, 30, '5', '0.05', 0, 'ltc1qoldaddress', 'PAID', 1000, 4600, 'ADL-OLDK-EYAA-BBCC')")
        self.db.execute("CREATE TABLE crypto_invoices (invoice_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, days INTEGER NOT NULL, amount TEXT NOT NULL, credited INTEGER NOT NULL DEFAULT 0)")
        self.db.execute("INSERT INTO crypto_invoices VALUES (555, 88, 90, '13', 1)")
        with self.db:
            access.record_stars_payment(self.db, 99, {"telegram_payment_charge_id": "CHG-XYZ-1", "invoice_payload": "adeleai-stars-90-v1", "total_amount": 840}, now=2000)
        self.web_order = self.order(plan="30")
        access.apply_callback(self.db, paid(self.web_order["order_id"], balance="5"), now=3000)
        self.key = access.order(self.db, self.web_order["order_id"])["key"]
        self.db.commit()

    def test_every_route_is_listed_and_keys_are_masked(self):
        text = "\n".join(self.lookup.recent(self.db))
        for expected in ("Shkeeper orders", "LTC-AB12CD34", "invoice 555", "840 stars", "CHG-XYZ-1", "keys: 1 issued"):
            self.assertIn(expected, text)
        self.assertNotIn(self.key, text)
        self.assertNotIn("ADL-OLDK-EYAA-BBCC", text)
        self.assertIn(self.key, "\n".join(self.lookup.recent(self.db, reveal=True)))

    def test_find_by_order_address_user_charge_and_key(self):
        oid, address = self.web_order["order_id"], self.web_order["address"]
        self.assertIn(oid, "\n".join(self.lookup.find(self.db, oid[:8])))
        self.assertIn(oid, "\n".join(self.lookup.find(self.db, address)))
        self.assertIn("[old LTC]", "\n".join(self.lookup.find(self.db, "77")))
        self.assertIn("[Crypto Bot]", "\n".join(self.lookup.find(self.db, "88")))
        self.assertIn("charge=CHG-XYZ-1", "\n".join(self.lookup.find(self.db, "CHG-XYZ")))
        self.assertIn("[key]", "\n".join(self.lookup.find(self.db, self.key.lower())))
        self.assertNotIn("[key]", "\n".join(self.lookup.find(self.db, "CHG-XYZ")))  # letters outside hex: cannot hit a random order id
        self.assertIn("Nothing found", self.lookup.find(self.db, "definitely-not-there")[0])

    def test_the_tool_does_not_write(self):
        self.db.commit()
        before = self.db.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
        import sqlite3
        ro = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)
        with self.assertRaises(sqlite3.OperationalError):
            ro.execute("INSERT INTO settings VALUES ('x', 'y')")
        self.lookup.recent(ro)
        self.lookup.find(ro, "x")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM orders").fetchone()[0], before)

    def test_stars_payment_is_recorded_once_per_charge(self):
        with self.db:
            self.assertFalse(access.record_stars_payment(self.db, 99, {"telegram_payment_charge_id": "CHG-XYZ-1", "total_amount": 840}))
            self.assertFalse(access.record_stars_payment(self.db, 99, {"total_amount": 840}))  # no charge id: nothing to keep
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM stars_payments").fetchone()[0], 1)

    def test_tool_handles_a_server_without_the_old_tables(self):
        import sqlite3
        db = sqlite3.connect(":memory:")
        db.execute("CREATE TABLE orders (order_id TEXT, token TEXT, channel TEXT, tg_user INTEGER, discord_user INTEGER, plan TEXT, days INTEGER, eur TEXT, crypto TEXT, address TEXT, amount_crypto TEXT, status TEXT, created INTEGER, expires INTEGER, paid_at INTEGER, key TEXT, notified INTEGER)")
        self.assertIn("== Totals ==", "\n".join(self.lookup.recent(db)))
        self.assertIn("Nothing found", self.lookup.find(db, "abc")[0])


class QrTests(Base):
    def setUp(self):
        super().setUp()
        import web
        self.web = web

    def test_uri_includes_amount_only_for_bitcoin_and_litecoin(self):
        uri, with_amount = self.web.payment_uri("LTC", "ltc1qaddress", "0.05840113")
        self.assertEqual((uri, with_amount), ("litecoin:ltc1qaddress?amount=0.05840113", True))
        self.assertEqual(self.web.payment_uri("BTC", "bc1qaddress", "0.00009312")[0], "bitcoin:bc1qaddress?amount=0.00009312")
        self.assertEqual(self.web.payment_uri("SOL", "SoLaddr", "0.0712"), ("SoLaddr", False))
        self.assertEqual(self.web.payment_uri("SOLANA-USDT", "SoLaddr", "5.02"), ("SoLaddr", False))
        self.assertEqual(self.web.payment_uri("ETH-USDT", "0xabc", "5.02"), ("0xabc", False))

    def test_uri_rejects_bad_amounts_and_never_uses_exponent_form(self):
        for bad in (None, "", "abc", "-1", "0", "NaN", "Infinity"):
            self.assertEqual(self.web.payment_uri("BTC", "bc1qaddress", bad), ("bc1qaddress", False), bad)
        self.assertEqual(self.web.payment_uri("BTC", "bc1qaddress", "1E-8")[0], "bitcoin:bc1qaddress?amount=0.00000001")

    def test_qr_svg_is_a_square_with_quiet_zone(self):
        svg = self.web.qr_svg("litecoin:ltc1qaddress?amount=0.1", "label")
        self.assertIn('viewBox="0 0 ', svg)
        side = int(svg.split('viewBox="0 0 ')[1].split(" ")[0])
        self.assertGreaterEqual(side, 21 + 8)
        self.assertNotIn("<script", svg)

    def test_pending_order_page_has_qr_and_paid_page_does_not(self):
        o = access.create_order(self.db, "web", "30", "LTC", invoice=lambda c, i, e: ("ltc1qxy2kgdygjrsqtzq2n0yrf2493p83kkfjhx0wlh", "0.05840113"))
        page = self.web.order_page(access.order(self.db, o["order_id"])).decode()
        self.assertIn('class="qr"', page)
        self.assertIn("The code includes the amount", page)
        access.apply_callback(self.db, paid(o["order_id"], balance="5"))
        self.assertNotIn('class="qr"', self.web.order_page(access.order(self.db, o["order_id"])).decode())

    def test_stale_quote_encodes_address_only(self):
        o = access.create_order(self.db, "web", "30", "BTC", invoice=lambda c, i, e: ("bc1qar0srrr7xfkvy5l643lydnw9re59gtzzwf5mdq", "0.0001"), now=1000)
        page = self.web.order_page(access.order(self.db, o["order_id"])).decode()
        self.assertIn("holds the address only", page)


class WebCallbackTests(unittest.TestCase):
    """Drives the real HTTP handler on a local port."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        os.environ["DATABASE_PATH"] = os.path.join(cls.tmp.name, "w.sqlite3")
        import web
        cls.web = web
        web.DB = os.environ["DATABASE_PATH"]
        cfg.SHKEEPER_API_KEYS = ["btc-key-unrelated", "test-api-key"]
        cfg.SHKEEPER_API_KEY = cfg.SHKEEPER_API_KEYS[0]
        db = access.connect(web.DB)
        access.init_db(db)
        cls.order = access.create_order(db, "web", "90", "BTC", invoice=fake_invoice)
        db.close()
        cls.server = web.ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.tmp.cleanup()

    def post(self, body, ts, sig):
        conn = HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=5)
        conn.request("POST", cfg.CALLBACK_PATH, body, {"Content-Type": "application/json",
                                                        "X-Shkeeper-Timestamp": ts, "X-Shkeeper-Signature": sig})
        status = conn.getresponse().status
        conn.close()
        return status

    def test_signed_callback_accepted_unsigned_rejected(self):
        body = json.dumps(paid(self.order["order_id"])).encode()
        ts = str(int(time.time()))
        sig = hmac.new(b"test-api-key", ts.encode() + b"." + body, hashlib.sha256).hexdigest()
        self.assertEqual(self.post(body, ts, "0" * 64), 401)
        self.assertEqual(self.post(body, ts, sig), 202)
        self.assertEqual(self.post(body, ts, sig), 202)
        db = access.connect(self.web.DB)
        try:
            self.assertEqual(access.order(db, self.order["order_id"])["status"], "PAID")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM keys").fetchone()[0], 1)
        finally:
            db.close()

    def test_pages_render(self):
        conn = HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=5)
        for path, expected in (("/impressum", 404), ("/datenschutz", 404), ("/order/" + "x" * 32, 404),
                               ("/order/" + self.order["token"], 200), ("/healthz", 200)):
            conn.request("GET", path)
            response = conn.getresponse()
            response.read()
            self.assertEqual(response.status, expected, path)
        conn.close()

    def get(self, path):
        conn = HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=5)
        conn.request("GET", path)
        response = conn.getresponse()
        body = response.read().decode()
        conn.close()
        return response.status, body

    def test_stars_is_the_default_payment_and_crypto_stays_an_alternative(self):
        import shkeeper_api as sk
        original = sk.available_coins
        sk.available_coins = lambda: ["BTC", "LTC"]
        try:
            status, page = self.get("/")
        finally:
            sk.available_coins = original
        self.assertEqual(status, 200)
        self.assertLess(page.index('value="STARS"'), page.index('value="BTC"'))
        self.assertIn('value="STARS" checked', page)
        self.assertNotIn('value="BTC" checked', page)

    def post_form(self, form):
        conn = HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=5)
        conn.request("POST", "/order", form, {"Content-Type": "application/x-www-form-urlencoded"})
        response = conn.getresponse()
        response.read()
        location = response.getheader("Location")
        conn.close()
        return response.status, location

    def test_unavailable_coins_are_named_on_the_page(self):
        import shkeeper_api as sk
        saved = sk.available_coins, cfg.COINS
        try:
            cfg.COINS = ["BTC", "LTC", "ETH"]
            sk.available_coins = lambda: ["BTC", "ETH"]
            page = self.get("/")[1]
            self.assertIn("Temporarily unavailable: Litecoin (LTC).", page)
            sk.available_coins = lambda: ["BTC", "LTC", "ETH"]
            self.assertNotIn("Temporarily unavailable", self.get("/")[1])
            sk.available_coins = lambda: []
            self.assertIn("Crypto checkout is paused", self.get("/")[1])
        finally:
            sk.available_coins, cfg.COINS = saved

    def test_csp_lets_the_stars_redirect_reach_telegram(self):
        conn = HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=5)
        conn.request("GET", "/")
        response = conn.getresponse()
        response.read()
        csp = response.getheader("Content-Security-Policy")
        conn.close()
        self.assertIn("form-action 'self' https://t.me;", csp)

    def test_trial_card_is_shown_by_default_and_hidden_at_price_zero(self):
        import shkeeper_api as sk
        saved, original = cfg.STARS_TRIAL_PRICE, sk.available_coins
        sk.available_coins = lambda: ["BTC"]
        try:
            cfg.STARS_TRIAL_PRICE = 50
            self.assertIn('class="trial"', self.get("/")[1])
            self.assertIn("start=trial", self.get("/")[1])
            cfg.STARS_TRIAL_PRICE = 0
            self.assertNotIn('class="trial"', self.get("/")[1])
        finally:
            cfg.STARS_TRIAL_PRICE, sk.available_coins = saved, original

    def test_stars_choice_redirects_into_the_bot_without_an_order(self):
        self.assertEqual(self.post_form("plan=90&coin=STARS"), (303, f"https://t.me/{self.web.TG_BOT}?start=stars_90"))
        self.assertEqual(self.post_form("plan=7&coin=STARS")[0], 400)

    def test_proof_section_is_hidden_when_empty_and_escaped_when_filled(self):
        db = access.connect(self.web.DB)
        try:
            status, page = self.get("/")
            self.assertNotIn("What&#x27;s working right now", page)
            self.assertNotIn("proof-h", page)
            access.set_working(db, "Model <b>X</b>", "working", "<script>alert(1)</script>")
            access.add_sample(db, "Title", "line <img src=x onerror=alert(1)>")
            status, page = self.get("/")
        finally:
            db.execute("DELETE FROM working_status")
            db.execute("DELETE FROM samples")
            db.commit()
            db.close()
        self.assertIn("proof-h", page)
        self.assertIn("pill-working", page)
        self.assertNotIn("<script>alert(1)</script>", page)
        self.assertNotIn("<img src=x", page)
        self.assertIn("Model &lt;b&gt;X&lt;/b&gt;", page)

    def test_fonts_are_served_and_allowed_by_csp(self):
        conn = HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=5)
        conn.request("GET", "/static/fonts/archivo-latin.woff2")
        response = conn.getresponse()
        body = response.read()
        self.assertEqual((response.status, response.getheader("Content-Type"), body[:4]), (200, "font/woff2", b"wOF2"))
        conn.request("GET", "/static/fonts/../../web.py")
        response = conn.getresponse()
        response.read()
        self.assertEqual(response.status, 404)
        conn.request("GET", "/")
        response = conn.getresponse()
        response.read()
        self.assertIn("font-src 'self'", response.getheader("Content-Security-Policy"))
        conn.close()


if __name__ == "__main__":
    unittest.main()
