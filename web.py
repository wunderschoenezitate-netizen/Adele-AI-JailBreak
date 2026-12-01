"""Website for adeleai.org: plans, crypto checkout through Shkeeper, order status, Shkeeper callback.

Runs behind nginx on 127.0.0.1:WEB_PORT. Only the standard library is used, like bot.py.
"""
import html
import json
import logging
import math
import os
import threading
import time
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse

import access
import boost
import payment_config as cfg
import shkeeper_api
from qrcodegen import QrCode

DB = os.environ.get("DATABASE_PATH", "adeleai.sqlite3")
HOST = os.environ.get("WEB_HOST", "127.0.0.1")
PORT = int(os.environ.get("WEB_PORT", "8088"))
TG_BOT = os.environ.get("TELEGRAM_BOT_USERNAME", "AdlesesAI_bot")
BOOST_BOT = os.environ.get("BOOST_BOT_USERNAME", "adele_boosts_bot")
DISCORD_INVITE = os.environ.get("DISCORD_INVITE_URL", "")
ORDERS_PER_IP_PER_HOUR = int(os.environ.get("ORDERS_PER_IP_PER_HOUR", "10"))
MAX_BODY = 256 * 1024
BOOST_HOST = os.environ.get("BOOST_HOST", "boost.adeleai.org").lower()

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("web")

# Landing page copy. Edit freely; it is plain text and gets HTML-escaped. [TODO] marks content only you can supply.
TAGLINE = "A members-only Telegram group with working prompts and workflows for the current AI models."
INSIDE = [
    ("lock", "Private Telegram group", "You join with a single-use invitation as soon as your key is redeemed."),
    ("spark", "Prompts and workflows", "Tested material for the current top models, posted inside the group."),
    ("bell", "First to know", "New posts reach members before they appear anywhere else."),
]
INCLUDED = [
    "Access to the private Telegram group for the term you pick",
    "Everything posted in the group while your term runs",
    "Exchange with other members",
    "Support through the Telegram bot",
]
NOT_INCLUDED = [
    "Automatic renewal: every term is a separate payment",
    "A full unlock from every jailbreak: not every jailbreak works as a full unlock on every model",
]
FAQ = [
    ("What exactly do I get?",
     "Access to the private AdeleAI Telegram group for the term you choose. After payment you get a single-use key, "
     "and the Telegram bot turns it into your invitation. Inside you find prompts, workflows and updates, and you "
     "exchange with other members."),
    ("How long is the key valid?",
     "Your term starts when you redeem the key in the Telegram bot, not when you pay. A key you have not redeemed "
     "does not expire. When the term ends, the bot removes you from the group; buy a new term to stay."),
    ("What if my payment goes wrong or I send the wrong amount?",
     "If less than the shown amount arrives, your order page says so: send the missing amount to the same address. "
     "A payment that arrives after the one-hour price window is still credited. Coins sent on a different network "
     "than the one shown cannot be recovered. For a wrong or extra amount, contact support in the Telegram bot and "
     "include your order number."),
    ("How do I reach support?",
     "In the Telegram bot, tap 🆘 Support and write your message. Include your order number if you have one. "
     "The bot is the only support contact."),
]

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
STATIC_TYPES = {"/static/fonts/archivo-latin.woff2": "font/woff2",
                "/static/fonts/martian-mono-latin.woff2": "font/woff2",
                "/static/fonts/unbounded-latin.woff2": "font/woff2",
                "/static/img/logo-96.webp": "image/webp",
                "/static/img/logo-256.webp": "image/webp",
                "/static/img/banner.webp": "image/webp"}

# Shkeeper coin -> (badge text, brand colour, name, network shown to the buyer or None)
COIN_META = {
    "BTC": ("BTC", "#f7931a", "Bitcoin", None),
    "LTC": ("LTC", "#345d9d", "Litecoin", None),
    "ETH": ("ETH", "#627eea", "Ethereum", None),
    "SOL": ("SOL", "#9945ff", "Solana", None),
    "SOLANA-USDT": ("USDT", "#26a17b", "Tether USDT", "Solana network"),
    "ETH-USDT": ("USDT", "#26a17b", "Tether USDT", "Ethereum network (ERC20)"),
    "USDT": ("USDT", "#26a17b", "Tether USDT", "Tron network (TRC20)"),
}

_rate_lock = threading.Lock()
_rate = {}


def allow_order(ip, now=None, bucket="order", limit=None):
    now = time.time() if now is None else now
    limit = ORDERS_PER_IP_PER_HOUR if limit is None else limit
    key = ip if bucket == "order" else f"{bucket}:{ip}"
    with _rate_lock:
        recent = [t for t in _rate.get(key, []) if now - t < 3600]
        if len(recent) >= limit:
            _rate[key] = recent
            return False
        recent.append(now)
        _rate[key] = recent
        if len(_rate) > 10000:
            for key in [k for k, v in _rate.items() if not v or now - v[-1] >= 3600]:
                del _rate[key]
        return True


def per_month(eur, days):
    """Price per month for a plan: 30 days = 1 month, 90 = 3, 365 = 12; other lengths use 30-day months."""
    months = {30: 1, 90: 3, 365: 12}.get(days) or max(1, round(days / 30))
    return (Decimal(eur) / months).quantize(Decimal("0.01"))


# BIP 21 payment URI schemes. Only these two carry the amount: their format is a fixed standard. For every other
# coin the QR code holds the plain address, because token transfers need a contract address and chain details
# that are not safe to guess.
BIP21_SCHEME = {"BTC": "bitcoin", "LTC": "litecoin"}


def payment_uri(coin, address, amount=None):
    """Return (text for the QR code, True when it includes the amount)."""
    scheme = BIP21_SCHEME.get(coin)
    if scheme and amount:
        try:
            value = Decimal(str(amount))
        except Exception:
            value = None
        if value is not None and value.is_finite() and value > 0:
            return f"{scheme}:{quote(address, safe='')}?amount={format(value, 'f')}", True
    return address, False


def qr_svg(text, label):
    """Inline SVG of a QR code (medium error correction, 4-module quiet zone, dark modules on white)."""
    qr = QrCode.encode_text(text, QrCode.Ecc.MEDIUM)
    border = 4
    size = qr.get_size() + 2 * border
    cells = "".join(f"M{x + border} {y + border}h1v1h-1z"
                    for y in range(qr.get_size()) for x in range(qr.get_size()) if qr.get_module(x, y))
    return (f'<svg class="qr" viewBox="0 0 {size} {size}" role="img" aria-label="{html.escape(label)}" '
            f'shape-rendering="crispEdges"><rect width="{size}" height="{size}" fill="#fff"/>'
            f'<path d="{cells}" fill="#000"/></svg>')


def _rosette(cx=100, cy=100):
    """Guilloche rosette from rotated ellipses and a ring of circles, as on security print."""
    ell = "".join(f'<ellipse cx="{cx}" cy="{cy}" rx="92" ry="34" transform="rotate({k * 7.5} {cx} {cy})"/>' for k in range(24))
    ring = "".join(f'<circle cx="{cx + 46 * math.cos(math.radians(k * 10)):.1f}" cy="{cy + 46 * math.sin(math.radians(k * 10)):.1f}" r="40"/>'
                   for k in range(36))
    return f'<g>{ell}</g><g class="r2">{ring}</g>'


def _waves(width=600, height=36, lines=7, step=6):
    paths = []
    for k in range(lines):
        pts = []
        for x in range(0, width + 1, step):
            y = height / 2 + (height / 2 - 3) * math.sin(2 * math.pi * x / 75 + k * 0.45) * math.cos(2 * math.pi * x / 600)
            pts.append(f"{x} {y:.1f}")
        paths.append(f'<path d="M{"L".join(pts)}"/>')
    return "".join(paths)


SEAL = f'<svg class="seal" viewBox="0 0 200 200" aria-hidden="true" focusable="false">{_rosette()}</svg>'
BAND = ('<svg class="band" viewBox="0 0 600 36" preserveAspectRatio="none" aria-hidden="true" focusable="false">'
        f'{_waves()}</svg>')

_ICON_PATHS = {
    "term": '<rect x="3" y="5" width="18" height="14" rx="2.5"/><path d="M3 10h18M7 15h5"/>',
    "wallet": '<path d="M4 7.5h14.5A1.5 1.5 0 0 1 20 9v9a1.5 1.5 0 0 1-1.5 1.5H5.5A1.5 1.5 0 0 1 4 18z"/><path d="M4 7.5 15 4.5v3"/><path d="M16 13.5h.01"/>',
    "send": '<path d="M21 4 3 11.2l6.3 2.1L11.5 20l3.2-4.3L19 19z"/><path d="m9.3 13.3 8.2-6.3"/>',
    "lock": '<rect x="5" y="11" width="14" height="10" rx="2.5"/><path d="M8.5 11V8a3.5 3.5 0 0 1 7 0v3"/><path d="M12 15v2"/>',
    "spark": '<path d="M12 3c.6 4.2 2.8 6.4 7 7-4.2.6-6.4 2.8-7 7-.6-4.2-2.8-6.4-7-7 4.2-.6 6.4-2.8 7-7z"/>',
    "bell": '<path d="M6 16v-5a6 6 0 1 1 12 0v5l1.5 2h-15z"/><path d="M10 20.5a2 2 0 0 0 4 0"/>',
    "check": '<path d="m5 12.5 4.5 4.5L19 7.5"/>',
    "plus": '<path d="M12 5v14M5 12h14"/>',
    "minus": '<path d="M5 12h14"/>',
}


def icon(name, cls="icon"):
    return (f'<svg class="{cls}" viewBox="0 0 24 24" aria-hidden="true" focusable="false" fill="none" stroke="currentColor" '
            f'stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">{_ICON_PATHS[name]}</svg>')


_W = 'fill="none" stroke="#fff" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"'
# Simplified own drawings of the coin symbols (32x32, white on the coin colour).
COIN_GLYPHS = {
    "BTC": f'<path {_W} d="M12.5 9.5h5a3 3 0 0 1 0 6h-5m0 0h5.8a3.2 3.2 0 0 1 0 6.5H12.5V9.5M14.5 7v2.5M17.5 7v2.5M14.5 22v2.5M17.5 22v2.5"/>',
    "LTC": f'<path {_W} d="M14.5 8.5l-2.4 11.2M10.6 18.4l9-3.2M12.1 19.7H21"/>',
    "ETH": '<path fill="#fff" d="M16 6l-6 10 6 3.7 6-3.7z" opacity=".95"/><path fill="#fff" d="M16 21l-6-3.7 6 8.7 6-8.7z" opacity=".8"/>',
    "SOL": '<path fill="#fff" d="M11.2 9h12.2l-2.6 2.8H8.6zM8.6 14.6h12.2l2.6 2.8H11.2zM11.2 20.2h12.2l-2.6 2.8H8.6z"/>',
    "USDT": f'<path {_W} d="M10.5 10h11M16 10v12.5"/><ellipse {_W} cx="16" cy="15.2" rx="6.6" ry="2"/>',
}
COIN_GLYPHS["ETH-USDT"] = COIN_GLYPHS["SOLANA-USDT"] = COIN_GLYPHS["USDT"]
COIN_CHAIN = {"ETH-USDT": ("#627eea", COIN_GLYPHS["ETH"]), "SOLANA-USDT": ("#9945ff", COIN_GLYPHS["SOL"])}


