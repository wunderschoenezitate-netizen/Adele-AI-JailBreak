"""Single owner of subscriptions, orders and access keys.

The Telegram bot, the Discord bot and the website all create orders and grant access through this module.
Access itself is the private Telegram group: a paid order either extends the buyer's Telegram subscription
directly (Telegram orders) or issues a single-use ADL key (website and Discord orders) that the buyer redeems
in the Telegram bot. That key is the link between a website/Discord purchase and a Telegram identity.
"""
import json
import logging
import re
import secrets
import sqlite3
import time
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

import payment_config as cfg

log = logging.getLogger("access")

KEY_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
KEY_RE = re.compile(r"ADL-[A-Z2-9]{4}-[A-Z2-9]{4}-[A-Z2-9]{4}")
ORDER_ID_RE = re.compile(r"AD-[0-9A-F]{16}")
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{32}")
CHANNELS = ("web", "discord", "telegram")


def connect(path):
    db = sqlite3.connect(path, timeout=10)
    db.execute("PRAGMA journal_mode=WAL")
    return db


def init_db(db):
    # subscriptions and keys keep the exact columns bot.py and discord_sales.py already create.
    db.execute("CREATE TABLE IF NOT EXISTS subscriptions (user_id INTEGER PRIMARY KEY, expires INTEGER NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS keys (key TEXT PRIMARY KEY, days INTEGER NOT NULL, order_id TEXT, used_by INTEGER, used_at INTEGER)")
    db.execute("""CREATE TABLE IF NOT EXISTS orders (
        order_id TEXT PRIMARY KEY, token TEXT NOT NULL UNIQUE, channel TEXT NOT NULL,
        tg_user INTEGER, discord_user INTEGER, plan TEXT NOT NULL, days INTEGER NOT NULL, eur TEXT NOT NULL,
        crypto TEXT NOT NULL, address TEXT, amount_crypto TEXT, status TEXT NOT NULL,
        created INTEGER NOT NULL, expires INTEGER NOT NULL, paid_at INTEGER, key TEXT,
        notified INTEGER NOT NULL DEFAULT 0, last_callback TEXT)""")
    db.execute("CREATE INDEX IF NOT EXISTS orders_notify ON orders (status, notified)")
    # users has the same columns bot.py creates; referral_* tables belong to the affiliate reward.
    db.execute("CREATE TABLE IF NOT EXISTS users (user_id INTEGER PRIMARY KEY, referrer_id INTEGER)")
    db.execute("CREATE TABLE IF NOT EXISTS referral_qualified (user_id INTEGER PRIMARY KEY, referrer_id INTEGER NOT NULL, at INTEGER NOT NULL)")
    db.execute("CREATE INDEX IF NOT EXISTS referral_qualified_referrer ON referral_qualified (referrer_id)")
    db.execute("""CREATE TABLE IF NOT EXISTS commissions (
        id INTEGER PRIMARY KEY AUTOINCREMENT, referrer_id INTEGER NOT NULL, buyer_id INTEGER NOT NULL,
        source TEXT NOT NULL UNIQUE, cents INTEGER NOT NULL, created INTEGER NOT NULL, available_at INTEGER NOT NULL,
        paid_at INTEGER, notified INTEGER NOT NULL DEFAULT 0)""")
    db.execute("CREATE INDEX IF NOT EXISTS commissions_referrer ON commissions (referrer_id)")
    db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS trials (user_id INTEGER PRIMARY KEY, at INTEGER NOT NULL)")
    db.execute("""CREATE TABLE IF NOT EXISTS stars_payments (
        charge_id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, payload TEXT NOT NULL, amount INTEGER NOT NULL,
        recurring INTEGER NOT NULL DEFAULT 0, at INTEGER NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS stars_payments_user ON stars_payments (user_id)")
    db.execute("""CREATE TABLE IF NOT EXISTS working_status (
        model TEXT PRIMARY KEY, status TEXT NOT NULL, note TEXT NOT NULL DEFAULT '', tested_at INTEGER NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS samples (
        id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, body TEXT NOT NULL, created INTEGER NOT NULL)""")
    import boost
    boost.init_db(db)
    db.commit()


def new_key():
    return "ADL-" + "-".join("".join(secrets.choice(KEY_ALPHABET) for _ in range(4)) for _ in range(3))


def extend_subscription(db, user, days, now=None):
    """Extend inside the caller's transaction. Returns the new expiry."""
    now = int(time.time()) if now is None else now
    row = db.execute("SELECT expires FROM subscriptions WHERE user_id=?", (user,)).fetchone()
    expires = max(now, row[0] if row else 0) + days * 86400
    db.execute("INSERT INTO subscriptions VALUES (?, ?) ON CONFLICT(user_id) DO UPDATE SET expires=excluded.expires",
               (user, expires))
    return expires


def create_order(db, channel, plan, crypto, tg_user=None, discord_user=None, invoice=None, now=None):
    """Create an order and its Shkeeper invoice. invoice(crypto, order_id, eur) -> (address, amount).

    The row is written before the invoice is requested, so a callback can never arrive for an unknown order.
    """
    if channel not in CHANNELS or plan not in cfg.PLANS:
        raise ValueError("invalid channel or plan")
    if crypto not in cfg.COINS:
        raise ValueError("coin not enabled")
    if invoice is None:
        import shkeeper_api
        invoice = shkeeper_api.create_invoice
    eur, days = cfg.PLANS[plan]
    now = int(time.time()) if now is None else now
    order_id = "AD-" + secrets.token_hex(8).upper()
    token = secrets.token_urlsafe(24)
    with db:
        db.execute("INSERT INTO orders (order_id, token, channel, tg_user, discord_user, plan, days, eur, crypto,"
                   " status, created, expires) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'NEW', ?, ?)",
                   (order_id, token, channel, tg_user, discord_user, plan, days, eur, crypto, now, now + cfg.ORDER_TTL))
    try:
        address, amount = invoice(crypto, order_id, eur)
    except Exception:
        with db:
            db.execute("UPDATE orders SET status='FAILED' WHERE order_id=? AND status='NEW'", (order_id,))
        raise
    with db:
        db.execute("UPDATE orders SET address=?, amount_crypto=?, status='PENDING' WHERE order_id=? AND status='NEW'",
                   (address, amount, order_id))
    return order(db, order_id)


ORDER_COLUMNS = ("order_id", "token", "channel", "tg_user", "discord_user", "plan", "days", "eur", "crypto",
                 "address", "amount_crypto", "status", "created", "expires", "paid_at", "key", "notified")


def order(db, order_id):
    row = db.execute(f"SELECT {', '.join(ORDER_COLUMNS)} FROM orders WHERE order_id=?", (order_id,)).fetchone()
    return dict(zip(ORDER_COLUMNS, row)) if row else None


def order_by_token(db, token):
    if not TOKEN_RE.fullmatch(token or ""):
        return None
    row = db.execute("SELECT order_id FROM orders WHERE token=?", (token,)).fetchone()
    return order(db, row[0]) if row else None


def _decimal(value):
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return result if result.is_finite() else None


def apply_callback(db, payload, now=None):
    """Apply one verified Shkeeper callback. Returns a short outcome string for logging.

    Every outcome is acknowledged with 202 by the caller: a valid signature means Shkeeper sent it, and
    any non-202 answer makes Shkeeper resend it every 60 s forever. Outcomes that need a human are logged
    and stored on the order instead.
    """
    now = int(time.time()) if now is None else now
    if not isinstance(payload, dict):
        return "ignored: payload is not an object"
    external_id = payload.get("external_id")
    if not isinstance(external_id, str) or not ORDER_ID_RE.fullmatch(external_id):
        return "ignored: foreign or malformed external_id"
    current = order(db, external_id)
    if current is None:
        return "ignored: unknown order"
    db.execute("UPDATE orders SET last_callback=? WHERE order_id=?", (json.dumps(payload)[:4000], external_id))
    db.commit()

    status = payload.get("status")
    if status == "unconfirmed":
        return "seen unconfirmed transaction"
    if status not in ("PARTIAL", "PAID", "OVERPAID"):
        return f"ignored: status {status!r}"
    if current["status"] == "PAID":
        return "duplicate: already paid"
    if payload.get("fiat") != cfg.FIAT:
        _flag(db, external_id, "REVIEW")
        log.error("Order %s: callback fiat %r, expected %s", external_id, payload.get("fiat"), cfg.FIAT)
        return "review: fiat mismatch"
    balance = _decimal(payload.get("balance_fiat"))
    price = Decimal(current["eur"])
    if balance is None or balance < 0:
        _flag(db, external_id, "REVIEW")
        return "review: invalid balance_fiat"
    if status == "PARTIAL" or payload.get("paid") is not True:
        if current["status"] in ("NEW", "PENDING"):
            _flag(db, external_id, "PARTIAL")
        return f"partial: {balance} of {price} {cfg.FIAT}"
    if balance < price * cfg.SHKEEPER_MIN_PAID_RATIO:
        _flag(db, external_id, "REVIEW")
        log.error("Order %s: Shkeeper says %s but balance %s < %s x %s", external_id, status, balance, price,
                  cfg.SHKEEPER_MIN_PAID_RATIO)
        return "review: paid status below minimum ratio"
    return "paid" if fulfil(db, external_id, now) else "duplicate: already paid"


def _flag(db, order_id, status):
    with db:
        db.execute("UPDATE orders SET status=? WHERE order_id=? AND status!='PAID'", (status, order_id))


def fulfil(db, order_id, now=None):
    """Mark the order paid and grant access exactly once. Returns False when it was already paid."""
    now = int(time.time()) if now is None else now
    with db:
        cur = db.execute("UPDATE orders SET status='PAID', paid_at=? WHERE order_id=? AND status!='PAID'",
                         (now, order_id))
        if cur.rowcount != 1:
            return False
        tg_user, days, eur = db.execute("SELECT tg_user, days, eur FROM orders WHERE order_id=?", (order_id,)).fetchone()
        if tg_user is not None:
            extend_subscription(db, tg_user, days, now)
            referral_qualify(db, tg_user, now)
            accrue_commission(db, tg_user, "order:" + order_id, eur, now)
        else:
            key = new_key()
            db.execute("INSERT INTO keys (key, days, order_id) VALUES (?, ?, ?)", (key, days, order_id))
            db.execute("UPDATE orders SET key=? WHERE order_id=?", (key, order_id))
    return True


def redeem_key(db, user, key, now=None):
    """Return an error message, or None when the key was accepted."""
    row = db.execute("SELECT days, used_by, order_id FROM keys WHERE key=?", (key,)).fetchone()
    if not row:
        return "❌ Key not found. Check the key and try again."
    if row[1] is not None:
        return "❌ This key was already used."
    now = int(time.time()) if now is None else now
    with db:
        cur = db.execute("UPDATE keys SET used_by=?, used_at=? WHERE key=? AND used_by IS NULL", (user, now, key))
        if cur.rowcount != 1:
            return "❌ This key was already used."
        extend_subscription(db, user, row[0], now)
        referral_qualify(db, user, now)
        if row[2]:  # only keys that came from a sale earn commission, not keys made by hand
            accrue_commission(db, user, "key:" + key, plan_price(row[0]), now)
    return None


def pending_notifications(db, channel_column):
    """Paid orders whose buyer on the given channel has not been told yet."""
    if channel_column not in ("tg_user", "discord_user"):
        raise ValueError(channel_column)
    return db.execute(f"SELECT order_id, {channel_column}, key, days FROM orders"
                      f" WHERE status='PAID' AND notified=0 AND {channel_column} IS NOT NULL").fetchall()


def mark_notified(db, order_id):
    with db:
        db.execute("UPDATE orders SET notified=1 WHERE order_id=?", (order_id,))


def referral_qualify(db, user, now=None):
    """Count `user` once as a subscribed member of their referrer (shown under "Referral link").

    Call it inside the transaction that grants the user's subscription through a purchase or a redeemed key.
    Returns True when the member was counted now.
    """
    now = int(time.time()) if now is None else now
    row = db.execute("SELECT referrer_id FROM users WHERE user_id=?", (user,)).fetchone()
    referrer = row[0] if row else None
    if referrer is None or referrer == user:
        return False
    cur = db.execute("INSERT OR IGNORE INTO referral_qualified (user_id, referrer_id, at) VALUES (?, ?, ?)",
                     (user, referrer, now))
    return cur.rowcount == 1


def referral_stats(db, user):
    """(people who started the bot through the link, subscribed members through the link)"""
    started = db.execute("SELECT COUNT(*) FROM users WHERE referrer_id=?", (user,)).fetchone()[0]
    subscribed = db.execute("SELECT COUNT(*) FROM referral_qualified WHERE referrer_id=?", (user,)).fetchone()[0]
    return started, subscribed


def money(cents):
    return f"€{cents // 100}.{cents % 100:02d}"


def plan_price(days):
    """EUR price of the plan with this many days, or None for lengths that are not a plan."""
    for eur, plan_days in cfg.PLANS.values():
        if plan_days == days:
            return Decimal(eur)
    return None


def accrue_commission(db, buyer, source, eur, now=None):
    """Book the affiliate commission for a crypto purchase by `buyer`. Returns the cents booked now (0 if none).

    Call it inside the transaction that granted the purchase. `source` is unique per purchase, so repeated calls
    book nothing twice. With AFFILIATE_FIRST_ONLY only a buyer's first purchase earns commission.
    """
    now = int(time.time()) if now is None else now
    if cfg.AFFILIATE_PERCENT <= 0 or eur is None:
        return 0
    price = _decimal(eur)
    if price is None or price <= 0:
        return 0
    row = db.execute("SELECT referrer_id FROM users WHERE user_id=?", (buyer,)).fetchone()
    referrer = row[0] if row else None
    if referrer is None or referrer == buyer:
        return 0
    if cfg.AFFILIATE_FIRST_ONLY and db.execute("SELECT 1 FROM commissions WHERE buyer_id=?", (buyer,)).fetchone():
        return 0
    cents = int((price * cfg.AFFILIATE_PERCENT).to_integral_value(rounding=ROUND_HALF_UP))  # EUR x percent = cents
    if cents <= 0:
        return 0
    cur = db.execute("INSERT OR IGNORE INTO commissions (referrer_id, buyer_id, source, cents, created, available_at)"
                     " VALUES (?, ?, ?, ?, ?, ?)", (referrer, buyer, source, cents, now, now + cfg.AFFILIATE_HOLD_DAYS * 86400))
    return cents if cur.rowcount == 1 else 0


def commission_stats(db, referrer, now=None):
    now = int(time.time()) if now is None else now
    rows = db.execute("SELECT cents, available_at, paid_at FROM commissions WHERE referrer_id=?", (referrer,)).fetchall()
    return {"earned": sum(c for c, _, _ in rows),
            "paid": sum(c for c, _, p in rows if p is not None),
            "payable": sum(c for c, a, p in rows if p is None and a <= now),
            "pending": sum(c for c, a, p in rows if p is None and a > now)}


def commission_balances(db, now=None):
    now = int(time.time()) if now is None else now
    return db.execute("SELECT referrer_id, SUM(cents) FROM commissions WHERE paid_at IS NULL AND available_at <= ?"
                      " GROUP BY referrer_id HAVING SUM(cents) > 0 ORDER BY SUM(cents) DESC", (now,)).fetchall()


def pay_out(db, referrer, now=None):
    """Mark everything payable for `referrer` as paid and return the cents. Call it after you sent the money."""
    now = int(time.time()) if now is None else now
    with db:
        # RETURNING (SQLite 3.35+) counts exactly the rows this statement marked, so a second call pays out nothing.
        rows = db.execute("UPDATE commissions SET paid_at=? WHERE referrer_id=? AND paid_at IS NULL AND available_at <= ?"
                          " RETURNING cents", (now, referrer, now)).fetchall()
    return sum(cents for (cents,) in rows)


def pending_commission_notices(db):
    return db.execute("SELECT id, referrer_id, cents FROM commissions WHERE notified=0").fetchall()


def mark_commission_notified(db, commission_id):
    with db:
        db.execute("UPDATE commissions SET notified=1 WHERE id=?", (commission_id,))


def stats_since(db):
    """Unix time from which /stats counts orders; 0 until the admin sets a zero point."""
    row = db.execute("SELECT value FROM settings WHERE key='stats_since'").fetchone()
    try:
        return int(row[0]) if row else 0
    except ValueError:
        return 0


def reset_stats(db, now=None):
    now = int(time.time()) if now is None else now
    with db:
        db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('stats_since', ?)", (str(now),))
    return now


def order_funnel(db, now=None):
    """Counts of Shkeeper orders created since the zero point, by channel, plus paid revenue in EUR."""
    now = int(time.time()) if now is None else now
    since = stats_since(db)
    channels = {}
    for channel, status, created, eur in db.execute(
            "SELECT channel, status, created, eur FROM orders WHERE created >= ?", (since,)):
        row = channels.setdefault(channel, {"orders": 0, "paid": 0, "open": 0, "abandoned": 0, "revenue": Decimal(0)})
        row["orders"] += 1
        if status == "PAID":
            row["paid"] += 1
            row["revenue"] += _decimal(eur) or Decimal(0)
        elif status in ("NEW", "PENDING", "PARTIAL"):
            row["open" if now - created <= cfg.ORDER_TTL else "abandoned"] += 1
    active = db.execute("SELECT COUNT(*) FROM subscriptions WHERE expires > ?", (now,)).fetchone()[0]
    return since, channels, active


# ---- trial: one per Telegram user

def trial_used(db, user):
    return db.execute("SELECT 1 FROM trials WHERE user_id=?", (user,)).fetchone() is not None


def trial_available(db, user):
    return cfg.STARS_TRIAL_PRICE > 0 and not trial_used(db, user)


def grant_trial(db, user, now=None):
    """Mark the trial used and add its days. Call it for a successful trial payment."""
    now = int(time.time()) if now is None else now
    with db:
        db.execute("INSERT OR IGNORE INTO trials (user_id, at) VALUES (?, ?)", (user, now))
        return extend_subscription(db, user, cfg.TRIAL_DAYS, now)


# ---- proof section: what works right now, and sample outputs. The admin owns the content; dates are set by the
# bot at the moment of the update, so a "last tested" date always means the day the admin said it.

WORKING_STATUSES = ("working", "partial", "patched")
MAX_MODEL, MAX_NOTE, MAX_TITLE, MAX_BODY = 60, 160, 80, 1500


def set_working(db, model, status, note="", now=None):
    """Add or update a row. Returns an error message, or None on success."""
    now = int(time.time()) if now is None else now
    model, note, status = (model or "").strip(), (note or "").strip(), (status or "").strip().lower()
    if not model or len(model) > MAX_MODEL:
        return f"Model name must be 1 to {MAX_MODEL} characters."
    if status not in WORKING_STATUSES:
        return "Status must be one of: " + ", ".join(WORKING_STATUSES) + "."
    if len(note) > MAX_NOTE:
        return f"Note is limited to {MAX_NOTE} characters."
    with db:
        db.execute("INSERT INTO working_status (model, status, note, tested_at) VALUES (?, ?, ?, ?)"
                   " ON CONFLICT(model) DO UPDATE SET status=excluded.status, note=excluded.note, tested_at=excluded.tested_at",
                   (model, status, note, now))
    return None


def remove_working(db, model):
    with db:
        return db.execute("DELETE FROM working_status WHERE model=?", ((model or "").strip(),)).rowcount == 1


def working_rows(db):
    """(model, status, note, tested_at), working first, then partial, then patched, newest test first."""
    order = {s: i for i, s in enumerate(WORKING_STATUSES)}
    rows = db.execute("SELECT model, status, note, tested_at FROM working_status").fetchall()
    return sorted(rows, key=lambda r: (order.get(r[1], 9), -r[3], r[0].lower()))


def add_sample(db, title, body, now=None):
    now = int(time.time()) if now is None else now
    title, body = (title or "").strip(), (body or "").strip()
    if not title or len(title) > MAX_TITLE:
        return None, f"Title must be 1 to {MAX_TITLE} characters."
    if not body or len(body) > MAX_BODY:
        return None, f"Sample text must be 1 to {MAX_BODY} characters."
    with db:
        cur = db.execute("INSERT INTO samples (title, body, created) VALUES (?, ?, ?)", (title, body, now))
    return cur.lastrowid, None


def remove_sample(db, sample_id):
    with db:
        return db.execute("DELETE FROM samples WHERE id=?", (sample_id,)).rowcount == 1


def sample_rows(db, limit=3):
    return db.execute("SELECT id, title, body, created FROM samples ORDER BY created DESC, id DESC LIMIT ?", (limit,)).fetchall()


def record_stars_payment(db, user, payment, now=None):
    """Keep the Telegram payment id of a Stars payment: support lookups and refunds (refundStarPayment) need it."""
    now = int(time.time()) if now is None else now
    charge = str(payment.get("telegram_payment_charge_id") or "")
    if not charge:
        return False
    cur = db.execute("INSERT OR IGNORE INTO stars_payments (charge_id, user_id, payload, amount, recurring, at) VALUES (?, ?, ?, ?, ?, ?)",
                     (charge, user, str(payment.get("invoice_payload")), int(payment.get("total_amount") or 0),
                      1 if payment.get("is_recurring") else 0, now))
    return cur.rowcount == 1
