# Groceries: shopping list → online shop cart

Goal: you keep a shopping list in Home Assistant (both phones, or by voice), and a bot on the server fills the
online shop's cart from it, e.g. on Saturday morning. You open the shop, check the cart, add anything else and pay.
No AI at run time: what each list item means in the shop is decided once, in a table of approved products.

Shop: [Alphamega](https://www.alphamega.com.cy/) (Cyprus). Other shops need their own requests in `bot.py`.

Files: [`stack/grocery-bot/`](../../stack/grocery-bot/) (container: `Dockerfile`, `entrypoint.sh`, `bot.py`,
`products.example.yaml`), [`stack/ha-packages/groceries.yaml`](../../stack/ha-packages/groceries.yaml) (HA: script,
schedule, session sensor, notifications), [`stack/ha-templates/groceries_texts.example.jinja`](../../stack/ha-templates/groceries_texts.example.jinja)
(notification texts), service `grocery-bot` in [`stack/compose.yaml`](../../stack/compose.yaml).

## How it works

```
HA to-do list ──► script "fill the shop cart" ──► grocery-bot API (127.0.0.1:8099)
 "Rice", "buckwheat 2"                               │  products.yaml: name → product ID, qty, replacements
                                                     ▼
                                     ordinary Chromium, logged in to the shop
                                     (the shop's own requests, inside a shop tab)
                                                     │
HA: sends the report ◄───────────────────────────────┘  "Cart ready: 12 lines, €54.30. Not available: ..."
```

- **A real browser, not an HTTP script.** The shop sits behind a bot check (Cloudflare) that turns away plain
  HTTP clients. The container runs an ordinary Chromium with a persistent profile and a virtual screen; `bot.py`
  attaches to it over the DevTools port only while it works and sends the same requests the shop's pages send.
- **A person passes the checks, the bot doesn't.** The bot never logs in, never solves a "verify you are human" box,
  and doesn't hide that it's automated. When the shop asks for either, the session sensor changes, HA sends a
  notification, and you do it on the bot's screen (noVNC). The session then lasts: the shop's login cookie is set for
  about a week, the bot-check pass for much longer. Every 12 hours HA has the bot open the cart, which shows in time
  when a login is due and keeps the login in use. Whether a visit renews the login cookie is visible in
  `sensor.grocery_bot_session_expires` (its expiry time; the value itself is never read).
- **A hiccup isn't a logout.** When the cart page doesn't come back as logged in, the bot looks again a minute later,
  and HA once more an hour later: only then does it ask you to log in. A page that doesn't load or answers with a
  server error is `site_error`, not `logged_out`.
- **Cart = exactly the list.** Each run empties the cart first, so use this shop account for the bot only.
  All products go in one request; whatever doesn't land (out of stock) is retried with the next approved replacement.
- **Stock in your warehouse first.** The shop accepts out-of-stock products into the cart and only checkout refuses
  them. So before adding, the bot asks the shop's search for the stock of every needed ID (12 per request) and takes
  the first ID from the table that is in stock in the warehouse serving you (`GROCERY_STOCK_STORE` in `.env`: the
  search reports `stockStatus_<N>` per warehouse; yours is the one where an item checkout called out of stock shows
  "Out of stock"). Empty: any warehouse counts.
- **Search fallback:** when neither the product nor its approved replacements land (out of stock, or the IDs are gone),
  the bot uses the shop's own search page with the product's remembered English name, then the name without brand
  and size, then its category. It adds the best in-stock match by itself: same category, at most twice the price,
  and at least half of the name's key words (generic ones like "cheese" or "fresh" don't count, so ricotta isn't
  replaced by mascarpone); same brand (+3), same size (+3), same fat/percent (+2, a preference, not a must) and shared
  words rank it. The report
  marks matches without the same brand, size, percent and all key words "check". No questions asked: fix it in the cart before paying.
  Searches are capped (25 per run, 100 per day, counted before each request); when the cap is reached or the search
  fails, the report says so and lists those items to add by hand.
- **Gentle on the shop:** a few dozen requests a week, 1.5 s between them, no catalogue crawling.

## Setup

1. **Build and start** (on the server, in the stack directory):
   ```bash
   sudo install -d -m 700 -o 1001 -g 1001 grocery-bot/data    # pwuser inside the container
   docker compose up -d --build grocery-bot
   ```
2. **Log in once on the bot's screen.** VNC, noVNC and DevTools listen on `127.0.0.1` only; open the screen through
   an SSH tunnel from your computer:
   ```bash
   ssh -N -L 6080:127.0.0.1:6080 homeserver
   ```
   Then open <http://localhost:6080/vnc.html?autoconnect=1&resize=scale>: the shop in the bot's browser. Sign in
   (phone number + SMS code), tick the human check if it shows. Don't close the browser window (if you do, the
   container restarts; the session stays in the profile). Check:
   ```bash
   docker exec grocery-bot python3 /app/bot.py status     # "state": "ok"
   ```