def coin_badge(coin):
    if coin == "STARS":
        return ('<svg class="coin-badge" viewBox="0 0 32 32" aria-hidden="true" focusable="false"><circle cx="16" cy="16" r="15" fill="#f2c35b"/>'
                '<path d="M16 6.5l2.9 6 6.6.9-4.8 4.6 1.2 6.5-5.9-3.2-5.9 3.2 1.2-6.5-4.8-4.6 6.6-.9z" fill="#1a1206"/></svg>')
    text, color, _, _ = COIN_META.get(coin, (coin[:4], "#6b6470", coin, None))
    glyph = COIN_GLYPHS.get(coin)
    if glyph is None:
        glyph = (f'<text x="16" y="19.2" text-anchor="middle" font-family="Archivo,sans-serif" font-weight="800" '
                 f'font-size="{"7" if len(text) > 3 else "8.5"}" fill="#fff">{html.escape(text)}</text>')
    fill = color
    chain = ""
    if coin in COIN_CHAIN:
        chain_color, chain_glyph = COIN_CHAIN[coin]
        chain = (f'<circle cx="25" cy="25" r="6.2" fill="{chain_color}" stroke="#16131b" stroke-width="1.6"/>'
                 f'<g transform="translate(25 25) scale(.3) translate(-16 -16)">{chain_glyph}</g>')
    return (f'<svg class="coin-badge" viewBox="0 0 32 32" aria-hidden="true" focusable="false">'
            f'<circle cx="16" cy="16" r="15" fill="{fill}"/>{glyph}{chain}</svg>')


# Service icons: generic own drawings (24x24, stroke) for platforms and kinds, not the platforms' logos.
_S = 'fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"'
PLATFORM_ICONS = {
    "TikTok": f'<path {_S} d="M14.5 4.5v10.7a3.6 3.6 0 1 1-3.6-3.6M14.5 4.5c.3 2.2 1.9 3.9 4.1 4.1"/>',
    "Instagram": f'<rect {_S} x="4" y="4" width="16" height="16" rx="4.6"/><circle {_S} cx="12" cy="12" r="3.6"/><circle cx="16.8" cy="7.3" r="1.1" fill="currentColor"/>',
    "YouTube": f'<rect {_S} x="3" y="6" width="18" height="12" rx="4"/><path d="M10.3 9.6v4.8l4.2-2.4z" fill="currentColor"/>',
    "Telegram": f'<path {_S} d="M20.5 4.2L3.6 10.7l5.2 1.9 1.9 5.3 2.8-3.1 4.4 3.2zM8.8 12.6l7.2-4.4-5.3 6.2"/>',
}
KIND_ICONS = {
    "followers": f'<circle {_S} cx="10" cy="8.5" r="3.4"/><path {_S} d="M3.8 19.5c.4-3.4 3-5.4 6.2-5.4s5.8 2 6.2 5.4M18 8v5M15.5 10.5h5"/>',
    "subscribers": f'<circle {_S} cx="10" cy="8.5" r="3.4"/><path {_S} d="M3.8 19.5c.4-3.4 3-5.4 6.2-5.4s5.8 2 6.2 5.4M15.6 11.4l1.8 1.8 3.2-3.4"/>',
    "members": f'<circle {_S} cx="9" cy="8.8" r="3"/><circle {_S} cx="16.6" cy="9.6" r="2.4"/><path {_S} d="M3.4 19c.4-3.2 2.6-5 5.6-5s5.2 1.8 5.6 5M15.2 14.4c2.6-.4 5 .8 5.6 4.2"/>',
    "likes": f'<path {_S} d="M12 19.6l-6.8-6.9a4.1 4.1 0 0 1 5.8-5.8l1 1 1-1a4.1 4.1 0 0 1 5.8 5.8z"/>',
    "views": f'<path {_S} d="M2.8 12S6 5.8 12 5.8 21.2 12 21.2 12 18 18.2 12 18.2 2.8 12 2.8 12z"/><circle {_S} cx="12" cy="12" r="2.9"/>',
    "post views": f'<path {_S} d="M2.8 12S6 5.8 12 5.8 21.2 12 21.2 12 18 18.2 12 18.2 2.8 12 2.8 12z"/><circle {_S} cx="12" cy="12" r="2.9"/>',
}


def svc_icon(kind, name, cls="svc"):
    paths = (PLATFORM_ICONS if kind == "platform" else KIND_ICONS).get(name.lower() if kind != "platform" else name)
    if paths is None:
        return ""
    return f'<svg class="{cls}" viewBox="0 0 24 24" aria-hidden="true" focusable="false">{paths}</svg>'


