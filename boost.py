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
# Smallest order total. Crypto payments below about a dollar are mostly eaten by network fees; change it in bot.env.
MIN_USD = Decimal(os.environ.get("BOOST_MIN_USD", "1"))
ORDER_ID_RE = re.compile(r"BO-[0-9A-F]{16}")
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{32}")
UA = "AdeleAIShop/1.0"
MAX_RESPONSE = 40_000_000  # the full service list of a large panel is several megabytes
TERMINAL = ("Completed", "Canceled", "Cancelled", "Partial", "Refunded")
UNPAID = ("NEW", "PENDING", "PARTIAL", "REVIEW", "FAILED")
COLUMNS = ("order_id", "token", "service_id", "label", "link", "quantity", "usd", "cost", "crypto", "address",
           "amount_crypto", "status", "created", "expires", "paid_at", "provider_order", "provider_status", "remains",
           "provider_error", "last_check", "alerted")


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
    db.execute("CREATE TABLE IF NOT EXISTS boost_services (service_id INTEGER PRIMARY KEY, label TEXT NOT NULL)")
    db.execute("""CREATE TABLE IF NOT EXISTS boost_orders (
        order_id TEXT PRIMARY KEY, token TEXT NOT NULL UNIQUE, service_id INTEGER NOT NULL, label TEXT NOT NULL,
        link TEXT NOT NULL, quantity INTEGER NOT NULL, usd TEXT NOT NULL, cost TEXT NOT NULL, crypto TEXT NOT NULL,
        address TEXT, amount_crypto TEXT, status TEXT NOT NULL, created INTEGER NOT NULL, expires INTEGER NOT NULL,
        paid_at INTEGER, provider_order INTEGER, provider_status TEXT, remains TEXT, provider_error TEXT,
        last_check INTEGER NOT NULL DEFAULT 0, alerted TEXT NOT NULL DEFAULT '', last_callback TEXT)""")
    db.execute("CREATE INDEX IF NOT EXISTS boost_orders_status ON boost_orders (status)")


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


def per_1000(rate, markup):
    """The list price per 1000 units, exactly what a customer is charged per 1000. From $1 up it is rounded down to the
    cent (1.4314 -> 1.43); below $1 it keeps up to four decimals, rounded up (0.02625 -> 0.0263)."""
    value = Decimal(rate) * (1 + Decimal(markup) / 100)
    if value >= 1:
        return value.quantize(Decimal("0.01"), rounding=ROUND_FLOOR)
    return value.quantize(Decimal("0.0001"), rounding=ROUND_CEILING)


def raw_price(rate, quantity, markup):
    """Customer price in USD (rounded up to the cent) for `quantity` units at the list price, no minimum."""
    return (per_1000(rate, markup) * quantity / 1000).quantize(Decimal("0.01"), rounding=ROUND_CEILING)


def sell_price(rate, quantity, markup):
    """What the customer pays: the raw price, but never less than the minimum order total."""
    return max(MIN_USD, raw_price(rate, quantity, markup)).quantize(Decimal("0.01"))


