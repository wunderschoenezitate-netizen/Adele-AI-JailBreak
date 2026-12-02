# AdeleAI Telegram bot

Python 3.10 or newer is required. Set `BOT_TOKEN`, `PRIVATE_CHANNEL_ID`, and `CRYPTO_PAY_TOKEN` in the environment, then run `python bot.py`. The bot uses SQLite in its working directory. Keep the database and tokens private and back up the database. Only one bot process may poll Telegram at a time.

## Website and Shkeeper payments

Sales run through three front ends that share one SQLite database and one access module (`access.py`):

- **Website** (`web.py`, adeleai.org): plan and coin selection, order status page, Shkeeper callback at `/shkeeper/callback`.
- **Telegram bot** (`bot.py`): Shkeeper coins plus the existing Crypto Bot option.
- **Discord bot** (`discord_sales.py`): Shkeeper coins. The old LTC xpub path is used only when Shkeeper is not configured.

Access is always the private Telegram group. Telegram orders extend the buyer's subscription directly. Website and
Discord orders produce a single-use `ADL-` key, which the buyer redeems in the Telegram bot by pasting it or through
the link `https://t.me/<bot>?start=key_<KEY>`. The website's callback handler grants access; the bots only send the
invitation or key, so each bot token is still polled by one process only.

Shkeeper endpoints, coin names and the callback format, with their source commit, are in `payment_config.py`.

### Shkeeper server requirements (from the Helm chart defaults, check before installing)

| Coin | Shkeeper name | Backend it needs |
|---|---|---|
| BTC | `BTC` | Default points to the vendor's public node; a local node is optional (`btc_fullnode`) |
| LTC | `LTC` | Default points to the vendor's public node; a local node is optional (`ltc_fullnode`) |
| ETH, USDT ERC20 | `ETH`, `ETH-USDT` | An Ethereum RPC endpoint you provide (`eth_fullnode.url`) |
| SOL, USDT SPL | `SOL`, `SOLANA-USDT` | A Solana RPC endpoint you provide (`solana_fullnode.url`) |
| USDT TRC20 | `USDT` | A Tron node (`tron_fullnode`); not enabled by default here |

Shkeeper installs with k3s and Helm. A full Ethereum or Solana node needs far more disk and RAM than a small shared
server has; use an RPC provider or a separate server for Shkeeper.

### Environment

Copy `deploy/web.env.example` to `/etc/adele/web.env` (mode 600). The bot and Discord services need the same
`DATABASE_PATH`, `SHKEEPER_URL`, `SHKEEPER_API_KEY`, `SHKEEPER_COINS` and `PUBLIC_BASE_URL` values.

| Variable | Meaning |
|---|---|
| `SHKEEPER_URL` | Base URL of your Shkeeper, without `/api` |
| `SHKEEPER_API_KEY` | Shkeeper API key; it is also the webhook signing secret |
| `SHKEEPER_COINS` | Coins offered, Shkeeper names, comma-separated |
| `SHKEEPER_MIN_PAID_RATIO` | Must match the Shkeeper wallet's lower limit (default 95 % = `0.95`) |
| `PUBLIC_BASE_URL` | `https://adeleai.org`; Shkeeper must be able to reach `<this>/shkeeper/callback` |
| `WEB_PORT` | Local port for `web.py`; must be free and match `deploy/nginx/adeleai.org.conf` |
| `TELEGRAM_BOT_USERNAME`, `DISCORD_INVITE_URL` | Links on the website |

### Setup order

1. Back up the database: `sqlite3 adeleai.sqlite3 ".backup adeleai-backup.sqlite3"`. The new `orders` table is
   added with `CREATE TABLE IF NOT EXISTS`; existing tables are not changed.
2. Install and configure Shkeeper, enable the wallets for the coins above, copy the API key.
3. Put the env files in place, install `deploy/systemd/adele-web.service`, then `systemctl enable --now adele-web`.
4. Install `deploy/nginx/adeleai.org.conf` into nginx (commands are at the top of that file), then run certbot for HTTPS.
5. Restart the Telegram bot and the Discord bot so they load the new code and settings.
6. For auto-deploy, set the repository variable `DEPLOY_EXTRA_SERVICES` (for example `adele-web adele-discord`).

Tests: `python3 -m unittest discover -s tests`.

### Third-party code