CSS = """
@font-face{font-family:"Unbounded";src:url(/static/fonts/unbounded-latin.woff2) format("woff2");font-weight:200 900;font-display:swap}
@font-face{font-family:"Archivo";src:url(/static/fonts/archivo-latin.woff2) format("woff2");font-weight:100 900;font-stretch:62% 125%;font-display:swap}
@font-face{font-family:"Martian Mono";src:url(/static/fonts/martian-mono-latin.woff2) format("woff2");font-weight:100 800;font-stretch:75% 112.5%;font-display:swap}
:root{--bg:#08070b;--bg-2:#100e14;--surface:#16131b;--surface-2:#1d1a23;--line:#2e2934;--line-2:#433b47;
--text:#f4efe6;--text-2:#bcb3a4;--gold:#f2c35b;--gold-hi:#ffe6a3;--gold-lo:#b98320;
--gold-grad:linear-gradient(135deg,#8a5a12 0%,#d9a23a 28%,#ffe29a 50%,#d39a2e 72%,#8a5a12 100%);
--ok:#4fd6a0;--warn:#ff9c87;--display:"Unbounded","Archivo",system-ui,sans-serif;--sans:"Archivo",system-ui,sans-serif;
--mono:"Martian Mono",ui-monospace,monospace;--radius:14px;color-scheme:dark}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%;scrollbar-color:#4a3f2c var(--bg);scroll-behavior:smooth;overflow-x:clip}
body{margin:0;background:var(--bg);color:var(--text);font:400 1rem/1.6 var(--sans);caret-color:var(--gold);overflow-x:clip}
::selection{background:var(--gold);color:#1a1206}
a{color:var(--gold);text-underline-offset:.2em;text-decoration-thickness:1px}
a:hover{color:var(--gold-hi);text-decoration-thickness:2px}
:focus-visible{outline:3px solid var(--gold-hi);outline-offset:3px;border-radius:6px}
.wrap{position:relative;max-width:68rem;margin:0 auto;padding:0 1rem}
.skip{position:absolute;left:1rem;top:-3rem;background:var(--gold);color:#1a1206;padding:.5rem .8rem;border-radius:8px;z-index:10}
.skip:focus{top:.75rem}
header.site{display:flex;justify-content:space-between;align-items:center;gap:1rem;padding:1rem 0}
.brand{display:flex;align-items:center;gap:.6rem;color:var(--text);text-decoration:none;font:600 1rem/1 var(--display);letter-spacing:-.01em}
.brand img{width:2.5rem;height:2.5rem;border-radius:10px;mix-blend-mode:screen}
.brand span{color:var(--text-2);font-weight:400}
header.site nav a{font-size:.95rem}
h1,h2,h3{font-family:var(--display);font-weight:700;letter-spacing:-.025em;line-height:1.08;text-wrap:balance;margin:0}
h1{font-size:clamp(2rem,7.6vw,3.5rem)}
h2{font-size:clamp(1.45rem,4.8vw,2.1rem);font-weight:600}
h3{font-size:1.05rem;font-weight:600;letter-spacing:-.01em;line-height:1.25}
.lede{margin:1rem 0 0;max-width:34rem;color:var(--text-2);font-size:1.1rem}
.hero{position:relative;padding:1.5rem 0 2.5rem}
.hero-bg{position:absolute;top:-5rem;bottom:0;left:calc(50% - 50vw);right:calc(50% - 50vw);z-index:-1;background:url(/static/img/banner.webp) 70% 30%/cover no-repeat;opacity:.2;
filter:saturate(.8);-webkit-mask-image:linear-gradient(180deg,#000 0%,#000 35%,transparent 92%);mask-image:linear-gradient(180deg,#000 0%,#000 35%,transparent 92%)}
.hero-bg::after{content:"";position:absolute;inset:0;background:radial-gradient(70% 60% at 70% 30%,transparent,var(--bg) 85%)}
.hero-grid{display:grid;gap:2rem;align-items:center}
.from{margin:1.25rem 0 0;color:var(--text);font-weight:600}
.from b{font:500 1.05rem/1 var(--mono);color:var(--gold)}
.ticket{position:relative;isolation:isolate;padding:1.5rem 1.4rem 1.25rem;border-radius:var(--radius);color:var(--text);
background:linear-gradient(160deg,#1b1710,#0d0b10 55%,#15110a) padding-box,var(--gold-grad) border-box;border:1.5px solid transparent;
box-shadow:0 24px 60px -24px #000,0 0 60px -20px #f2c35b55;overflow:hidden}
.ticket .seal{position:absolute;z-index:-1;right:-3.5rem;top:-3rem;width:15rem;height:15rem;fill:none;stroke:#e3ad3e;stroke-width:.4;opacity:.28}
.ticket .seal .r2{stroke:#fff1c7;opacity:.6}
.ticket .band{display:block;width:calc(100% + 2.8rem);height:1.6rem;margin:1.1rem -1.4rem 0;fill:none;stroke:#e3ad3e;stroke-width:.7;opacity:.45}
.t-head{display:flex;align-items:center;gap:.65rem}
.t-head img{width:2.6rem;height:2.6rem;border-radius:10px;mix-blend-mode:screen}
.t-name{font:600 1.05rem/1.1 var(--display)}
.t-sub{color:var(--text-2);font-size:.85rem}
.t-label{margin:1.6rem 0 .4rem;color:var(--text-2);font-size:.85rem}
.key{font:500 clamp(1.15rem,5.4vw,1.7rem)/1.2 var(--mono);letter-spacing:.02em;white-space:nowrap;color:var(--gold-hi)}
.redact{display:inline-block;width:3.05em;height:.78em;margin:0 .06em;vertical-align:-.02em;border-radius:3px;
background:linear-gradient(100deg,#3b3020 25%,#b48a36 45%,#ffe29a 50%,#b48a36 55%,#3b3020 75%);background-size:400% 100%;background-position:100% 0;
animation:shimmer 3.2s cubic-bezier(.45,0,.2,1) infinite}
.redact:nth-child(2){animation-delay:.12s}.redact:nth-child(3){animation-delay:.24s}
@keyframes shimmer{0%{background-position:100% 0}60%,100%{background-position:0 0}}
.foil{height:.4rem;margin:1.2rem -1.4rem 0;background:var(--gold-grad);background-size:200% 100%;opacity:.9}
.t-foot{margin:.9rem 0 0;color:var(--text-2);font-size:.85rem}
@media (hover:hover) and (prefers-reduced-motion:no-preference){
.ticket{transition:transform .6s cubic-bezier(.16,1,.3,1),box-shadow .6s;transform:perspective(1100px) rotateX(0) rotateY(0)}
.ticket:hover{transform:perspective(1100px) rotateX(4deg) rotateY(-6deg) translateY(-3px);box-shadow:0 34px 70px -26px #000,0 0 80px -18px #f2c35b77}}
section.block{padding:3rem 0 0}
.block>h2{margin-bottom:1.25rem}
.checkout{margin-top:.25rem;padding:1.25rem 1rem 0;border:1px solid var(--line);border-radius:var(--radius);background:var(--bg-2)}
.notice{margin:0 0 1rem;padding:.8rem 1rem;border:1px solid var(--warn);border-radius:10px;background:#2a1513;color:#ffd6cc}
.notice a{color:inherit}
fieldset{border:0;margin:0 0 1.5rem;padding:0;min-width:0}
legend{padding:0;margin-bottom:.7rem;font:600 1rem/1.2 var(--display)}
.terms{display:grid;gap:.6rem}
.term,.coin{position:relative;display:grid;cursor:pointer;border:1.5px solid var(--line);border-radius:12px;background:var(--surface);transition:border-color .2s,background .2s}
.term input,.coin input{position:absolute;opacity:0;width:1px;height:1px}
.term{grid-template-columns:1fr auto;align-items:center;gap:.2rem 1rem;padding:1rem 1.1rem}
.term-days{font:600 1.05rem/1.2 var(--display)}
.term-price{grid-row:span 2;font:500 1.75rem/1 var(--mono);color:var(--text);text-align:right}
.term-month{color:var(--text-2);font-size:.9rem}
.term .tick{position:absolute;top:.6rem;right:.6rem;width:1.1rem;height:1.1rem;color:#1a1206;background:var(--gold);border-radius:50%;padding:2px;opacity:0;transition:opacity .2s}
.term:hover,.coin:hover{border-color:var(--line-2);background:var(--surface-2)}
.term:has(input:checked),.coin:has(input:checked){border-color:var(--gold);background:linear-gradient(160deg,#2a2112,var(--surface) 70%)}
.term:has(input:checked) .term-price{color:var(--gold-hi)}
.term:has(input:checked) .tick{opacity:1}
.term:has(input:focus-visible),.coin:has(input:focus-visible){outline:3px solid var(--gold-hi);outline-offset:2px}
.trial{display:grid;grid-template-columns:1fr auto;gap:.1rem 1rem;margin-top:.6rem;padding:.9rem 1.1rem;border:1.5px dashed var(--gold-lo);border-radius:12px;
background:linear-gradient(160deg,#241d0e,var(--surface) 70%);color:var(--text);text-decoration:none}
.trial:hover{border-color:var(--gold);color:var(--text)}
.trial-title{font:600 1rem/1.25 var(--display)}
.trial-price{grid-row:span 2;align-self:center;font:500 1.35rem/1 var(--mono);color:var(--gold-hi)}
.trial-note{color:var(--text-2);font-size:.85rem}
.coins{display:grid;grid-template-columns:1fr 1fr;gap:.55rem}
.coin{grid-template-columns:auto 1fr;align-items:center;gap:.15rem .7rem;padding:.75rem .8rem}
.coin-badge{grid-row:span 2;width:2rem;height:2rem}
.coin-name{font-weight:700;line-height:1.2}
.coin-net{color:var(--text-2);font-size:.82rem;line-height:1.25}
.coin-net.is-net{color:var(--gold)}
.coin.has-net{grid-column:1/-1}
.net-note{grid-column:1/-1;display:flex;gap:.5rem;align-items:flex-start;margin:.3rem 0 0;color:var(--text-2);font-size:.88rem;line-height:1.45}
.net-note .icon{flex:none;width:1.1rem;height:1.1rem;margin-top:.1rem;color:var(--gold)}
.checkout-bar{position:sticky;bottom:0;z-index:5;margin:0 -1rem;padding:.85rem 1rem calc(.85rem + env(safe-area-inset-bottom));
background:#0c0b10f2;border-top:1px solid var(--line);border-radius:0 0 var(--radius) var(--radius)}
.summary{display:flex;justify-content:space-between;align-items:baseline;gap:.75rem;margin:0 0 .65rem;font-size:.95rem;color:var(--text-2)}
.summary strong{color:var(--text);font-weight:700}
.sum-plan,.sum-coin,.sum-price{display:none}
.sum-price{font:500 1.15rem/1 var(--mono);color:var(--gold-hi)}
@supports selector(:has(*)){.sum-fallback{display:none}}
.cta{display:block;width:100%;padding:1.05rem 1.25rem;border:0;border-radius:12px;color:#1a1206;cursor:pointer;text-align:center;text-decoration:none;
font:700 1.02rem/1 var(--display);letter-spacing:-.01em;background:linear-gradient(180deg,#ffe6a3,#f0bd4e 45%,#c8922a);
box-shadow:0 1px 0 #fff8 inset,0 10px 28px -12px #f2c35b99}
.cta:hover{color:#1a1206;filter:brightness(1.06)}
.cta:active{transform:translateY(1px)}
.fine{margin:.9rem 0 1.25rem;font-size:.86rem;line-height:1.5;color:var(--text-2);max-width:40rem}
.timeline{list-style:none;margin:0;padding:0;display:grid;gap:0;counter-reset:step}
.timeline li{position:relative;display:grid;grid-template-columns:3rem 1fr;gap:1rem;padding-bottom:1.6rem;counter-increment:step}
.timeline li:last-child{padding-bottom:0}
.timeline li::after{content:"";position:absolute;left:1.5rem;top:3.1rem;bottom:.3rem;width:1px;background:linear-gradient(var(--gold-lo),transparent)}
.timeline li:last-child::after{display:none}
.step-icon{display:grid;place-items:center;width:3rem;height:3rem;border-radius:50%;border:1.5px solid var(--gold-lo);background:var(--surface);color:var(--gold)}
.step-icon .icon{width:1.35rem;height:1.35rem}
.step-n{display:block;margin-bottom:.15rem;font:500 .8rem/1.2 var(--mono);color:var(--gold)}
.timeline p{margin:.3rem 0 0;color:var(--text-2)}
.features{display:grid;gap:.75rem}
.feature{padding:1.2rem 1.2rem 1.1rem;border:1px solid var(--line);border-radius:var(--radius);background:var(--bg-2)}
.feature .icon{width:1.6rem;height:1.6rem;color:var(--gold);margin-bottom:.8rem}
.feature p{margin:.35rem 0 0;color:var(--text-2)}
.scope{display:grid;gap:.75rem;margin-top:.75rem}
.scope>div{padding:1.1rem 1.2rem;border:1px solid var(--line);border-radius:var(--radius)}
.scope ul{list-style:none;margin:.6rem 0 0;padding:0;display:grid;gap:.45rem}
.scope li{display:grid;grid-template-columns:1.25rem 1fr;gap:.55rem;color:var(--text-2)}
.scope li .icon{width:1.2rem;height:1.2rem;margin-top:.15rem}
.scope .yes .icon{color:var(--ok)}.scope .no .icon{color:var(--text-2)}
.faq details{border-bottom:1px solid var(--line)}
.faq details:first-of-type{border-top:1px solid var(--line)}
.faq summary{list-style:none;display:flex;justify-content:space-between;gap:1rem;padding:1.05rem 0;cursor:pointer;font-weight:700}
.faq summary::-webkit-details-marker{display:none}
.faq summary .icon{flex:none;width:1.2rem;height:1.2rem;color:var(--gold);transition:transform .25s}
.faq details[open] summary .icon{transform:rotate(45deg)}
.faq details p{margin:0 0 1.1rem;color:var(--text-2);max-width:44rem}
footer.site{margin-top:4rem;padding:1.5rem 0 calc(2rem + env(safe-area-inset-bottom));border-top:1px solid var(--line);color:var(--text-2);font-size:.9rem;
display:flex;flex-wrap:wrap;justify-content:space-between;gap:.75rem 2rem}
footer.site nav{display:flex;flex-wrap:wrap;gap:.5rem 1.25rem}
.sum-price-stars{display:none;font:500 1.15rem/1 var(--mono);color:var(--gold-hi)}
.proof{width:100%;border-collapse:collapse;margin:0 0 .5rem}
.proof th{padding:.6rem .75rem;text-align:left;font-size:.82rem;font-weight:600;color:var(--text-2);border-bottom:1px solid var(--line-2)}
.proof td{padding:.8rem .75rem;border-bottom:1px solid var(--line);vertical-align:top}
.ago{color:var(--text-2);font-size:.88rem}
.pill{display:inline-block;padding:.15rem .65rem;border-radius:99px;font-size:.85rem;font-weight:700;border:1px solid currentColor}
.pill-working{color:var(--ok)}.pill-partial{color:var(--gold)}.pill-patched{color:var(--warn)}
.sample-h{margin:1.75rem 0 .8rem}
.samples{display:grid;gap:.75rem}
.sample{margin:0;padding:1rem;border:1px solid var(--line);border-radius:var(--radius);background:var(--bg-2)}
.sample figcaption{margin-bottom:.6rem}
.sample pre{margin:0;white-space:pre-wrap;overflow-wrap:anywhere;font:400 .9rem/1.55 var(--mono);color:var(--text)}
@media (max-width:45.99rem){
.proof thead{position:absolute;left:-9999px}
.proof,.proof tbody,.proof tr,.proof td{display:block;width:100%}
.proof tr{padding:.8rem 0;border-bottom:1px solid var(--line)}
.proof td{padding:.2rem 0;border:0}
.proof td::before{content:attr(data-label);display:block;font-size:.78rem;color:var(--text-2)}
.proof td[data-label="Model"]{font-weight:700}
.proof td[data-label="Note"]:empty{display:none}}
.order{max-width:40rem;margin:1rem auto 0}
.order .ticket{margin-top:1.4rem;padding-bottom:1.4rem}
.o-meta{display:flex;justify-content:space-between;align-items:center;gap:1rem;margin-bottom:1rem}
.o-no{font:500 .78rem/1.3 var(--mono);color:var(--text-2);word-break:break-all}
.stamp{flex:none;padding:.35rem .7rem;border:3px double currentColor;border-radius:8px;font:700 .85rem/1 var(--display);transform:rotate(-5deg)}
.stamp-wait{color:var(--gold)}.stamp-ok{color:var(--ok)}.stamp-bad{color:var(--warn)}
.order h1{font-size:clamp(1.7rem,6.4vw,2.6rem)}
.order .lede{font-size:1rem;margin-top:.6rem}
.pay{margin:1.4rem 0 0}
.pay dt{font-size:.85rem;color:var(--text-2);margin-top:1rem}
.pay dd{margin:.25rem 0 0}
.amount{font:500 clamp(1.35rem,6vw,2rem)/1.15 var(--mono);color:var(--gold-hi)}
.amount small{font:600 .95rem/1.2 var(--sans);color:var(--text-2);margin-left:.4rem}
.pay-grid{display:grid;gap:1.25rem;align-items:start}
.qr-card{justify-self:start;padding:.75rem;border-radius:12px;background:#fff;max-width:15rem;width:100%}
.qr{display:block;width:100%;height:auto}
.qr-note{margin:.6rem 0 0;font-size:.82rem;line-height:1.45;color:var(--text-2);max-width:15rem}
.addr{display:block;padding:.8rem .9rem;border:1px solid var(--line-2);border-radius:10px;background:#0b0a0e;color:var(--text);
font:500 .92rem/1.5 var(--mono);word-break:break-all;user-select:all;-webkit-user-select:all}
.key-big{font-size:clamp(1.45rem,7.2vw,2.4rem)}
.key-live{position:relative;display:inline-block}
.key-live::after{content:"";position:absolute;inset:-.1em -.15em;background:var(--gold-grad);transform-origin:right center;animation:unredact .9s cubic-bezier(.16,1,.3,1) .35s both}
@keyframes unredact{to{transform:scaleX(0)}}
.order .cta{margin-top:1.3rem}
@media (prefers-reduced-motion:reduce){html{scroll-behavior:auto}.redact{animation:none;background-position:50% 0}
.key-live::after{animation:none;transform:scaleX(0)}*{transition:none!important}}
@media (min-width:46rem){
.samples{grid-template-columns:repeat(3,1fr)}
.wrap{padding:0 1.5rem}
.hero{padding:3rem 0 3.5rem}
.hero-grid{grid-template-columns:1.1fr .9fr;gap:3rem}
.checkout{padding:1.75rem 1.75rem 0}
.checkout-bar{margin:0 -1.75rem;padding:1rem 1.75rem}
.terms{grid-template-columns:repeat(3,1fr)}
.term{grid-template-columns:1fr;padding:1.2rem 1.2rem 1.1rem;gap:.35rem}
.term-price{grid-row:auto;text-align:left;font-size:2rem;margin-top:.35rem}
.coins{grid-template-columns:repeat(3,1fr)}
.coin.has-net{grid-column:auto}
.pay-grid{grid-template-columns:1fr auto;gap:2rem}
.pay-grid .qr-col{order:2}
.timeline{grid-template-columns:repeat(3,1fr);gap:1.5rem}
.timeline li{grid-template-columns:1fr;gap:.9rem;padding:0}
.timeline li::after{left:3.6rem;right:-1.5rem;top:1.5rem;bottom:auto;width:auto;height:1px;background:linear-gradient(90deg,var(--gold-lo),transparent)}
.features{grid-template-columns:repeat(3,1fr)}
.scope{grid-template-columns:1fr 1fr}
.ticket{padding:1.75rem 1.75rem 1.4rem}
.ticket .band{width:calc(100% + 3.5rem);margin-left:-1.75rem;margin-right:-1.75rem}
.foil{margin-left:-1.75rem;margin-right:-1.75rem}
}
"""


