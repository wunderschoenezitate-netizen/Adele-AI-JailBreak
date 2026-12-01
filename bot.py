import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal

import http.client
import json
import socket
from urllib.request import Request, urlopen

import access
import payment_config
import shkeeper_api

TOKEN = os.environ["BOT_TOKEN"]
CHANNEL = os.environ["PRIVATE_CHANNEL_ID"]
PUBLIC_CHANNEL = os.environ.get("PUBLIC_CHANNEL_ID", "")
PRIVATE_TOPIC_ID = int(os.environ.get("PRIVATE_TOPIC_ID", "0")) or None  # forum topic in the private group
DISCORD_WEBHOOK = os.environ.get("DISCORD_WEBHOOK_URL", "")  # public posts are mirrored here
DISCORD_UA = "AdeleAIBot/1.0"
STARS_PRICES = payment_config.STARS_PRICES  # Telegram Stars price per plan, shared with the website
STARS_TRIAL_PAYLOAD = "adeleai-stars-trial-v1"
STARS_PERIOD = 2592000  # Telegram only allows 30-day subscriptions in Stars; longer plans are one-time payments
STARS_PAYLOADS = {"30": "adeleai-monthly-v1", "90": "adeleai-stars-90-v1", "365": "adeleai-stars-365-v1"}
STARS_BY_PAYLOAD = {payload: plan for plan, payload in STARS_PAYLOADS.items()}
CRYPTO_TOKEN = os.environ.get("CRYPTO_PAY_TOKEN", "")
PLANS = {"30": ("5", 30), "90": ("13", 90), "365": ("48", 365)}
DB = os.environ.get("DATABASE_PATH", "adeleai.sqlite3")
logging.basicConfig(level=logging.INFO)


if os.environ.get("FORCE_IPV4", "1") != "0":
    # Python tries every resolved address in turn with the full timeout, so one blackholed IPv6 route costs 20-40 s.
    _getaddrinfo = socket.getaddrinfo
    socket.getaddrinfo = lambda host, port, family=0, *args, **kwargs: _getaddrinfo(host, port, socket.AF_INET, *args, **kwargs)

SLOW_CALL_SECONDS = 2.0
_local = threading.local()


def api(method, **data):
    # One kept-alive HTTPS connection per thread: no TLS handshake per call.
    body = json.dumps(data).encode("utf-8")
    timeout = data.get("timeout", 0) + 10 if method == "getUpdates" else 20
    started = time.monotonic()
    for attempt in (0, 1):
        conn = getattr(_local, "conn", None)
        reused = conn is not None
        if conn is None:
            conn = _local.conn = http.client.HTTPSConnection("api.telegram.org", timeout=timeout)
        elif conn.sock:
            conn.sock.settimeout(timeout)
        try:
            conn.request("POST", f"/bot{TOKEN}/{method}", body, {"Content-Type": "application/json"})
            raw = conn.getresponse().read()
            break
        except Exception as exc:
            conn.close()
            _local.conn = None
            # A connection the server closed while idle fails immediately; retry once on a fresh one.
            if reused and attempt == 0 and isinstance(exc, ConnectionError):
                continue
            raise
    elapsed = time.monotonic() - started
    if elapsed > SLOW_CALL_SECONDS and method != "getUpdates":
        logging.warning("Slow Telegram call %s: %.1f s", method, elapsed)
    result = json.loads(raw)
    if not result.get("ok"):
        raise RuntimeError(f"{method}: {result}")
    return result.get("result")


def send(chat, text, markup=None):
    data = {"chat_id": chat, "text": text}
    if markup is not None:
        data["reply_markup"] = markup
    api("sendMessage", **data)


def crypto_api(method, **data):
    request = Request("https://pay.crypt.bot/api/" + method,
                      data=json.dumps(data).encode("utf-8"),
                      headers={"Content-Type": "application/json", "Crypto-Pay-API-Token": CRYPTO_TOKEN,
                               "User-Agent": "AdeleAIPrivateBot/1.0"})
    with urlopen(request, timeout=15) as response:
        result = json.load(response)
    if not result.get("ok"):
        raise RuntimeError(f"Crypto Pay {method}: {result.get('error')}")
    return result["result"]


def menu(chat):
    send(chat, "DdeleAI Private 🔒 — everything you need to use AI without limits.\n\nInside:\n🔓 Jailbreaks for all top models\n🆓 Ways to get free access to paid AI\n⚡ Working prompts and workflows\n📢 Everything before anyone else\n\nChoose an action 👇", {
        "keyboard": [[{"text": "💳 Subscription"}, {"text": "📊 My status"}],
                     [{"text": "🔗 Referral link"}, {"text": "📋 Information"}],
                     [{"text": "🆘 Support"}]],
        "resize_keyboard": True})