`qrcodegen.py` is the QR Code generator library by Project Nayuki (MIT License, https://www.nayuki.io/page/qr-code-generator-library), vendored unchanged so the website needs no extra installs. The fonts under `static/fonts` are licensed under the SIL Open Font License (license files next to them).

### Telegram Stars

All three plans can be paid with Telegram Stars: the 30-day plan as a subscription that Telegram renews every 30 days (Telegram only allows 30-day periods in Stars), the 90- and 365-day plans as one-time payments. The bot creates the invoice link with `createInvoiceLink`; `pre_checkout_query` and `successful_payment` validate the exact payload and amount before granting or extending access. Prices are set with `PRICE_STARS_30`, `PRICE_STARS_90` and `PRICE_STARS_365` in the bot's environment file (defaults 320, 840 and 3110). The old `PRICE_STARS` still sets the 30-day price if the new variable is absent. Telegram's built-in affiliate program pays commission on Star revenue only, so crypto purchases earn no affiliate commission.

### Affiliate commission (crypto purchases)

Someone who invites a member through their referral link (`https://t.me/<bot>?start=ref_<id>`) earns a share of the price when that member buys with crypto: in the Telegram bot, or on the website or Discord (it counts when the buyer redeems the key in the bot). Telegram Stars purchases are excluded because Telegram's own affiliate program pays on those. Keys created by hand never earn commission.

| Variable | Default | Meaning |
|---|---|---|
| `AFFILIATE_PERCENT` | `30` | Percent of the plan price; `0` switches the commission off |
| `AFFILIATE_FIRST_PURCHASE_ONLY` | `true` | `false` pays on every purchase of a referred member |
| `AFFILIATE_HOLD_DAYS` | `7` | Days before a commission becomes payable |

The bot shows each affiliate their balance under "Referral link" and tells them when they earn something. Payouts are manual: the affiliate sends a wallet address through Support, the admin sends the money, then runs `/payout <user id>` in the bot. `/commissions` lists who has a payable balance. The payout command needs SQLite 3.35 or newer.

### Admin statistics

`/stats` (admin only, in the bot) counts Shkeeper orders created since a zero point: per channel the orders, paid orders with revenue, open orders (inside the one-hour price window) and abandoned ones, plus the number of active subscriptions. `/stats reset` sets the zero point to now, so test orders made before it are not counted. Stars and Crypto Bot purchases are not recorded as orders and do not appear in this list.

### Proof section and Stars-first checkout

The landing page shows a "What's working right now" table and up to three sample outputs. Both stay hidden until you add content, and nothing is filled in by default. The admin edits them in the bot; the last-tested date is the day of the update, so it cannot be set by hand:

- `/working <model> | <working|partial|patched> | <note>` adds or updates a row and sets its date to today; `/working` lists the rows; `/working remove <model>` deletes one.
- `/sample add <title> | <text>`, `/sample` (list) and `/sample remove <id>` manage the sample outputs (the newest three are shown).

The checkout offers Telegram Stars first and preselected, with crypto as the alternative. Choosing Stars on the website opens the bot with `?start=stars_<plan>`, and the bot sends the invoice. A one-time trial paid in Stars (once per Telegram user) is on by default at 50 Stars for 3 days; set `PRICE_STARS_TRIAL` and `TRIAL_DAYS` in the bot's environment file to change it, or `PRICE_STARS_TRIAL=0` to switch it off. The page's Content-Security-Policy allows form submissions to `https://t.me`, which the Stars redirect needs. The website and the bot read the same price variables, so set them in the shared file.

### Finding an order

`python3 lookup.py recent` lists the newest entries of every payment route (Shkeeper orders for website, Telegram and Discord; the old Discord Litecoin route; Crypto Bot invoices; Telegram Stars payments) plus totals. `python3 lookup.py find <text>` searches by order id or a part of it, crypto address, Telegram or Discord id, access key or Stars charge id. `python3 lookup.py check <order id>` asks Shkeeper about a Shkeeper order and shows whether a payment arrived that was not credited. Access keys are masked unless you add `--keys`. The tool only reads the database. Stars payments are recorded from the moment this feature is deployed, with the Telegram charge id that a refund needs.

The same lookup is available to the admin in the bot: `/orders [count]`, `/find <text>` and `/check <order id>`. Keys are always masked there.

## Boost shop (social media boosts on a subdomain)

`boost.py` sells a curated list of services from the Bulk Medya reseller API (`https://bulkmedya.org/api/v2`) on its own host name (`BOOST_HOST`, default `boost.adeleai.org`), served by the same web process. Customers pay in crypto through Shkeeper; invoices are in USD because the provider prices in USD. After the payment is confirmed the order is placed at the provider exactly once. Everything unclear (timeout while ordering, provider error, cancelled or partial delivery) is sent to the admin in the bot and never retried automatically.

Environment (`/opt/adeleai/bot.env` for the bot, `/etc/adele/web.env` for the web service; the web service needs the key because it places the orders):
`BOOST_API_KEY` (your Bulk Medya key), `BOOST_HOST`, `BOOST_API_URL` (optional), `BOOST_MIN_USD` (smallest order total, default 1).

Admin commands in the bot: `/boost` (status, balance, list), `/boost services [search]`, `/boost add <service id> [label]`, `/boost remove <service id>`, `/boost markup <percent>`, `/boost retry <order id>`, `/boost close <order id>`. The shop stays closed until at least one service is added and a markup is set. Prices follow the provider's current rate: customer price = provider rate x quantity / 1000 x (1 + markup), rounded up to the cent. Orders are refused while the provider balance is lower than their cost. `/orders`, `/find` and `lookup.py` also list boost orders.

### Boost bot

`bot_boost.py` is a separate Telegram bot for boost customers (`BOOST_BOT_TOKEN`, username in `BOOST_BOT_USERNAME`, default `adele_boosts_bot`, which the boost pages link to). It runs as its own process because each token may be polled by one process only. Customers use `/status <order id>` or write a question; the admin gets it as a message and answers by replying. Sale and problem alerts stay in the main bot. Create the service by copying the main bot's unit: `sed 's#bot\.py#bot_boost.py#' /etc/systemd/system/adele-bot.service > /etc/systemd/system/adele-boost-bot.service`.

Many products at once: `python3 boost_import.py --list [text]` prints the provider's services (id, category, name, USD per 1000, limits). `python3 boost_import.py services.txt` adds the services in a file with one `id|label` per line; the label is the name customers see, and omitting it uses the provider's name. The order form groups services by the provider's category.

Storefront: the boost site shows one card per product (the part of a label before ` · `, for example "TikTok Followers"), grouped by platform, and a detail page per product at `/p/<slug>` with description, the plans to pick from (cheapest first, with the price per 1000 and the smallest order) and the order form. Each product has a default description by kind (followers, likes, views, subscribers, members, post views). Replace it with `/boost describe <slug> <text>` (for example `/boost describe tiktok-followers Our text`), or clear it with `/boost describe <slug> -`. Plain text only; it is escaped.

Prices: the list price per 1000 is the provider rate plus your markup. From $1 up it is rounded down to the cent (1.4314 becomes 1.43), below $1 it keeps up to four decimals (rounded up). The price shown is exactly what is charged. Services whose provider name says they need to be live (`live` as a word) are refused by `boost_import.py` and never shown in the shop. Coin and service icons are simple own drawings in `web.py` (`COIN_GLYPHS`, `PLATFORM_ICONS`, `KIND_ICONS`).

Cart and minimum: a single order must reach `BOOST_MIN_USD` (default 0.10) to be bought directly ("Buy now"); smaller items go into the cart, and the cart total (the exact line prices added up and rounded up once) must reach it. A cart is paid with one invoice (`BG-` id); each line then becomes its own provider order (`BO-` id). The cart lives on the server and is tied to a cookie.

Protection against price manipulation: the browser only sends a plan id, a link, a quantity and a coin, and the price is always computed on the server from the provider rate and your markup. Quantities are ASCII digits only and capped (`MAX_QTY`, and a cart holds at most 20 lines). Free, negative or nonsensical provider services are never sold. A payment counts as complete only at `BOOST_MIN_PAID_RATIO` (default 0.99) of the price, because Shkeeper itself marks invoices paid at 95 %. Before a paid order is placed, the provider's current cost is compared with what the customer paid: if it is higher, the order is held for you instead of selling at a loss. Callbacks are signed, idempotent and checked for currency; form posts are refused when they come from another site (`Origin` and `Sec-Fetch-Site`); orders and cart additions are rate limited per IP.

Provider balance: a new order is refused when the Bulk Medya balance minus what open orders still need (paid orders not placed yet and unpaid ones inside their price window) cannot pay for it. `BOOST_BALANCE_RESERVE` keeps an extra amount back. The bot warns you once when the free balance drops below a level (`/boost lowbalance <usd>`, default 10) and again after you topped up and it dropped again. If the provider refuses a paid order for lack of funds, the order is placed again by itself once the balance covers it; every other error waits for you. Top-ups at Bulk Medya are manual.

Fixed price for one service: `/boost price <service id> <usd per 1000>` sells that service at a fixed price instead of rate plus markup (for example a cheap entry offer); `/boost price <id> -` removes it. It is refused below the provider's price, and if the provider later raises its price above the fixed price the markup applies again automatically, so the service is never sold below cost. A new import keeps the price.

In the boost bot the admin can silence a customer: `/ban <telegram id>` (or `/ban` as a reply to a forwarded message), `/unban <id>`, `/banned`. A banned user gets no answer and nothing is forwarded.
