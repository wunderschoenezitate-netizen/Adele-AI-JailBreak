"""Telegram bot for the boost shop: support relay and order status. Orders and payments stay on the website.

Runs as its own process with its own token (BOOST_BOT_TOKEN); each token may be polled by one process only.
Customers write to the bot, the admin (settings admin_id, the same person as in the main bot) answers by replying to
the forwarded message. /status <order id> shows payment and delivery progress. Alerts about sales and problems stay
in the main bot.
"""
import http.client
import json
import logging
import os
import socket
import sqlite3
import time

import boost

TOKEN = os.environ.get("BOOST_BOT_TOKEN", "")
DB = os.environ.get("DATABASE_PATH", "adeleai.sqlite3")
SITE = os.environ.get("BOOST_SITE_URL", "https://boost.adeleai.org")
MAX_TEXT = 1500
log = logging.getLogger("boost-bot")
_recent = {}

STATUS_LINES = {
    "NEW": "Creating the invoice.", "FAILED": "The invoice could not be created. Please place a new order.",
    "PENDING": "Waiting for your payment.", "PARTIAL": "Part of your payment arrived. Send the missing amount to the same address.",
    "PAID": "Payment received, your order is being started.", "SUBMITTING": "Payment received, your order is being started.",
    "SUBMITTED": "Your order has started.", "SUBMIT_FAILED": "We are checking your order and will get back to you here.",
    "CHECK": "We are checking your order and will get back to you here.", "REVIEW": "Your payment needs a check. Write here and include the order number.",
    "CLOSED": "This order was handled by support.",
}

if os.environ.get("FORCE_IPV4", "1") != "0":
    _getaddrinfo = socket.getaddrinfo
    socket.getaddrinfo = lambda host, port, family=0, *a, **k: _getaddrinfo(host, port, socket.AF_INET, *a, **k)


def api(method, **data):
    conn = http.client.HTTPSConnection("api.telegram.org", timeout=data.get("timeout", 0) + 15)
    try:
        conn.request("POST", f"/bot{TOKEN}/{method}", json.dumps(data).encode("utf-8"), {"Content-Type": "application/json"})
        result = json.loads(conn.getresponse().read())
    finally:
        conn.close()
    if not result.get("ok"):
        raise RuntimeError(f"{method}: {result}")
    return result["result"]


def send(chat, text):
    return api("sendMessage", chat_id=chat, text=text[:4000])