def action(name, user, db):
    row = db.execute("SELECT expires FROM subscriptions WHERE user_id=?", (user,)).fetchone()
    active = bool(row and row[0] > time.time())
    if name == "buy":
        online = [payment_config.COIN_LABELS[c] for c in shkeeper_api.available_coins() if c in payment_config.COIN_LABELS]
        send(user, "AdeleAI Private plans\n\n30 days — €5\n90 days — €13\n365 days — €48\n\nPay with Telegram Stars"
                   + (f" or with {', '.join(online)}" if online else "")
                   + ". Stars: the 30-day plan is a monthly subscription, the 90- and 365-day plans are a one-time payment. "
                     "Each purchase grants access for the selected period.", {
            "inline_keyboard": [[{"text": "30 days · €5", "callback_data": "plan_30"}],
                                [{"text": "90 days · €13", "callback_data": "plan_90"}],
                                [{"text": "365 days · €48", "callback_data": "plan_365"}]]
                               + ([[{"text": f"🎁 {payment_config.TRIAL_DAYS}-day trial · {payment_config.STARS_TRIAL_PRICE} ⭐",
                                     "callback_data": "trial"}]] if access.trial_available(db, user) else [])})
    elif name == "trial":
        if not access.trial_available(db, user):
            send(user, "The trial is not available. Tap 💳 Subscription to see the plans.")
            return
        days, amount = payment_config.TRIAL_DAYS, payment_config.STARS_TRIAL_PRICE
        try:
            link = api("createInvoiceLink", title=f"AdeleAI Private · {days}-day trial", provider_token="", currency="XTR",
                       description=f"{days} days of access to the private group. One payment, no renewal, once per person.",
                       payload=STARS_TRIAL_PAYLOAD, prices=[{"label": f"{days} days", "amount": amount}])
        except Exception:
            logging.exception("Could not create the trial invoice for %s", user)
            send(user, "Telegram Stars are not available right now. Please try again later or tap 🆘 Support.")
            return
        send(user, f"🎁 {amount} Stars for {days} days of access. This is a one-time payment and does not renew. "
                   "Your invitation arrives here as soon as the payment goes through.",
             {"inline_keyboard": [[{"text": f"Pay {amount} ⭐", "url": link}]]})
    elif name.startswith("plan_") and name[5:] in PLANS:
        plan = name[5:]
        coins = shkeeper_api.available_coins()
        stars = plan in STARS_PRICES
        if not coins and not CRYPTO_TOKEN and not stars:
            send(user, "Crypto payments are being set up. Please tap 🆘 Support to open a ticket.")
            return
        if not coins and not stars:
            action("cb_" + plan, user, db)
            return
        price, days = PLANS[plan]
        rows = [[{"text": payment_config.COIN_LABELS[c], "callback_data": f"pay_{plan}_{c}"}] for c in coins]
        if CRYPTO_TOKEN:
            rows.append([{"text": "Crypto Bot (Telegram wallet)", "callback_data": "cb_" + plan}])
        if stars:
            suffix = " per month" if plan == "30" else ""
            rows.append([{"text": f"⭐ Telegram Stars ({STARS_PRICES[plan]} ⭐{suffix})", "callback_data": "stars_" + plan}])
        send(user, f"{days} days · €{price}\n\nChoose how you want to pay:", {"inline_keyboard": rows})
    elif name.startswith("stars_") and name[6:] in STARS_PRICES:
        plan = name[6:]
        days, amount = PLANS[plan][1], STARS_PRICES[plan]
        recurring = plan == "30"
        params = dict(title=f"AdeleAI Private · {days} days", payload=STARS_PAYLOADS[plan], provider_token="", currency="XTR",
                      prices=[{"label": f"{days} days", "amount": amount}])
        if recurring:
            params["description"] = "Access to the private group. Renews every 30 days until you cancel it in Telegram."
            params["subscription_period"] = STARS_PERIOD
        else:
            params["description"] = f"Access to the private group for {days} days. One payment, no renewal."
        try:
            link = api("createInvoiceLink", **params)
        except Exception:
            logging.exception("Could not create the Stars invoice for %s", user)
            send(user, "Telegram Stars are not available right now. Please pick another payment method or tap 🆘 Support.")
            return
        note = ("This is a subscription: Telegram renews it every 30 days until you cancel it in your Telegram settings."
                if recurring else "This is a one-time payment and does not renew.")
        send(user, f"⭐ {amount} Stars for {days} days of access.\n{note} Your invitation arrives here as soon as the payment goes through.",
             {"inline_keyboard": [[{"text": f"Pay {amount} ⭐", "url": link}]]})
    elif name.startswith("pay_"):
        parts = name.split("_", 2)
        if len(parts) != 3 or parts[1] not in PLANS or parts[2] not in shkeeper_api.available_coins():
            send(user, "This payment option is no longer available. Tap 💳 Subscription to start again.")
            return
        try:
            order = access.create_order(db, "telegram", parts[1], parts[2], tg_user=user)
        except Exception:
            logging.exception("Shkeeper invoice failed for %s", user)
            send(user, "The payment service is not reachable right now. Please try again in a few minutes.")
            return
        send(user, f"🧾 Order {order['order_id']}\n{order['days']} days · €{order['eur']}\n\n"
                   f"Send exactly {order['amount_crypto']} {payment_config.COIN_LABELS[order['crypto']]} to:\n"
                   f"{order['address']}\n\nOnly send this coin on this network. The amount is held for one hour. "
                   "You get your invitation here as soon as the payment is confirmed.\n\n"
                   f"Status: {payment_config.PUBLIC_BASE_URL}/order/{order['token']}")
    elif name.startswith("cb_") and name[3:] in PLANS:
        if not CRYPTO_TOKEN:
            send(user, "Crypto payments are being set up. Please tap 🆘 Support to open a ticket.")
            return
        price, days = PLANS[name[3:]]
        invoice = crypto_api("createInvoice", currency_type="fiat", fiat="EUR", amount=price,
                             accepted_assets="USDT,ETH,BTC,LTC", description=f"AdeleAI Private — {days} days",
                             payload=f"{user}:{days}", expires_in=3600)
        db.execute("INSERT INTO crypto_invoices (invoice_id, user_id, days, amount) VALUES (?, ?, ?, ?)",
                   (invoice["invoice_id"], user, days, price))
        db.commit()
        send(user, f"Pay €{price} for {days} days. This invoice expires in one hour.", {
            "inline_keyboard": [[{"text": "Pay with Crypto Bot", "url": invoice["bot_invoice_url"]}]]})
    elif name == "status":
        if active:
            expiry = datetime.fromtimestamp(row[0], timezone.utc).strftime("%d %b %Y, %H:%M UTC")
            send(user, f"✅ Your subscription is active until {expiry}.")
            invite(user)
        else:
            send(user, "You don't have an active subscription. Tap Subscription to join.")
    elif name == "referral":
        started, subscribed = access.referral_stats(db, user)
        username = api("getMe")["username"]
        text = (f"Your referral link:\nhttps://t.me/{username}?start=ref_{user}\n\n"
                f"People who started the bot through your link: {started}\n"
                f"Members who subscribed through your link: {subscribed}")
        if payment_config.AFFILIATE_PERCENT > 0:
            c = access.commission_stats(db, user)
            scope = "their first crypto purchase" if payment_config.AFFILIATE_FIRST_ONLY else "each crypto purchase"
            text += (f"\n\n💶 Commission: {payment_config.AFFILIATE_PERCENT.normalize():f}% of the price of {scope}. "
                     f"It becomes payable {payment_config.AFFILIATE_HOLD_DAYS} days after the purchase.\n"
                     f"Earned {access.money(c['earned'])} · waiting {access.money(c['pending'])} · "
                     f"payable {access.money(c['payable'])} · paid {access.money(c['paid'])}\n"
                     "To get paid, tap 🆘 Support and send your wallet address for BTC, LTC, ETH or USDT. Say which coin it is, and for USDT which network (for example Ethereum).")
        send(user, text)
    elif name == "info":
        send(user, "AdeleAI Private gives subscribers access to the private group.\n\nPlans: 30 days €5, 90 days €13, 365 days €48. Crypto plans require a new payment to renew.\n\nPayment support: tap 🆘 Support in the menu to open a ticket.")


