"""Social media boost shop (own subdomain): a curated list of Bulk Medya services, paid through Shkeeper.

Provider API (https://bulkmedya.org/api/v2, from the provider's developer guide): POST with key + action.
  services -> list of {service, name, category, rate (USD per 1000), min, max, refill, cancel}
  add      -> {"order": id}            status -> {charge, start_count, status, remains, currency}
  balance  -> {"balance", "currency"}  errors come as {"error": "..."}

The shop sells only the services you add with /boost add. Customers pay in crypto (Shkeeper, fiat USD); after the
payment is confirmed the order is placed at the provider exactly once. Anything unclear (timeout while placing the
order, provider error, cancelled or partial delivery) is handed to the admin instead of being retried blindly.
"""
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen

import payment_config as cfg

log = logging.getLogger("boost")

API_URL = os.environ.get("BOOST_API_URL", "https://bulkmedya.org/api/v2")
API_KEY = os.environ.get("BOOST_API_KEY", "")
FIAT = "USD"
# Smallest payment: a single order must reach it to be bought directly, smaller items are combined in the cart.
MIN_USD = Decimal(os.environ.get("BOOST_MIN_USD", "0.10"))
ORDER_ID_RE = re.compile(r"(?:BO|BG)-[0-9A-F]{16}")
BO_RE = re.compile(r"BO-[0-9A-F]{16}")
BG_RE = re.compile(r"BG-[0-9A-F]{16}")
QTY_RE = re.compile(r"[0-9]{1,9}")  # ASCII digits only: no signs, no decimals, no look-alike digits of other scripts
MAX_LINES = 20
# Balance that is never promised to customers (fees, rounding, a margin for rate changes).
RESERVE_USD = Decimal(os.environ.get("BOOST_BALANCE_RESERVE", "0"))
DEFAULT_LOW_BALANCE = Decimal("10")
FUNDS_RE = re.compile(r"(not enough|insufficient|low).{0,30}(fund|balance|credit)|(fund|balance|credit).{0,30}(not enough|insufficient|low)", re.I)
MAX_QTY = 100_000_000  # no single line is larger, whatever limit the provider lists
# Share of the price that must have arrived. Shkeeper itself marks an invoice paid at 95 %, which would be a 5 % discount.
MIN_PAID_RATIO = Decimal(os.environ.get("BOOST_MIN_PAID_RATIO", "0.99"))
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{32}")
UA = "AdeleAIShop/1.0"
MAX_RESPONSE = 40_000_000  # the full service list of a large panel is several megabytes
TERMINAL = ("Completed", "Canceled", "Cancelled", "Partial", "Refunded")
UNPAID = ("NEW", "PENDING", "PARTIAL", "REVIEW", "FAILED")
GROUP_COLUMNS = ("group_id", "token", "usd", "cost", "crypto", "address", "amount_crypto", "status", "created", "expires",
                 "paid_at")
COLUMNS = ("order_id", "token", "service_id", "label", "link", "quantity", "usd", "cost", "crypto", "address",
           "amount_crypto", "status", "created", "expires", "paid_at", "provider_order", "provider_status", "remains",
           "provider_error", "last_check", "alerted", "group_id")


class ProviderError(RuntimeError):
    """The provider answered and said no: nothing was ordered."""


class ProviderUnreachable(ProviderError):
    """No usable answer (timeout, HTTP error, garbage). An order may or may not exist at the provider."""


def enabled():
    return bool(API_KEY)


def _call(action, **params):
    body = urlencode({"key": API_KEY, "action": action, **params}).encode("utf-8")
    request = Request(API_URL, data=body, headers={"User-Agent": UA, "Accept": "application/json"})
    try:
        with urlopen(request, timeout=25) as response:
            result = json.loads(response.read(MAX_RESPONSE))
    except Exception as exc:
        raise ProviderUnreachable(f"{action}: {exc!r}") from exc
    if isinstance(result, dict) and result.get("error"):
        raise ProviderError(str(result["error"])[:200])
    return result


_cache = {"at": 0.0, "services": {}}


def provider_services(force=False):
    """All provider services as {id: {...}}; cached for ten minutes."""
    now = time.monotonic()
    if not force and _cache["services"] and now - _cache["at"] < 600:
        return _cache["services"]
    services = {}
    for entry in _call("services"):
        try:
            services[int(entry["service"])] = {
                "name": str(entry.get("name", ""))[:120], "category": str(entry.get("category", ""))[:80],
                "rate": Decimal(str(entry["rate"])), "min": int(entry["min"]), "max": int(entry["max"]),
                "type": str(entry.get("type", "")), "refill": bool(entry.get("refill"))}
            info = services[int(entry["service"])]
            if not (info["rate"].is_finite() and info["rate"] > 0 and 1 <= info["min"] <= info["max"]):
                del services[int(entry["service"])]  # a free, negative or nonsensical service is never sold
        except (KeyError, TypeError, ValueError, InvalidOperation):
            continue
    _cache.update(at=now, services=services)
    return services


def provider_balance():
    result = _call("balance")
    if str(result.get("currency", "USD")).upper() != "USD":
        raise ProviderError("provider balance is not in USD")
    return Decimal(str(result["balance"]))


