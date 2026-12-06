#!/usr/bin/env python3
"""Fill the online shop cart (Alphamega, Cyprus; a Dynamicweb shop) from a list of product IDs.

Runs inside the grocery-bot container and attaches to its already open, logged-in Chromium over the DevTools port.
Everything happens inside a shop tab with the browser's own cookies: the same requests the shop's pages send.
It never logs in or passes the human check by itself: when the shop asks for either, it reports the state and a
person does it on the bot's screen (noVNC). Guide: docs/devices/groceries.md

  bot.py status                   state of the session: ok | challenge | logged_out | error
  bot.py show                     cart lines
  bot.py add 123456:2 234567:1    add products (product ID:quantity) to the cart as it is
  bot.py set 123456:2 234567:1    empty the cart, then add exactly these
  bot.py clear                    empty the cart
  bot.py fill "Rice" "pasta 2"    empty the cart, then add the shopping list items mapped by products.yaml
  bot.py serve                    HTTP API for Home Assistant on 127.0.0.1:8099 (started by the container)

Output: one JSON object.

products.yaml (/data/products.yaml, your own list, not in git): what each shopping list name means in the shop.

  rice:                       # a name in the shopping list (any case)
    aliases: [basmati]        # other names for the same thing (other languages, short forms)
    id: [123456, 123457]      # the product, then approved replacements in order (if the first can't be added)
    qty: 1                    # quantity when the list item has no number

A number in the list item overrides qty: "rice 2", "2 rice", "rice x2".
"""
import fcntl
import json
import re
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import yaml
from playwright.sync_api import sync_playwright

SHOP = "https://www.alphamega.com.cy"
CART = SHOP + "/en/cart"
ADD = "/Default.aspx?ID=216&LayoutTemplate=Swift_MiniCart.cshtml&redirect=false"   # the shop's "Add" button
CDP = "http://127.0.0.1:9222"
STATE_FILE = "/data/state/status.json"
LOCK_FILE = "/data/state/lock"
PRODUCTS = "/data/products.yaml"
LISTEN = ("127.0.0.1", 8099)
PAUSE = 1.5            # seconds between requests: a person's pace, the shop asks crawlers to go slow

# Cart lines as the cart page renders them.
READ_CART = """() => [...document.querySelectorAll('article[data-product-id]')].map(a => {
  const q = a.querySelector('input[name^="QuantityOrderLine"]');
  const n = a.querySelector('h3 a');
  return {id: a.dataset.productId, name: n ? n.title : '', qty: q ? Number(q.value) : null,
          line: q ? q.name.replace('QuantityOrderLine', '') : null, max: q ? Number(q.max) : null,
          price: a.dataset.orderlineTotalPrice};
})"""

# One request for any number of products, like the shop's own multi-add form.
ADD_ITEMS = """async ([url, items]) => {
  const fd = new FormData();
  fd.append('redirect', 'false'); fd.append('cartcmd', 'setmulti'); fd.append('CartType', 'minicart');
  items.forEach((it, i) => {
    const n = i + 1;
    fd.append('ProductLoopCounter' + n, String(n));
    fd.append('ProductID' + n, it.id);
    fd.append('Quantity' + n, String(it.qty));
  });
  const r = await fetch(url, {method: 'POST', body: fd, credentials: 'same-origin'});
  return r.status;
}"""

DELETE_LINE = """async (key) => (await fetch('/en/cart?CartCmd=DelOrderLine&key=' + encodeURIComponent(key),
                                          {credentials: 'same-origin'})).status"""


def session_state(page):
    """ok | challenge | logged_out, after giving a passive human check a few seconds to clear by itself."""
    for _ in range(15):
        if "just a moment" not in page.title().lower():
            break
        time.sleep(1)
    if "just a moment" in page.title().lower() or page.locator("iframe[src*='challenges.cloudflare.com']").count():
        return "challenge"
    if page.locator("a[href*='ExtranetLogoff']").count():
        return "ok"
    return "logged_out"


def open_cart(page):
    page.goto(CART, wait_until="domcontentloaded", timeout=60000)
    try:
        page.wait_for_load_state("load", timeout=30000)
    except Exception:
        pass                  # trackers can keep "load" pending; the cart is in the HTML already
    return session_state(page)


def norm(s):
    # case- and space-insensitive; Russian ё matches е
    return " ".join(str(s).lower().replace("ё", "е").split())


# "rice 2", "rice x2", "2 rice", "2x rice"
QTY_AFTER = re.compile(r"^(.+?)\s+[x×*]?\s*(\d+)$")
QTY_BEFORE = re.compile(r"^(\d+)\s*[x×*]?\s+(.+)$")


def split_qty(text):
    t = norm(text)
    m = QTY_AFTER.match(t)
    if m:
        return m.group(1), int(m.group(2))
    m = QTY_BEFORE.match(t)
    if m:
        return m.group(2), int(m.group(1))
    return t, None


def load_products():
    with open(PRODUCTS) as f:
        data = yaml.safe_load(f) or {}
    index = {}
    for key, p in data.items():
        ids = p.get("id")
        entry = {"key": key, "ids": [str(i) for i in (ids if isinstance(ids, list) else [ids])],
                 "qty": int(p.get("qty", 1))}
        for name in [key, *(p.get("aliases") or [])]:
            index[norm(name)] = entry
    return index