def invite(chat):
    link = api("createChatInviteLink", chat_id=CHANNEL, member_limit=1,
               expire_date=int(time.time()) + 3600)["invite_link"]
    send(chat, "Your subscription is active. This single-use invitation expires in one hour:\n" + link)


MEDIA_KEYS = ("photo", "document", "video", "animation", "audio", "voice", "video_note", "sticker")


def has_media(message):
    return any(key in message for key in MEDIA_KEYS)


def discord_escape(chunk):
    # Only escape characters Discord would otherwise turn into formatting.
    return re.sub(r"([\*_~`|])", r"\\1", chunk)


def discord_render(chunk, depth):
    text = chunk if (depth["code"] or depth["raw"]) else discord_escape(chunk)
    if depth["quote"]:
        text = text.replace("\n", "\n> ")
    return text


def telegram_to_discord_md(text, entities):
    """Convert Telegram text + entities (UTF-16 offsets) to Discord markdown."""
    units = text.encode("utf-16-le")
    total = len(units) // 2

    def slice_units(a, b):
        return units[a * 2:b * 2].decode("utf-16-le")

    simple = {"bold": ("**", "**"), "italic": ("*", "*"), "underline": ("__", "__"),
              "strikethrough": ("~~", "~~"), "spoiler": ("||", "||")}
    events = []  # (pos, rank, sort_key, open_marker, close_marker, mode)
    for e in entities or []:
        start, end = e["offset"], e["offset"] + e["length"]
        kind = e["type"]
        if kind == "text_link":
            o, c, mode = "[", f"]({e['url']})", None
        elif kind == "mention":
            handle = slice_units(start, end).lstrip("@")
            o, c, mode = "[", f"](https://t.me/{handle})", "raw"
        elif kind in simple:
            (o, c), mode = simple[kind], None
        elif kind == "code":
            o, c, mode = "`", "`", "code"
        elif kind == "pre":
            o, c, mode = "```\n", "\n```", "code"
        elif kind in ("blockquote", "expandable_blockquote"):
            o, c, mode = "> ", "", "quote"
        else:
            continue
        events.append((start, 1, -end, o, mode, True))
        events.append((end, 0, -start, c, mode, False))

    out, cursor = [], 0
    depth = {"code": 0, "raw": 0, "quote": 0}
    for pos, _, _, marker, mode, opening in sorted(events, key=lambda ev: (ev[0], ev[1], ev[2])):
        out.append(discord_render(slice_units(cursor, pos), depth))
        out.append(marker)
        cursor = pos
        if mode:
            depth[mode] += 1 if opening else -1
    out.append(discord_render(slice_units(cursor, total), depth))
    return "".join(out)


def discord_post(body, content_type):
    req = Request(DISCORD_WEBHOOK, data=body, headers={"Content-Type": content_type, "User-Agent": DISCORD_UA})
    with urlopen(req, timeout=30) as response:
        response.read()


def media_info(message):
    for key in MEDIA_KEYS:
        if key in message:
            item = message[key][-1] if key == "photo" else message[key]
            name = item.get("file_name") or ("photo.jpg" if key == "photo" else f"{key}")
            return item["file_id"], name, item.get("file_size")
    return None