def init_db(db):
    db.execute("CREATE TABLE IF NOT EXISTS boost_services (service_id INTEGER PRIMARY KEY, label TEXT NOT NULL, price TEXT)")
    try:
        db.execute("ALTER TABLE boost_services ADD COLUMN price TEXT")  # a fixed price per 1000 that replaces the markup
    except sqlite3.OperationalError:
        pass
    db.execute("""CREATE TABLE IF NOT EXISTS boost_orders (
        order_id TEXT PRIMARY KEY, token TEXT NOT NULL UNIQUE, service_id INTEGER NOT NULL, label TEXT NOT NULL,
        link TEXT NOT NULL, quantity INTEGER NOT NULL, usd TEXT NOT NULL, cost TEXT NOT NULL, crypto TEXT NOT NULL,
        address TEXT, amount_crypto TEXT, status TEXT NOT NULL, created INTEGER NOT NULL, expires INTEGER NOT NULL,
        paid_at INTEGER, provider_order INTEGER, provider_status TEXT, remains TEXT, provider_error TEXT,
        last_check INTEGER NOT NULL DEFAULT 0, alerted TEXT NOT NULL DEFAULT '', last_callback TEXT, group_id TEXT)""")
    try:
        db.execute("ALTER TABLE boost_orders ADD COLUMN group_id TEXT")
    except sqlite3.OperationalError:
        pass  # the column exists already
    db.execute("CREATE INDEX IF NOT EXISTS boost_orders_status ON boost_orders (status)")
    db.execute("CREATE INDEX IF NOT EXISTS boost_orders_group ON boost_orders (group_id)")
    # A cart is paid with one invoice (a group); every line of it becomes a boost_orders row that is placed on its own.
    db.execute("""CREATE TABLE IF NOT EXISTS boost_groups (
        group_id TEXT PRIMARY KEY, token TEXT NOT NULL UNIQUE, usd TEXT NOT NULL, cost TEXT NOT NULL, crypto TEXT NOT NULL,
        address TEXT, amount_crypto TEXT, status TEXT NOT NULL, created INTEGER NOT NULL, expires INTEGER NOT NULL,
        paid_at INTEGER, last_callback TEXT, alerted TEXT NOT NULL DEFAULT '')""")
    db.execute("CREATE TABLE IF NOT EXISTS boost_carts (token TEXT PRIMARY KEY, created INTEGER NOT NULL, updated INTEGER NOT NULL)")
    db.execute("""CREATE TABLE IF NOT EXISTS boost_cart_lines (
        id INTEGER PRIMARY KEY AUTOINCREMENT, cart_token TEXT NOT NULL, service_id INTEGER NOT NULL, link TEXT NOT NULL,
        quantity INTEGER NOT NULL, created INTEGER NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS boost_cart_lines_cart ON boost_cart_lines (cart_token)")


# ---- catalogue and prices ----------------------------------------------------------------------------------------

def get_markup(db):
    row = db.execute("SELECT value FROM settings WHERE key='boost_markup'").fetchone()
    try:
        return Decimal(row[0]) if row else None
    except InvalidOperation:
        return None


def set_markup(db, percent):
    value = Decimal(str(percent))
    if not value.is_finite() or value < 0 or value > 1000:
        raise ValueError("markup must be between 0 and 1000 percent")
    with db:
        db.execute("INSERT OR REPLACE INTO settings VALUES ('boost_markup', ?)", (str(value),))


def per_1000(rate, markup, fixed=None):
    """The list price per 1000 units, exactly what a customer is charged per 1000. From $1 up it is rounded down to the
    cent (1.4314 -> 1.43); below $1 it keeps up to four decimals, rounded up (0.02625 -> 0.0263)."""
    if fixed is not None:
        return Decimal(fixed).quantize(Decimal("0.0001"), rounding=ROUND_CEILING)
    value = Decimal(rate) * (1 + Decimal(markup) / 100)
    if value >= 1:
        return value.quantize(Decimal("0.01"), rounding=ROUND_FLOOR)
    return value.quantize(Decimal("0.0001"), rounding=ROUND_CEILING)


def raw_price(rate, quantity, markup, fixed=None):
    """Customer price in USD (rounded up to the cent) for `quantity` units at the list price, no minimum."""
    return (per_1000(rate, markup, fixed) * quantity / 1000).quantize(Decimal("0.01"), rounding=ROUND_CEILING)


def sell_price(rate, quantity, markup, fixed=None):
    """What the customer pays: the raw price, but never less than the minimum order total."""
    return max(MIN_USD, raw_price(rate, quantity, markup, fixed)).quantize(Decimal("0.01"))


def line_price(rate, quantity, markup, fixed=None):
    """Exact price of a line (not rounded to the cent). Carts add exact line prices and round the sum up once."""
    return per_1000(rate, markup, fixed) * quantity / 1000


def cents_up(value):
    return Decimal(value).quantize(Decimal("0.01"), rounding=ROUND_CEILING)


def min_quantity(rate, markup, service_min, fixed=None):
    """Smallest quantity that reaches the minimum order total on its own (direct purchase), at least the provider's minimum."""
    unit = per_1000(rate, markup, fixed) / 1000
    if unit <= 0:
        return service_min
    return max(service_min, int((MIN_USD / unit).to_integral_value(rounding=ROUND_CEILING)))


def money(value):
    """Decimal as plain text with at least two decimals and no further trailing zeros: 1.1250 -> 1.125, 100 -> 100.00."""
    text = format(Decimal(value).normalize(), "f")
    whole, _, fraction = text.partition(".")
    return f"{whole}.{fraction.ljust(2, '0')}"


def add_service(db, service_id, label=None):
    info = provider_services(force=True).get(int(service_id))
    if info is None:
        raise ValueError("the provider has no service with this id")
    with db:
        db.execute("INSERT INTO boost_services (service_id, label) VALUES (?, ?) ON CONFLICT(service_id) DO UPDATE SET label=excluded.label",
                   (int(service_id), (label or info["name"])[:80]))
    return info


def set_price(db, service_id, usd_per_1000):
    """Sell one service at a fixed price per 1000 instead of rate plus markup. Refused below the provider's price. '-' clears it."""
    if str(usd_per_1000).strip() == "-":
        with db:
            return db.execute("UPDATE boost_services SET price=NULL WHERE service_id=?", (int(service_id),)).rowcount == 1
    value = Decimal(str(usd_per_1000))
    info = provider_services().get(int(service_id))
    if not value.is_finite() or value <= 0 or value > 100000:
        raise ValueError("the price must be a positive number of dollars per 1000")
    if info is not None and value < info["rate"]:
        raise ValueError(f"${money(value)} is below the provider's price of ${money(info['rate'])} per 1000")
    with db:
        return db.execute("UPDATE boost_services SET price=? WHERE service_id=?", (str(value), int(service_id))).rowcount == 1


LIVE_RE = re.compile(r"\blive\b", re.I)


def needs_live(info):
    """True for services that only work while the account or stream is live; they are not sold."""
    return bool(LIVE_RE.search(f"{info['name']} {info['category']}"))


def import_services(db, lines):
    """Add many services from lines of `id|label` (label optional; blank lines and # comments are skipped).
    Returns (added, problems). Existing entries are updated; unknown ids are reported and skipped."""
    live = provider_services(force=True)
    added, problems = 0, []
    with db:
        for number, raw in enumerate(lines, 1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            ident, _, label = line.partition("|")
            if not ident.strip().isdigit() or int(ident) not in live:
                problems.append(f"line {number}: no provider service {ident.strip()!r}")
                continue
            if needs_live(live[int(ident)]):
                problems.append(f"line {number}: service {int(ident)} needs the account or stream to be live, not added")
                continue
            db.execute("INSERT INTO boost_services (service_id, label) VALUES (?, ?) ON CONFLICT(service_id) DO UPDATE SET label=excluded.label",
                       (int(ident), (label.strip() or live[int(ident)]["name"])[:80]))
            added += 1
    return added, problems


def remove_service(db, service_id):
    with db:
        return db.execute("DELETE FROM boost_services WHERE service_id=?", (int(service_id),)).rowcount == 1


def catalogue(db):
    """Curated services joined with the provider's current rate, limits and the markup. Services the provider no
    longer lists are left out. Raises ProviderError when the provider cannot be reached."""
    markup = get_markup(db)
    live = provider_services()
    out = []
    for service_id, label, fixed in db.execute("SELECT service_id, label, price FROM boost_services ORDER BY service_id"):
        info = live.get(service_id)
        if fixed is not None and info is not None and Decimal(fixed) < info["rate"]:
            fixed = None  # the provider raised its price above the fixed price: fall back to rate plus markup, never sell below cost
        if info and not needs_live(info):
            out.append({"id": service_id, "label": label, "category": info["category"], "rate": info["rate"], "min": info["min"], "max": min(info["max"], MAX_QTY),
                        "per_1000": None if markup is None else per_1000(info["rate"], markup, fixed),
                        "fixed": fixed,
                        "min_order": info["min"],
                        "direct_min": info["min"] if markup is None else min_quantity(info["rate"], markup, info["min"], fixed),
                        "markup": markup})
    return out


def closed_reason(db):
    if not enabled():
        return "The shop is not configured yet."
    if not cfg.shkeeper_enabled():
        return "Payments are not available right now."
    if get_markup(db) is None:
        return "The shop is not open yet."
    if db.execute("SELECT COUNT(*) FROM boost_services").fetchone()[0] == 0:
        return "No services are available yet."
    return None


def validate_link(link):
    link = (link or "").strip()
    parts = urlparse(link)
    if (not 8 <= len(link) <= 300 or parts.scheme not in ("http", "https") or not parts.netloc
            or any(ord(ch) < 33 for ch in link)):
        raise ValueError("Enter the full link, starting with https://")
    return link


# ---- storefront: products are the groups of the labels ("TikTok Followers · Basic" belongs to "TikTok Followers") ------

PLATFORM_ORDER = ["TikTok", "Instagram", "YouTube", "Telegram"]
DEFAULT_TEXT = {
    "followers": ("Adds followers to a public profile.",
                  ["Delivery starts shortly after your payment is confirmed and runs in the background.",
                   "Larger orders take longer. The order page shows the progress.",
                   "Followers can drop over time. Plans with refill replace drops during the refill period named in the plan."]),
    "subscribers": ("Adds subscribers to a public channel.",
                    ["Delivery starts shortly after your payment is confirmed and runs in the background.",
                     "Larger orders take longer. The order page shows the progress.",
                     "Subscribers can drop over time. Plans with refill replace drops during the refill period named in the plan."]),
    "members": ("Adds members to a public channel or group.",
                ["Delivery starts shortly after your payment is confirmed and runs in the background.",
                 "Larger orders take longer. The order page shows the progress.",
                 "Members can drop over time. Plans with refill replace drops during the refill period named in the plan."]),
    "likes": ("Adds likes to a public post or video.",
              ["Use the link of the single post or video, not the profile.",
               "Delivery starts shortly after your payment is confirmed.",
               "Likes can drop over time. Plans with refill replace drops during the refill period named in the plan."]),
    "views": ("Adds views to a public video or post.",
              ["Use the link of the single video or post, not the profile.",
               "Delivery starts shortly after your payment is confirmed and is usually quick.",
               "Platforms count views by their own rules. The number shown on the platform can differ from the number ordered."]),
    "post views": ("Adds views to public posts of a Telegram channel.",
                   ["Use the link of the post or of the channel, as the plan says.",
                    "Delivery starts shortly after your payment is confirmed and is usually quick."]),
}
TIER_NOTE = ("Basic is the lowest price. Standard is the balanced choice. Premium is the higher quality tier, "
             "usually with a longer refill period. What each plan includes is listed with the plan.")
COMMON_NOTES = ["The profile or post must be public. We never ask for a password.",
                "An order cannot be changed after it has started, so check the link first.",
                "No refund after an order has started. If we cannot deliver, contact support with your order number."]


def slugify(name):
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def products(db):
    """Storefront products from the catalogue, in display order: [{slug, name, platform, kind, items}] with items cheapest first."""
    groups = {}
    for entry in catalogue(db):
        name = entry["label"].split(" · ", 1)[0] if " · " in entry["label"] else (entry["category"] or "Other")
        tier = entry["label"].split(" · ", 1)[1] if " · " in entry["label"] else entry["label"]
        groups.setdefault(name, []).append(dict(entry, tier=tier))
    out = []
    for name, items in groups.items():
        first = name.split(" ", 1)
        platform, kind = (first[0], first[1] if len(first) > 1 else "") if first[0] in PLATFORM_ORDER else ("Other", name)
        out.append({"slug": slugify(name), "name": name, "platform": platform, "kind": kind,
                    "items": sorted(items, key=lambda e: e["rate"])})
    rank = {p: i for i, p in enumerate(PLATFORM_ORDER)}
    return sorted(out, key=lambda p: (rank.get(p["platform"], 99), p["name"]))


def description(db, product):
    """(intro, [bullets]) for a product: the admin's own text if set, else the default for its kind."""
    row = db.execute("SELECT value FROM settings WHERE key=?", ("boost_desc:" + product["slug"],)).fetchone()
    intro, bullets = DEFAULT_TEXT.get(product["kind"].lower(), ("", []))
    if row:
        return row[0], []
    return intro, bullets


def set_description(db, slug, text):
    with db:
        if text.strip() in ("", "-"):
            db.execute("DELETE FROM settings WHERE key=?", ("boost_desc:" + slug,))
        else:
            db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", ("boost_desc:" + slug, text.strip()[:1200]))


# ---- orders ------------------------------------------------------------------------------------------------------

def _entry_for(entries, service_id):
    return next((e for e in entries if e["id"] == service_id), None)


def check_line(entries, service_id, link, quantity):
    """Validate one line against the current catalogue. Returns (entry, cleaned link); raises ValueError for the customer."""
    link = validate_link(link)
    entry = _entry_for(entries, service_id)
    if entry is None:
        raise ValueError("Please choose a plan from the list.")
    if not isinstance(quantity, int) or isinstance(quantity, bool) or not entry["min_order"] <= quantity <= entry["max"]:
        raise ValueError(f"Quantity for this plan must be between {entry['min_order']} and {entry['max']}.")
    return entry, link


def committed_cost(db, now=None):
    """What open orders will still cost at the provider: paid orders not placed yet, and unpaid ones whose price window is open."""
    now = int(time.time()) if now is None else now
    row = db.execute("SELECT COALESCE(SUM(CAST(cost AS REAL)), 0) FROM boost_orders WHERE status IN ('PAID','SUBMITTING')"
                     " OR (status IN ('NEW','PENDING','PARTIAL') AND expires > ?)", (now,)).fetchone()
    return Decimal(str(row[0])).quantize(Decimal("0.0001"), rounding=ROUND_CEILING)


def free_balance(db, now=None):
    """(provider balance, committed to open orders, what is left to sell). Raises ProviderError when the provider cannot be asked."""
    funds = provider_balance()
    committed = committed_cost(db, now)
    return funds, committed, funds - committed


def _funds_cover(db, cost):
    """Refuse a new order when the provider balance, minus what open orders still need, cannot pay for it."""
    try:
        funds, committed, free = free_balance(db)
    except ProviderError:
        raise ValueError("This service is temporarily unavailable. Please try again later.")
    if free - RESERVE_USD < cost:
        log.error("Provider balance %s, open orders need %s: not enough for another %s", funds, committed, cost)
        raise ValueError("This service is temporarily unavailable. Please try again later.")


def _prepare(db, crypto):
    if crypto not in cfg.COINS:
        raise ValueError("Please choose an available coin.")
    reason = closed_reason(db)
    if reason:
        raise ValueError(reason)
    return catalogue(db), get_markup(db)


def create_order(db, service_id, link, quantity, crypto, invoice=None, now=None):
    """Buy one item directly: one order with its own Shkeeper invoice (in USD). The price is computed here from the
    provider rate and the markup; nothing the browser sends can change it. The row exists before the invoice."""
    entries, markup = _prepare(db, crypto)
    entry, link = check_line(entries, service_id, link, quantity)
    usd = cents_up(line_price(entry["rate"], quantity, markup, entry["fixed"]))
    if usd < MIN_USD:
        raise ValueError(f"This order is ${money(usd)}, the smallest direct purchase is ${money(MIN_USD)}. "
                         "Add it to the cart and combine it with other items.")
    cost = Decimal(entry["rate"]) * quantity / 1000
    _funds_cover(db, cost)
    if invoice is None:
        import shkeeper_api
        invoice = shkeeper_api.create_invoice
    now = int(time.time()) if now is None else now
    order_id = "BO-" + secrets.token_hex(8).upper()
    with db:
        db.execute("INSERT INTO boost_orders (order_id, token, service_id, label, link, quantity, usd, cost, crypto,"
                   " status, created, expires) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'NEW', ?, ?)",
                   (order_id, secrets.token_urlsafe(24), service_id, entry["label"], link, quantity, str(usd),
                    str(cost.quantize(Decimal("0.0001"))), crypto, now, now + cfg.ORDER_TTL))
    try:
        address, amount = invoice(crypto, order_id, str(usd), FIAT)
    except Exception:
        with db:
            db.execute("UPDATE boost_orders SET status='FAILED' WHERE order_id=? AND status='NEW'", (order_id,))
        raise
    with db:
        db.execute("UPDATE boost_orders SET address=?, amount_crypto=?, status='PENDING' WHERE order_id=? AND status='NEW'",
                   (address, amount, order_id))
    return order(db, order_id)


def create_group(db, lines, crypto, invoice=None, now=None):
    """Pay several lines with one invoice. lines = [(service_id, link, quantity)]. The total is the sum of the exact line
    prices rounded up once; it must reach the minimum payment. Returns the group."""
    if not 1 <= len(lines) <= MAX_LINES:
        raise ValueError(f"A cart holds between 1 and {MAX_LINES} items.")
    entries, markup = _prepare(db, crypto)
    checked, total, cost = [], Decimal(0), Decimal(0)
    for service_id, link, quantity in lines:
        entry, clean = check_line(entries, service_id, link, quantity)
        exact = line_price(entry["rate"], quantity, markup, entry["fixed"])
        line_cost = Decimal(entry["rate"]) * quantity / 1000
        checked.append((entry, clean, quantity, exact, line_cost))
        total += exact
        cost += line_cost
    usd = cents_up(total)
    if usd < MIN_USD:
        raise ValueError(f"The cart total is ${money(usd)}, the minimum is ${money(MIN_USD)}. Add more items to reach it.")
    _funds_cover(db, cost)
    if invoice is None:
        import shkeeper_api
        invoice = shkeeper_api.create_invoice
    now = int(time.time()) if now is None else now
    group_id = "BG-" + secrets.token_hex(8).upper()
    with db:
        db.execute("INSERT INTO boost_groups (group_id, token, usd, cost, crypto, status, created, expires)"
                   " VALUES (?, ?, ?, ?, ?, 'NEW', ?, ?)",
                   (group_id, secrets.token_urlsafe(24), str(usd), str(cost.quantize(Decimal("0.0001"))), crypto, now, now + cfg.ORDER_TTL))
        for entry, clean, quantity, exact, line_cost in checked:
            db.execute("INSERT INTO boost_orders (order_id, token, service_id, label, link, quantity, usd, cost, crypto,"
                       " status, created, expires, group_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'NEW', ?, ?, ?)",
                       ("BO-" + secrets.token_hex(8).upper(), secrets.token_urlsafe(24), entry["id"], entry["label"], clean,
                        quantity, str(cents_up4(exact)), str(line_cost.quantize(Decimal("0.0001"))), crypto, now, now + cfg.ORDER_TTL, group_id))
    try:
        address, amount = invoice(crypto, group_id, str(usd), FIAT)
    except Exception:
        with db:
            db.execute("UPDATE boost_groups SET status='FAILED' WHERE group_id=? AND status='NEW'", (group_id,))
            db.execute("UPDATE boost_orders SET status='FAILED' WHERE group_id=? AND status='NEW'", (group_id,))
        raise
    with db:
        db.execute("UPDATE boost_groups SET address=?, amount_crypto=?, status='PENDING' WHERE group_id=? AND status='NEW'",
                   (address, amount, group_id))
        db.execute("UPDATE boost_orders SET status='PENDING' WHERE group_id=? AND status='NEW'", (group_id,))
    return group(db, group_id)


def cents_up4(value):
    return Decimal(value).quantize(Decimal("0.0001"), rounding=ROUND_CEILING)


def order(db, order_id):
    row = db.execute(f"SELECT {', '.join(COLUMNS)} FROM boost_orders WHERE order_id=?", (order_id,)).fetchone()
    return dict(zip(COLUMNS, row)) if row else None


def order_by_token(db, token):
    if not TOKEN_RE.fullmatch(token or ""):
        return None
    row = db.execute("SELECT order_id FROM boost_orders WHERE token=? AND group_id IS NULL", (token,)).fetchone()
    return order(db, row[0]) if row else None


def group(db, group_id):
    row = db.execute(f"SELECT {', '.join(GROUP_COLUMNS)} FROM boost_groups WHERE group_id=?", (group_id,)).fetchone()
    return dict(zip(GROUP_COLUMNS, row)) if row else None


def group_by_token(db, token):
    if not TOKEN_RE.fullmatch(token or ""):
        return None
    row = db.execute("SELECT group_id FROM boost_groups WHERE token=?", (token,)).fetchone()
    return group(db, row[0]) if row else None


def group_lines(db, group_id):
    ids = [r[0] for r in db.execute("SELECT order_id FROM boost_orders WHERE group_id=? ORDER BY rowid", (group_id,))]
    return [order(db, i) for i in ids]


def _judge(payload, price):
    """Decide what a verified Shkeeper callback means for an invoice of `price` USD: (verdict, message), where the verdict is
    'paid', 'partial', 'review' or 'ignore'."""
    status = payload.get("status")
    if status == "unconfirmed":
        return "ignore", "seen unconfirmed transaction"
    if status not in ("PARTIAL", "PAID", "OVERPAID"):
        return "ignore", f"ignored: status {status!r}"
    try:
        balance = Decimal(str(payload.get("balance_fiat")))
    except InvalidOperation:
        balance = None
    if payload.get("fiat") != FIAT or balance is None or not balance.is_finite() or balance < 0:
        return "review", "review: fiat or balance not usable"
    if status == "PARTIAL" or payload.get("paid") is not True:
        return "partial", f"partial: {balance} of {price} {FIAT}"
    if balance < price * MIN_PAID_RATIO:
        return "review", "review: paid status below the minimum share of the price"
    return "paid", "paid"


def apply_callback(db, payload, now=None):
    """Apply a verified Shkeeper callback for a boost order (BO-) or a cart payment (BG-). Returns a short outcome string."""
    now = int(time.time()) if now is None else now
    external_id = payload.get("external_id") if isinstance(payload, dict) else None
    if not isinstance(external_id, str) or not ORDER_ID_RE.fullmatch(external_id):
        return "ignored: malformed external_id"
    marks = ",".join("?" * len(UNPAID))
    if BG_RE.fullmatch(external_id):
        current = group(db, external_id)
        if current is None:
            return "ignored: unknown boost cart payment"
        with db:
            db.execute("UPDATE boost_groups SET last_callback=? WHERE group_id=?", (json.dumps(payload)[:4000], external_id))
        verdict, message = _judge(payload, Decimal(current["usd"]))
        if verdict == "ignore":
            return message
        if current["status"] not in UNPAID:
            return "duplicate: already paid"
        if verdict == "paid":
            with db:
                cur = db.execute(f"UPDATE boost_groups SET status='PAID', paid_at=? WHERE group_id=? AND status IN ({marks})",
                                 (now, external_id, *UNPAID))
                if cur.rowcount != 1:
                    return "duplicate: already paid"
                db.execute(f"UPDATE boost_orders SET status='PAID', paid_at=? WHERE group_id=? AND status IN ({marks})",
                           (now, external_id, *UNPAID))
            return "paid"
        with db:
            db.execute(f"UPDATE boost_groups SET status=? WHERE group_id=? AND status IN ({marks})",
                       ("PARTIAL" if verdict == "partial" else "REVIEW", external_id, *UNPAID))
        return message
    current = order(db, external_id)
    if current is None:
        return "ignored: unknown boost order"
    with db:
        db.execute("UPDATE boost_orders SET last_callback=? WHERE order_id=?", (json.dumps(payload)[:4000], external_id))
    verdict, message = _judge(payload, Decimal(current["usd"]))
    if verdict == "ignore":
        return message
    if current["status"] not in UNPAID:
        return "duplicate: already paid"
    if verdict == "paid":
        with db:
            cur = db.execute(f"UPDATE boost_orders SET status='PAID', paid_at=? WHERE order_id=? AND status IN ({marks})",
                             (now, external_id, *UNPAID))
        return "paid" if cur.rowcount == 1 else "duplicate: already paid"
    _flag(db, external_id, "PARTIAL" if verdict == "partial" else "REVIEW")
    return message


def _flag(db, order_id, status):
    with db:
        db.execute(f"UPDATE boost_orders SET status=? WHERE order_id=? AND status IN ({','.join('?' * len(UNPAID))})",
                   (status, order_id, *UNPAID))


def submit_pending(db, now=None):
    """Place every paid order at the provider, once. A claim step makes sure two workers never order twice. Before it orders,
    it checks that the provider's current price is still below what the customer paid; if not, the order is held for the admin."""
    now = int(time.time()) if now is None else now
    ids = [r[0] for r in db.execute("SELECT order_id FROM boost_orders WHERE status='PAID' ORDER BY paid_at LIMIT 20")]
    if not ids:
        return
    try:
        live = provider_services(force=True)
    except ProviderError as exc:
        log.warning("Boost orders wait: the provider list is not reachable (%s)", exc)
        return
    for order_id in ids:
        with db:
            claimed = db.execute("UPDATE boost_orders SET status='SUBMITTING', last_check=? WHERE order_id=? AND status='PAID'",
                                 (now, order_id)).rowcount
        if not claimed:
            continue
        service_id, link, quantity, paid = db.execute(
            "SELECT service_id, link, quantity, usd FROM boost_orders WHERE order_id=?", (order_id,)).fetchone()
        info = live.get(service_id)
        if info is None or Decimal(info["rate"]) * quantity / 1000 > Decimal(paid):
            reason = ("the provider no longer lists this service" if info is None else
                      f"the provider's price (${money(Decimal(info['rate']) * quantity / 1000)}) is above the sale price (${money(paid)})")
            with db:
                db.execute("UPDATE boost_orders SET status='SUBMIT_FAILED', provider_error=?, last_check=? WHERE order_id=?",
                           (reason[:200], now, order_id))
            log.warning("Boost order %s held: %s", order_id, reason)
            continue
        try:
            number = int(_call("add", service=service_id, link=link, quantity=quantity)["order"])
        except ProviderUnreachable as exc:
            # The order may exist at the provider. Retrying could charge twice, so a human decides.
            outcome = ("CHECK", None, f"no clear answer: {exc}")
        except ProviderError as exc:
            outcome = ("SUBMIT_FAILED", None, str(exc))
        except (KeyError, TypeError, ValueError) as exc:
            outcome = ("CHECK", None, f"unreadable answer: {exc!r}")
        else:
            outcome = ("SUBMITTED", number, None)
        with db:
            db.execute("UPDATE boost_orders SET status=?, provider_order=?, provider_error=?, last_check=? WHERE order_id=?",
                       (outcome[0], outcome[1], outcome[2], now, order_id))
        log.info("Boost order %s: %s", order_id, outcome[0])


# ---- cart --------------------------------------------------------------------------------------------------------

def cart_token_ok(token):
    return bool(TOKEN_RE.fullmatch(token or ""))


def cart_new(db, now=None):
    now = int(time.time()) if now is None else now
    token = secrets.token_urlsafe(24)
    with db:
        db.execute("INSERT INTO boost_carts VALUES (?, ?, ?)", (token, now, now))
    return token


def cart_add(db, token, service_id, link, quantity, now=None):
    """Add a line. Nothing about the price is stored: it is computed from the live catalogue whenever the cart is shown."""
    now = int(time.time()) if now is None else now
    if not cart_token_ok(token) or db.execute("SELECT 1 FROM boost_carts WHERE token=?", (token,)).fetchone() is None:
        raise ValueError("Your cart expired. Please add the item again.")
    reason = closed_reason(db)
    if reason:
        raise ValueError(reason)
    _, link = check_line(catalogue(db), service_id, link, quantity)
    with db:
        if db.execute("SELECT COUNT(*) FROM boost_cart_lines WHERE cart_token=?", (token,)).fetchone()[0] >= MAX_LINES:
            raise ValueError(f"A cart holds at most {MAX_LINES} items.")
        db.execute("INSERT INTO boost_cart_lines (cart_token, service_id, link, quantity, created) VALUES (?, ?, ?, ?, ?)",
                   (token, service_id, link, quantity, now))
        db.execute("UPDATE boost_carts SET updated=? WHERE token=?", (now, token))


def cart_remove(db, token, line_id):
    with db:
        return db.execute("DELETE FROM boost_cart_lines WHERE id=? AND cart_token=?", (line_id, token)).rowcount == 1


def cart_summary(db, token):
    """{lines, total, enough, ok}: lines with their current exact price; `ok` is False when an item is not available any more."""
    if not cart_token_ok(token):
        return {"lines": [], "total": Decimal(0), "enough": False, "ok": False}
    markup = get_markup(db)
    try:
        entries = catalogue(db) if markup is not None else []
    except ProviderError:
        entries = []
    lines, total, ok = [], Decimal(0), True
    for line_id, service_id, link, quantity in db.execute(
            "SELECT id, service_id, link, quantity FROM boost_cart_lines WHERE cart_token=? ORDER BY id", (token,)):
        entry = _entry_for(entries, service_id)
        valid = entry is not None and entry["min_order"] <= quantity <= entry["max"]
        price = line_price(entry["rate"], quantity, markup, entry["fixed"]) if valid else None
        if valid:
            total += price
        else:
            ok = False
        lines.append({"id": line_id, "service_id": service_id, "label": entry["label"] if entry else "Not available any more",
                      "link": link, "quantity": quantity, "price": price, "available": valid})
    total = cents_up(total)
    return {"lines": lines, "total": total, "enough": total >= MIN_USD, "ok": ok and bool(lines)}


def cart_checkout(db, token, crypto, invoice=None, now=None):
    """Turn the cart into one payment. The lines are taken out of the cart in one atomic step, so a double click or two tabs
    cannot create two payments for the same items; if the payment cannot be created they go back into the cart."""
    summary = cart_summary(db, token)
    if not summary["lines"]:
        raise ValueError("Your cart is empty.")
    if not summary["ok"]:
        raise ValueError("Remove the items that are not available any more.")
    with db:
        taken = db.execute("DELETE FROM boost_cart_lines WHERE cart_token=? RETURNING id, service_id, link, quantity, created",
                           (token,)).fetchall()
    if not taken:
        raise ValueError("Your cart is empty.")
    try:
        return create_group(db, [(s, l, q) for _, s, l, q, _ in taken], crypto, invoice, now)
    except Exception:
        with db:
            for _, service_id, link, quantity, created in taken:
                db.execute("INSERT INTO boost_cart_lines (cart_token, service_id, link, quantity, created) VALUES (?, ?, ?, ?, ?)",
                           (token, service_id, link, quantity, created))
        raise


def cart_purge(db, now=None, older_than=7 * 86400):
    now = int(time.time()) if now is None else now
    with db:
        db.execute("DELETE FROM boost_cart_lines WHERE cart_token IN (SELECT token FROM boost_carts WHERE updated < ?)", (now - older_than,))
        db.execute("DELETE FROM boost_carts WHERE updated < ?", (now - older_than,))


def refresh_open(db, now=None, every=120):
    """Ask the provider about submitted orders that are not finished, at most every `every` seconds per order."""
    now = int(time.time()) if now is None else now
    rows = db.execute("SELECT order_id, provider_order FROM boost_orders WHERE status='SUBMITTED' AND last_check<=?"
                      " AND COALESCE(provider_status,'') NOT IN (%s) ORDER BY last_check LIMIT 100"
                      % ",".join("?" * len(TERMINAL)), (now - every, *TERMINAL)).fetchall()
    if not rows:
        return
    result = _call("status", orders=",".join(str(r[1]) for r in rows))
    for order_id, number in rows:
        info = result.get(str(number)) if isinstance(result, dict) else None
        with db:
            if isinstance(info, dict) and info.get("status"):
                db.execute("UPDATE boost_orders SET provider_status=?, remains=?, last_check=? WHERE order_id=?",
                           (str(info["status"])[:40], str(info.get("remains", ""))[:20], now, order_id))
            else:
                db.execute("UPDATE boost_orders SET last_check=? WHERE order_id=?", (now, order_id))


def get_low_balance(db):
    row = db.execute("SELECT value FROM settings WHERE key='boost_low_balance'").fetchone()
    try:
        return Decimal(row[0]) if row else DEFAULT_LOW_BALANCE
    except InvalidOperation:
        return DEFAULT_LOW_BALANCE


def set_low_balance(db, usd):
    value = Decimal(str(usd))
    if not value.is_finite() or value < 0 or value > 100000:
        raise ValueError("the warning level must be between 0 and 100000 dollars")
    with db:
        db.execute("INSERT OR REPLACE INTO settings VALUES ('boost_low_balance', ?)", (str(value),))
        db.execute("DELETE FROM settings WHERE key='boost_low_alerted'")


def balance_alert(db, now=None, every=300):
    """A warning text when the free provider balance is below the warning level and the admin has not been told yet
    (confirm with balance_alert_sent after delivering it).
    Asks the provider at most every `every` seconds. The warning repeats only after the balance was above the level again."""
    now = int(time.time()) if now is None else now
    row = db.execute("SELECT value FROM settings WHERE key='boost_balance_checked'").fetchone()
    if row and now - int(row[0]) < every:
        return None
    with db:
        db.execute("INSERT OR REPLACE INTO settings VALUES ('boost_balance_checked', ?)", (str(now),))
    try:
        funds, committed, free = free_balance(db, now)
    except ProviderError:
        return None
    level = get_low_balance(db)
    alerted = db.execute("SELECT 1 FROM settings WHERE key='boost_low_alerted'").fetchone()
    if free >= level:
        if alerted:
            with db:
                db.execute("DELETE FROM settings WHERE key='boost_low_alerted'")
        return None
    if alerted:
        return None
    return (f"Bulk Medya balance is low: ${money(funds)} on the account, ${money(committed)} needed for open orders, "
            f"${money(free)} free (warning level ${money(level)}). New orders are refused when the free balance cannot pay for them. "
            "Top up at Bulk Medya.")


def balance_alert_sent(db, now=None):
    """Call this after the warning was really delivered; until then it is offered again on the next check."""
    now = int(time.time()) if now is None else now
    with db:
        db.execute("INSERT OR REPLACE INTO settings VALUES ('boost_low_alerted', ?)", (str(now),))


def requeue_funds_failures(db):
    """Orders the provider refused for lack of funds go back into the queue by themselves once the balance can pay for them.
    The provider answered with an error, so nothing was ordered and trying again cannot double-charge."""
    rows = db.execute("SELECT order_id, cost FROM boost_orders WHERE status='SUBMIT_FAILED' AND provider_error IS NOT NULL"
                      " ORDER BY paid_at LIMIT 20").fetchall()
    rows = [(i, c) for i, c in rows if FUNDS_RE.search(db.execute("SELECT provider_error FROM boost_orders WHERE order_id=?", (i,)).fetchone()[0] or "")]
    if not rows:
        return
    try:
        funds = provider_balance()
    except ProviderError:
        return
    for order_id, cost in rows:
        if funds >= Decimal(cost):
            funds -= Decimal(cost)
            with db:
                db.execute("UPDATE boost_orders SET status='PAID', provider_error=NULL, alerted='' WHERE order_id=? AND status='SUBMIT_FAILED'", (order_id,))
            log.info("Boost order %s is queued again, the balance covers it now", order_id)


def retry(db, order_id):
    """Admin: put a failed or unclear order back in the queue. Check the provider's own order list first."""
    with db:
        return db.execute("UPDATE boost_orders SET status='PAID', provider_error=NULL WHERE order_id=?"
                          " AND status IN ('SUBMIT_FAILED','CHECK')", (order_id,)).rowcount == 1


def close(db, order_id):
    """Admin: mark an order or a cart payment as handled by hand (refunded, redone elsewhere)."""
    if BG_RE.fullmatch(order_id or ""):
        with db:
            return db.execute("UPDATE boost_groups SET status='CLOSED' WHERE group_id=? AND status IN ('REVIEW','PARTIAL','PENDING')",
                              (order_id,)).rowcount == 1
    with db:
        return db.execute("UPDATE boost_orders SET status='CLOSED' WHERE order_id=? AND status IN"
                          " ('SUBMIT_FAILED','CHECK','REVIEW','SUBMITTED','SUBMITTING')", (order_id,)).rowcount == 1


def admin_alerts(db, now=None):
    """[(order_id, key, text)] for events the admin has not been told about yet."""
    now = int(time.time()) if now is None else now
    out = []
    for oid, status, pstatus, usd, label, qty, error, alerted, created in db.execute(
            "SELECT order_id, status, provider_status, usd, label, quantity, provider_error, alerted, created"
            " FROM boost_orders WHERE status NOT IN ('NEW','PENDING','PARTIAL','FAILED','CLOSED') AND created > ?",
            (now - 60 * 86400,)):
        if status == "SUBMITTED" and pstatus in ("Canceled", "Cancelled", "Partial", "Refunded"):
            key, text = pstatus, f"Boost order {oid}: the provider reports {pstatus}. The customer paid ${usd}: refund by hand, then /boost close {oid}."
        elif status == "SUBMITTED":
            key, text = "sold", f"Boost sale: {label} x {qty}, ${usd} ({oid})"
        elif status in ("SUBMIT_FAILED", "CHECK", "REVIEW"):
            key = status
            text = (f"Boost order {oid} needs you: {status}" + (f" ({error})" if error else "")
                    + f". {label} x {qty}, paid ${usd}. Look at the provider's order list first; /boost retry {oid} orders again,"
                    f" /boost close {oid} when handled by hand.")
        elif status == "SUBMITTING" and now - created > 600:
            key, text = "stuck", f"Boost order {oid} has been SUBMITTING for a while. Check the provider, then /boost retry {oid} or /boost close {oid}."
        else:
            continue
        if alerted != key:
            out.append((oid, key, text))
    for gid, usd, alerted in db.execute("SELECT group_id, usd, alerted FROM boost_groups WHERE status='REVIEW' AND created > ?",
                                        (now - 60 * 86400,)):
        if alerted != "REVIEW":
            out.append((gid, "REVIEW", f"Cart payment {gid} needs you: the payment arrived but does not match (${usd}). Check it in the Shkeeper "
                                       f"panel and with /check, then /boost close {gid} when handled by hand."))
    return out


def mark_alerted(db, order_id, key):
    with db:
        db.execute("UPDATE boost_groups SET alerted=? WHERE group_id=?" if BG_RE.fullmatch(order_id)
                   else "UPDATE boost_orders SET alerted=? WHERE order_id=?", (key, order_id))


def worker(db_path):
    """Background loop of the web process: place paid orders, refresh delivery status."""
    import access
    db = access.connect(db_path)
    while True:
        try:
            if enabled():
                requeue_funds_failures(db)
                submit_pending(db)
                refresh_open(db)
                cart_purge(db)
        except Exception:
            log.exception("Boost worker round failed")
        time.sleep(15)


def start_worker(db_path):
    threading.Thread(target=worker, args=(db_path,), daemon=True).start()


def product_slug_for_service(db, service_id):
    return next((p["slug"] for p in products(db) if any(i["id"] == service_id for i in p["items"])), None)