def page(title, body, refresh=None, extra_css="", boost_shop=False):
    meta = f'<meta http-equiv="refresh" content="{int(refresh)}">' if refresh else ""
    bot = html.escape(BOOST_BOT if boost_shop else TG_BOT)
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">{meta}
<meta name="theme-color" content="#08070b">
<link rel="icon" href="/static/img/logo-96.webp" type="image/webp">
<link rel="preload" href="/static/fonts/unbounded-latin.woff2" as="font" type="font/woff2" crossorigin>
<title>{html.escape(title)}</title><style>{CSS}{extra_css}</style></head><body>
<a class="skip" href="#main">Skip to content</a>
<div class="wrap">
<header class="site"><a class="brand" href="/"><img src="/static/img/logo-96.webp" alt="" width="40" height="40">AdeleAI&nbsp;<span>{"Boost" if boost_shop else "Private"}</span></a>
<nav aria-label="Menu">{'<a href="/cart">Cart</a>' if boost_shop else ""}<a href="https://t.me/{bot}">Telegram bot</a></nav></header>
<main id="main">{body}</main>
<footer class="site"><span>{"Pay in crypto through our own payment server." if boost_shop else "Pay with Telegram Stars, or in crypto through our own payment server."}</span>
<nav aria-label="Telegram"><a href="https://t.me/{bot}">@{bot}</a></nav></footer>
</div></body></html>""".encode("utf-8")


def _redacted_key():
    return 'ADL-<span class="redact"></span>-<span class="redact"></span>-<span class="redact"></span>'


def _ticket(label, key_html, foot, cls=""):
    return (f'<div class="ticket {cls}">{SEAL}<div class="t-head"><img src="/static/img/logo-256.webp" alt="" width="42" height="42">'
            '<div><div class="t-name">AdeleAI Private</div><div class="t-sub">Access key</div></div></div>'
            f'<p class="t-label">{html.escape(label)}</p><p class="key" style="margin:0">{key_html}</p>'
            f'<div class="foil" aria-hidden="true"></div><p class="t-foot">{html.escape(foot)}</p>{BAND}</div>')


def _summary_css(coins):
    rules = []
    for p in cfg.PLANS:
        rules.append(f'.checkout:has(input[name="plan"][value="{p}"]:checked) .sum-plan[data-plan="{p}"],'
                     f'.checkout:has(input[name="plan"][value="{p}"]:checked) .sum-price[data-plan="{p}"]{{display:inline}}')
    for c in ["STARS"] + list(coins):
        rules.append(f'.checkout:has(input[name="coin"][value="{c}"]:checked) .sum-coin[data-coin="{c}"]{{display:inline}}')
    stars = '.checkout:has(input[name="coin"][value="STARS"]:checked)'
    rules.append(f'{stars} .sum-price[data-plan]{{display:none}}')
    for p in cfg.PLANS:
        rules.append(f'{stars}:has(input[name="plan"][value="{p}"]:checked) .sum-price-stars[data-plan="{p}"]{{display:inline}}')
    return "".join(rules)


STATUS_LABEL = {"working": "Working", "partial": "Partly working", "patched": "Patched"}


def _ago(ts, now):
    days = max(0, (now - ts) // 86400)
    return "today" if days == 0 else ("1 day ago" if days == 1 else f"{days} days ago")


def proof_html(now=None):
    """The 'what's working right now' table and sample outputs. Empty until the admin adds content."""
    now = int(time.time()) if now is None else now
    try:
        db = access.connect(DB)
        try:
            rows, samples = access.working_rows(db), access.sample_rows(db)
        finally:
            db.close()
    except Exception:
        log.exception("Could not read the proof section")
        return ""
    if not rows and not samples:
        return ""
    out = ['<section class="block" aria-labelledby="proof-h"><h2 id="proof-h">What\'s working right now</h2>']
    if rows:
        body = "".join(
            f'<tr><td data-label="Model">{html.escape(m)}</td>'
            f'<td data-label="Status"><span class="pill pill-{html.escape(s)}">{STATUS_LABEL.get(s, html.escape(s))}</span></td>'
            f'<td data-label="Last tested"><time datetime="{time.strftime("%Y-%m-%d", time.gmtime(t))}">'
            f'{time.strftime("%d %b %Y", time.gmtime(t))}</time> <span class="ago">({_ago(t, now)})</span></td>'
            f'<td data-label="Note">{html.escape(n)}</td></tr>' for m, s, n, t in rows)
        out.append('<table class="proof"><thead><tr><th scope="col">Model</th><th scope="col">Status</th>'
                   f'<th scope="col">Last tested</th><th scope="col">Note</th></tr></thead><tbody>{body}</tbody></table>'
                   '<p class="fine">Tested by us on the date shown. Providers change their models without notice, so a status can go '
                   'out of date: the date tells you how fresh it is.</p>')
    if samples:
        cards = "".join(f'<figure class="sample"><figcaption><strong>{html.escape(t)}</strong> '
                        f'<span class="ago">{time.strftime("%d %b %Y", time.gmtime(c))}</span></figcaption>'
                        f'<pre>{html.escape(b)}</pre></figure>' for _, t, b, c in samples)
        out.append(f'<h3 class="sample-h">Sample outputs</h3><div class="samples">{cards}</div>'
                   '<p class="fine">Examples we picked. Results differ by model, version and day.</p>')
    out.append("</section>")
    return "".join(out)


def landing(error=""):
    coins = shkeeper_api.available_coins()
    bot = html.escape(TG_BOT)
    err = f'<p class="notice" role="alert">{html.escape(error)}</p>' if error else ""
    cheapest = min(per_month(eur, days) for eur, days in cfg.PLANS.values())
    terms = "".join(
        f'<label class="term"><input type="radio" name="plan" value="{p}"{" checked" if p == "90" else ""}>'
        f'<span class="term-days">{days} days</span><span class="term-price">€{html.escape(eur)}</span>'
        f'<span class="term-month">€{per_month(eur, days)} per month</span>{icon("check", "tick")}</label>'
        for p, (eur, days) in cfg.PLANS.items())
    tiles = [f'<label class="coin"><input type="radio" name="coin" value="STARS" checked>{coin_badge("STARS")}'
             '<span class="coin-name">Telegram Stars</span><span class="coin-net is-net">One tap inside Telegram</span></label>']
    for c in coins:
        _, _, name, net = COIN_META.get(c, (c, "", cfg.COIN_LABELS.get(c, c), None))
        sub = (f'<span class="coin-net is-net">{html.escape(net)}</span>' if net
               else f'<span class="coin-net">{html.escape(COIN_META.get(c, (c,))[0])}</span>')
        tiles.append(f'<label class="coin{" has-net" if net else ""}"><input type="radio" name="coin" value="{c}">'
                     f'{coin_badge(c)}<span class="coin-name">{html.escape(name)}</span>{sub}</label>')
    if any(COIN_META.get(c, (None,) * 4)[3] for c in coins):
        tiles.append(f'<p class="net-note">{icon("spark")}<span>USDT runs on more than one network. Send it on the '
                     'network shown on the tile you pick. A transfer on another network cannot be recovered.</span></p>')
    sum_plan = "".join(f'<strong class="sum-plan" data-plan="{p}">{days} days</strong>' for p, (_, days) in cfg.PLANS.items())
    sum_price = "".join(f'<span class="sum-price" data-plan="{p}">€{html.escape(eur)}</span>' for p, (eur, _) in cfg.PLANS.items())
    sum_stars = "".join(f'<span class="sum-price-stars" data-plan="{p}">{cfg.STARS_PRICES[p]} ⭐</span>' for p in cfg.PLANS)
    sum_coin = ('<span class="sum-coin" data-coin="STARS">, paid with Telegram Stars</span>'
                + "".join(f'<span class="sum-coin" data-coin="{c}">, paid with {html.escape(cfg.COIN_LABELS.get(c, c))}</span>' for c in coins))
    stars_note = ('<p class="fine">Telegram Stars: the 30-day plan is a monthly subscription that renews until you cancel it '
                  'in Telegram. The 90- and 365-day plans are one payment and do not renew.</p>')
    down = [cfg.COIN_LABELS[c] for c in cfg.COINS if c in cfg.COIN_LABELS and c not in coins]
    if not coins:
        crypto_note = '<p class="notice" role="status">Crypto checkout is paused right now. Telegram Stars still work.</p>'
    elif down:
        crypto_note = (f'<p class="notice" role="status">Temporarily unavailable: {html.escape(", ".join(down))}. '
                       'Telegram Stars and the other options work.</p>')
    else:
        crypto_note = ''
    trial = (f'<a class="trial" href="https://t.me/{bot}?start=trial"><span class="trial-title">Not sure yet? Try {cfg.TRIAL_DAYS} days</span>'
             f'<span class="trial-price">{cfg.STARS_TRIAL_PRICE} ⭐</span>'
             '<span class="trial-note">Paid in Telegram Stars, one trial per person, no renewal</span></a>') if cfg.STARS_TRIAL_PRICE > 0 else ''
    checkout = (f'<form class="checkout" method="post" action="/order">{err}{crypto_note}'
                f'<fieldset><legend>Term</legend><div class="terms">{terms}</div>{trial}</fieldset>'
                f'<fieldset><legend>Pay with</legend><div class="coins">{"".join(tiles)}</div></fieldset>'
                '<div class="checkout-bar"><p class="summary"><span><span class="sum-fallback">Your selection</span>'
                f'{sum_plan}{sum_coin}</span>{sum_price}{sum_stars}</p>'
                '<button class="cta" type="submit">Continue to payment</button></div>'
                '<p class="fine">Stars open in Telegram and pay with one tap. Crypto shows the exact amount and a payment address; '
                f'your key is issued as soon as the payment is confirmed.</p>{stars_note}</form>')
    steps = [("term", "Pick a term and a coin", "You get an address and the exact amount to send."),
             ("wallet", "Pay from any wallet", "Your order page updates by itself and shows your key once the payment is confirmed."),
             ("send", "Redeem the key in Telegram", "The bot checks the key and sends your invitation to the private group.")]
    timeline = "".join(f'<li><span class="step-icon">{icon(ic)}</span><div><span class="step-n">Step {i}</span>'
                       f'<h3>{html.escape(t)}</h3><p>{html.escape(d)}</p></div></li>'
                       for i, (ic, t, d) in enumerate(steps, 1))
    features = "".join(f'<div class="feature">{icon(ic)}<h3>{html.escape(t)}</h3><p>{html.escape(d)}</p></div>'
                       for ic, t, d in INSIDE)
    yes = "".join(f'<li>{icon("check")}<span>{html.escape(t)}</span></li>' for t in INCLUDED)
    no = "".join(f'<li>{icon("minus")}<span>{html.escape(t)}</span></li>' for t in NOT_INCLUDED)
    faq = "".join(f'<details><summary>{html.escape(q)}{icon("plus")}</summary><p>{html.escape(a)}</p></details>' for q, a in FAQ)
    discord = f' or on <a href="{html.escape(DISCORD_INVITE)}">Discord</a>' if DISCORD_INVITE else ""
    ticket = _ticket("Your key appears here after payment", _redacted_key(), "Single use. You redeem it in the Telegram bot.")
    return page("AdeleAI Private", f"""
<section class="hero"><div class="hero-bg" aria-hidden="true"></div><div class="hero-grid">
<div><h1>Your key to AdeleAI Private</h1><p class="lede">{html.escape(TAGLINE)}</p>
<p class="from">From <b>€{cheapest}</b> per month with crypto, or pay with Telegram Stars.</p></div>
{ticket}</div></section>
{proof_html()}
<section class="block" aria-labelledby="buy-h"><h2 id="buy-h">Get your key</h2>{checkout}</section>
<section class="block" aria-labelledby="how-h"><h2 id="how-h">How it works</h2><ol class="timeline">{timeline}</ol></section>
<section class="block" aria-labelledby="in-h"><h2 id="in-h">Inside the group</h2><div class="features">{features}</div>
<div class="scope"><div class="yes"><h3>Included</h3><ul>{yes}</ul></div><div class="no"><h3>Not included</h3><ul>{no}</ul></div></div></section>
<section class="block faq" aria-labelledby="faq-h"><h2 id="faq-h">Questions</h2>{faq}
<p class="fine">You can also buy directly in the <a href="https://t.me/{bot}">Telegram bot</a>{discord}.</p></section>""",
                extra_css=_summary_css(coins))