def mirror_to_discord(body_text, entities, media_message=None):
    if not DISCORD_WEBHOOK:
        return
    md = telegram_to_discord_md(body_text or "", entities or [])[:4000]
    payload = {"username": "Adele AI"}
    if md:
        payload["embeds"] = [{"description": md, "color": 0x0EA5E9}]
    info = media_info(media_message) if media_message else None
    if info is None or (info[2] or 0) > 9_000_000:
        if "embeds" in payload:
            discord_post(json.dumps(payload).encode("utf-8"), "application/json")
        return
    file_id, filename, _ = info
    file_path = api("getFile", file_id=file_id)["file_path"]
    with urlopen(f"https://api.telegram.org/file/bot{TOKEN}/{file_path}", timeout=60) as response:
        data = response.read()
    boundary = uuid.uuid4().hex
    body = b"".join([
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"payload_json\"\r\n"
        f"Content-Type: application/json\r\n\r\n{json.dumps(payload)}\r\n".encode("utf-8"),
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"files[0]\"; filename=\"{filename}\"\r\n"
        f"Content-Type: application/octet-stream\r\n\r\n".encode("utf-8"),
        data, b"\r\n", f"--{boundary}--\r\n".encode("utf-8"),
    ])
    discord_post(body, f"multipart/form-data; boundary={boundary}")


KEY_RE = re.compile(r"ADL-[A-Z2-9]{4}-[A-Z2-9]{4}-[A-Z2-9]{4}")


def redeem_key(user, key, db):
    """Return an error message, or None when the key was accepted."""
    return access.redeem_key(db, user, key)


# Reply-keyboard buttons. Pressing one while a support message is awaited cancels the support step instead of
# being sent to support as the message text.
MENU_CHOICES = {"💳 Subscription": "buy", "📊 My status": "status", "🔗 Referral link": "referral", "📋 Information": "info"}


WORKING_USAGE = ("Usage: /working <model> | <working|partial|patched> | <short note>\n"
                 "Sets the row and its last-tested date to today. /working remove <model> deletes a row.")
SAMPLE_USAGE = "Usage: /sample add <title> | <text>   or   /sample remove <id>"


