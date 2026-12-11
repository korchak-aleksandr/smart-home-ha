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
  bot.py check-table              open every product ID in products.yaml: gone (404) or renamed? (no cart changes)
  bot.py serve                    HTTP API for Home Assistant on 127.0.0.1:8099 (started by the container)

Output: one JSON object.

products.yaml (/data/products.yaml, your own list, not in git): what each shopping list name means in the shop.

  rice:                       # a name in the shopping list (any case)
    aliases: [basmati]        # other names for the same thing (other languages, short forms)
    id: [123456, 123457]      # the product, then approved replacements in order (if the first can't be added)
    qty: 1                    # quantity when the list item has no number

A list item is matched by its whole name first ("Milk 2 l" stays a name), then with a number split off, which
overrides qty: "rice 2", "2 rice", "rice x2".

Product IDs can change (a new pack, a delisted product). The bot keeps a catalog (/data/state/catalog.json: ID → the
shop's name, last seen) and reports, without blocking the cart: a product whose shop name changed, and for an item
that didn't land, whether its IDs still exist (out of stock) or are gone (404: update products.yaml).
"""
import fcntl
import json
import re
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import yaml
from playwright.sync_api import sync_playwright

SHOP = "https://www.alphamega.com.cy"
CART = SHOP + "/en/cart"
ADD = "/Default.aspx?ID=216&LayoutTemplate=Swift_MiniCart.cshtml&redirect=false"   # the shop's "Add" button
CDP = "http://127.0.0.1:9222"
STATE_FILE = "/data/state/status.json"
CATALOG = "/data/state/catalog.json"
PRODUCT_PAGE = SHOP + "/en/groceries?productId="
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


def probe(page, pid):
    """A product page: {"exists": True, "name": ...}, {"exists": False} on 404, None if the shop didn't answer."""
    r = page.goto(PRODUCT_PAGE + pid, wait_until="domcontentloaded", timeout=60000)
    time.sleep(PAUSE)
    if r is not None and r.status == 404:
        return {"exists": False}
    h1 = page.locator("h1")
    if r is not None and r.status == 200 and h1.count():
        return {"exists": True, "name": " ".join(h1.first.inner_text().split())}
    return None


def load_catalog():
    try:
        with open(CATALOG) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_catalog(catalog):
    try:
        with open(CATALOG, "w") as f:
            json.dump(catalog, f, ensure_ascii=False, indent=0)
    except OSError:
        pass


def remember(catalog, pid, name, key=None):
    """Store the shop's name for an ID; return {"id", "key", "was", "now"} if it differs from the remembered one."""
    name = " ".join((name or "").split())
    if not name:
        return None
    old = catalog.get(pid, {}).get("name")
    catalog[pid] = {"name": name, "seen": int(time.time())}
    if old and old.lower() != name.lower():
        return {"id": pid, "key": key, "was": old, "now": name}
    return None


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
        entry, qty = index.get(norm(text)), None      # the whole name first: "Milk 2 l" is a name
        if not entry:
            name, qty = split_qty(text)
            entry = index.get(name)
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
            if out["state"] == "ok":
                out["cart"] = page.evaluate(READ_CART)
                out["total"] = round(sum(float((l["price"] or "0").replace(",", ".")) for l in out["cart"]), 2)
                catalog, keys = load_catalog(), {i: w["key"] for w in wanted for i in w["ids"]}
                out["renamed"] = [c for l in out["cart"] if (c := remember(catalog, l["id"], l["name"], keys.get(l["id"])))]
                save_catalog(catalog)
            if wanted and out["state"] == "ok":
                out["items"] = []
                for i, w in enumerate(wanted):
                    pid = w["ids"][tries[i]]
                    item = {"key": w["key"], "names": w["names"], "qty": w["qty"],
                            "id": pid if pid in have else None, "replaced": pid in have and tries[i] > 0}
                    if pid not in have:
                        # Out of stock, or IDs gone? Open each tried product page (404 = gone).
                        found = [(t, probe(page, t)) for t in w["ids"][:tries[i] + 1]]
                        item["gone_ids"] = [t for t, r in found if r and not r["exists"]]
                        item["problem"] = "gone" if len(item["gone_ids"]) == len(found) else "out_of_stock"
                    out["items"].append(item)
        finally:
            page.close()      # only our tab; the browser and its session stay
            browser.close()   # disconnects; a browser we attached to keeps running
    return out


def check_table():
    """Every product ID in products.yaml: still there (and under which name), or gone. Doesn't touch the cart."""
    out = {"command": "check-table", "time": int(time.time()), "gone": [], "renamed": [], "checked": 0}
    with open(PRODUCTS) as f:
        data = yaml.safe_load(f) or {}
    with open(LOCK_FILE, "w") as lock, sync_playwright() as p:
        fcntl.flock(lock, fcntl.LOCK_EX)
        browser = p.chromium.connect_over_cdp(CDP)
        page = browser.contexts[0].new_page()
        try:
            out["state"] = open_cart(page)
            catalog = load_catalog()
            for key, prod in (data.items() if out["state"] == "ok" else []):
                ids = prod.get("id")
                for pid in [str(i) for i in (ids if isinstance(ids, list) else [ids])]:
                    r = probe(page, pid)
                    out["checked"] += 1
                    if r is None:
                        continue                      # no answer: neither gone nor fine, try next week
                    if not r["exists"]:
                        out["gone"].append({"key": key, "id": pid})
                    elif c := remember(catalog, pid, r["name"], key):
                        out["renamed"].append(c)
            save_catalog(catalog)
        finally:
            page.close()
            browser.close()
    return out


def safe_run(cmd, wanted=(), extra=None):
    try:
        out = check_table() if cmd == "check-table" else run(cmd, wanted)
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
    """GET /state: last known state (no shop request). POST /check: check now. POST /fill {"items": [...]}.
    POST /check-table: every product ID in products.yaml (a few minutes)."""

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
        if self.path == "/check-table":
            return self.reply(200, safe_run("check-table"))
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
    cmds = ("status", "show", "add", "set", "clear", "fill", "check-table", "serve")
    if not argv or argv[0] not in cmds:
        raise SystemExit(__doc__)
    cmd, args = argv[0], argv[1:]
    if cmd == "serve":
        # Threads: /state answers while a long run is going; shop runs still go one at a time (lock file).
        ThreadingHTTPServer(LISTEN, Api).serve_forever()
    if cmd == "fill":
        out = fill(args)
    else:
        out = safe_run(cmd, parse_items(args) if cmd in ("add", "set") else ())
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0 if out["state"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