STATUS_TEXT = {
    "NEW": ("Creating invoice", "stamp-bad", "This order has no payment address"),
    "PENDING": ("Awaiting payment", "stamp-wait", "Waiting for your payment"),
    "PARTIAL": ("Partly paid", "stamp-wait", "Part of your payment arrived"),
    "PAID": ("Paid", "stamp-ok", "Your key is ready"),
    "REVIEW": ("Under review", "stamp-bad", "Your payment needs a check"),
    "FAILED": ("Invoice failed", "stamp-bad", "This order has no payment address"),
}


def _order_head(order, heading):
    label, css, _ = STATUS_TEXT.get(order["status"], (order["status"], "stamp-bad", ""))
    return (f'<div class="o-meta"><span class="o-no">Order {html.escape(order["order_id"])}</span>'
            f'<span class="stamp {css}">{html.escape(label)}</span></div><h1>{html.escape(heading)}</h1>'
            f'<p class="lede">{order["days"]} days of access for €{html.escape(order["eur"])}</p>')


def order_page(order):
    now = int(time.time())
    coin = html.escape(cfg.COIN_LABELS.get(order["crypto"], order["crypto"]))
    title = f"Order {order['order_id']}"
    heading = STATUS_TEXT.get(order["status"], ("", "", "Your order"))[2]
    bot = html.escape(TG_BOT)
    if order["status"] == "PAID":
        if order["key"]:
            key = html.escape(order["key"])
            body = (_order_head(order, heading)
                    + _ticket("Your access key", f'<span class="key-big key-live">{key}</span>', "Works once. Keep it private.")
                    + f'<a class="cta" href="https://t.me/{bot}?start=key_{key}">Activate in Telegram</a>'
                    f'<p class="fine">You can also paste the key as a message into <a href="https://t.me/{bot}">@{bot}</a>. '
                    'Anyone with the link to this page can see the key.</p>')
        else:
            body = (_order_head(order, "Access added to your Telegram account")
                    + '<p class="fine" style="font-size:1rem">The bot has sent your invitation to the private group.</p>')
        return page(title, f'<div class="order">{body}</div>')
    if order["status"] in ("NEW", "FAILED") or not order["address"]:
        body = (_order_head(order, STATUS_TEXT["FAILED"][2])
                + '<p class="notice" style="margin-top:1.4rem"><a href="/">Start a new order</a> to get a payment address.</p>')
        return page(title, f'<div class="order">{body}</div>')
    notes = ""
    if now > order["expires"] and order["status"] == "PENDING":
        notes += ('<p class="notice" style="margin-top:1.4rem">This amount was calculated more than an hour ago. '
                  'If you have not paid yet, <a href="/">start a new order</a> for a current amount. '
                  'A payment you already sent is still credited.</p>')
    if order["status"] == "PARTIAL":
        notes += ('<p class="notice" style="margin-top:1.4rem">Send the missing amount to the same address. '
                  'Your key is issued when the full amount has arrived.</p>')
    if order["status"] == "REVIEW":
        notes += (f'<p class="notice" style="margin-top:1.4rem">Contact support in <a href="https://t.me/{bot}">the Telegram bot</a> '
                  'and include the order number.</p>')
    stale = now > order["expires"] and order["status"] == "PENDING"
    uri, with_amount = payment_uri(order["crypto"], order["address"], None if stale else order["amount_crypto"])
    qr_note = ("Scan with your wallet app. The code includes the amount." if with_amount else
               "Scan with your wallet app. The code holds the address only: enter the amount shown here yourself.")
    qr = (f'<div class="qr-col"><div class="qr-card">{qr_svg(uri, "Payment QR code for the address shown")}</div>'
          f'<p class="qr-note">{qr_note}</p></div>')
    body = (_order_head(order, heading) + notes
            + f'<div class="pay-grid"><dl class="pay"><dt>Send exactly</dt><dd class="amount">{html.escape(order["amount_crypto"])}<small>{coin}</small></dd>'
            f'<dt>To this address</dt><dd><span class="addr">{html.escape(order["address"])}</span></dd></dl>{qr}</div>'
            f'<p class="fine">Send only {coin} on this network. Another coin or network cannot be recovered. '
            'Tap the address once to select it. This page refreshes by itself and shows your key when the payment is confirmed.</p>'
            + _ticket("Your key appears here after payment", _redacted_key(), "Single use. You redeem it in the Telegram bot."))
    return page(title, f'<div class="order">{body}</div>', refresh=20)


BOOST_CSS = """
.boost-form input[type=url],.boost-form input[type=number]{width:100%;box-sizing:border-box;padding:.85rem 1rem;
border:1px solid var(--line-2);border-radius:10px;background:var(--surface-2);color:var(--text);font:inherit;min-height:48px}
.site nav a+a{margin-left:1.2rem}
.cart-line{display:grid;gap:.4rem;padding:.9rem 1rem;margin:0 0 .6rem;border:1px solid var(--line);border-radius:12px;background:var(--surface)}
.cart-top{display:flex;justify-content:space-between;gap:1rem;align-items:baseline}.cart-name{font:600 1rem/1.3 var(--display)}
.cart-price{font:600 1rem/1 var(--mono);color:var(--gold-hi);white-space:nowrap}.cart-link{color:var(--text-2);font-size:.85rem;word-break:break-all}
.cart-total{display:flex;justify-content:space-between;margin:1rem 0;font:600 1.2rem/1.2 var(--display)}
.btn2{display:inline-block;width:100%;margin-top:.6rem;padding:.85rem 1rem;border:1.5px solid var(--line-2);border-radius:12px;background:transparent;color:var(--text);font:600 1rem/1 var(--sans);cursor:pointer}.btn2:hover{border-color:var(--gold)}
.btn-x{padding:.45rem .8rem;border:1px solid var(--line-2);border-radius:8px;background:transparent;color:var(--text-2);cursor:pointer}
.boost-form .checkout-bar{position:static;margin:0;padding:.5rem 0 1rem;background:none;border:0;box-shadow:none}
.boost-form label.f{display:block;margin:0 0 1rem}.boost-form label.f>span{display:block;margin:0 0 .4rem;color:var(--text-2)}
.p-grid{display:grid;gap:1rem;grid-template-columns:repeat(auto-fill,minmax(250px,1fr))}
.p-card{display:flex;flex-direction:column;border:1px solid var(--line);border-radius:16px;overflow:hidden;background:var(--bg-2);color:var(--text);text-decoration:none;transition:border-color .2s,transform .2s}
.p-card:hover,.p-card:focus-visible{border-color:var(--gold);transform:translateY(-2px)}
.p-art{position:relative;display:flex;flex-direction:column;justify-content:flex-end;gap:.2rem;min-height:9rem;padding:1.1rem}
.p-art b{font:700 2.4rem/1 var(--display);letter-spacing:.02em}.p-art em{display:flex;align-items:center;gap:.45rem;font:500 1rem/1.2 var(--display);font-style:normal;color:#ffffffcc}
.p-art{overflow:hidden}.p-orb{position:absolute;right:-2.2rem;top:-2.2rem;width:9rem;height:9rem;border-radius:50%;background:radial-gradient(circle at 35% 35%,#ffffff2e,#ffffff08 60%,transparent 70%);pointer-events:none}
.p-glyph{width:3.1rem;height:3.1rem;color:#fff;filter:drop-shadow(0 4px 14px #00000066)}.p-kind-icon{width:1.15rem;height:1.15rem;color:#ffffffd9}
.p-hero .p-glyph{width:4.2rem;height:4.2rem}
.p-badge{position:absolute;top:.8rem;right:.8rem;padding:.25rem .65rem;border:1px solid #ffffff44;border-radius:999px;background:#00000066;font-size:.78rem}
.p-body{display:grid;gap:.9rem;padding:1rem 1.1rem 1.1rem}.p-body h3{margin:0;font:600 1.05rem/1.25 var(--display)}
.p-foot{display:flex;align-items:end;justify-content:space-between;gap:1rem}
.p-from{display:block;color:var(--text-2);font-size:.75rem;letter-spacing:.06em;text-transform:uppercase}
.p-price{font:600 1.5rem/1.1 var(--mono);color:var(--gold-hi)}.p-price small{font-size:.8rem;color:var(--text-2)}
.p-go{display:grid;place-items:center;width:2.6rem;height:2.6rem;border:1px solid var(--line-2);border-radius:10px;color:var(--gold)}
.crumbs{margin:0 0 1.2rem;color:var(--text-2);font-size:.9rem}.crumbs a{color:var(--text-2)}
.p-layout{display:grid;gap:1.5rem}@media(min-width:900px){.p-layout{grid-template-columns:1.15fr 1fr;align-items:start}.p-buy{position:sticky;top:1rem}}
.p-hero{border:1px solid var(--line);border-radius:16px;overflow:hidden;margin-bottom:1rem}.p-hero .p-art{min-height:12rem}
.p-info{padding:1.2rem;border:1px solid var(--line);border-radius:16px;background:var(--bg-2)}
.p-info h2{font:600 1.05rem/1.2 var(--display);margin:0 0 .6rem}.p-info ul{margin:0 0 1.2rem;padding-left:1.1rem;color:var(--text-2)}.p-info li{margin:.35rem 0}
.p-info p{color:var(--text-2);margin:0 0 1rem}
.tier{position:relative;display:grid;gap:.25rem;margin:0 0 .6rem;padding:.9rem 1rem;border:1.5px solid var(--line);border-radius:12px;background:var(--surface);cursor:pointer}
.tier input{position:absolute;opacity:0;width:1px;height:1px}.tier:hover{border-color:var(--line-2)}
.tier:has(input:checked){border-color:var(--gold);background:linear-gradient(160deg,#2a2112,var(--surface) 70%)}
.tier-top{display:flex;justify-content:space-between;gap:1rem;align-items:baseline}.tier-name{font:600 1rem/1.3 var(--display)}
.tier-price{font:600 1.1rem/1 var(--mono);color:var(--gold-hi);white-space:nowrap}.tier-meta{color:var(--text-2);font-size:.85rem}
.tier-ladder{color:var(--text-2);font-size:.82rem;font-family:var(--mono)}
"""
BOOST_STEPS = [("term", "Pick a product", "Choose a platform and what you need."),
               ("wallet", "Pay in crypto", "You get an address and the exact amount to send."),
               ("send", "We start the order", "It starts as soon as the payment is confirmed. The order page shows the progress.")]