def handle(update, db):
    if "pre_checkout_query" in update:
        q = update["pre_checkout_query"]
        plan = STARS_BY_PAYLOAD.get(q.get("invoice_payload"))
        if q.get("invoice_payload") == STARS_TRIAL_PAYLOAD:
            valid = (q.get("currency") == "XTR" and q.get("total_amount") == payment_config.STARS_TRIAL_PRICE
                     and access.trial_available(db, q.get("from", {}).get("id")))
        else:
            valid = plan is not None and q.get("currency") == "XTR" and q.get("total_amount") == STARS_PRICES[plan]
        args = {"pre_checkout_query_id": q["id"], "ok": valid}
        if not valid:
            args["error_message"] = "This invoice is no longer valid. Please start again."
        api("answerPreCheckoutQuery", **args)
        return
    if "callback_query" in update:
        q = update["callback_query"]
        api("answerCallbackQuery", callback_query_id=q["id"])
        user = q["from"]["id"]
        action(q["data"], user, db)
        return
    message = update.get("message", {})
    if message.get("new_chat_members") and str(message.get("chat", {}).get("id")) == str(CHANNEL):
        # Telegram's "X joined the group" service message in the private group.
        try:
            api("deleteMessage", chat_id=message["chat"]["id"], message_id=message["message_id"])
        except Exception:
            logging.exception("Could not delete join message %s", message.get("message_id"))
        return
    if message.get("chat", {}).get("type") != "private":
        return
    user = message["from"]["id"]
    text = message.get("text", "")
    admin = db.execute("SELECT value FROM settings WHERE key='admin_id'").fetchone()
    admin_id = int(admin[0]) if admin else None
    if user == admin_id and text.startswith("/post "):
        parts = text.split(maxsplit=2)
        if len(parts) < 3:
            send(user, "Usage: /post @channel Your message")
            return
        target, content = parts[1], parts[2]
        try:
            member = api("getChatMember", chat_id=target, user_id=user)
            if member.get("status") not in ("creator", "administrator"):
                send(user, "You must be an administrator of the target channel.")
                return
            send(target, content)
            send(user, "Message published.")
        except Exception:
            logging.exception("Channel post failed")
            send(user, "Could not publish. Check the channel name and the bot's posting permissions.")
        return
    if user == admin_id and text.split()[:1] == ["/working"]:
        arg = text[len("/working"):].strip()
        if not arg:
            rows = access.working_rows(db)
            send(user, "Rows on the website:\n" + "\n".join(f"{m}: {s}" + (f" ({n})" if n else "") for m, s, n, _ in rows)
                 if rows else "No rows yet.\n" + WORKING_USAGE)
        elif arg.startswith("remove "):
            send(user, "Removed." if access.remove_working(db, arg[len("remove "):]) else "No such model.")
        else:
            parts = [p.strip() for p in arg.split("|", 2)]
            error = access.set_working(db, parts[0], parts[1] if len(parts) > 1 else "", parts[2] if len(parts) > 2 else "") if len(parts) > 1 else WORKING_USAGE
            send(user, error or f"Saved. The website shows {parts[0]} as {parts[1].lower()}, tested today.")
        return
    if user == admin_id and text.split()[:1] == ["/sample"]:
        arg = text[len("/sample"):].strip()
        if arg.startswith("remove ") and arg[len("remove "):].strip().isdigit():
            send(user, "Removed." if access.remove_sample(db, int(arg[len("remove "):])) else "No such sample.")
        elif arg.startswith("add "):
            title, _, body = arg[len("add "):].partition("|")
            sample_id, error = access.add_sample(db, title, body)
            send(user, error or f"Saved as sample {sample_id}. The website shows the newest three.")
        elif not arg:
            rows = access.sample_rows(db, 20)
            send(user, "\n".join(f"{i}: {t}" for i, t, _, _ in rows) if rows else "No samples yet.\n" + SAMPLE_USAGE)
        else:
            send(user, SAMPLE_USAGE)
        return
    if user == admin_id and text.split()[:1] == ["/stats"]:
        if text.split()[1:] == ["reset"]:
            access.reset_stats(db)
            send(user, "Zero point set to now. /stats counts only orders created from here on.")
            return
        since, channels, active = access.order_funnel(db)
        lines = ["Since " + (datetime.fromtimestamp(since, timezone.utc).strftime("%d %b %Y, %H:%M UTC") if since else "the beginning")
                 + " (set a new zero point with /stats reset)"]
        for channel in sorted(channels):
            c = channels[channel]
            lines.append(f"{channel}: {c['orders']} orders · {c['paid']} paid (€{c['revenue']}) · {c['open']} open · {c['abandoned']} abandoned")
        if not channels:
            lines.append("No orders yet.")
        lines.append(f"Active subscriptions (all channels): {active}")
        lines.append("Counts Shkeeper orders only. Stars and Crypto Bot purchases are not in this list.")
        send(user, "\n".join(lines))
        return
    if user == admin_id and text == "/commissions":
        rows = access.commission_balances(db)
        if rows:
            send(user, "Payable commissions:\n" + "\n".join(f"{uid}: {access.money(cents)}" for uid, cents in rows)
                 + "\n\nAfter you have sent the money, mark it with /payout <user id>.")
        else:
            send(user, "No commissions are payable right now.")
        return
    if user == admin_id and text.startswith("/payout"):
        arg = text[len("/payout"):].strip()
        if not arg.isdigit():
            send(user, "Usage: /payout <user id>. Marks everything payable for that user as paid.")
            return
        total = access.pay_out(db, int(arg))
        send(user, f"Marked {access.money(total)} as paid for {arg}." if total else "Nothing is payable for that user.")
        return
    if user == admin_id and text.split()[:1] == ["/boost"]:
        send(user, boost_admin(db, text[len("/boost"):].split()))
        return
    if user == admin_id and text.split()[:1] in (["/orders"], ["/find"], ["/check"]):
        import lookup
        command, _, arg = text.partition(" ")
        arg = arg.strip()
        if command == "/orders":
            lines = lookup.recent(db, int(arg) if arg.isdigit() and 0 < int(arg) <= 30 else 10)
        elif not arg:
            lines = ["Usage: /orders [count] · /find <order id part, address, Telegram or Discord id, key, Stars charge id> · /check <order id>"]
        elif command == "/find":
            lines = lookup.find(db, arg)
        else:
            lines = lookup.check(db, arg)
        out = "\n".join(lines)
        send(user, out if len(out) <= 3900 else out[:3900] + "\n… (cut, narrow the search)")
        return
    if user == admin_id and message.get("reply_to_message") and text:
        reply_id = message["reply_to_message"]["message_id"]
        ticket = db.execute("SELECT user_id FROM support_messages WHERE message_id=?", (reply_id,)).fetchone()
        if ticket:
            send(ticket[0], "💬 Support: " + text)
            send(user, "Reply sent.")
            return
    key_candidate = text.strip().upper()
    if KEY_RE.fullmatch(key_candidate):
        error = redeem_key(user, key_candidate, db)
        if error:
            send(user, error)
        else:
            send(user, "✅ Key accepted. Your access is active.")
            invite(user)
        return
    if user == admin_id and text == "/open":
        db.execute("INSERT OR REPLACE INTO admin_post_mode VALUES (?)", (user,))
        db.commit()
        send(user, "📝 Post mode on. Your next message (text, photo or file) goes to the public channel and Discord. /cancel to stop.")
        return
    is_post_command = text.startswith("/") and not text.startswith(("/public ", "/private "))
    in_post_mode = db.execute("SELECT 1 FROM admin_post_mode WHERE user_id=?", (user,)).fetchone()
    if user == admin_id:
        # Route diagnostics for the admin only; logs message kinds, never content.
        logging.info("Admin message %s: kinds=%s post_mode=%s reply=%s command=%s", message.get("message_id"),
                     sorted(k for k in message if k not in ("from", "chat", "date", "message_id")),
                     bool(in_post_mode), bool(message.get("reply_to_message")), is_post_command)
    if user == admin_id and in_post_mode and not message.get("reply_to_message") and not is_post_command and (text or has_media(message)):
        # Default target is the public jailbreak channel. Start a text or caption with "/private " for the private channel.
        media = has_media(message)
        body = message.get("caption", "") if media else text
        entities_key = "caption_entities" if media else "entities"
        entities = message.get(entities_key) or []
        target, name, cut, thread = PUBLIC_CHANNEL, "public channel", 0, None
        for prefix, prefix_target, prefix_name in (("/private ", CHANNEL, "private channel"), ("/public ", PUBLIC_CHANNEL, "public channel")):
            if body.startswith(prefix):
                target, name, cut = prefix_target, prefix_name, len(prefix)
                thread = PRIVATE_TOPIC_ID if prefix_target == CHANNEL else None
                break
        if not target:
            send(user, "No target channel is configured.")
            return
        new_body = body[cut:]
        # Shift formatting entities so bold, links, etc. survive the prefix removal.
        new_entities = [{**e, "offset": e["offset"] - cut} for e in entities if e["offset"] >= cut] if cut else entities
        try:
            if media:
                params = {"chat_id": target, "from_chat_id": user, "message_id": message["message_id"]}
                if thread:
                    params["message_thread_id"] = thread
                if cut:
                    params["caption"] = new_body
                    params["caption_entities"] = new_entities
                api("copyMessage", **params)
            elif cut:
                if not new_body:
                    send(user, "Nothing to post.")
                    return
                api("sendMessage", chat_id=target, text=new_body, entities=new_entities,
                    **({"message_thread_id": thread} if thread else {}))
            else:
                api("copyMessage", chat_id=target, from_chat_id=user, message_id=message["message_id"],
                    **({"message_thread_id": thread} if thread else {}))
            db.execute("DELETE FROM admin_post_mode WHERE user_id=?", (user,))
            db.commit()
            logging.info("Admin post %s copied to %s", message.get("message_id"), name)
            send(user, f"✅ Posted to the {name}.")
        except Exception:
            logging.exception("Channel post failed")
            send(user, f"Could not post to the {name}. Check the bot's posting permissions.")
        return
    if text == "🆘 Support" or text == "/support":
        db.execute("INSERT OR REPLACE INTO support_pending VALUES (?)", (user,))
        db.commit()
        send(user, "Send your support message here. Use /cancel to cancel.")
        return
    if text == "/cancel":
        db.execute("DELETE FROM support_pending WHERE user_id=?", (user,))
        db.execute("DELETE FROM admin_post_mode WHERE user_id=?", (user,))
        db.commit()
        send(user, "Cancelled.")
        return
    support_pending = db.execute("SELECT 1 FROM support_pending WHERE user_id=?", (user,)).fetchone()
    if support_pending and (text in MENU_CHOICES or text.startswith("/")):
        db.execute("DELETE FROM support_pending WHERE user_id=?", (user,))
        db.commit()
        support_pending = None
    if support_pending and text:
        if not admin_id:
            send(user, "Support is currently unavailable. Please try again later.")
            return
        result = api("sendMessage", chat_id=admin_id, text=f"Support request from user {user}:\n\n{text}\n\nReply to this message to respond.")
        db.execute("INSERT INTO support_messages VALUES (?, ?)", (result["message_id"], user))
        db.execute("DELETE FROM support_pending WHERE user_id=?", (user,))
        db.commit()
        send(user, "Your message was sent to support.")
        return
    payment = message.get("successful_payment")
    if payment:
        if payment.get("invoice_payload") == STARS_TRIAL_PAYLOAD:
            if payment.get("currency") != "XTR" or payment.get("total_amount") != payment_config.STARS_TRIAL_PRICE:
                logging.error("Unexpected trial payment from %s", user)
                return
            access.grant_trial(db, user)
            with db:
                access.record_stars_payment(db, user, payment)
            invite(user)
            return
        plan = STARS_BY_PAYLOAD.get(payment.get("invoice_payload"))
        if plan is None or payment.get("currency") != "XTR" or payment.get("total_amount") != STARS_PRICES[plan]:
            logging.error("Unexpected payment from %s", user)
            return
        with db:
            if plan == "30":
                expires = payment.get("subscription_expiration_date", int(time.time()) + STARS_PERIOD)
                db.execute("INSERT INTO subscriptions VALUES (?, ?) ON CONFLICT(user_id) DO UPDATE SET expires=max(expires, excluded.expires)", (user, expires))
            else:
                access.extend_subscription(db, user, PLANS[plan][1])
            access.referral_qualify(db, user)
            access.record_stars_payment(db, user, payment)
        invite(user)
    elif message.get("text", "").split(" ")[0].split("@")[0] == "/start":
        parts = message.get("text", "").split(maxsplit=1)
        if len(parts) == 2 and parts[1].startswith("key_") and KEY_RE.fullmatch(parts[1][4:].upper()):
            # Deep link from the website or a Discord DM: t.me/<bot>?start=key_ADL-XXXX-XXXX-XXXX
            db.execute("INSERT OR IGNORE INTO users (user_id, referrer_id) VALUES (?, NULL)", (user,))
            db.commit()
            error = redeem_key(user, parts[1][4:].upper(), db)
            if error:
                send(user, error)
            else:
                send(user, "✅ Key accepted. Your access is active.")
                invite(user)
            menu(user)
            return
        if len(parts) == 2 and (parts[1] == "trial" or (parts[1].startswith("stars_") and parts[1][6:] in STARS_PRICES)):
            # Deep link from the website's Telegram Stars option: t.me/<bot>?start=stars_90 or ?start=trial
            db.execute("INSERT OR IGNORE INTO users (user_id, referrer_id) VALUES (?, NULL)", (user,))
            db.commit()
            action(parts[1], user, db)
            return
        referrer = None
        if len(parts) == 2 and parts[1].startswith("ref_") and parts[1][4:].isdigit():
            candidate = int(parts[1][4:])
            if candidate != user and db.execute("SELECT 1 FROM users WHERE user_id=?", (candidate,)).fetchone():
                referrer = candidate
        db.execute("INSERT OR IGNORE INTO users (user_id, referrer_id) VALUES (?, ?)", (user, referrer))
        db.commit()
        menu(user)
    elif message.get("text", "").split(" ")[0].split("@")[0] == "/paysupport":
        send(user, "For payment support, tap 🆘 Support in the menu to open a ticket.")
    else:
        selected = MENU_CHOICES.get(message.get("text"))
        if selected:
            action(selected, user, db)
        elif user == admin_id:
            logging.info("Admin message %s matched no handler", message.get("message_id"))