3. **Product table:** copy [`products.example.yaml`](../../stack/grocery-bot/products.example.yaml) to
   `grocery-bot/data/products.yaml` (owner 1001, mode 600) and add your products. The product ID is the number in
   the product link (`...&productId=123456`) and under the name in the cart. No restart needed.
4. **Home Assistant:**
   - *Settings → Devices & services → Add integration → Local To-do*: one list with the entity ID `todo.groceries`,
     or one list per group (aisles, like a paper list): `todo.groceries_produce`, `todo.groceries_dairy`, ...
     The bot reads every list whose entity ID starts with `todo.groceries`.
   - Optional page: a dashboard (*Settings → Dashboards → Add*, sections view) with a built-in *To-do list* card per
     group, a button running `script.groceries_fill_cart` and a link to the shop cart; add it to the Home page as a
     shortcut.
   - Notifications: a notify group for everyone who keeps the list, in a package of your own (it names your
     phones, so it stays on the server), e.g. `packages/family_notify.yaml`:
     ```yaml
     notify:
       - platform: group
         name: family
         services:
           - service: mobile_app_<phone_1>
           - service: mobile_app_<phone_2>
     ```
     and in `secrets.yaml`:
     ```yaml
     groceries_notify: notify.family                          # cart reports, Friday reminder
     groceries_notify_admin: notify.mobile_app_<your_phone>   # "log the bot in": whoever opens its screen
     ```
   - *Settings → Devices & services → Helpers → Create helper → Date and/or time*, **time** only, entity ID
     `input_datetime.groceries_cart_time`: when the cart is filled on Saturday (e.g. 08:00). The Friday reminder
     shows the same time. Change it there any time.
   - Notification texts: copy [`groceries_texts.example.jinja`](../../stack/ha-templates/groceries_texts.example.jinja)
     to `homeassistant/config/custom_templates/groceries_texts.jinja` and change the wording or language there. Your
     copy stays on the server; package updates don't touch it. After editing: *Developer tools → YAML → Custom Jinja2
     templates* (reload).
   - Install the package and restart HA:
     ```bash
     scp stack/ha-packages/groceries.yaml homeserver:/tmp/
     ssh homeserver 'sudo install -m 644 /tmp/groceries.yaml /opt/smart-home/homeassistant/config/packages/
       cd /opt/smart-home && docker compose restart homeassistant'
     ```

After editing `bot.py`: copy it to `grocery-bot/` and `docker compose up -d --build grocery-bot` (the session survives
the restart).

## Use

- **Ticks:** keep your usual items in the lists. Unticked = to buy, ticked = at home. Ran out → untick; delivered →
  tick. The bot fills the cart with every unticked item and never changes the lists.
- **List items:** a name from `products.yaml` (keys = the item names in the HA lists, exactly; aliases optional),
  any case. The whole name is matched first, so numbers that belong to a product stay part of it (`Milk 2 l`); then
  a number at either end is the quantity: `rice 2`, `2 rice`, `rice x2`. The same product twice adds up. Without a
  number, `qty` from the table. Keep counts out of item names (`Cucumbers`, not `Cucumbers (4)`).
- **Reminder:** Friday 10:00, to everyone in `groceries_notify`: update the list (tap: opens it in the HA app).
- **Run:** on Saturday at the time in `input_datetime.groceries_cart_time` (local time), or any time: *Settings → Automations & scenes → Scripts → Groceries:
  fill the shop cart*. Tap the report notification to open the cart in the shop. The Saturday run skips when someone
  filled the cart by hand since Friday (the script or the button: `input_datetime.groceries_last_manual_fill`; maybe
  the order is already placed), and says so. If the shop's site or the bot
  fails, it tries once more 10 minutes later before reporting the error.
- **Report:** lines and total; *Replaced* (an approved replacement went in), *Not available* (out of stock, no
  replacement could be added), *No longer on the site* (every ID of the item returns 404: update `products.yaml`),
  *Add by hand* (not in `products.yaml`), *Check: … is now "…"* (the shop renamed a product; it was still added).
  The list isn't changed: tick items off yourselves when the delivery arrives (that also checks the cart was right).