PLATFORM_ART = {"TikTok": ("TT", "linear-gradient(135deg,#1b0f33,#0b3d4a)"), "Instagram": ("IG", "linear-gradient(135deg,#3a1238,#4d2a12)"),
                "YouTube": ("YT", "linear-gradient(135deg,#3b0f16,#1b0b0d)"), "Telegram": ("TG", "linear-gradient(135deg,#0b2b45,#0b1633)")}


def _art(product, badge=""):
    letters, background = PLATFORM_ART.get(product["platform"], ("··", "linear-gradient(135deg,#222,#111)"))
    big = svc_icon("platform", product["platform"], "p-glyph")
    kind = svc_icon("kind", product["kind"], "p-kind-icon")
    return (f'<div class="p-art" style="background:{background}">{badge}<span class="p-orb" aria-hidden="true"></span>'
            f'{big or f"<b>{letters}</b>"}<em>{kind}{html.escape(product["kind"] or product["name"])}</em></div>')


def _boost_products():
    """(reason the shop is closed or None, products)."""
    db = access.connect(DB)
    try:
        reason = boost.closed_reason(db)
        if reason:
            return reason, []
        try:
            return None, boost.products(db)
        except boost.ProviderError:
            return "The service list is not reachable right now. Please try again shortly.", []
    finally:
        db.close()


def boost_landing(error=""):
    reason, products = _boost_products()
    err = f'<p class="notice" role="alert">{html.escape(error)}</p>' if error else ""
    if reason or not products:
        sections = f'<p class="notice" role="status">{html.escape(reason or "No services are available yet.")}</p>'
    else:
        sections = ""
        for platform in dict.fromkeys(p["platform"] for p in products):
            cards = ""
            for p in (q for q in products if q["platform"] == platform):
                cheapest = min(i["per_1000"] for i in p["items"])
                n = len(p["items"])
                badge = f'<span class="p-badge">{n} option{"s" if n != 1 else ""}</span>'
                cards += (f'<a class="p-card" href="/p/{p["slug"]}">{_art(p, badge)}<div class="p-body"><h3>{html.escape(p["name"])}</h3>'
                          f'<div class="p-foot"><div><span class="p-from">Starting from</span><span class="p-price">${boost.money(cheapest)} <small>per 1000</small></span></div>'
                          f'<span class="p-go" aria-hidden="true">{icon("send")}</span></div></div></a>')
            sections += f'<section class="block" aria-labelledby="h-{platform.lower()}"><h2 id="h-{platform.lower()}">{html.escape(platform)}</h2><div class="p-grid">{cards}</div></section>'
    steps = "".join(f'<li><span class="step-icon">{icon(ic)}</span><div><span class="step-n">Step {i}</span>'
                    f'<h3>{html.escape(t)}</h3><p>{html.escape(d)}</p></div></li>' for i, (ic, t, d) in enumerate(BOOST_STEPS, 1))
    faq = [("Is it safe for my account?", "We never ask for a password. We only need a public link. Platforms can remove or drop "
            "engagement that they detect as artificial; delivery can differ from the number ordered."),
           ("What if something is not delivered?", "The order page shows the progress. If an order is cancelled or only partly "
            "delivered, contact support in the Telegram bot with your order number."),
           ("Can I get a refund?", "Not after an order has started, because it is placed right away. "
            "If we cannot deliver it, contact support with the order number.")]
    faq_html = "".join(f'<details><summary>{html.escape(q)}{icon("plus")}</summary><p>{html.escape(a)}</p></details>' for q, a in faq)
    return page("AdeleAI Boost", f"""
<section class="hero"><div class="hero-bg" aria-hidden="true"></div><div class="hero-grid"><div>
<h1>Social media boosts</h1><p class="lede">Followers, likes and views for public profiles and posts. Pay in crypto, no account needed.</p></div></div></section>
{err}{sections}
<section class="block" aria-labelledby="how-h"><h2 id="how-h">How it works</h2><ol class="timeline">{steps}</ol></section>
<section class="block faq" aria-labelledby="faq-h"><h2 id="faq-h">Questions</h2>{faq_html}
<p class="fine">Support: <a href="https://t.me/{html.escape(BOOST_BOT)}">Telegram bot</a>.</p></section>""", extra_css=BOOST_CSS, boost_shop=True)


def boost_product_page(slug, error="", chosen=None):
    """Detail page of one product: description, the plans to choose from and the order form. None when the slug is unknown."""
    db = access.connect(DB)
    try:
        reason = boost.closed_reason(db)
        try:
            products = [] if reason else boost.products(db)
        except boost.ProviderError:
            products, reason = [], "The service list is not reachable right now. Please try again shortly."
        product = next((p for p in products if p["slug"] == slug), None)
        intro, bullets = boost.description(db, product) if product else ("", [])
    finally:
        db.close()
    if product is None:
        return None
    coins = shkeeper_api.available_coins()
    items = product["items"]
    default = chosen if chosen in {i["id"] for i in items} else items[min(1, len(items) - 1)]["id"]
    tiers = ""
    for i in items:
        steps = [q for q in (1000, 5000, 10000, 50000) if i["min_order"] <= q <= i["max"]
                 and boost.cents_up(boost.line_price(i["rate"], q, i["markup"], i["fixed"])) >= boost.MIN_USD]
        ladder = ('<span class="tier-ladder">' + " · ".join(f'{q:,} = ${boost.money(boost.cents_up(boost.line_price(i["rate"], q, i["markup"], i["fixed"])))}' for q in steps[:3]) + '</span>') if steps else ""
        tiers += (f'<label class="tier"><input type="radio" name="service" value="{i["id"]}"{" checked" if i["id"] == default else ""}>'
                  f'<span class="tier-top"><span class="tier-name">{html.escape(i["tier"])}</span>'
                  f'<span class="tier-price">${boost.money(i["per_1000"])} <small>per 1000</small></span></span>'
                  f'<span class="tier-meta">Order {i["min_order"]:,} to {i["max"]:,}'
                  + (f' · buy directly from {i["direct_min"]:,}' if i["direct_min"] > i["min_order"] else "") + f'</span>{ladder}</label>')
    tiles = "".join(
        f'<label class="coin"><input type="radio" name="coin" value="{c}"{" checked" if n == 0 else ""}>{coin_badge(c)}'
        f'<span class="coin-name">{html.escape(COIN_META.get(c, (c, "", cfg.COIN_LABELS.get(c, c), None))[2])}</span></label>'
        for n, c in enumerate(coins))
    err = f'<p class="notice" role="alert">{html.escape(error)}</p>' if error else ""
    if coins:
        form = (f'<form class="checkout boost-form" method="post" action="/order">{err}'
                f'<fieldset><legend>Plan</legend>{tiers}</fieldset>'
                '<label class="f"><span>Link</span><input type="url" name="link" placeholder="https://" maxlength="300" required></label>'
                '<label class="f"><span>Quantity</span><input type="number" name="quantity" min="1" step="1" inputmode="numeric" required></label>'
                f'<fieldset><legend>Pay with</legend><div class="coins">{tiles}</div></fieldset>'
                '<div class="checkout-bar"><p class="summary"><span>You see the total on the next page. Nothing is charged until you send the payment.</span></p>'
                '<button class="cta" type="submit" name="action" value="buy">Buy now</button>'
                '<button class="btn2" type="submit" name="action" value="cart">Add to cart</button></div>'
                f'<p class="fine">Buying directly needs an order total of at least ${boost.money(boost.MIN_USD)}. Smaller items can be '
                f'combined in the cart, the cart total must reach ${boost.money(boost.MIN_USD)}.</p></form>')
    else:
        form = '<p class="notice" role="status">Payments are paused right now. Please try again shortly.</p>'
    info = "".join(f"<li>{html.escape(t)}</li>" for t in bullets)
    body = (f'<p class="crumbs"><a href="/">Home</a> / <a href="/#h-{html.escape(product["platform"].lower())}">{html.escape(product["platform"])}</a> / {html.escape(product["name"])}</p>'
            f'<div class="p-layout"><div><div class="p-hero">{_art(product)}</div><div class="p-info">'
            f'<h2>{html.escape(product["name"])}</h2><p>{html.escape(intro)}</p>' + (f"<ul>{info}</ul>" if info else "")
            + '<h2>How the plans differ</h2><p>' + html.escape(boost.TIER_NOTE) + '</p><h2>Good to know</h2><ul>'
            + "".join(f"<li>{html.escape(t)}</li>" for t in boost.COMMON_NOTES)
            + f'</ul></div></div><div class="p-buy">{form}</div></div>')
    return page(product["name"] + " | AdeleAI Boost", body, extra_css=BOOST_CSS, boost_shop=True)