def expire_members(db):
    for user, in db.execute("SELECT user_id FROM subscriptions WHERE expires <= ?", (int(time.time()),)).fetchall():
        try:
            api("banChatMember", chat_id=CHANNEL, user_id=user)
            api("unbanChatMember", chat_id=CHANNEL, user_id=user, only_if_banned=True)
            db.execute("DELETE FROM subscriptions WHERE user_id=?", (user,))
            db.commit()
        except Exception:
            logging.exception("Could not remove expired subscriber %s", user)


def check_crypto_payments(db):
    if not CRYPTO_TOKEN:
        return
    pending = db.execute("SELECT invoice_id, user_id, days, amount FROM crypto_invoices WHERE credited=0").fetchall()
    for invoice_id, user, days, amount in pending:
        invoices = crypto_api("getInvoices", invoice_ids=str(invoice_id), count=1).get("items", [])
        if not invoices:
            continue
        invoice = invoices[0]
        if invoice.get("status") == "expired":
            db.execute("DELETE FROM crypto_invoices WHERE invoice_id=?", (invoice_id,))
            db.commit()
            continue
        if invoice.get("status") != "paid":
            continue
        if invoice.get("fiat") != "EUR" or Decimal(invoice.get("amount", "0")) != Decimal(amount) or invoice.get("payload") != f"{user}:{days}":
            logging.error("Invoice %s has unexpected payment details", invoice_id)
            continue
        with db:
            row = db.execute("SELECT expires FROM subscriptions WHERE user_id=?", (user,)).fetchone()
            expires = max(int(time.time()), row[0] if row else 0) + days * 86400
            db.execute("INSERT INTO subscriptions VALUES (?, ?) ON CONFLICT(user_id) DO UPDATE SET expires=excluded.expires", (user, expires))
            db.execute("UPDATE crypto_invoices SET credited=1 WHERE invoice_id=?", (invoice_id,))
            access.referral_qualify(db, user)
            access.accrue_commission(db, user, f"cb:{invoice_id}", amount)
        try:
            invite(user)
        except Exception:
            logging.exception("Could not send invite for invoice %s; user can use My status", invoice_id)


