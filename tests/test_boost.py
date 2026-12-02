import os
import sys
import tempfile
import time
import unittest
from decimal import Decimal
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("BOT_TOKEN", "test-token")
os.environ.setdefault("PRIVATE_CHANNEL_ID", "-100123")

import access  # noqa: E402
import boost  # noqa: E402
import bot  # noqa: E402
import lookup  # noqa: E402
import payment_config as cfg  # noqa: E402

SERVICES = [{"service": 1, "name": "Followers", "type": "Default", "category": "TikTok", "rate": "0.90", "min": "50", "max": "10000", "refill": True, "cancel": True},
            {"service": 2, "name": "Views", "type": "Default", "category": "TikTok", "rate": "0.10", "min": "100", "max": "100000", "refill": False, "cancel": False}]


class FakeProvider:
    def __init__(self):
        self.calls, self.balance, self.add_result, self.status = [], "100", {"order": 777}, {}

    def __call__(self, action, **params):
        self.calls.append((action, params))
        if action == "services":
            return SERVICES
        if action == "balance":
            return {"balance": self.balance, "currency": "USD"}
        if action == "add":
            if isinstance(self.add_result, Exception):
                raise self.add_result
            return self.add_result
        if action == "status":
            return self.status
        raise AssertionError(action)


class BoostCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = access.connect(os.path.join(self.tmp.name, "t.sqlite3"))
        access.init_db(self.db)
        self.provider = FakeProvider()
        patches = [mock.patch.object(boost, "_call", self.provider), mock.patch.object(boost, "API_KEY", "k"),
                   mock.patch.object(cfg, "SHKEEPER_URL", "http://s"), mock.patch.object(cfg, "SHKEEPER_API_KEY", "x"),
                   mock.patch.object(boost, "provider_services", wraps=boost.provider_services)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        boost._cache.update(at=0.0, services={})
        self.invoices = []
        def invoice(crypto, order_id, amount, fiat):
            self.invoices.append((crypto, order_id, amount, fiat))
            return "bc1q" + "a" * 30, "0.0001"
        self.invoice = invoice
        self.coin = cfg.COINS[0]

    def open_shop(self, markup="50"):
        boost.add_service(self.db, 1, "TikTok followers")
        boost.set_markup(self.db, markup)

    def order(self, quantity=1000):
        return boost.create_order(self.db, 1, "https://www.tiktok.com/@someone", quantity, self.coin, invoice=self.invoice)

    def pay(self, order, **extra):
        payload = {"external_id": order["order_id"], "status": "PAID", "paid": True, "fiat": "USD", "balance_fiat": order["usd"]}
        payload.update(extra)
        return boost.apply_callback(self.db, payload)


class ShopTests(BoostCase):
    def test_closed_until_markup_and_services_exist(self):
        self.assertIn("not open", boost.closed_reason(self.db))
        boost.set_markup(self.db, "40")
        self.assertIn("No services", boost.closed_reason(self.db))
        boost.add_service(self.db, 1)
        self.assertIsNone(boost.closed_reason(self.db))
        with self.assertRaises(ValueError):
            boost.add_service(self.db, 99)

    def test_price_is_provider_rate_plus_markup_rounded_up(self):
        self.open_shop("50")
        order = self.order(1000)
        self.assertEqual(order["usd"], "1.35")  # 0.90 per 1000 + 50 %
        self.assertEqual(self.invoices[0][2:], ("1.35", "USD"))
        self.assertEqual(boost.catalogue(self.db)[0]["per_1000"], Decimal("1.35"))
        self.assertEqual(boost.sell_price("0.90", 50, "50"), boost.MIN_USD)  # tiny orders are lifted to the minimum

    def test_rejects_bad_input_and_low_provider_balance(self):
        self.open_shop()
        for args in ((2, "https://x.example/a", 1000), (1, "https://x.example/a", 49), (1, "https://x.example/a", 10001),
                     (1, "not a link", 1000), (1, "javascript:alert(1)", 1000), (1, "https://x.example/ a", 1000)):
            with self.assertRaises(ValueError, msg=args):
                boost.create_order(self.db, *args, self.coin, invoice=self.invoice)
        self.provider.balance = "0.50"
        with self.assertRaises(ValueError):
            self.order(1000)
        self.assertEqual(self.invoices, [])

    def test_failed_invoice_marks_the_order_failed(self):
        self.open_shop()
        def broken(*a):
            raise RuntimeError("shkeeper down")
        with self.assertRaises(RuntimeError):
            boost.create_order(self.db, 1, "https://x.example/a", 1000, self.coin, invoice=broken)
        self.assertEqual(self.db.execute("SELECT status FROM boost_orders").fetchone()[0], "FAILED")


class PaymentTests(BoostCase):
    def test_paid_order_is_placed_once(self):
        self.open_shop()
        order = self.order()
        self.assertEqual(self.pay(order), "paid")
        self.assertEqual(self.pay(order), "duplicate: already paid")
        boost.submit_pending(self.db)
        boost.submit_pending(self.db)
        adds = [c for c in self.provider.calls if c[0] == "add"]
        self.assertEqual(len(adds), 1)
        self.assertEqual(adds[0][1], {"service": 1, "link": "https://www.tiktok.com/@someone", "quantity": 1000})
        row = boost.order(self.db, order["order_id"])
        self.assertEqual((row["status"], row["provider_order"]), ("SUBMITTED", 777))

    def test_partial_wrong_currency_and_low_balance_never_order(self):
        self.open_shop()
        order = self.order()
        self.assertTrue(self.pay(order, status="PARTIAL", paid=False, balance_fiat="0.5").startswith("partial"))
        self.assertEqual(boost.order(self.db, order["order_id"])["status"], "PARTIAL")
        self.assertIn("review", self.pay(order, fiat="EUR"))
        boost.submit_pending(self.db)
        self.assertEqual([c for c in self.provider.calls if c[0] == "add"], [])
        self.assertEqual(self.pay(order), "paid")  # the rest arrives later

    def test_provider_failures_go_to_the_admin_not_into_a_retry_loop(self):
        self.open_shop()
        refused, unclear = self.order(), self.order()
        self.pay(refused)
        self.provider.add_result = boost.ProviderError("Not enough funds")
        boost.submit_pending(self.db)
        self.assertEqual(boost.order(self.db, refused["order_id"])["status"], "SUBMIT_FAILED")
        self.pay(unclear)
        self.provider.add_result = boost.ProviderUnreachable("timeout")
        boost.submit_pending(self.db)
        self.assertEqual(boost.order(self.db, unclear["order_id"])["status"], "CHECK")
        calls = len([c for c in self.provider.calls if c[0] == "add"])
        boost.submit_pending(self.db)
        self.assertEqual(len([c for c in self.provider.calls if c[0] == "add"]), calls)  # nothing is retried by itself
        alerts = boost.admin_alerts(self.db)
        self.assertEqual({a[0] for a in alerts}, {refused["order_id"], unclear["order_id"]})
        for oid, key, _ in alerts:
            boost.mark_alerted(self.db, oid, key)
        self.assertEqual(boost.admin_alerts(self.db), [])
        self.provider.add_result = {"order": 5}
        self.assertTrue(boost.retry(self.db, refused["order_id"]))
        boost.submit_pending(self.db)
        self.assertEqual(boost.order(self.db, refused["order_id"])["status"], "SUBMITTED")
        self.assertFalse(boost.retry(self.db, refused["order_id"]))

    def test_status_refresh_and_admin_alerts(self):
        self.open_shop()
        order = self.order()
        self.pay(order)
        boost.submit_pending(self.db, now=1000)
        self.assertEqual([a[1] for a in boost.admin_alerts(self.db)], ["sold"])
        boost.mark_alerted(self.db, order["order_id"], "sold")
        self.provider.status = {"777": {"status": "In progress", "remains": "40", "charge": "1"}}
        boost.refresh_open(self.db, now=2000)
        row = boost.order(self.db, order["order_id"])
        self.assertEqual((row["provider_status"], row["remains"]), ("In progress", "40"))
        self.provider.status = {"777": {"status": "Canceled", "remains": "1000"}}
        boost.refresh_open(self.db, now=3000)
        alerts = boost.admin_alerts(self.db)
        self.assertEqual(alerts[0][1], "Canceled")
        self.assertIn("refund by hand", alerts[0][2])
        boost.mark_alerted(self.db, order["order_id"], "Canceled")
        before = len(self.provider.calls)
        boost.refresh_open(self.db, now=9000)
        self.assertEqual(len(self.provider.calls), before)  # finished orders are not polled again

    def test_foreign_ids_are_ignored(self):
        self.assertTrue(boost.apply_callback(self.db, {"external_id": "AD-0123456789ABCDEF"}).startswith("ignored"))
        self.assertTrue(boost.apply_callback(self.db, {"external_id": "BO-0123456789ABCDEF", "status": "PAID"}).startswith("ignored"))


class AdminAndPageTests(BoostCase):
    def setUp(self):
        super().setUp()
        self.sent = []
        for p in (mock.patch.object(bot, "send", lambda chat, text, markup=None: self.sent.append((chat, text))),):
            p.start()
            self.addCleanup(p.stop)
        for ddl in ("support_pending (user_id INTEGER PRIMARY KEY)", "admin_post_mode (user_id INTEGER PRIMARY KEY)",
                    "support_messages (message_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL)"):
            self.db.execute("CREATE TABLE IF NOT EXISTS " + ddl)
        self.db.execute("INSERT OR REPLACE INTO settings VALUES ('admin_id', '999')")
        self.db.commit()

    def say(self, text, user=999):
        bot.handle({"message": {"chat": {"type": "private"}, "from": {"id": user}, "message_id": 1, "text": text}}, self.db)
        return self.sent[-1][1]

    def test_admin_curates_the_list_and_sets_the_markup(self):
        self.assertIn("1: Followers", self.say("/boost services tiktok"))
        self.assertIn("No service matches", self.say("/boost services nothing-like-this"))
        self.assertIn("Set /boost markup", self.say("/boost add 1 TikTok followers"))
        self.assertIn("Markup set to 25", self.say("/boost markup 25"))
        self.assertIn("Shop is open", self.say("/boost"))
        self.assertIn("$1.12 per 1000", self.say("/boost"))
        self.assertIn("Not done", self.say("/boost markup -5"))
        self.assertIn("Removed", self.say("/boost remove 1"))
        before = len(self.sent)
        bot.handle({"message": {"chat": {"type": "private"}, "from": {"id": 5}, "message_id": 1, "text": "/boost markup 1"}}, self.db)
        self.assertEqual(boost.get_markup(self.db), Decimal("25"))  # a stranger changes nothing

    def test_background_task_tells_the_admin_once(self):
        self.open_shop()
        order = self.order()
        self.pay(order)
        boost.submit_pending(self.db)
        bot.notify_boost(self.db)
        bot.notify_boost(self.db)
        self.assertEqual([c for c, _ in self.sent], [999])
        self.assertIn("Boost sale", self.sent[0][1])

    def test_lookup_finds_boost_orders(self):
        self.open_shop()
        order = self.order()
        self.assertIn(order["order_id"], "\n".join(lookup.recent(self.db)))
        self.assertIn("[boost]", "\n".join(lookup.find(self.db, order["order_id"][:8])))
        self.assertIn("[boost]", "\n".join(lookup.find(self.db, "tiktok.com")))

    def test_pages(self):
        import web
        self.open_shop()
        with mock.patch.object(web.shkeeper_api, "available_coins", lambda: [self.coin]), mock.patch.object(web, "DB", os.path.join(self.tmp.name, "t.sqlite3")):
            html_page = web.boost_landing().decode()
            self.assertIn('href="/p/tiktok"', html_page)  # no " · " in the label: the provider category is the product
            product = web.boost_product_page("tiktok").decode()
            self.assertIn("TikTok followers", product)
            self.assertIn('action="/order"', product)
            self.assertIsNone(web.boost_product_page("nope"))
            order = self.order()
            self.assertIn(order["address"], web.boost_order_page(boost.order(self.db, order["order_id"])).decode())
            self.pay(order)
            self.assertIn("starting your order", web.boost_order_page(boost.order(self.db, order["order_id"])).decode())
            boost.submit_pending(self.db)
            self.assertIn("Status: Pending", web.boost_order_page(boost.order(self.db, order["order_id"])).decode())


if __name__ == "__main__":
    unittest.main()


class BoostBotTests(BoostCase):
    def setUp(self):
        super().setUp()
        import bot_boost
        self.bb = bot_boost
        bot_boost.init_db(self.db)
        self.db.execute("INSERT OR REPLACE INTO settings VALUES ('admin_id', '999')")
        self.db.commit()
        self.out, self.next_id = [], 100
        def send(chat, text):
            self.next_id += 1
            self.out.append((chat, text))
            return {"message_id": self.next_id}
        self.send = send
        bot_boost._recent.clear()

    def say(self, user, text, reply_to=None, now=1000):
        message = {"chat": {"type": "private"}, "from": {"id": user}, "text": text}
        if reply_to:
            message["reply_to_message"] = {"message_id": reply_to}
        self.bb.handle({"message": message}, self.db, self.send, now=now)
        return self.out[-1]

    def test_status_shows_progress_and_rejects_garbage(self):
        self.open_shop()
        order = self.order()
        self.assertIn("Waiting for your payment", self.say(5, "/status " + order["order_id"].lower())[1])
        self.pay(order)
        boost.submit_pending(self.db)
        self.assertIn("Delivery: Pending", self.say(5, "/status " + order["order_id"])[1])
        self.assertIn("Send /status followed", self.say(5, "/status nonsense")[1])
        self.assertIn("Send /status followed", self.say(5, "/status BO-0000000000000000")[1])

    def test_support_goes_to_the_admin_and_the_answer_comes_back(self):
        self.assertIn("will answer", self.say(5, "Where is my order?")[1])
        forwarded = self.out[-2]
        self.assertEqual(forwarded[0], 999)
        self.assertIn("Where is my order?", forwarded[1])
        self.say(999, "On its way", reply_to=self.next_id - 1)
        self.assertEqual(self.out[-2], (5, "Support: On its way"))
        self.assertIn("Reply to a forwarded", self.say(999, "hello")[1])

    def test_flood_limit_and_no_admin(self):
        for i in range(5):
            self.say(6, f"msg {i}")
        self.assertIn("wait a moment", self.say(6, "again")[1])
        self.db.execute("DELETE FROM settings WHERE key='admin_id'")
        self.db.commit()
        self.assertIn("not available", self.say(7, "hi")[1])


class ImportTests(BoostCase):
    def test_import_adds_updates_and_reports_unknown_ids(self):
        added, problems = boost.import_services(self.db, ["# comment", "", "1|Clean name", "2", "99|Nope", "x|bad"])
        self.assertEqual(added, 2)
        self.assertEqual(len(problems), 2)
        labels = dict(self.db.execute("SELECT service_id, label FROM boost_services"))
        self.assertEqual(labels, {1: "Clean name", 2: "Views"})
        self.assertEqual(boost.import_services(self.db, ["1|Renamed"])[0], 1)
        self.assertEqual(self.db.execute("SELECT label FROM boost_services WHERE service_id=1").fetchone()[0], "Renamed")

    def test_labels_without_a_dot_use_the_provider_category_as_product(self):
        boost.import_services(self.db, ["1|Followers", "2|Views"])
        boost.set_markup(self.db, "20")
        self.assertEqual([p["name"] for p in boost.products(self.db)], ["TikTok"])


class LargeAnswerTests(unittest.TestCase):
    def test_a_service_list_bigger_than_two_megabytes_is_read_completely(self):
        import io
        import json as jsonlib
        big = jsonlib.dumps([{"service": i, "name": "x" * 300, "type": "Default", "category": "c", "rate": "1", "min": "1", "max": "9",
                              "refill": False, "cancel": False} for i in range(8000)]).encode()
        self.assertGreater(len(big), 2_000_000)
        class Response(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): return False
        with mock.patch.object(boost, "urlopen", lambda *a, **k: Response(big)):
            self.assertEqual(len(boost._call("services")), 8000)


class TierGroupingTests(BoostCase):
    def test_labels_with_a_dot_group_together_and_sort_by_price(self):
        import web
        boost.import_services(self.db, ["2|TikTok Views · Premium", "1|TikTok Views · Basic"])  # id 1 costs more per 1000 than id 2
        boost.set_markup(self.db, "0")
        with mock.patch.object(boost, "MIN_USD", Decimal("1")), mock.patch.object(web.shkeeper_api, "available_coins", lambda: [self.coin]), \
                mock.patch.object(web, "DB", os.path.join(self.tmp.name, "t.sqlite3")):
            landing = web.boost_landing().decode()
            page = web.boost_product_page("tiktok-views").decode()
        self.assertEqual(landing.count('href="/p/tiktok-views"'), 1)
        self.assertIn("2 options", landing)
        self.assertLess(page.index(">Premium<"), page.index(">Basic<"))  # cheapest first: id 2 (0.10) before id 1 (0.90)
        self.assertIn("10,000 = $1.00", page)  # id 2: 0.10 per 1000, the $1 minimum needs 10,000
        self.assertIn("5,000 = $4.50", page)   # id 1: 0.90 per 1000
        self.assertNotIn("1,000 = ", page)      # below the smallest quantity of both plans


class MinimumTests(BoostCase):
    def setUp(self):
        super().setUp()
        patch = mock.patch.object(boost, "MIN_USD", Decimal("1"))
        patch.start()
        self.addCleanup(patch.stop)

    def test_direct_purchase_quantity_comes_from_the_minimum_and_the_list_price_stays_true(self):
        self.open_shop("100")
        boost.import_services(self.db, ["1|Followers", "2|Views"])  # id 2: 0.10 per 1000 -> 0.20 with 100 %
        by_id = {e["id"]: e for e in boost.catalogue(self.db)}
        self.assertEqual(by_id[2]["per_1000"], Decimal("0.2"))
        self.assertEqual(boost.money(by_id[2]["per_1000"]), "0.20")
        self.assertEqual((by_id[2]["min_order"], by_id[2]["direct_min"]), (100, 5000))  # 5000 x 0.0002 = $1
        self.assertEqual(by_id[1]["direct_min"], 556)

    def test_a_direct_order_below_the_minimum_is_refused_and_points_to_the_cart(self):
        self.open_shop("100")
        boost.import_services(self.db, ["2|Views"])
        with self.assertRaises(ValueError) as caught:
            boost.create_order(self.db, 2, "https://x.example/a", 1000, self.coin, invoice=self.invoice)
        self.assertIn("cart", str(caught.exception))
        self.assertEqual(self.invoices, [])
        order = boost.create_order(self.db, 2, "https://x.example/a", 5000, self.coin, invoice=self.invoice)
        self.assertEqual(order["usd"], "1.00")

    def test_the_minimum_can_be_set_lower(self):
        self.open_shop("100")
        boost.import_services(self.db, ["2|Views"])
        with mock.patch.object(boost, "MIN_USD", Decimal("0.5")):
            self.assertEqual({e["id"]: e for e in boost.catalogue(self.db)}[2]["direct_min"], 2500)


class RoundingAndLiveTests(BoostCase):
    def test_list_price_rounds_down_from_one_dollar_and_up_below(self):
        self.assertEqual(boost.per_1000("0.7157", "100"), Decimal("1.43"))     # 1.4314 -> 1.43
        self.assertEqual(boost.per_1000("1.999", "0"), Decimal("1.99"))        # never rounded up above $1
        self.assertEqual(boost.per_1000("0.0273", "100"), Decimal("0.0546"))   # below $1 the decimals stay
        self.assertEqual(boost.per_1000("0.013125", "100"), Decimal("0.0263"))  # 0.02625 -> up
        self.assertEqual(boost.sell_price("0.7157", 1000, "100"), Decimal("1.43"))  # shown = charged
        self.assertEqual(boost.sell_price("0.7157", 10000, "100"), Decimal("14.30"))

    def test_services_that_need_to_be_live_are_not_sold(self):
        S = boost.provider_services()
        original = dict(S)
        S[3] = {"name": "TikTok Views [Account must be LIVE]", "category": "TikTok", "rate": Decimal("1"), "min": 10, "max": 1000, "type": "Default", "refill": False}
        S[4] = {"name": "TikTok Lifetime Views", "category": "TikTok", "rate": Decimal("1"), "min": 10, "max": 1000, "type": "Default", "refill": False}
        boost.set_markup(self.db, "0")
        with mock.patch.object(boost, "provider_services", lambda force=False: S):
            added, problems = boost.import_services(self.db, ["3|Live one", "4|Lifetime one", "1|Followers"])
            self.assertEqual(added, 2)
            self.assertIn("needs the account or stream to be live", problems[0])
            self.db.execute("INSERT OR REPLACE INTO boost_services (service_id, label) VALUES (3, 'Sneaked in')")
            self.assertEqual({e["id"] for e in boost.catalogue(self.db)}, {1, 4})


class StorefrontTests(BoostCase):
    def setUp(self):
        super().setUp()
        import web
        self.web = web
        for p in (mock.patch.object(web.shkeeper_api, "available_coins", lambda: [self.coin]),
                  mock.patch.object(web, "DB", os.path.join(self.tmp.name, "t.sqlite3"))):
            p.start()
            self.addCleanup(p.stop)
        boost.import_services(self.db, ["1|TikTok Followers · Basic (no refill)", "2|TikTok Followers · Standard (30-day refill)"])
        boost.set_markup(self.db, "100")

    def test_cards_group_by_platform_and_show_the_starting_price(self):
        page = self.web.boost_landing().decode()
        self.assertIn('<h2 id="h-tiktok">TikTok</h2>', page)
        self.assertIn("Starting from", page)
        self.assertIn("$0.20 <small>per 1000</small>", page)  # id 2: 0.10 x 2
        self.assertIn("2 options", page)

    def test_product_page_has_description_plans_and_form_and_a_default_plan(self):
        page = self.web.boost_product_page("tiktok-followers").decode()
        self.assertIn("Adds followers to a public profile", page)
        self.assertIn("No refund after an order has started", page)
        self.assertEqual(page.count('name="service"'), 2)
        self.assertIn('name="link"', page)
        self.assertIn('value="1" checked', self.web.boost_product_page("tiktok-followers", chosen=1).decode())
        self.assertIn("alert", self.web.boost_product_page("tiktok-followers", "Boom").decode())

    def test_the_admin_can_replace_and_clear_a_description(self):
        db = self.db
        db.execute("INSERT OR REPLACE INTO settings VALUES ('admin_id', '999')")
        db.commit()
        boost.set_description(db, "tiktok-followers", "My own <b>text</b>")
        page = self.web.boost_product_page("tiktok-followers").decode()
        self.assertIn("My own &lt;b&gt;text&lt;/b&gt;", page)  # escaped
        self.assertNotIn("Adds followers to a public profile", page)
        boost.set_description(db, "tiktok-followers", "-")
        self.assertIn("Adds followers to a public profile", self.web.boost_product_page("tiktok-followers").decode())


class CartTests(BoostCase):
    def setUp(self):
        super().setUp()
        boost.import_services(self.db, ["1|TikTok Followers · Basic", "2|TikTok Views · Basic"])  # 0.90 and 0.10 per 1000
        boost.set_markup(self.db, "0")
        self.token = boost.cart_new(self.db)

    def add(self, service, quantity, link="https://www.tiktok.com/@a"):
        boost.cart_add(self.db, self.token, service, link, quantity)

    def test_small_items_combine_to_the_minimum_and_one_payment_covers_all(self):
        self.add(2, 500)   # 0.05
        self.add(2, 500, "https://www.tiktok.com/@b")   # 0.05
        summary = boost.cart_summary(self.db, self.token)
        self.assertEqual((summary["total"], summary["enough"]), (Decimal("0.10"), True))
        grp = boost.cart_checkout(self.db, self.token, self.coin, invoice=self.invoice)
        self.assertEqual(self.invoices[0][0:1] + self.invoices[0][2:], (self.coin, "0.10", "USD"))
        self.assertTrue(self.invoices[0][1].startswith("BG-"))
        lines = boost.group_lines(self.db, grp["group_id"])
        self.assertEqual([l["usd"] for l in lines], ["0.0500", "0.0500"])
        self.assertEqual(boost.cart_summary(self.db, self.token)["lines"], [])  # the cart is empty now
        self.assertEqual(boost.apply_callback(self.db, {"external_id": grp["group_id"], "status": "PAID", "paid": True,
                                                         "fiat": "USD", "balance_fiat": "0.10"}), "paid")
        self.assertEqual(boost.apply_callback(self.db, {"external_id": grp["group_id"], "status": "PAID", "paid": True,
                                                         "fiat": "USD", "balance_fiat": "0.10"}), "duplicate: already paid")
        boost.submit_pending(self.db)
        boost.submit_pending(self.db)
        self.assertEqual(len([c for c in self.provider.calls if c[0] == "add"]), 2)  # each line once
        self.assertEqual({l["status"] for l in boost.group_lines(self.db, grp["group_id"])}, {"SUBMITTED"})

    def test_the_total_is_rounded_up_once_and_never_below_the_sum(self):
        self.add(2, 130)   # 0.013
        self.add(2, 130, "https://www.tiktok.com/@b")  # 0.013
        self.add(1, 100, "https://www.tiktok.com/@c")  # 0.09
        self.assertEqual(boost.cart_summary(self.db, self.token)["total"], Decimal("0.12"))  # 0.116 -> 0.12

    def test_below_the_minimum_the_cart_cannot_be_paid(self):
        self.add(2, 500)
        self.assertFalse(boost.cart_summary(self.db, self.token)["enough"])
        with self.assertRaises(ValueError) as caught:
            boost.cart_checkout(self.db, self.token, self.coin, invoice=self.invoice)
        self.assertIn("minimum", str(caught.exception))
        self.assertEqual(self.invoices, [])
        self.assertEqual(len(boost.cart_summary(self.db, self.token)["lines"]), 1)  # nothing was taken out

    def test_the_same_cart_cannot_be_paid_twice_and_a_failed_invoice_gives_the_items_back(self):
        self.add(1, 1000)
        boost.cart_checkout(self.db, self.token, self.coin, invoice=self.invoice)
        with self.assertRaises(ValueError):
            boost.cart_checkout(self.db, self.token, self.coin, invoice=self.invoice)  # empty now
        self.assertEqual(len(self.invoices), 1)
        self.add(1, 1000)
        def broken(*a):
            raise RuntimeError("shkeeper down")
        with self.assertRaises(RuntimeError):
            boost.cart_checkout(self.db, self.token, self.coin, invoice=broken)
        self.assertEqual(len(boost.cart_summary(self.db, self.token)["lines"]), 1)

    def test_a_cart_checkout_uses_todays_prices_not_a_stored_price(self):
        self.add(1, 1000)   # 0.90 per 1000 at markup 0
        boost.set_markup(self.db, "50")
        self.assertEqual(boost.cart_summary(self.db, self.token)["total"], Decimal("1.35"))
        grp = boost.cart_checkout(self.db, self.token, self.coin, invoice=self.invoice)
        self.assertEqual(grp["usd"], "1.35")

    def test_cart_input_is_validated(self):
        for service, quantity, link in ((99, 1000, "https://x.example/a"), (1, 0, "https://x.example/a"), (1, -5, "https://x.example/a"),
                                        (1, 50 - 1, "https://x.example/a"), (1, 10_000_001, "https://x.example/a"),
                                        (1, 1000, "javascript:alert(1)"), (1, 1000, "https://x.example/ a")):
            with self.assertRaises(ValueError, msg=(service, quantity, link)):
                boost.cart_add(self.db, self.token, service, link, quantity)
        with self.assertRaises(ValueError):
            boost.cart_add(self.db, "x" * 32, 1, "https://x.example/a", 1000)  # a cart that does not exist
        with self.assertRaises(ValueError):
            boost.cart_add(self.db, "../etc/passwd", 1, "https://x.example/a", 1000)
        for i in range(boost.MAX_LINES):
            self.add(1, 100, f"https://x.example/{i}")
        with self.assertRaises(ValueError):
            self.add(1, 100, "https://x.example/one-too-many")

    def test_a_service_that_disappears_blocks_the_checkout_and_old_carts_are_purged(self):
        self.add(1, 1000)
        boost.remove_service(self.db, 1)
        summary = boost.cart_summary(self.db, self.token)
        self.assertFalse(summary["ok"])
        with self.assertRaises(ValueError):
            boost.cart_checkout(self.db, self.token, self.coin, invoice=self.invoice)
        self.assertEqual(self.invoices, [])
        boost.cart_purge(self.db, now=int(time.time()) + 8 * 86400)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM boost_cart_lines").fetchone()[0], 0)

    def test_only_the_owner_token_can_remove_a_line(self):
        self.add(1, 1000)
        line = boost.cart_summary(self.db, self.token)["lines"][0]["id"]
        other = boost.cart_new(self.db)
        self.assertFalse(boost.cart_remove(self.db, other, line))
        self.assertTrue(boost.cart_remove(self.db, self.token, line))


class PriceManipulationTests(BoostCase):
    def setUp(self):
        super().setUp()
        boost.import_services(self.db, ["1|TikTok Followers · Basic"])
        boost.set_markup(self.db, "0")

    def paid(self, grp_or_order_id, usd, **extra):
        payload = {"external_id": grp_or_order_id, "status": "PAID", "paid": True, "fiat": "USD", "balance_fiat": usd}
        payload.update(extra)
        return boost.apply_callback(self.db, payload)

    def test_underpaying_by_five_percent_is_not_accepted_as_paid(self):
        order = self.order(1000)   # $0.90 -> 0.90
        self.assertTrue(self.paid(order["order_id"], "0.855").startswith("review"))  # 95 %: Shkeeper says PAID, we do not
        self.assertEqual(boost.order(self.db, order["order_id"])["status"], "REVIEW")
        boost.submit_pending(self.db)
        self.assertEqual([c for c in self.provider.calls if c[0] == "add"], [])
        self.assertEqual(self.paid(order["order_id"], "0.90"), "paid")  # the rest arrives: now it counts

    def test_wrong_currency_and_garbage_amounts_never_pay(self):
        order = self.order(1000)
        for extra in ({"fiat": "EUR"}, {"fiat": "usd"}, {"balance_fiat": "abc"}, {"balance_fiat": "NaN"}, {"balance_fiat": "-5"},
                      {"balance_fiat": None}, {"paid": "yes"}):
            self.assertNotEqual(self.paid(order["order_id"], "0.90", **extra), "paid", msg=extra)
        self.assertNotEqual(boost.order(self.db, order["order_id"])["status"], "PAID")

    def test_a_raised_provider_price_holds_the_order_instead_of_selling_at_a_loss(self):
        order = self.order(1000)   # paid $0.90 for cost 0.90
        self.assertEqual(self.paid(order["order_id"], "0.90"), "paid")
        boost._cache.update(at=0.0, services={})
        SERVICES[0]["rate"] = "1.50"
        try:
            boost.submit_pending(self.db)
        finally:
            SERVICES[0]["rate"] = "0.90"
        row = boost.order(self.db, order["order_id"])
        self.assertEqual(row["status"], "SUBMIT_FAILED")
        self.assertIn("above the sale price", row["provider_error"])
        self.assertEqual([c for c in self.provider.calls if c[0] == "add"], [])
        self.assertEqual(boost.admin_alerts(self.db)[0][1], "SUBMIT_FAILED")

    def test_free_negative_or_nonsensical_provider_services_are_never_sold(self):
        boost._cache.update(at=0.0, services={})
        original = list(SERVICES)
        SERVICES.extend([dict(SERVICES[0], service=7, rate="0"), dict(SERVICES[0], service=8, rate="-1"),
                         dict(SERVICES[0], service=9, rate="1", min="500", max="100"), dict(SERVICES[0], service=10, rate="NaN")])
        try:
            live = boost.provider_services(force=True)
        finally:
            SERVICES[:] = original
        self.assertEqual(sorted(live), [1, 2])

    def test_quantity_input_is_ascii_digits_only(self):
        for text in ("-5", "+5", "1e3", "1.5", "0x10", " 12", "١٢٣", "１２３", "", "1234567890", "12 3"):
            self.assertIsNone(boost.QTY_RE.fullmatch(text), msg=text)
        for text in ("1", "1000", "999999999"):
            self.assertIsNotNone(boost.QTY_RE.fullmatch(text))

    def test_a_cart_payment_below_its_total_does_not_start_any_line(self):
        token = boost.cart_new(self.db)
        boost.cart_add(self.db, token, 1, "https://x.example/a", 1000)
        grp = boost.cart_checkout(self.db, token, self.coin, invoice=self.invoice)
        self.assertTrue(self.paid(grp["group_id"], "0.50").startswith("review"))
        boost.submit_pending(self.db)
        self.assertEqual([c for c in self.provider.calls if c[0] == "add"], [])
        self.assertEqual(boost.admin_alerts(self.db)[0][1], "REVIEW")
        self.assertEqual(self.paid(grp["group_id"], "0.90"), "paid")


class HttpTests(BoostCase):
    """The real request handler on a local port: host routing, cart cookie, origin check, prices from the server only."""

    def setUp(self):
        super().setUp()
        import http.client
        import threading
        import web
        from http.server import ThreadingHTTPServer
        self.http, self.web = http.client, web
        boost.import_services(self.db, ["1|TikTok Followers · Basic", "2|TikTok Views · Basic"])
        boost.set_markup(self.db, "0")
        self.db.commit()
        for p in (mock.patch.object(web.shkeeper_api, "available_coins", lambda: [self.coin]),
                  mock.patch.object(web.shkeeper_api, "create_invoice", lambda c, i, a, fiat=None: self.invoice(c, i, a, fiat)),
                  mock.patch.object(web, "DB", os.path.join(self.tmp.name, "t.sqlite3")), mock.patch.object(web, "BOOST_HOST", "boost.test"),
                  mock.patch.object(web, "_rate", {})):
            p.start()
            self.addCleanup(p.stop)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.server_close)

    def request(self, method, path, body=None, headers=None, host="boost.test"):
        conn = self.http.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        conn.request(method, path, body, {"Host": host, "Content-Type": "application/x-www-form-urlencoded", **(headers or {})})
        response = conn.getresponse()
        data = response.read().decode()
        out = (response.status, {k.lower(): v for k, v in response.getheaders()}, data)
        conn.close()
        return out

    def test_a_client_cannot_set_the_price_or_use_odd_numbers(self):
        base = "service=1&link=https%3A%2F%2Ftiktok.com%2F%40a&coin=" + self.coin + "&action=buy"
        status, headers, _ = self.request("POST", "/order", base + "&quantity=1000&usd=0.01&price=0.01&amount=0.01&total=0.01&cost=0")
        self.assertEqual(status, 303)
        self.assertEqual(self.db.execute("SELECT usd FROM boost_orders").fetchone()[0], "0.90")  # the server's price, nothing else
        for quantity in ("-5", "0", "1e3", "1.5", "%EF%BC%91%EF%BC%90%EF%BC%90%EF%BC%90", "99999999999999999999", "abc", ""):
            status, _, _ = self.request("POST", "/order", base + "&quantity=" + quantity)
            self.assertEqual(status, 400, msg=quantity)

    def test_cart_flow_over_http_with_the_cookie(self):
        form = "service=2&link=https%3A%2F%2Ftiktok.com%2F%40a&quantity=500&action=cart"
        status, headers, _ = self.request("POST", "/order", form)
        self.assertEqual((status, headers["location"]), (303, "/cart"))
        cookie = headers["set-cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Lax", cookie)
        jar = {"Cookie": cookie.split(";")[0]}
        self.request("POST", "/order", form.replace("%40a", "%40b"), jar)
        status, _, page = self.request("GET", "/cart", headers=jar)
        self.assertEqual(status, 200)
        self.assertIn("$0.10", page)
        status, headers, _ = self.request("POST", "/cart/checkout", "coin=" + self.coin, jar)
        self.assertEqual(status, 303)
        status, _, order_page = self.request("GET", headers["location"])
        self.assertIn(self.invoices[-1][1], order_page)   # the BG id
        self.assertEqual(self.invoices[-1][2], "0.10")
        # without the cookie nobody else sees or pays this cart
        status, _, other = self.request("GET", "/cart")
        self.assertIn("Your cart is empty", other)

    def test_a_forged_cookie_and_a_foreign_origin_do_nothing(self):
        forged = {"Cookie": "boost_cart=" + "A" * 32}
        status, _, _ = self.request("POST", "/order", "service=2&link=https%3A%2F%2Ftiktok.com%2F%40a&quantity=500&action=cart", forged)
        self.assertEqual(status, 303)  # a new cart is made, the guessed token is not adopted
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM boost_cart_lines WHERE cart_token=?", ("A" * 32,)).fetchone()[0], 0)
        form = "service=1&link=https%3A%2F%2Ftiktok.com%2F%40a&quantity=1000&coin=" + self.coin + "&action=buy"
        status, _, _ = self.request("POST", "/order", form, {"Origin": "https://evil.example"})
        self.assertEqual(status, 403)
        status, _, _ = self.request("POST", "/order", form, {"Origin": "null"})
        self.assertEqual(status, 403)
        status, _, _ = self.request("POST", "/order", form, {"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(status, 403)
        status, _, _ = self.request("POST", "/order", form, {"Sec-Fetch-Site": "same-site"})
        self.assertEqual(status, 403)
        status, _, _ = self.request("POST", "/order", form, {"Origin": "null", "Sec-Fetch-Site": "same-origin"})
        self.assertEqual(status, 303)
        status, _, _ = self.request("POST", "/order", form, {"Origin": "https://boost.test"})
        self.assertEqual(status, 303)
        status, _, _ = self.request("POST", "/cart/checkout", "coin=" + self.coin, {"Origin": "https://evil.example"})
        self.assertEqual(status, 403)

    def test_the_main_site_does_not_serve_the_boost_cart(self):
        status, _, _ = self.request("GET", "/cart", host="adeleai.org")
        self.assertEqual(status, 404)
        status, _, _ = self.request("POST", "/cart/checkout", "coin=BTC", host="adeleai.org")
        self.assertEqual(status, 404)

    def test_rate_limits_apply_to_orders_and_to_the_cart(self):
        form = "service=1&link=https%3A%2F%2Ftiktok.com%2F%40a&quantity=1000&coin=" + self.coin + "&action=buy"
        codes = [self.request("POST", "/order", form)[0] for _ in range(self.web.ORDERS_PER_IP_PER_HOUR + 2)]
        self.assertEqual(codes[:self.web.ORDERS_PER_IP_PER_HOUR], [303] * self.web.ORDERS_PER_IP_PER_HOUR)
        self.assertEqual(codes[-1], 429)


class QuantityCapTests(BoostCase):
    def test_the_largest_line_is_capped_whatever_the_provider_says(self):
        boost._cache.update(at=0.0, services={})
        original = dict(SERVICES[1])
        SERVICES[1]["max"] = "2147483647"
        try:
            boost.import_services(self.db, ["2|TikTok Views · Basic"])
            boost.set_markup(self.db, "0")
            self.assertEqual(boost.catalogue(self.db)[0]["max"], boost.MAX_QTY)
            with self.assertRaises(ValueError):
                boost.create_order(self.db, 2, "https://x.example/a", boost.MAX_QTY + 1, self.coin, invoice=self.invoice)
        finally:
            SERVICES[1].clear()
            SERVICES[1].update(original)


class BalanceTests(BoostCase):
    def setUp(self):
        super().setUp()
        boost.import_services(self.db, ["1|TikTok Followers · Basic"])  # 0.90 per 1000
        boost.set_markup(self.db, "0")

    def test_open_orders_reserve_balance_so_the_provider_account_cannot_be_oversold(self):
        self.provider.balance = "1.50"
        first = self.order(1000)                      # cost 0.90, free was 1.50
        with self.assertRaises(ValueError):           # free is now 0.60
            self.order(1000)
        self.assertEqual(len(self.invoices), 1)
        self.assertEqual(boost.committed_cost(self.db), Decimal("0.9000"))
        later = int(time.time()) + cfg.ORDER_TTL + 5   # the unpaid price window is over: the reservation is released
        self.assertEqual(boost.committed_cost(self.db, later), Decimal("0"))
        self.pay(first)
        self.assertEqual(boost.committed_cost(self.db, later), Decimal("0.9000"))  # paid but not placed yet: still reserved
        boost.submit_pending(self.db)
        self.assertEqual(boost.committed_cost(self.db, later), Decimal("0"))      # placed: the provider balance has dropped

    def test_a_reserve_can_be_kept_back(self):
        self.provider.balance = "1.50"
        with mock.patch.object(boost, "RESERVE_USD", Decimal("1")):
            with self.assertRaises(ValueError):
                self.order(1000)
        self.order(1000)

    def test_the_admin_is_warned_once_when_the_free_balance_is_low_and_again_only_after_a_top_up(self):
        self.provider.balance = "4"
        self.assertIn("balance is low", boost.balance_alert(self.db, now=1000))
        self.assertIn("balance is low", boost.balance_alert(self.db, now=1400))     # not delivered yet: offered again
        boost.balance_alert_sent(self.db, now=1400)
        self.assertIsNone(boost.balance_alert(self.db, now=2000))                   # delivered: nothing new
        self.provider.balance = "50"
        self.assertIsNone(boost.balance_alert(self.db, now=3000))                   # topped up
        self.provider.balance = "4"
        self.assertIn("balance is low", boost.balance_alert(self.db, now=4000))     # low again: a new warning
        calls = len([c for c in self.provider.calls if c[0] == "balance"])
        boost.balance_alert(self.db, now=4100)
        self.assertEqual(len([c for c in self.provider.calls if c[0] == "balance"]), calls)  # the provider is asked every 5 minutes at most

    def test_the_warning_level_is_set_by_the_admin(self):
        self.provider.balance = "30"
        self.assertIsNone(boost.balance_alert(self.db, now=1000))                   # default level is 10
        boost.set_low_balance(self.db, "40")
        self.assertIn("warning level $40.00", boost.balance_alert(self.db, now=5000))
        with self.assertRaises(ValueError):
            boost.set_low_balance(self.db, "-1")

    def test_orders_refused_for_lack_of_funds_are_queued_again_once_the_balance_can_pay(self):
        order = self.order(1000)
        self.pay(order)
        self.provider.add_result = boost.ProviderError("Not enough funds on balance")
        boost.submit_pending(self.db)
        self.assertEqual(boost.order(self.db, order["order_id"])["status"], "SUBMIT_FAILED")
        self.provider.balance = "0.10"
        boost.requeue_funds_failures(self.db)
        self.assertEqual(boost.order(self.db, order["order_id"])["status"], "SUBMIT_FAILED")  # still too little
        self.provider.balance = "20"
        self.provider.add_result = {"order": 31}
        boost.requeue_funds_failures(self.db)
        boost.submit_pending(self.db)
        self.assertEqual(boost.order(self.db, order["order_id"])["status"], "SUBMITTED")
        self.assertEqual(len([c for c in self.provider.calls if c[0] == "add"]), 2)

    def test_other_provider_errors_are_never_retried_automatically(self):
        order = self.order(1000)
        self.pay(order)
        self.provider.add_result = boost.ProviderError("Incorrect link")
        boost.submit_pending(self.db)
        self.provider.balance = "999"
        boost.requeue_funds_failures(self.db)
        self.assertEqual(boost.order(self.db, order["order_id"])["status"], "SUBMIT_FAILED")


class BalanceBotTests(BoostCase):
    def setUp(self):
        super().setUp()
        self.sent = []
        patch = mock.patch.object(bot, "send", lambda chat, text, markup=None: self.sent.append((chat, text)))
        patch.start()
        self.addCleanup(patch.stop)
        for ddl in ("support_pending (user_id INTEGER PRIMARY KEY)", "admin_post_mode (user_id INTEGER PRIMARY KEY)",
                    "support_messages (message_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL)"):
            self.db.execute("CREATE TABLE IF NOT EXISTS " + ddl)
        self.db.execute("INSERT OR REPLACE INTO settings VALUES ('admin_id', '999')")
        self.db.commit()
        boost.import_services(self.db, ["1|TikTok Followers · Basic"])
        boost.set_markup(self.db, "0")

    def say(self, text, user=999):
        bot.handle({"message": {"chat": {"type": "private"}, "from": {"id": user}, "message_id": 1, "text": text}}, self.db)
        return self.sent[-1][1]

    def test_status_shows_free_balance_and_the_level_can_be_changed(self):
        self.provider.balance = "25"
        self.assertIn("free: $25.00", self.say("/boost"))
        self.assertIn("warned when the free balance drops below $40.00", self.say("/boost lowbalance 40"))

    def test_the_background_task_sends_the_low_balance_warning_once(self):
        self.provider.balance = "3"
        bot.notify_boost(self.db)
        bot.notify_boost(self.db)
        warnings = [t for c, t in self.sent if "balance is low" in t]
        self.assertEqual(len(warnings), 1)


class FixedPriceTests(BoostCase):
    def setUp(self):
        super().setUp()
        boost.import_services(self.db, ["1|TikTok Followers · Basic"])  # 0.90 per 1000 at the provider
        boost.set_markup(self.db, "100")

    def test_a_fixed_price_replaces_the_markup_for_one_service_only(self):
        boost.import_services(self.db, ["2|TikTok Views · Basic"])
        self.assertTrue(boost.set_price(self.db, 1, "1.5"))
        by_id = {e["id"]: e for e in boost.catalogue(self.db)}
        self.assertEqual(by_id[1]["per_1000"], Decimal("1.5"))      # fixed
        self.assertEqual(by_id[2]["per_1000"], Decimal("0.2"))      # still rate plus 100 %
        order = self.order(1000)
        self.assertEqual(order["usd"], "1.50")

    def test_a_fixed_price_below_the_provider_price_is_refused(self):
        for text in ("0.89", "0", "-1", "abc", "NaN"):
            with self.assertRaises((ValueError, ArithmeticError), msg=text):
                boost.set_price(self.db, 1, text)
        self.assertTrue(boost.set_price(self.db, 1, "0.90"))        # at cost is allowed, below is not

    def test_the_price_survives_a_new_import_and_can_be_cleared(self):
        boost.set_price(self.db, 1, "1.2")
        boost.import_services(self.db, ["1|TikTok Followers · Renamed"])
        self.assertEqual(boost.catalogue(self.db)[0]["per_1000"], Decimal("1.2"))
        self.assertTrue(boost.set_price(self.db, 1, "-"))
        self.assertEqual(boost.catalogue(self.db)[0]["per_1000"], Decimal("1.80"))

    def test_when_the_provider_raises_its_price_above_the_fixed_price_the_markup_applies_again(self):
        boost.set_price(self.db, 1, "1.0")
        boost._cache.update(at=0.0, services={})
        SERVICES[0]["rate"] = "1.20"
        try:
            self.assertEqual(boost.catalogue(self.db)[0]["per_1000"], Decimal("2.40"))   # never sold below cost
        finally:
            SERVICES[0]["rate"] = "0.90"

    def test_the_admin_sets_the_price_in_the_bot(self):
        sent = []
        with mock.patch.object(bot, "send", lambda chat, text, markup=None: sent.append(text)):
            for ddl in ("support_pending (user_id INTEGER PRIMARY KEY)", "admin_post_mode (user_id INTEGER PRIMARY KEY)",
                        "support_messages (message_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL)"):
                self.db.execute("CREATE TABLE IF NOT EXISTS " + ddl)
            self.db.execute("INSERT OR REPLACE INTO settings VALUES ('admin_id', '999')")
            self.db.commit()
            def say(text):
                bot.handle({"message": {"chat": {"type": "private"}, "from": {"id": 999}, "message_id": 1, "text": text}}, self.db)
                return sent[-1]
            self.assertIn("now sold at $1.20 per 1000", say("/boost price 1 1.2"))
            self.assertIn("(fixed)", say("/boost"))
            self.assertIn("below the provider's price", say("/boost price 1 0.5"))
            self.assertIn("removed", say("/boost price 1 -"))
            self.assertIn("not in the list", say("/boost price 99 1"))


class BanTests(BoostCase):
    def setUp(self):
        super().setUp()
        import bot_boost
        self.bb = bot_boost
        bot_boost.init_db(self.db)
        self.db.execute("INSERT OR REPLACE INTO settings VALUES ('admin_id', '999')")
        self.db.commit()
        self.out, self.next_id = [], 100
        def send(chat, text):
            self.next_id += 1
            self.out.append((chat, text))
            return {"message_id": self.next_id}
        self.send = send
        bot_boost._recent.clear()

    def say(self, user, text, reply_to=None):
        message = {"chat": {"type": "private"}, "from": {"id": user}, "text": text}
        if reply_to:
            message["reply_to_message"] = {"message_id": reply_to}
        self.bb.handle({"message": message}, self.db, self.send, now=1000)
        return self.out[-1] if self.out else None

    def test_a_banned_customer_gets_no_answer_and_reaches_nobody(self):
        self.say(5, "Quero pagar com a Nubank")
        forwarded_id = self.next_id - 1
        self.assertIn("Banned 5", self.say(999, "/ban", reply_to=forwarded_id)[1])     # as a reply to the forwarded message
        sent_before = len(self.out)
        self.say(5, "0,28")
        self.say(5, "/start")
        self.say(5, "/status BO-0123456789ABCDEF")
        self.assertEqual(len(self.out), sent_before)                                    # silence: nothing sent, nothing forwarded
        self.assertIn("Banned: 5", self.say(999, "/banned")[1])
        self.assertIn("Unbanned 5", self.say(999, "/unban 5")[1])
        self.assertIn("Social media boosts", self.say(5, "/start")[1])                  # works again

    def test_only_the_admin_can_ban_and_the_admin_cannot_ban_themselves(self):
        self.say(6, "/ban 7")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM boost_banned").fetchone()[0], 0)
        self.assertIn("That is you", self.say(999, "/ban 999")[1])
        self.assertIn("Usage", self.say(999, "/ban abc")[1])
        self.assertIn("Banned 12345", self.say(999, "/ban 12345")[1])
        self.assertIn("Nobody is banned", (self.say(999, "/unban 12345"), self.say(999, "/banned"))[1][1])
