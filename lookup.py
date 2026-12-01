"""Read-only lookup across every payment route of the shop. It never changes the database.

  python3 lookup.py recent [N]          newest entries of every route and a few totals
  python3 lookup.py find <text>         order id (or a part), crypto address, Telegram or Discord id, key, Stars charge id
  python3 lookup.py check <order id>    ask Shkeeper what it knows about a Shkeeper order
Add --keys to show full access keys (they are masked by default).

The database path comes from DATABASE_PATH or from /opt/adeleai/bot.env.
"""
import os
import sqlite3
import sys
import time

ENV_FILE = "/opt/adeleai/bot.env"


def load_env(path=ENV_FILE):
    try:
        lines = open(path, encoding="utf-8").read().splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key, value.strip().strip('"').strip("'"))


def when(ts):
    return time.strftime("%Y-%m-%d %H:%M", time.gmtime(ts)) + " UTC" if ts else "-"


def mask(key, reveal):
    if not key:
        return "-"
    return key if reveal else "ADL-****-****-" + key[-4:]


def query(db, sql, params=()):
    try:
        return db.execute(sql, params).fetchall()
    except sqlite3.OperationalError:  # a table this server never created, for example the old LTC route
        return []


def recent(db, n=10, reveal=False):
    out = ["== Shkeeper orders (website, Telegram, Discord) =="]
    for created, oid, channel, status, coin, eur, tg, dc, notified, key in query(
            db, "SELECT created, order_id, channel, status, crypto, eur, tg_user, discord_user, notified, key FROM orders"
                " ORDER BY created DESC LIMIT ?", (n,)):
        out.append(f"{when(created)}  {oid}  {channel:8} {status:8} {coin:12} €{eur:>3}  tg={tg or '-'} dc={dc or '-'}"
                   f"  informed={'yes' if notified else 'no'}  key={mask(key, reveal)}")
    out.append("== Boost orders ==")
    for created, oid, status, label, qty, usd, coin, provider, group in query(
            db, "SELECT created, order_id, status, label, quantity, usd, crypto, provider_order, group_id FROM boost_orders"
                " ORDER BY created DESC LIMIT ?", (n,)):
        out.append(f"{when(created)}  {oid}  {status:12} {label[:30]} x{qty}  ${usd}  {coin}  provider order={provider or '-'}"
                   + (f"  cart={group}" if group else ""))
    out.append("== Boost cart payments ==")
    for created, gid, status, usd, coin in query(
            db, "SELECT created, group_id, status, usd, crypto FROM boost_groups ORDER BY created DESC LIMIT ?", (n,)):
        out.append(f"{when(created)}  {gid}  {status:8} ${usd}  {coin}")
    out.append("== Old Discord Litecoin route (ltc_orders) ==")
    for created, oid, dc, status, eur, key in query(
            db, "SELECT created, order_id, discord_user, status, eur, key FROM ltc_orders ORDER BY created DESC LIMIT ?", (n,)):
        out.append(f"{when(created)}  {oid}  {status:8} €{eur:>3}  dc={dc}  key={mask(key, reveal)}")
    out.append("== Crypto Bot invoices (no date stored) ==")
    for invoice, user, days, amount, credited in query(
            db, "SELECT invoice_id, user_id, days, amount, credited FROM crypto_invoices ORDER BY invoice_id DESC LIMIT ?", (n,)):
        out.append(f"invoice {invoice}  tg={user}  {days} days  €{amount}  credited={'yes' if credited else 'no'}")
    out.append("== Telegram Stars payments ==")
    for at, user, payload, amount, recurring, charge in query(
            db, "SELECT at, user_id, payload, amount, recurring, charge_id FROM stars_payments ORDER BY at DESC LIMIT ?", (n,)):
        out.append(f"{when(at)}  tg={user}  {amount} stars  {payload}{'  (renewal)' if recurring else ''}  charge={charge}")
    now = int(time.time())
    keys = query(db, "SELECT COUNT(*), SUM(used_by IS NULL) FROM keys")
    subs = query(db, "SELECT COUNT(*) FROM subscriptions WHERE expires > ?", (now,))
    out.append("== Totals ==")
    out.append(f"keys: {keys[0][0] if keys else 0} issued, {int(keys[0][1] or 0) if keys else 0} not redeemed yet; "
               f"active subscriptions: {subs[0][0] if subs else 0}")
    out.append("Note: Stars payments are recorded since this feature went live; older Stars purchases exist only as subscriptions.")
    return out