def min_quantity(rate, markup, service_min):
    """Smallest quantity that is allowed: the provider's minimum, or more when the minimum order total needs it."""
    unit = per_1000(rate, markup) / 1000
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
        db.execute("INSERT OR REPLACE INTO boost_services VALUES (?, ?)", (int(service_id), (label or info["name"])[:80]))
    return info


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
            db.execute("INSERT OR REPLACE INTO boost_services VALUES (?, ?)",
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
    for service_id, label in db.execute("SELECT service_id, label FROM boost_services ORDER BY service_id"):
        info = live.get(service_id)
        if info and not needs_live(info):
            out.append({"id": service_id, "label": label, "category": info["category"], "rate": info["rate"], "min": info["min"], "max": info["max"],
                        "per_1000": None if markup is None else per_1000(info["rate"], markup),
                        "min_order": info["min"] if markup is None else min_quantity(info["rate"], markup, info["min"]),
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
TIER_NOTE = ("Basic is the lowest price. Standard is the balanced choice. Premium is the supplier's higher quality tier, "
             "usually with a longer refill period. The details of each plan come from the supplier's own description.")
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

def create_order(db, service_id, link, quantity, crypto, invoice=None, now=None):
    """Create a boost order and its Shkeeper invoice (in USD). The row exists before the invoice is requested."""
    if crypto not in cfg.COINS:
        raise ValueError("Please choose an available coin.")
    reason = closed_reason(db)
    if reason:
        raise ValueError(reason)
    link = validate_link(link)
    entry = next((e for e in catalogue(db) if e["id"] == service_id), None)
    if entry is None:
        raise ValueError("Please choose a service from the list.")
    if not entry["min"] <= quantity <= entry["max"]:
        raise ValueError(f"Quantity for this service must be between {entry['min']} and {entry['max']}.")
    if quantity < entry["min_order"]:
        raise ValueError(f"The minimum for this service is {entry['min_order']} (the smallest order total is ${money(MIN_USD)}).")
    cost = Decimal(entry["rate"]) * quantity / 1000
    try:
        funds = provider_balance()
    except ProviderError:
        raise ValueError("This service is temporarily unavailable. Please try again later.")
    if funds < cost:
        log.error("Provider balance %s is below the cost %s of a customer order", funds, cost)
        raise ValueError("This service is temporarily unavailable. Please try again later.")
    usd = sell_price(entry["rate"], quantity, get_markup(db)).quantize(Decimal("0.01"))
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


def order(db, order_id):
    row = db.execute(f"SELECT {', '.join(COLUMNS)} FROM boost_orders WHERE order_id=?", (order_id,)).fetchone()
    return dict(zip(COLUMNS, row)) if row else None


def order_by_token(db, token):
    if not TOKEN_RE.fullmatch(token or ""):
        return None
    row = db.execute("SELECT order_id FROM boost_orders WHERE token=?", (token,)).fetchone()
    return order(db, row[0]) if row else None


def apply_callback(db, payload, now=None):
    """Apply a verified Shkeeper callback for a boost order. Returns a short outcome string for the log."""
    now = int(time.time()) if now is None else now
    external_id = payload.get("external_id") if isinstance(payload, dict) else None
    if not isinstance(external_id, str) or not ORDER_ID_RE.fullmatch(external_id):
        return "ignored: malformed external_id"
    current = order(db, external_id)
    if current is None:
        return "ignored: unknown boost order"
    with db:
        db.execute("UPDATE boost_orders SET last_callback=? WHERE order_id=?", (json.dumps(payload)[:4000], external_id))
    status = payload.get("status")
    if status == "unconfirmed":
        return "seen unconfirmed transaction"
    if status not in ("PARTIAL", "PAID", "OVERPAID"):
        return f"ignored: status {status!r}"
    if current["status"] not in UNPAID:
        return "duplicate: already paid"
    try:
        balance = Decimal(str(payload.get("balance_fiat")))
    except InvalidOperation:
        balance = None
    price = Decimal(current["usd"])
    if payload.get("fiat") != FIAT or balance is None or not balance.is_finite() or balance < 0:
        _flag(db, external_id, "REVIEW")
        return "review: fiat or balance not usable"
    if status == "PARTIAL" or payload.get("paid") is not True:
        _flag(db, external_id, "PARTIAL")
        return f"partial: {balance} of {price} {FIAT}"
    if balance < price * cfg.SHKEEPER_MIN_PAID_RATIO:
        _flag(db, external_id, "REVIEW")
        return "review: paid status below minimum ratio"
    with db:
        cur = db.execute(f"UPDATE boost_orders SET status='PAID', paid_at=? WHERE order_id=?"
                         f" AND status IN ({','.join('?' * len(UNPAID))})", (now, external_id, *UNPAID))
    return "paid" if cur.rowcount == 1 else "duplicate: already paid"


def _flag(db, order_id, status):
    with db:
        db.execute(f"UPDATE boost_orders SET status=? WHERE order_id=? AND status IN ({','.join('?' * len(UNPAID))})",
                   (status, order_id, *UNPAID))


def submit_pending(db, now=None):
    """Place every paid order at the provider, once. A claim step makes sure two workers never order twice."""
    now = int(time.time()) if now is None else now
    ids = [r[0] for r in db.execute("SELECT order_id FROM boost_orders WHERE status='PAID' ORDER BY paid_at LIMIT 20")]
    for order_id in ids:
        with db:
            claimed = db.execute("UPDATE boost_orders SET status='SUBMITTING', last_check=? WHERE order_id=? AND status='PAID'",
                                 (now, order_id)).rowcount
        if not claimed:
            continue
        service_id, link, quantity = db.execute(
            "SELECT service_id, link, quantity FROM boost_orders WHERE order_id=?", (order_id,)).fetchone()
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


def retry(db, order_id):
    """Admin: put a failed or unclear order back in the queue. Check the provider's own order list first."""
    with db:
        return db.execute("UPDATE boost_orders SET status='PAID', provider_error=NULL WHERE order_id=?"
                          " AND status IN ('SUBMIT_FAILED','CHECK')", (order_id,)).rowcount == 1


def close(db, order_id):
    """Admin: mark an order as handled by hand (refunded, redone elsewhere)."""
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
    return out


def mark_alerted(db, order_id, key):
    with db:
        db.execute("UPDATE boost_orders SET alerted=? WHERE order_id=?", (key, order_id))


def worker(db_path):
    """Background loop of the web process: place paid orders, refresh delivery status."""
    import access
    db = access.connect(db_path)
    while True:
        try:
            if enabled():
                submit_pending(db)
                refresh_open(db)
        except Exception:
            log.exception("Boost worker round failed")
        time.sleep(15)


def start_worker(db_path):
    threading.Thread(target=worker, args=(db_path,), daemon=True).start()


def product_slug_for_service(db, service_id):
    return next((p["slug"] for p in products(db) if any(i["id"] == service_id for i in p["items"])), None)