def init_db(db):
    db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS boost_support (message_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS boost_banned (user_id INTEGER PRIMARY KEY, at INTEGER NOT NULL)")
    db.commit()


def status_text(order):
    lines = [f"Order {order['order_id']}", f"{order['label']} x {order['quantity']}, ${order['usd']}",
             STATUS_LINES.get(order["status"], order["status"])]
    if order["status"] == "SUBMITTED":
        lines.append(f"Delivery: {order['provider_status'] or 'Pending'}" + (f", {order['remains']} remaining" if order["remains"] else ""))
    return "\n".join(lines)


def group_text(grp, lines):
    head = {"PENDING": "Waiting for your payment.", "PARTIAL": "Part of your payment arrived. Send the missing amount to the same address.",
            "REVIEW": "Your payment needs a check. Write here and include the order number.", "FAILED": "The invoice could not be created.",
            "CLOSED": "This order was handled by support.", "PAID": "Payment received."}.get(grp["status"], grp["status"])
    out = [f"Order {grp['group_id']}", f"{len(lines)} item(s), ${grp['usd']}", head]
    for line in lines:
        state = ((line["provider_status"] or "Pending") + (f", {line['remains']} remaining" if line["remains"] else "")
                 if line["status"] == "SUBMITTED" else STATUS_LINES.get(line["status"], line["status"]))
        out.append(f"- {line['label']} x {line['quantity']}: {state}")
    return "\n".join(out)


def too_fast(user, now):
    stamps = [t for t in _recent.get(user, []) if now - t < 60]
    _recent[user] = stamps + [now]
    return len(stamps) >= 5


def handle(update, db, send=send, now=None):
    now = time.time() if now is None else now
    message = update.get("message") or {}
    if message.get("chat", {}).get("type") != "private" or "from" not in message:
        return
    user, text = message["from"]["id"], (message.get("text") or "").strip()
    if not text:
        return
    row = db.execute("SELECT value FROM settings WHERE key='admin_id'").fetchone()
    admin = int(row[0]) if row else None
    if user != admin and db.execute("SELECT 1 FROM boost_banned WHERE user_id=?", (user,)).fetchone():
        return  # banned: no answer, nothing is forwarded to the admin
    if user == admin:
        reply_to = (message.get("reply_to_message") or {}).get("message_id")
        ticket = db.execute("SELECT user_id FROM boost_support WHERE message_id=?", (reply_to,)).fetchone() if reply_to else None
        command, _, arg = text.partition(" ")
        if command in ("/ban", "/unban"):
            target = arg.strip() or (str(ticket[0]) if ticket else "")
            if not target.isdigit():
                send(user, f"Usage: {command} <telegram id>, or send {command} as a reply to a forwarded customer message.")
            elif int(target) == admin:
                send(user, "That is you.")
            elif command == "/ban":
                with db:
                    db.execute("INSERT OR REPLACE INTO boost_banned VALUES (?, ?)", (int(target), int(now)))
                send(user, f"Banned {target}. Their messages are ignored without an answer. /unban {target} undoes it.")
            else:
                with db:
                    removed = db.execute("DELETE FROM boost_banned WHERE user_id=?", (int(target),)).rowcount
                send(user, f"Unbanned {target}." if removed else f"{target} was not banned.")
            return
        if command == "/banned":
            ids = [str(r[0]) for r in db.execute("SELECT user_id FROM boost_banned ORDER BY at DESC LIMIT 50")]
            send(user, "Banned: " + ", ".join(ids) if ids else "Nobody is banned.")
            return
        if ticket:
            send(ticket[0], "Support: " + text)
            send(user, "Reply sent.")
        else:
            send(user, "Reply to a forwarded customer message to answer it. Shop settings are in the main bot (/boost).")
        return
    command, _, arg = text.partition(" ")
    if command == "/start":
        send(user, f"Social media boosts. Order on {SITE} and pay in crypto.\n\nSend /status <order id> to see your order, "
                   "or write your question here and we will answer in this chat.")
    elif command == "/status":
        number = arg.strip().upper()
        if boost.BG_RE.fullmatch(number) and boost.group(db, number):
            send(user, group_text(boost.group(db, number), boost.group_lines(db, number)))
        else:
            order = boost.order(db, number) if boost.BO_RE.fullmatch(number) else None
            send(user, status_text(order) if order else "Send /status followed by your order number, like /status BO-0123456789ABCDEF.")
    elif command.startswith("/"):
        send(user, "Send /status <order id>, or just write your question.")
    elif too_fast(user, now):
        send(user, "Please wait a moment before sending more messages.")
    elif admin is None:
        send(user, "Support is not available right now. Please try again later.")
    else:
        try:
            sent = send(admin, f"Support from {user}:\n{text[:MAX_TEXT]}")
        except Exception:
            log.exception("Could not forward a support message")
            send(user, "Support is not available right now. Please try again later.")
            return
        with db:
            db.execute("INSERT OR REPLACE INTO boost_support VALUES (?, ?)", (sent["message_id"], user))
        send(user, "Thanks, we got your message and will answer here.")


def main():
    if not TOKEN:
        raise SystemExit("BOOST_BOT_TOKEN is not set")
    logging.basicConfig(level=logging.INFO)
    db = sqlite3.connect(DB, timeout=10)
    db.execute("PRAGMA journal_mode=WAL")
    import access
    access.init_db(db)
    init_db(db)
    api("deleteWebhook", drop_pending_updates=False)
    offset = 0
    while True:
        try:
            for update in api("getUpdates", offset=offset, timeout=25, allowed_updates=["message"]):
                offset = update["update_id"] + 1
                try:
                    handle(update, db)
                except Exception:
                    log.exception("Update %s failed", update.get("update_id"))
        except Exception:
            log.exception("Polling failed")
            time.sleep(5)


if __name__ == "__main__":
    main()