def find(db, text, reveal=False):
    text = text.strip()
    like, number = f"%{text}%", int(text) if text.isdigit() else None
    out = []
    for r in query(db, "SELECT created, order_id, channel, status, crypto, eur, address, amount_crypto, tg_user, discord_user, notified, key"
                       " FROM orders WHERE order_id LIKE ? OR address LIKE ? OR key = ? OR tg_user = ? OR discord_user = ?",
                   (like, like, text.upper(), number, number)):
        out.append(f"[order] {when(r[0])}  {r[1]}  {r[2]} {r[3]}  {r[4]}  €{r[5]}  send {r[7]} to {r[6]}  tg={r[8] or '-'} dc={r[9] or '-'}"
                   f"  informed={'yes' if r[10] else 'no'}  key={mask(r[11], reveal)}")
    for r in query(db, "SELECT created, order_id, status, label, quantity, usd, crypto, address, provider_order, link, group_id FROM boost_orders"
                       " WHERE order_id LIKE ? OR address LIKE ? OR link LIKE ? OR provider_order = ? OR group_id LIKE ?",
                   (like, like, like, number, like)):
        out.append(f"[boost] {when(r[0])}  {r[1]}  {r[2]}  {r[3]} x{r[4]}  ${r[5]}  {r[6]}  address={r[7] or '-'}  provider order={r[8] or '-'}  {r[9]}"
                   + (f"  cart={r[10]}" if r[10] else ""))
    for r in query(db, "SELECT created, group_id, status, usd, crypto, address, amount_crypto FROM boost_groups"
                       " WHERE group_id LIKE ? OR address LIKE ?", (like, like)):
        out.append(f"[boost cart] {when(r[0])}  {r[1]}  {r[2]}  ${r[3]}  send {r[6]} {r[4]} to {r[5]}")
    for r in query(db, "SELECT created, order_id, status, eur, address, discord_user, key FROM ltc_orders"
                       " WHERE order_id LIKE ? OR address LIKE ? OR key = ? OR discord_user = ?", (like, like, text.upper(), number)):
        out.append(f"[old LTC] {when(r[0])}  {r[1]}  {r[2]}  €{r[3]}  {r[4]}  dc={r[5]}  key={mask(r[6], reveal)}")
    for r in query(db, "SELECT invoice_id, user_id, days, amount, credited FROM crypto_invoices WHERE invoice_id = ? OR user_id = ?", (number, number)):
        out.append(f"[Crypto Bot] invoice {r[0]}  tg={r[1]}  {r[2]} days  €{r[3]}  credited={'yes' if r[4] else 'no'}")
    for r in query(db, "SELECT at, user_id, payload, amount, recurring, charge_id FROM stars_payments WHERE charge_id LIKE ? OR user_id = ?", (like, number)):
        out.append(f"[Stars] {when(r[0])}  tg={r[1]}  {r[3]} stars  {r[2]}{'  (renewal)' if r[4] else ''}  charge={r[5]}")
    for r in query(db, "SELECT key, days, order_id, used_by, used_at FROM keys WHERE key = ? OR order_id LIKE ? OR used_by = ?", (text.upper(), like, number)):
        out.append(f"[key] {mask(r[0], reveal)}  {r[1]} days  from={r[2] or 'made by hand'}  "
                   + (f"redeemed by tg={r[3]} on {when(r[4])}" if r[3] is not None else "not redeemed"))
    if number is not None:
        for (expires,) in query(db, "SELECT expires FROM subscriptions WHERE user_id = ?", (number,)):
            out.append(f"[subscription] tg={number}  until {when(expires)}" + ("" if expires > time.time() else "  (expired)"))
    return out or ["Nothing found. Stars purchases from before the recording went live are only visible as a subscription: search the Telegram id."]


def check(db, order_id):
    rows = query(db, "SELECT status, crypto, eur FROM orders WHERE order_id = ?", (order_id.strip(),))
    if not rows:
        return ["No Shkeeper order with this id."]
    import shkeeper_api
    out = [f"ours: {rows[0][0]}  {rows[0][1]}  €{rows[0][2]}"]
    try:
        for inv in shkeeper_api._request("GET", f"/api/v1/invoices/{order_id.strip()}").get("invoices", []):
            out.append(f"Shkeeper: {inv.get('status')}  balance {inv.get('balance_fiat')} of {inv.get('amount_fiat')} {inv.get('fiat')}"
                       f"  transactions: {len(inv.get('txs') or [])}")
    except Exception as exc:
        out.append(f"Shkeeper did not answer: {exc!r}")
    out.append("Shkeeper says PAID or OVERPAID while ours is not PAID: the payment arrived but was not credited.")
    return out


def main(argv):
    reveal = "--keys" in argv
    args = [a for a in argv if a != "--keys"]
    if not args or args[0] not in ("recent", "find", "check") or (args[0] != "recent" and len(args) < 2):
        print(__doc__)
        return 2
    load_env()
    path = os.environ.get("DATABASE_PATH", "adeleai.sqlite3")
    if not os.path.exists(path):
        print(f"Database not found: {path}")
        return 1
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    if args[0] == "recent":
        lines = recent(db, int(args[1]) if len(args) > 1 and args[1].isdigit() else 10, reveal)
    elif args[0] == "find":
        lines = find(db, " ".join(args[1:]), reveal)
    else:
        lines = check(db, args[1])
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