def notify_shkeeper_payments(db):
    # Orders paid through Shkeeper are granted by the web service's callback handler; the invite is sent here
    # because this is the only process that talks to Telegram for the bot token.
    for order_id, user, _, days in access.pending_notifications(db, "tg_user"):
        try:
            send(user, f"✅ Payment for order {order_id} confirmed: {days} days added.")
            invite(user)
            access.mark_notified(db, order_id)
        except Exception:
            logging.exception("Could not notify %s about order %s", user, order_id)


def notify_commissions(db):
    for commission_id, referrer, cents in access.pending_commission_notices(db):
        try:
            send(referrer, f"💶 You earned {access.money(cents)} commission for a purchase by a member you invited. "
                           f"It becomes payable after {payment_config.AFFILIATE_HOLD_DAYS} days. "
                           "Tap 🔗 Referral link to see your balance.")
            access.mark_commission_notified(db, commission_id)
        except Exception:
            logging.exception("Could not notify %s about commission %s", referrer, commission_id)


BOOST_USAGE = ("/boost: shop status\n/boost services [search]: list provider services\n/boost add <service id> [label]\n"
               "/boost remove <service id>\n/boost markup <percent>: your margin on the provider price\n"
               "/boost price <service id> <usd per 1000> (- clears it): fixed price instead of the markup\n/boost lowbalance <usd>: warn me below this free balance\n/boost describe <product slug> <text> (- clears it; slug like tiktok-followers)\n/boost retry <order id> · /boost close <order id>")