def map_list(texts):
    """Shopping list items → wanted products (merged by product) and the names products.yaml doesn't know."""
    index, wanted, unknown = load_products(), {}, []
    for text in texts:
        name, qty = split_qty(text)
        entry = index.get(name) or index.get(norm(text))
        if not entry:
            unknown.append(text)
            continue
        w = wanted.setdefault(entry["key"], {"key": entry["key"], "ids": entry["ids"], "qty": 0, "names": []})
        w["qty"] += qty or entry["qty"]
        w["names"].append(text)
    return list(wanted.values()), unknown


def parse_items(args):
    items = []
    for a in args:
        pid, _, qty = a.partition(":")
        if not pid.isdigit():
            raise SystemExit(f"bad product ID: {a}")
        items.append({"key": pid, "ids": [pid], "qty": int(qty or 1), "names": [a]})
    return items


def run(cmd, wanted=()):
    out = {"command": cmd, "time": int(time.time())}
    with open(LOCK_FILE, "w") as lock, sync_playwright() as p:
        fcntl.flock(lock, fcntl.LOCK_EX)          # one run at a time (HA request, status timer, manual)
        browser = p.chromium.connect_over_cdp(CDP)
        page = browser.contexts[0].new_page()
        try:
            out["state"] = open_cart(page)
            if out["state"] == "ok" and cmd in ("clear", "set", "fill"):
                for line in page.evaluate(READ_CART):
                    page.evaluate(DELETE_LINE, line["line"])
                    time.sleep(PAUSE)
                out["state"] = open_cart(page)
            tries, todo, have = [0] * len(wanted), list(range(len(wanted))), set()
            # Add everything in one request; whatever didn't land (out of stock), retry with the next approved
            # replacement, until each item is in the cart or out of replacements.
            while todo and out["state"] == "ok":
                batch = [{"id": wanted[i]["ids"][tries[i]], "qty": wanted[i]["qty"]} for i in todo]
                page.evaluate(ADD_ITEMS, [ADD, batch])
                time.sleep(PAUSE)
                out["state"] = open_cart(page)
                if out["state"] != "ok":
                    break
                have = {l["id"] for l in page.evaluate(READ_CART)}
                retry = []
                for i in todo:
                    if wanted[i]["ids"][tries[i]] not in have and tries[i] + 1 < len(wanted[i]["ids"]):
                        tries[i] += 1
                        retry.append(i)
                todo = retry
            if wanted and out["state"] == "ok":
                out["items"] = []
                for i, w in enumerate(wanted):
                    pid = w["ids"][tries[i]]
                    out["items"].append({"key": w["key"], "names": w["names"], "qty": w["qty"],
                                         "id": pid if pid in have else None, "replaced": pid in have and tries[i] > 0})
            if out["state"] == "ok":
                out["cart"] = page.evaluate(READ_CART)
                out["total"] = round(sum(float((l["price"] or "0").replace(",", ".")) for l in out["cart"]), 2)
        finally:
            page.close()      # only our tab; the browser and its session stay
            browser.close()   # disconnects; a browser we attached to keeps running
    return out


def safe_run(cmd, wanted=(), extra=None):
    try:
        out = run(cmd, wanted)
    except Exception as e:  # the browser is down, the page changed, ...
        out = {"command": cmd, "time": int(time.time()), "state": "error", "error": f"{type(e).__name__}: {e}"[:300]}
    out.update(extra or {})
    try:
        with open(STATE_FILE, "w") as f:
            json.dump({k: out[k] for k in ("time", "state", "command") if k in out}, f)
    except OSError:
        pass
    return out


def fill(texts):
    try:
        wanted, unknown = map_list(texts)
    except (OSError, yaml.YAMLError, AttributeError, TypeError, ValueError) as e:
        return {"command": "fill", "time": int(time.time()), "state": "error", "error": f"products.yaml: {e}"[:300]}
    return safe_run("fill", wanted, {"unknown": unknown})


class Api(BaseHTTPRequestHandler):
    """GET /state: last known state (no shop request). POST /check: check now. POST /fill {"items": [...]}."""

    def reply(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path != "/state":
            return self.reply(404, {"error": "not found"})
        try:
            with open(STATE_FILE) as f:
                return self.reply(200, json.load(f))
        except (OSError, ValueError):
            return self.reply(200, {"state": "unknown"})

    def do_POST(self):
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        except ValueError:
            return self.reply(400, {"error": "bad JSON"})
        if self.path == "/check":
            return self.reply(200, safe_run("status"))
        if self.path == "/fill":
            items = body.get("items")
            if not isinstance(items, list) or not all(isinstance(i, str) for i in items):
                return self.reply(400, {"error": "items: a list of strings"})
            return self.reply(200, fill(items))
        return self.reply(404, {"error": "not found"})

    def log_message(self, fmt, *args):
        sys.stderr.write("api: " + (fmt % args) + "\n")


def main():
    argv = sys.argv[1:]
    cmds = ("status", "show", "add", "set", "clear", "fill", "serve")
    if not argv or argv[0] not in cmds:
        raise SystemExit(__doc__)
    cmd, args = argv[0], argv[1:]
    if cmd == "serve":
        HTTPServer(LISTEN, Api).serve_forever()   # one request at a time: shop runs never overlap
    if cmd == "fill":
        out = fill(args)
    else:
        out = safe_run(cmd, parse_items(args) if cmd in ("add", "set") else ())
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0 if out["state"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