BOOST_STATUS = {
    "NEW": ("Creating invoice", "stamp-bad", "This order has no payment address"),
    "FAILED": ("Invoice failed", "stamp-bad", "This order has no payment address"),
    "PENDING": ("Awaiting payment", "stamp-wait", "Waiting for your payment"),
    "PARTIAL": ("Partly paid", "stamp-wait", "Part of your payment arrived"),
    "PAID": ("Paid", "stamp-ok", "Payment received, starting your order"),
    "SUBMITTING": ("Paid", "stamp-ok", "Payment received, starting your order"),
    "SUBMITTED": ("Started", "stamp-ok", "Your order is on its way"),
    "SUBMIT_FAILED": ("Needs a check", "stamp-bad", "We are checking your order"),
    "CHECK": ("Needs a check", "stamp-bad", "We are checking your order"),
    "REVIEW": ("Under review", "stamp-bad", "Your payment needs a check"),
    "CLOSED": ("Handled", "stamp-ok", "This order was handled by support"),
}


def boost_order_page(order):
    now = int(time.time())
    label, css, heading = BOOST_STATUS.get(order["status"], (order["status"], "stamp-bad", "Your order"))
    bot = html.escape(BOOST_BOT)
    head = (f'<div class="o-meta"><span class="o-no">Order {html.escape(order["order_id"])}</span>'
            f'<span class="stamp {css}">{html.escape(label)}</span></div><h1>{html.escape(heading)}</h1>'
            f'<p class="lede">{html.escape(order["label"])}, {order["quantity"]} for ${html.escape(order["usd"])}</p>')
    support = (f'<p class="notice" style="margin-top:1.4rem">Contact support in <a href="https://t.me/{bot}">the Telegram bot</a> '
               'and include the order number.</p>')
    if order["status"] in ("PAID", "SUBMITTING", "SUBMITTED"):
        detail = ""
        if order["status"] == "SUBMITTED":
            state = order["provider_status"] or "Pending"
            remains = f", {html.escape(order['remains'])} remaining" if order["remains"] else ""
            detail = f'<p class="fine" style="font-size:1rem">Status: {html.escape(state)}{remains}. This page refreshes by itself.</p>'
            if state in ("Canceled", "Cancelled", "Partial"):
                detail += support
        body = head + detail
        return page(f"Order {order['order_id']}", f'<div class="order">{body}</div>', refresh=30, boost_shop=True)
    if order["status"] in ("SUBMIT_FAILED", "CHECK", "REVIEW"):
        return page(f"Order {order['order_id']}", f'<div class="order">{head}{support}</div>', refresh=60, boost_shop=True)
    if order["status"] in ("NEW", "FAILED", "CLOSED") or not order["address"]:
        note = ('<p class="notice" style="margin-top:1.4rem"><a href="/">Start a new order</a> to get a payment address.</p>'
                if order["status"] != "CLOSED" else support)
        return page(f"Order {order['order_id']}", f'<div class="order">{head}{note}</div>', boost_shop=True)
    coin = html.escape(cfg.COIN_LABELS.get(order["crypto"], order["crypto"]))
    stale = now > order["expires"] and order["status"] == "PENDING"
    notes = ""
    if stale:
        notes += ('<p class="notice" style="margin-top:1.4rem">This amount was calculated more than an hour ago. If you have not paid yet, '
                  '<a href="/">start a new order</a>. A payment you already sent is still credited.</p>')
    if order["status"] == "PARTIAL":
        notes += '<p class="notice" style="margin-top:1.4rem">Send the missing amount to the same address.</p>'
    uri, with_amount = payment_uri(order["crypto"], order["address"], None if stale else order["amount_crypto"])
    qr_note = ("Scan with your wallet app. The code includes the amount." if with_amount else
               "Scan with your wallet app. The code holds the address only: enter the amount shown here yourself.")
    qr = (f'<div class="qr-col"><div class="qr-card">{qr_svg(uri, "Payment QR code for the address shown")}</div>'
          f'<p class="qr-note">{qr_note}</p></div>')
    body = (head + notes
            + f'<div class="pay-grid"><dl class="pay"><dt>Send exactly</dt><dd class="amount">{html.escape(order["amount_crypto"])}<small>{coin}</small></dd>'
            f'<dt>To this address</dt><dd><span class="addr">{html.escape(order["address"])}</span></dd></dl>{qr}</div>'
            f'<p class="fine">Send only {coin} on this network. Another coin or network cannot be recovered. '
            'This page refreshes by itself and starts your order when the payment is confirmed.</p>')
    return page(f"Order {order['order_id']}", f'<div class="order">{body}</div>', refresh=20, boost_shop=True)


def _coin_tiles(coins):
    return "".join(
        f'<label class="coin"><input type="radio" name="coin" value="{c}"{" checked" if n == 0 else ""}>{coin_badge(c)}'
        f'<span class="coin-name">{html.escape(COIN_META.get(c, (c, "", cfg.COIN_LABELS.get(c, c), None))[2])}</span></label>'
        for n, c in enumerate(coins))


def boost_cart_page(summary, error=""):
    coins = shkeeper_api.available_coins()
    err = f'<p class="notice" role="alert">{html.escape(error)}</p>' if error else ""
    crumbs = '<p class="crumbs"><a href="/">Home</a> / Cart</p><h1>Your cart</h1>'
    if not summary["lines"]:
        body = (crumbs + f'{err}<p class="lede">Your cart is empty.</p><a class="cta" href="/" style="display:inline-block;width:auto;padding:.9rem 1.4rem">Browse the shop</a>')
        return page("Cart | AdeleAI Boost", f'<div class="order">{body}</div>', extra_css=BOOST_CSS, boost_shop=True)
    rows = ""
    for line in summary["lines"]:
        price = f'${boost.money(boost.cents_up4(line["price"]))}' if line["available"] else "not available"
        rows += (f'<div class="cart-line"><div class="cart-top"><span class="cart-name">{html.escape(line["label"])} × {line["quantity"]:,}</span>'
                 f'<span class="cart-price">{price}</span></div><span class="cart-link">{html.escape(line["link"])}</span>'
                 f'<form method="post" action="/cart/remove"><input type="hidden" name="line" value="{line["id"]}">'
                 '<button class="btn-x" type="submit">Remove</button></form></div>')
    minimum = boost.money(boost.MIN_USD)
    short = ""
    if not summary["enough"]:
        missing = boost.cents_up(boost.MIN_USD - summary["total"])
        short = (f'<p class="notice" role="status">The cart total must be at least ${minimum}. Add ${boost.money(missing)} more to pay. '
                 '<a href="/">Keep shopping</a></p>')
    can_pay = summary["enough"] and summary["ok"] and bool(coins)
    pay = (f'<form class="boost-form" method="post" action="/cart/checkout"><fieldset><legend>Pay with</legend><div class="coins">{_coin_tiles(coins)}</div></fieldset>'
           f'<button class="cta" type="submit"{"" if can_pay else " disabled"}>Continue to payment</button>'
           '<p class="fine">You see the exact crypto amount on the next page. Nothing is charged until you send the payment.</p></form>'
           if coins else '<p class="notice" role="status">Payments are paused right now. Please try again shortly.</p>')
    body = (crumbs + err + rows + f'<div class="cart-total"><span>Total</span><span>${boost.money(summary["total"])}</span></div>' + short + pay
            + '<p class="fine"><a href="/">Add more items</a></p>')
    return page("Cart | AdeleAI Boost", f'<div class="order">{body}</div>', extra_css=BOOST_CSS, boost_shop=True)


LINE_STATE = {"NEW": "Waiting for payment", "PENDING": "Waiting for payment", "PAID": "Starting", "SUBMITTING": "Starting",
              "SUBMIT_FAILED": "Being checked by support", "CHECK": "Being checked by support", "CLOSED": "Handled by support"}


def boost_group_page(grp, lines):
    now = int(time.time())
    label, css, heading = BOOST_STATUS.get(grp["status"], (grp["status"], "stamp-bad", "Your order"))
    bot = html.escape(BOOST_BOT)
    paid = grp["status"] == "PAID"
    items = ""
    for line in lines:
        if line["status"] == "SUBMITTED":
            state = (line["provider_status"] or "Pending") + (f', {line["remains"]} remaining' if line["remains"] else "")
        else:
            state = LINE_STATE.get(line["status"], line["status"])
        items += (f'<div class="cart-line"><div class="cart-top"><span class="cart-name">{html.escape(line["label"])} × {line["quantity"]:,}</span>'
                  f'<span class="cart-price">${boost.money(line["usd"])}</span></div><span class="cart-link">{html.escape(line["link"])}</span>'
                  + (f'<span class="tier-meta">Status: {html.escape(state)}</span>' if paid else "") + '</div>')
    head = (f'<div class="o-meta"><span class="o-no">Order {html.escape(grp["group_id"])}</span>'
            f'<span class="stamp {css}">{html.escape(label)}</span></div><h1>{html.escape(heading)}</h1>'
            f'<p class="lede">{len(lines)} item{"s" if len(lines) != 1 else ""}, total ${boost.money(grp["usd"])}</p>')
    support = (f'<p class="notice" style="margin-top:1.4rem">Contact support in <a href="https://t.me/{bot}">the Telegram bot</a> '
               'and include the order number.</p>')
    if paid:
        return page(f"Order {grp['group_id']}", f'<div class="order">{head}{items}</div>', refresh=30, extra_css=BOOST_CSS, boost_shop=True)
    if grp["status"] in ("REVIEW", "CLOSED"):
        return page(f"Order {grp['group_id']}", f'<div class="order">{head}{items}{support}</div>', extra_css=BOOST_CSS, boost_shop=True)
    if grp["status"] in ("NEW", "FAILED") or not grp["address"]:
        note = '<p class="notice" style="margin-top:1.4rem"><a href="/cart">Back to the cart</a> to get a payment address.</p>'
        return page(f"Order {grp['group_id']}", f'<div class="order">{head}{items}{note}</div>', extra_css=BOOST_CSS, boost_shop=True)
    coin = html.escape(cfg.COIN_LABELS.get(grp["crypto"], grp["crypto"]))
    stale = now > grp["expires"] and grp["status"] == "PENDING"
    notes = ""
    if stale:
        notes += ('<p class="notice" style="margin-top:1.4rem">This amount was calculated more than an hour ago. If you have not paid yet, '
                  '<a href="/cart">start again from the cart</a>. A payment you already sent is still credited.</p>')
    if grp["status"] == "PARTIAL":
        notes += '<p class="notice" style="margin-top:1.4rem">Send the missing amount to the same address.</p>'
    uri, with_amount = payment_uri(grp["crypto"], grp["address"], None if stale else grp["amount_crypto"])
    qr_note = ("Scan with your wallet app. The code includes the amount." if with_amount else
               "Scan with your wallet app. The code holds the address only: enter the amount shown here yourself.")
    qr = (f'<div class="qr-col"><div class="qr-card">{qr_svg(uri, "Payment QR code for the address shown")}</div><p class="qr-note">{qr_note}</p></div>')
    body = (head + notes + items
            + f'<div class="pay-grid"><dl class="pay"><dt>Send exactly</dt><dd class="amount">{html.escape(grp["amount_crypto"])}<small>{coin}</small></dd>'
            f'<dt>To this address</dt><dd><span class="addr">{html.escape(grp["address"])}</span></dd></dl>{qr}</div>'
            f'<p class="fine">Send only {coin} on this network. Another coin or network cannot be recovered. '
            'This page refreshes by itself and starts your order when the payment is confirmed.</p>')
    return page(f"Order {grp['group_id']}", f'<div class="order">{body}</div>', refresh=20, extra_css=BOOST_CSS, boost_shop=True)