- **Product IDs change** (new packs, delisted products). The bot keeps `data/state/catalog.json` (ID → the shop's
  name, brand, category, size, price, stock, last seen). Every Friday at 18:00 `bot.py check-table` refreshes it from
  the shop's search, 12 IDs per request (about ten requests for a hundred IDs); only IDs the search doesn't return get
  their product page opened (404 = gone). The search can still list a product whose page is gone, and adding such an
  ID puts *another* product into the cart; so it also opens the pages of up to 30 IDs a week that nothing verified in
  the last 6 weeks (an ID is verified when it lands in a cart or its page opens), never-verified first. Problems only
  (gone IDs, renamed products) go to `groceries_notify_admin`.
- **Dead IDs:** before adding, a cart run opens the pages of the IDs it's about to try that nothing verified lately
  (up to 15 per run): a 404 is skipped (the next replacement or the search fallback steps in) and reported as gone.
  As a last net, the cart is emptied before a run, so any line the bot didn't ask for is the shop's stand-in for a
  dead ID: the bot removes it and the report says which item it replaced (check that ID in the table). The shop's
  stand-in is unpredictable (it looks like the last product the session touched), so the page checks are the real
  defence.
  The catalog is what the search fallback compares candidates with. It's written atomically (a crash never leaves
  half a file), the previous version stays as `catalog.json.prev` and is used if the file is unreadable (the run log
  says so), and a search answer without a brand or price never wipes the known one.
- **The page** (if you made one) can show the last report: `sensor.grocery_cart_report` (attribute `message`).
- **Session sensor** `sensor.grocery_bot_session`: `ok`, `logged_out` (log in on the bot's screen), `challenge`
  (tick the human check there), `site_error` (the shop's site didn't answer), `error` (the browser is down or the
  shop's page changed). Its attributes: the error text, the page the bot saw (HTTP status, title) and
  `session_expires`.
- **Run log:** `data/state/runs.jsonl`, one line per run: command, state, duration, error, the page, the login
  cookie's expiry and whether the visit renewed it, cart size and total (no products, no cookie values). The last
  failed session check leaves a screenshot in `data/state/last_failure.png`. Grafana's *Grocery bot* row shows the
  session history and when the login expires.

Command line, inside the container (`docker exec grocery-bot python3 /app/bot.py ...`): `status`, `show`,
`fill "rice 2" buckwheat`, `set 123456:2 234567:1` (by product ID), `add ...` (without emptying), `clear`,
`check-table`, `suggest "Milk 2 l" ...` (what the search fallback would add; nothing is added).

## The shop's requests

From the shop's own pages (Dynamicweb). If the shop changes them, this table and `bot.py` change together.

| Action | Request |
|--------|---------|
| Add / set quantity | `POST /Default.aspx?ID=216&LayoutTemplate=Swift_MiniCart.cshtml&redirect=false`, form fields `cartcmd=setmulti`, `ProductLoopCounterN=N`, `ProductIDN`, `QuantityN` for N = 1, 2, ... Sets the quantity (doesn't add to it). |
| Remove a line | `GET /en/cart?CartCmd=DelOrderLine&key=<order line>` |
| Change quantity in the cart | `POST /en/cart`, `QuantityOrderLine<order line>=N` |
| Read the cart | `/en/cart`: `article[data-product-id]` per line, quantity in `input[name^=QuantityOrderLine]` |
| Logged in? | a `Sign out` link (`ExtranetLogoff`) on the page |

The cart also has a per-line *allow replacements* box: the shop substitutes an unavailable product itself.

## Use it responsibly

This automates your own account on a real shop's site, nothing more. Everything the bot does is what its pages do in
a browser; it doesn't break or work around anything, and a person passes the logins and human checks. Keep it that
way:

- one household, your own account, and only for your own groceries;
- keep the limits and the pace (`PAUSE`, `SEARCH_PER_RUN`, `SEARCH_PER_DAY`): a weekly cart is a few dozen requests;
- respect the shop's terms of use; if they ask you to stop, stop;
- checkout and payment stay with a person.

If the shop offers an official API one day, use that instead: it's the better way for everyone.

## Security

- DevTools (9222), VNC (5900), noVNC (6080) and the API (8099) listen on `127.0.0.1` only, nothing is opened in the
  firewall. Whoever reaches DevTools controls the logged-in browser: never publish these ports.
- The browser profile holds the shop session: it's excluded from backups (log in again instead) and stays out of git,
  like `products.yaml`.
- Chromium runs with `--no-sandbox` (its sandbox needs user namespaces, which Docker's default profile blocks) as an
  unprivileged user, and opens one shop only.
- Payment and checkout are always done by a person.

## Limitations

- The shop can change its pages or its bot check at any time; the bot then reports `error` or asks for a check.
- The bot's screen is reachable through an SSH tunnel only, i.e. from a computer. A phone-friendly way (and SMS codes
  through the Telegram bot) comes later.
- Delivery slots aren't booked.