def boost_admin(db, args):
    import boost
    try:
        if not args:
            markup = boost.get_markup(db)
            lines = [boost.closed_reason(db) or "Shop is open.",
                     "Markup: " + (f"{markup}%" if markup is not None else "not set (the shop stays closed until you set it)")]
            try:
                funds, committed, free = boost.free_balance(db)
                lines.append(f"Provider balance: ${boost.money(funds)} · needed for open orders: ${boost.money(committed)} · free: ${boost.money(free)}"
                             f" · warning below ${boost.money(boost.get_low_balance(db))}")
                lines += [f"{s['id']}: {s['label']} · ${boost.money(s['per_1000'])} per 1000{' (fixed)' if s['fixed'] is not None else ''} · {s['min_order']}-{s['max']}" if s["per_1000"] is not None
                          else f"{s['id']}: {s['label']}" for s in boost.catalogue(db)]
            except boost.ProviderError as exc:
                lines.append(f"Provider not reachable: {exc}")
            return "\n".join(lines + ["", BOOST_USAGE])
        command, rest = args[0], args[1:]
        if command == "services":
            needle = " ".join(rest).lower()
            found = [(i, s) for i, s in sorted(boost.provider_services(force=True).items())
                     if needle in f"{s['name']} {s['category']}".lower()]
            lines = [f"{i}: {s['name']} [{s['category']}] ${s['rate']} per 1000 · {s['min']}-{s['max']}{' · refill' if s['refill'] else ''}"
                     for i, s in found[:25]]
            return "\n".join(lines + ([f"... {len(found) - 25} more, narrow the search"] if len(found) > 25 else [])) or "No service matches."
        if command == "add" and rest and rest[0].isdigit():
            info = boost.add_service(db, int(rest[0]), " ".join(rest[1:]) or None)
            return f"Added {rest[0]}: {info['name']}, provider ${info['rate']} per 1000. " + ("" if boost.get_markup(db) is not None else "Set /boost markup <percent> to open the shop.")
        if command == "remove" and rest and rest[0].isdigit():
            return "Removed." if boost.remove_service(db, int(rest[0])) else "That service is not in the list."
        if command == "markup" and len(rest) == 1:
            boost.set_markup(db, rest[0])
            return f"Markup set to {boost.get_markup(db)}%."
        if command == "price" and len(rest) == 2 and rest[0].isdigit():
            changed = boost.set_price(db, int(rest[0]), rest[1])
            if not changed:
                return "That service is not in the list."
            return "Fixed price removed, rate plus markup applies again." if rest[1] == "-" else f"{rest[0]} is now sold at ${boost.money(rest[1])} per 1000."
        if command == "lowbalance" and len(rest) == 1:
            boost.set_low_balance(db, rest[0])
            return f"You will be warned when the free balance drops below ${boost.money(boost.get_low_balance(db))}."
        if command == "describe" and rest:
            boost.set_description(db, rest[0], " ".join(rest[1:]))
            return ("Description cleared, the default text is used." if len(rest) == 1 or " ".join(rest[1:]).strip() == "-"
                    else f"Description for {rest[0]} saved.")
        if command == "retry" and len(rest) == 1:
            return "Queued again." if boost.retry(db, rest[0]) else "Only orders in SUBMIT_FAILED or CHECK can be retried."
        if command == "close" and len(rest) == 1:
            return "Closed." if boost.close(db, rest[0]) else "That order cannot be closed."
    except (ValueError, ArithmeticError) as exc:
        return f"Not done: {exc}"
    except boost.ProviderError as exc:
        return f"Provider error: {exc}"
    return BOOST_USAGE


def notify_boost(db):
    import boost
    admin = db.execute("SELECT value FROM settings WHERE key='admin_id'").fetchone()
    if not admin:
        return
    try:
        warning = boost.balance_alert(db)
        if warning:
            send(int(admin[0]), warning)
            boost.balance_alert_sent(db)
    except Exception:
        logging.exception("Could not check the Bulk Medya balance")
    for order_id, key, text in boost.admin_alerts(db):
        try:
            send(int(admin[0]), text)
            boost.mark_alerted(db, order_id, key)
        except Exception:
            logging.exception("Could not notify the admin about boost order %s", order_id)


def connect():
    # One connection per thread. WAL lets the background checks and the handlers write without blocking each other.
    db = sqlite3.connect(DB, timeout=10)
    db.execute("PRAGMA journal_mode=WAL")
    return db


def run_background_tasks(db):
    # Every task runs in its own try block: a failing Crypto Pay call must not stop buyers from getting their invitation.
    for task in (expire_members, check_crypto_payments, notify_shkeeper_payments, notify_commissions, notify_boost):
        try:
            task(db)
        except Exception:
            logging.exception("Background task %s failed", task.__name__)


def background(interval=30):
    db = connect()
    while True:
        run_background_tasks(db)
        time.sleep(interval)


def process(update):
    db = connect()
    try:
        handle(update, db)
    except Exception:
        logging.exception("Update %s failed", update.get("update_id"))
    finally:
        db.close()


def main():
    if any(price < 1 for price in STARS_PRICES.values()):
        raise ValueError("Stars prices must be positive")
    db = connect()
    db.execute("CREATE TABLE IF NOT EXISTS subscriptions (user_id INTEGER PRIMARY KEY, expires INTEGER NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS users (user_id INTEGER PRIMARY KEY, referrer_id INTEGER)")
    db.execute("CREATE TABLE IF NOT EXISTS crypto_invoices (invoice_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, days INTEGER NOT NULL, amount TEXT NOT NULL, credited INTEGER NOT NULL DEFAULT 0)")
    db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS support_pending (user_id INTEGER PRIMARY KEY)")
    db.execute("CREATE TABLE IF NOT EXISTS support_messages (message_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS admin_post_mode (user_id INTEGER PRIMARY KEY)")
    db.execute("CREATE TABLE IF NOT EXISTS keys (key TEXT PRIMARY KEY, days INTEGER NOT NULL, order_id TEXT, used_by INTEGER, used_at INTEGER)")
    db.commit()
    access.init_db(db)
    while True:
        try:
            admins = api("getChatAdministrators", chat_id=CHANNEL)
            creator = next((entry["user"]["id"] for entry in admins if entry["status"] == "creator"), None)
            if creator:
                db.execute("INSERT OR REPLACE INTO settings VALUES ('admin_id', ?)", (str(creator),))
                db.commit()
            api("deleteWebhook", drop_pending_updates=False)
            break
        except Exception:
            logging.exception("Bot startup failed; retrying")
            time.sleep(5)
    threading.Thread(target=background, daemon=True).start()
    pool = ThreadPoolExecutor(max_workers=8)
    offset = 0
    while True:
        try:
            for update in api("getUpdates", offset=offset, timeout=25, allowed_updates=["message", "callback_query", "pre_checkout_query"]):
                pool.submit(process, update)
                offset = update["update_id"] + 1
        except Exception:
            logging.exception("Polling failed")
            time.sleep(5)


if __name__ == "__main__":
    main()