class Handler(BaseHTTPRequestHandler):
    server_version = "AdeleAI"
    sys_version = ""

    def client_ip(self):
        peer = self.client_address[0]
        forwarded = self.headers.get("X-Forwarded-For", "")
        if peer in ("127.0.0.1", "::1") and forwarded:
            return forwarded.split(",")[-1].strip()
        return peer

    def send_body(self, status, body, content_type="text/html; charset=utf-8", extra=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")  # nothing leaves the site, but browsers still send a real Origin on form posts
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; font-src 'self'; img-src 'self'; form-action 'self' https://t.me; frame-ancestors 'none'; base-uri 'none'")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def read_body(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return None
        if length < 0 or length > MAX_BODY:
            return None
        return self.rfile.read(length)

    def same_origin(self):
        """A browser form post from another site carries an Origin header that is not ours; refuse it."""
        site = self.headers.get("Sec-Fetch-Site")
        if site and site not in ("same-origin", "none"):
            return False
        origin = self.headers.get("Origin")
        if origin is None:
            return True  # older clients send none; the SameSite cookie still protects the cart
        if origin == "null":
            return site == "same-origin"
        return urlparse(origin).netloc.split(":")[0].lower() == BOOST_HOST

    def cart_token(self):
        for part in self.headers.get("Cookie", "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == "boost_cart" and boost.cart_token_ok(value):
                return value
        return ""

    def cart_cookie(self, token):
        secure = "; Secure" if self.headers.get("X-Forwarded-Proto", "") == "https" else ""
        return {"Set-Cookie": f"boost_cart={token}; Path=/; Max-Age=604800; HttpOnly; SameSite=Lax{secure}"}

    def show_cart(self, error="", status=200):
        db = access.connect(DB)
        try:
            summary = boost.cart_summary(db, self.cart_token())
        finally:
            db.close()
        self.send_body(status, boost_cart_page(summary, error), extra={"Cache-Control": "no-store"})

    def cart_remove(self, body):
        form = parse_qs(body.decode("utf-8", "replace"), max_num_fields=5)
        line = form.get("line", [""])[0]
        db = access.connect(DB)
        try:
            if boost.QTY_RE.fullmatch(line):
                boost.cart_remove(db, self.cart_token(), int(line))
        finally:
            db.close()
        self.send_body(303, b"", "text/plain", {"Location": "/cart"})

    def cart_checkout(self, body):
        form = parse_qs(body.decode("utf-8", "replace"), max_num_fields=5)
        coin = form.get("coin", [""])[0]
        if coin not in shkeeper_api.available_coins():
            self.show_cart("Please choose an available coin.", 400)
            return
        if not allow_order(self.client_ip()):
            self.show_cart("Too many orders from your connection. Please try again later.", 429)
            return
        db = access.connect(DB)
        try:
            created = boost.cart_checkout(db, self.cart_token(), coin)
        except ValueError as exc:
            self.show_cart(str(exc), 400)
            return
        except Exception:
            log.exception("Boost cart checkout failed")
            self.show_cart("The payment service is not reachable right now. Please try again shortly.", 502)
            return
        finally:
            db.close()
        self.send_body(303, b"", "text/plain", {"Location": f"/o/{created['token']}"})

    def is_boost(self):
        return self.headers.get("Host", "").split(":")[0].lower() == BOOST_HOST

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/":
            self.send_body(200, boost_landing() if self.is_boost() else landing())
        elif path in STATIC_TYPES:
            try:
                with open(os.path.join(STATIC_DIR, path[len("/static/"):]), "rb") as f:
                    data = f.read()
            except OSError:
                self.send_body(404, b"not found", "text/plain")
                return
            self.send_body(200, data, STATIC_TYPES[path], {"Cache-Control": "public, max-age=604800"})
        elif path == "/healthz":
            self.send_body(200, b"ok", "text/plain")
        elif path.startswith("/p/") and self.is_boost():
            found = boost_product_page(path[len("/p/"):])
            if found is None:
                self.send_body(404, page("Not found", "<h1>Product not found</h1>", boost_shop=True))
            else:
                self.send_body(200, found)
        elif path == "/cart" and self.is_boost():
            self.show_cart()
        elif path.startswith("/o/") and self.is_boost():
            db = access.connect(DB)
            try:
                token = path[len("/o/"):]
                grp = boost.group_by_token(db, token)
                lines = boost.group_lines(db, grp["group_id"]) if grp else []
                found = None if grp else boost.order_by_token(db, token)
            finally:
                db.close()
            if grp is not None:
                self.send_body(200, boost_group_page(grp, lines), extra={"Cache-Control": "no-store"})
            elif found is None:
                self.send_body(404, page("Not found", "<h1>Order not found</h1>", boost_shop=True))
            else:
                self.send_body(200, boost_order_page(found), extra={"Cache-Control": "no-store"})
        elif path.startswith("/order/"):
            db = access.connect(DB)
            try:
                order = access.order_by_token(db, path[len("/order/"):])
            finally:
                db.close()
            if order is None:
                self.send_body(404, page("Not found", "<h1>Order not found</h1>"))
            else:
                self.send_body(200, order_page(order), extra={"Cache-Control": "no-store"})
        else:
            self.send_body(404, page("Not found", "<h1>Not found</h1>"))

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        body = self.read_body()
        if body is None:
            self.send_body(413, b"payload too large", "text/plain")
            return
        if path == cfg.CALLBACK_PATH:
            self.shkeeper_callback(body)
            return
        if self.is_boost() and not self.same_origin():
            self.send_body(403, b"forbidden", "text/plain")
            return
        if path == "/order":
            self.new_boost_order(body) if self.is_boost() else self.new_order(body)
        elif path == "/cart/remove" and self.is_boost():
            self.cart_remove(body)
        elif path == "/cart/checkout" and self.is_boost():
            self.cart_checkout(body)
        else:
            self.send_body(404, b"not found", "text/plain")

    def new_order(self, body):
        form = parse_qs(body.decode("utf-8", "replace"), max_num_fields=10)
        plan, coin = form.get("plan", [""])[0], form.get("coin", [""])[0]
        if coin == "STARS" and plan in cfg.STARS_PRICES:
            # Stars are paid inside Telegram: the bot sends the invoice for this plan.
            self.send_body(303, b"", "text/plain", {"Location": f"https://t.me/{TG_BOT}?start=stars_{plan}"})
            return
        if plan not in cfg.PLANS or coin not in shkeeper_api.available_coins():
            self.send_body(400, landing("Please choose a plan and an available coin."))
            return
        if not allow_order(self.client_ip()):
            self.send_body(429, landing("Too many orders from your connection. Please try again later."))
            return
        db = access.connect(DB)
        try:
            order = access.create_order(db, "web", plan, coin)
        except Exception:
            log.exception("Order creation failed")
            self.send_body(502, landing("The payment service is not reachable right now. Please try again shortly."))
            return
        finally:
            db.close()
        self.send_body(303, b"", "text/plain", {"Location": f"/order/{order['token']}"})

    def boost_error(self, status, message, service=None):
        slug = None
        if service is not None:
            db = access.connect(DB)
            try:
                slug = boost.product_slug_for_service(db, service)
            except Exception:
                slug = None
            finally:
                db.close()
        found = boost_product_page(slug, message, service) if slug else None
        self.send_body(status, found if found else boost_landing(message))

    def new_boost_order(self, body):
        form = parse_qs(body.decode("utf-8", "replace"), max_num_fields=12)
        field = lambda name: form.get(name, [""])[0].strip()
        # The browser sends a plan id, a link, a quantity and a coin. Prices are never read from the request.
        if not (boost.QTY_RE.fullmatch(field("service")) and boost.QTY_RE.fullmatch(field("quantity"))):
            self.boost_error(400, "Please choose a plan and enter a quantity (digits only).")
            return
        service, quantity = int(field("service")), int(field("quantity"))
        if field("action") == "cart":
            if not allow_order(self.client_ip(), bucket="cart", limit=120):
                self.boost_error(429, "Too many requests from your connection. Please try again later.", service)
                return
            db = access.connect(DB)
            token = self.cart_token()
            try:
                if not token or db.execute("SELECT 1 FROM boost_carts WHERE token=?", (token,)).fetchone() is None:
                    token = boost.cart_new(db)
                boost.cart_add(db, token, service, field("link"), quantity)
            except ValueError as exc:
                self.boost_error(400, str(exc), service)
                return
            finally:
                db.close()
            self.send_body(303, b"", "text/plain", {"Location": "/cart", **self.cart_cookie(token)})
            return
        if field("coin") not in shkeeper_api.available_coins():
            self.boost_error(400, "Please choose an available coin.", service)
            return
        if not allow_order(self.client_ip()):
            self.boost_error(429, "Too many orders from your connection. Please try again later.", service)
            return
        db = access.connect(DB)
        try:
            created = boost.create_order(db, service, field("link"), quantity, field("coin"))
        except ValueError as exc:
            self.boost_error(400, str(exc), service)
            return
        except Exception:
            log.exception("Boost order creation failed")
            self.boost_error(502, "The payment service is not reachable right now. Please try again shortly.", service)
            return
        finally:
            db.close()
        self.send_body(303, b"", "text/plain", {"Location": f"/o/{created['token']}"})

    def shkeeper_callback(self, body):
        if not shkeeper_api.verify_any(cfg.SHKEEPER_API_KEYS, body, self.headers.get("X-Shkeeper-Timestamp", ""),
                                             self.headers.get("X-Shkeeper-Signature", "")):
            log.warning("Rejected Shkeeper callback with bad signature")
            self.send_body(401, b"bad signature", "text/plain")
            return
        try:
            payload = json.loads(body)
        except ValueError:
            # Signed but unparseable: acknowledge so Shkeeper stops resending; a human has to look.
            log.error("Signed Shkeeper callback is not JSON: %r", body[:500])
            self.send_body(202, b"accepted", "text/plain")
            return
        db = access.connect(DB)
        try:
            if isinstance(payload, dict) and str(payload.get("external_id", "")).startswith(("BO-", "BG-")):
                outcome = boost.apply_callback(db, payload)
            else:
                outcome = access.apply_callback(db, payload)
        except Exception:
            log.exception("Callback processing failed; Shkeeper will retry")
            self.send_body(500, b"retry", "text/plain")
            return
        finally:
            db.close()
        log.info("Shkeeper callback %s: %s", payload.get("external_id") if isinstance(payload, dict) else "?", outcome)
        self.send_body(202, b"accepted", "text/plain")

    def log_message(self, fmt, *args):
        # Anonymous shop: no per-request access log. Client IPs and order tokens (bearer secrets) are never written.
        return


def main():
    db = access.connect(DB)
    access.init_db(db)
    db.close()
    if not cfg.shkeeper_enabled():
        log.warning("SHKEEPER_URL or SHKEEPER_API_KEY is not set: checkout is disabled, callbacks will be rejected")
    boost.start_worker(DB)
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True
    log.info("listening on %s:%s", HOST, PORT)
    server.serve_forever()


if __name__ == "__main__":
    main()
