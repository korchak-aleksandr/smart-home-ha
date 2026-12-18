#!/usr/bin/env python3
"""Fill the online shop cart (Alphamega, Cyprus; a Dynamicweb shop) from a list of product IDs.

Runs inside the grocery-bot container and attaches to its already open, logged-in Chromium over the DevTools port.
Everything happens inside a shop tab with the browser's own cookies: the same requests the shop's pages send.
It never logs in or passes the human check by itself: when the shop asks for either, it reports the state and a
person does it on the bot's screen (noVNC). Guide: docs/devices/groceries.md

  bot.py status                   state of the session: ok | challenge | logged_out | site_error | error
  bot.py show                     cart lines
  bot.py add 123456:2 234567:1    add products (product ID:quantity) to the cart as it is
  bot.py set 123456:2 234567:1    empty the cart, then add exactly these
  bot.py clear                    empty the cart
  bot.py fill "Rice" "pasta 2"    empty the cart, then add the shopping list items mapped by products.yaml
  bot.py check-table              every product ID in products.yaml: refresh the catalog, gone (404)? (no cart changes)
  bot.py suggest "Milk 2 l" ...   what the search fallback would add for these table items (no cart changes)
  bot.py serve                    HTTP API for Home Assistant on 127.0.0.1:8099 (started by the container)

Output: one JSON object.

products.yaml (/data/products.yaml, your own list, not in git): what each shopping list name means in the shop.

  rice:                       # a name in the shopping list (any case)
    aliases: [basmati]        # other names for the same thing (other languages, short forms)
    id: [123456, 123457]      # the product, then approved replacements in order (if the first can't be added)
    qty: 1                    # quantity when the list item has no number

A list item is matched by its whole name first ("Milk 2 l" stays a name), then with a number split off, which
overrides qty: "rice 2", "2 rice", "rice x2".

Product IDs can change (a new pack, a delisted product). The bot keeps a catalog (/data/state/catalog.json: ID →
the shop's name, brand, category, size, price, last seen; filled from the cart and from the weekly check-table, which
asks the shop's own search for 12 IDs at a time) and reports, without blocking the cart: a product whose shop name
changed, and for an item that didn't land, whether its IDs still exist (out of stock) or are gone (404).
The shop's search can still list a product whose page is gone, and adding such an ID puts another product into the
cart (an unpredictable one). So an ID is "verified" when it lands in a cart or its page opens: a cart run opens the
pages of unverified IDs before adding them (404 = skipped, reported as gone), check-table a few more per week; and
after set/fill (the cart was emptied first) any line the bot didn't ask for is removed and reported.

Stock: before adding, the bot asks the shop's search for the stock of every needed ID in your warehouse (STOCK_STORE)
and skips IDs that are out of stock there: the shop accepts out-of-stock products into the cart and only checkout
refuses them.

Session and run log: a state other than ok is checked once more a minute later (a passing site hiccup isn't a
logout); the page's HTTP status and title, and a screenshot of the last failure, show what the bot saw. Every run
appends one line to /data/state/runs.jsonl: command, state, duration, error, the page, and when the shop's login
cookie expires (the time only, never its value), so the log shows whether visits renew the session.

Search fallback: when neither the product nor its approved replacements land, the bot searches the shop for the
remembered English name and adds the best in-stock match by itself (same category, at most twice the price; brand,
size and shared words rank it). "Confident" = same brand and size. Searches are capped per run and per day.
"""
import datetime
import fcntl
import json
import os
import re
import sys
import time
from urllib.parse import quote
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
SEARCH_PAGE = SHOP + "/usearch?q="       # the shop's search page; it loads its results as JSON from its search service
SEARCH_QUOTA = "/data/state/search_quota.json"
SEARCH_PER_RUN = 25                      # searches per run (cart fill or table check) ...
SEARCH_PER_DAY = 100                     # ... and per day: a bug must not hammer the shop
SEARCH_BATCH = 12                        # product IDs per search (the shop returns 12 results a page)
# The search can list a product whose page is gone (404), and adding such an ID puts ANOTHER product into the cart.
# So an ID counts as verified only when it landed in a cart or its page opened; check-table opens the pages of
# unverified IDs (never verified first, then the oldest), a few per week.
VERIFY_MAX_AGE = 42 * 86400              # a verification older than this needs a new one
PAGE_CHECKS = 30                         # product pages check-table opens per run for that
PAGE_CHECKS_FILL = 15                    # ... and a cart run, for the IDs it's about to add (a dead one = a stand-in)
MAX_PRICE_RATIO = 2.0                    # a search replacement may cost at most twice the remembered price
# The shop's search reports stock per warehouse (stockStatus_<N>). Set STOCK_STORE to the one that serves your
# deliveries (find it: an item checkout says is out of stock is "Out of stock" only there). Empty: any warehouse.
STOCK_STORE = os.environ.get("STOCK_STORE", "").strip()
LOCK_FILE = "/data/state/lock"
RUN_LOG = "/data/state/runs.jsonl"        # one JSON line per run (no personal data: no cart contents, no cookies)
RUN_LOG_KEEP = 2000                      # lines kept (a few a day: years of history)
FAILURE_SHOT = "/data/state/last_failure.png"   # what the cart page looked like on the last failed session check
RETRY_PAUSE = 60                         # seconds before a failed session check is repeated once
SESSION_COOKIE = "DW_Extranet"           # the shop's login cookie: only its expiry time is read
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


# What the session checks of the current run saw (one run at a time: the lock file); safe_run logs it.
RUN_INFO = {}


def page_title(page):
    try:
        return " ".join(page.title().split())[:120]
    except Exception:
        return None


def open_cart(page):
    """ok | logged_out | challenge | site_error (no answer or a server error). Anything but ok is checked once more
    after RETRY_PAUSE: a site hiccup must not look like a logout."""
    for attempt in (1, 2):
        status, error = None, None
        try:
            r = page.goto(CART, wait_until="domcontentloaded", timeout=60000)
            status = r.status if r else None
            try:
                page.wait_for_load_state("load", timeout=30000)
            except Exception:
                pass          # trackers can keep "load" pending; the cart is in the HTML already
            state = "site_error" if status is None or status >= 500 else session_state(page)
        except Exception as e:
            state, error = "site_error", f"{type(e).__name__}: {e}"[:200]
        RUN_INFO["page"] = {"http": status, "title": page_title(page), "attempts": attempt,
                            **({"error": error} if error else {})}
        try:
            exp = next((c["expires"] for c in page.context.cookies(SHOP) if c["name"] == SESSION_COOKIE), None)
            RUN_INFO["session_expires"] = int(exp) if exp and exp > 0 else None
        except Exception:
            pass
        if state == "ok":
            return state
        if attempt == 1:
            time.sleep(RETRY_PAUSE)
    try:
        page.screenshot(path=FAILURE_SHOT)
    except Exception:
        pass
    return state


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
    """The catalog, or its previous copy if the file is unreadable (the run log says so)."""
    for path in (CATALOG, CATALOG + ".prev"):
        try:
            with open(path) as f:
                data = json.load(f)
            if path != CATALOG:
                RUN_INFO["catalog"] = "restored from catalog.json.prev"
            return data
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            note = f"{os.path.basename(path)} unreadable"
            RUN_INFO["catalog"] = f'{RUN_INFO["catalog"]}; {note}' if RUN_INFO.get("catalog") else note
    return {}


def save_catalog(catalog):
    """Atomic: written to a temporary file, then swapped in, so a crash never leaves half a catalog. The last good
    version stays as catalog.json.prev; an unreadable one is kept as catalog.json.broken for a look."""
    tmp = CATALOG + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(catalog, f, ensure_ascii=False, indent=0)
            f.flush()
            os.fsync(f.fileno())
        if os.path.exists(CATALOG):
            try:
                with open(CATALOG) as f:
                    json.load(f)
                os.replace(CATALOG, CATALOG + ".prev")
            except ValueError:
                os.replace(CATALOG, CATALOG + ".broken")
        os.replace(tmp, CATALOG)
    except OSError:
        pass


def remember(catalog, pid, name, key=None, verified=False):
    """Store the shop's name for an ID (verified: it landed in the cart or its page opened); return {"id", "key",
    "was", "now"} if the name differs from the remembered one."""
    name = " ".join((name or "").split())
    if not name:
        return None
    old = catalog.get(pid, {}).get("name")
    catalog.setdefault(pid, {}).update(name=name, seen=int(time.time()))      # keeps brand, category, price, ...
    if verified:
        catalog[pid]["verified"] = int(time.time())
    if old and old.lower() != name.lower():
        return {"id": pid, "key": key, "was": old, "now": name}
    return None


class SearchUnavailable(Exception):
    """reason: quota (our limits) or error (the shop's search didn't answer)."""


SIZE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(kg|gr|g|ml|lt|l|pcs|pc)\b", re.I)
UNIT = {"kg": ("g", 1000), "gr": ("g", 1), "g": ("g", 1), "ml": ("ml", 1), "lt": ("ml", 1000), "l": ("ml", 1000),
        "pcs": ("pcs", 1), "pc": ("pcs", 1)}


def size_of(title):
    """'Fresh Milk 3% Fat 2 L' → '2000ml', 'Haloumi 225 g' → '225g' (the last size in the name), or None."""
    m = SIZE.findall(title or "")
    if not m:
        return None
    value, unit = m[-1]
    base, factor = UNIT[unit.lower()]
    return f"{float(value.replace(',', '.')) * factor:g}{base}"


def words(text, drop=()):
    """Lower-case words of a product name without the size and without words in drop (e.g. the brand)."""
    text = SIZE.sub(" ", (text or "").lower())
    return {w for w in re.findall(r"[a-z\u0370-\u03ff]{2,}", text) if w not in drop}


PERCENT = re.compile(r"(\d+(?:[.,]\d+)?)\s*%")


def percents(text):
    """{'3%'} for 'Fresh Milk 3% Fat 2 L': fat and similar shares; a preference when ranking, not a requirement."""
    return {f"{float(v.replace(',', '.')):g}%" for v in PERCENT.findall(text or "")}


def short_query(name, brand):
    """The name without brand, sizes and percents, word order kept: 'Cottage Cheese with Raspberry Fat'."""
    drop = words(brand or "")
    text = PERCENT.sub(" ", SIZE.sub(" ", name or ""))
    return " ".join(w for w in re.findall(r"[^\W\d_]{2,}", text) if w.lower() not in drop)


def product_info(x):
    """One product from the shop's search JSON → the fields the catalog keeps."""
    def first(v):                             # the search returns some fields as lists
        return (v[0] if v else None) if isinstance(v, list) else v
    title = " ".join(str(first(x.get("title")) or "").split())
    paths = x.get("categoryPath") or []
    paths = [str(c) for c in (paths if isinstance(paths, list) else [paths])]
    leaves = {c.split(">")[-1].strip() for c in paths if c.strip()}
    deepest = max(paths, key=lambda c: c.count(">"), default="")      # a product can sit in several categories
    stock = {k: str(first(v)).lower() == "in stock" for k, v in x.items() if k.startswith("stockStatus")}
    mine = stock.get(f"stockStatus_{STOCK_STORE}") if STOCK_STORE else None
    try:
        price = float(first(x.get("price"))) or None
    except (TypeError, ValueError):
        price = None
    return {"id": str(first(x.get("sku"))), "name": title, "brand": str(first(x.get("brand")) or "").strip() or None,
            "category": deepest.split(">")[-1].strip() or None, "categories": sorted(leaves),
            "size": size_of(title), "price": price,
            "heavy": first(x.get("isHeavy")), "in_stock": mine if mine is not None else any(stock.values())}


class Searcher:
    """The shop's search, through its own search page, within SEARCH_PER_RUN and SEARCH_PER_DAY."""

    def __init__(self, page):
        self.page, self.used, self.unavailable = page, 0, None

    def __call__(self, query):
        if self.unavailable:
            raise SearchUnavailable(self.unavailable)
        today = datetime.date.today().isoformat()
        try:
            with open(SEARCH_QUOTA) as f:
                quota = json.load(f)
        except (OSError, ValueError):
            quota = {}
        if quota.get("day") != today:
            quota = {"day": today, "count": 0}
        if self.used >= SEARCH_PER_RUN or quota["count"] >= SEARCH_PER_DAY:
            self.unavailable = "quota"
            raise SearchUnavailable("quota")
        quota["count"] += 1                         # counted before the request: a crash still counts
        self.used += 1
        try:
            with open(SEARCH_QUOTA, "w") as f:
                json.dump(quota, f)
        except OSError:
            pass
        try:
            with self.page.expect_response(lambda r: "search.unbxd.io" in r.url and "/search?" in r.url,
                                           timeout=30000) as info:
                self.page.goto(SEARCH_PAGE + quote(query) + "&rows=12&start=0", wait_until="domcontentloaded",
                               timeout=60000)
            data = info.value.json()
        except Exception as e:
            self.unavailable = "error"
            raise SearchUnavailable("error") from e
        finally:
            time.sleep(PAUSE)
        return [product_info(x) for x in (data.get("response") or {}).get("products") or []]


def enrich(catalog, info, key=None):
    """Remember everything the search said about a product; returns a rename (see remember) or None."""
    change = remember(catalog, info["id"], info["name"], key)
    # Only what the search did say: a missing brand or price must not wipe the one we know.
    catalog[info["id"]].update({k: info[k] for k in ("brand", "category", "size", "price", "heavy", "in_stock")
                                if info[k] is not None})
    return change


# Words that say little about what a product is: a replacement must share the other ("key") words.
GENERIC = {"fresh", "fat", "cheese", "organic", "traditional", "classic", "original", "natural", "light", "free",
           "with", "and", "the", "of", "in", "pack", "family", "pcs", "cyprus", "authentic", "premium", "new", "pdo",
           # how it's made or packed, not what it is: salted pistachios ≠ salted cashews
           "roasted", "salted", "unsalted", "raw", "baked", "sliced", "slices", "chopped", "smoked", "dried", "frozen",
           "plain", "whole", "mini", "large", "small", "medium", "extra", "prepacked", "flavour", "flavoured", "less"}


def rank(ref, candidates, exclude):
    """Search results that can stand in for ref (a catalog entry), best first, with a confident flag."""
    brand = (ref.get("brand") or "").lower()
    ref_words = words(ref.get("name"), words(brand))
    key = ref_words - GENERIC or ref_words          # e.g. {ricotta}, {chicken, breast, fillet}, {porridge, oats}
    need = (len(key) + 1) // 2                      # at least half of them: ricotta ≠ mascarpone, breast ≠ drumsticks
    ranked = []
    for c in candidates:
        if c["id"] in exclude or not c["in_stock"]:
            continue
        if ref.get("category") and c.get("categories") and \
                ref["category"].lower() not in {x.lower() for x in c["categories"]}:
            continue
        if ref.get("price") and c.get("price") and c["price"] > MAX_PRICE_RATIO * ref["price"]:
            continue
        c_words = words(c["name"], words(brand) | words(c.get("brand") or ""))
        if len(key & c_words) < need:
            continue
        shared = len(ref_words & c_words) / max(1, len(ref_words | c_words))
        same_brand = bool(brand) and (c.get("brand") or "").lower() == brand
        same_size = bool(ref.get("size")) and c.get("size") == ref.get("size")
        ref_pct = percents(ref.get("name"))
        same_pct = bool(ref_pct) and percents(c["name"]) == ref_pct
        score = 3 * same_brand + 3 * same_size + 2 * same_pct + 4 * shared
        closeness = -abs((c.get("price") or 0) - (ref.get("price") or 0))
        confident = same_brand and same_size and (same_pct or not ref_pct) and key <= c_words
        ranked.append((score, closeness, {**c, "confident": confident}))
    return [c for _, _, c in sorted(ranked, key=lambda t: (t[0], t[1]), reverse=True)]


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


def find_replacements(searcher, ref, exclude):
    """Search for ref's name, then without brand and sizes, then its category; stop at the first query with matches.
    Returns (ranked candidates, queries tried). Raises SearchUnavailable."""
    queries, tried = [ref["name"], short_query(ref["name"], ref.get("brand")), ref.get("category")], []
    for q in dict.fromkeys(q for q in queries if q):
        tried.append(q)
        ranked = rank(ref, searcher(q), exclude)
        if ranked:
            return ranked, tried
    return [], tried


def search_replace(page, searcher, catalog, w, item, asked, avoid=()):
    """Nothing from the table landed: search the shop for the remembered name and add the best match (up to 3 tries).
    Sets item["search"] = {id, name, from, confident} or item["search_failed"] = quota | error | no_name | no_match."""
    ref = next((dict(catalog[i], id=i) for i in w["ids"] if catalog.get(i, {}).get("name")), None)
    if not ref:
        item["search_failed"] = "no_name"
        return
    try:
        ranked, _ = find_replacements(searcher, ref, set(w["ids"]) | set(avoid))   # avoid: the shop's stand-ins
    except SearchUnavailable as e:
        item["search_failed"] = str(e)
        return
    for c in ranked[:3]:
        asked.add(c["id"])
        page.evaluate(ADD_ITEMS, [ADD, [{"id": c["id"], "qty": w["qty"]}]])
        time.sleep(PAUSE)
        if open_cart(page) == "ok" and c["id"] in {l["id"] for l in page.evaluate(READ_CART)}:
            enrich(catalog, c)
            item.update(id=c["id"], search={"id": c["id"], "name": c["name"], "from": ref["name"],
                                            "confident": c["confident"]})
            return
    item["search_failed"] = "no_match"


def cart_total(lines):
    return round(sum(float((l["price"] or "0").replace(",", ".")) for l in lines), 2)


def remove_foreign(page, asked, swaps, catalog):
    """The cart was emptied before the run, so a line the bot didn't ask for is the shop's substitution for a dead
    ID: remove it. Returns [{id, name, instead: {id, key} or None}]; the replaced ID loses its verification."""
    out = []
    for l in page.evaluate(READ_CART):
        if l["id"] not in asked:
            page.evaluate(DELETE_LINE, l["line"])
            time.sleep(PAUSE)
            out.append({"id": l["id"], "name": l["name"], "instead": swaps.get(l["id"])})
    for f in out:
        if f["instead"] and f["instead"]["id"] in catalog:
            catalog[f["instead"]["id"]]["verified"] = 0          # check-table opens its page first
    return out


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
            searcher, stock, catalog = Searcher(page), {}, load_catalog()
            keys = {i: w["key"] for w in wanted for i in w["ids"]}
            out["renamed"] = []
            if wanted and out["state"] == "ok":
                # Stock in our warehouse first: the shop also puts out-of-stock products into the cart (checkout
                # refuses them later), so "landed in the cart" doesn't mean "available". 12 IDs per search.
                ids = list(dict.fromkeys(keys))
                try:
                    for n in range(0, len(ids), SEARCH_BATCH):
                        stock.update({x["id"]: x for x in searcher(",".join(ids[n:n + SEARCH_BATCH]))})
                    out["stock_check"] = "ok"
                except SearchUnavailable as e:
                    out["stock_check"] = str(e)           # IDs without an answer are tried as before
                out["renamed"] = [c for x in stock.values() if (c := enrich(catalog, x, keys.get(x["id"])))]
            # Per item: its IDs in table order, without those known to be out of stock in our warehouse.
            cand = [[i for i in w["ids"] if stock.get(i, {}).get("in_stock", True)] for w in wanted]
            # An ID whose page is gone makes the shop put another product in the cart: before adding, open the
            # pages of unverified IDs about to be tried (each item's first candidate; the next if that one is dead).
            dead, opened, now = set(), 0, int(time.time())
            for c in cand:
                while c and opened < PAGE_CHECKS_FILL and \
                        catalog.get(c[0], {}).get("verified", 0) < now - VERIFY_MAX_AGE and out["state"] == "ok":
                    r, opened = probe(page, c[0]), opened + 1
                    if r and not r["exists"]:
                        dead.add(c.pop(0))
                        continue
                    if r:
                        remember(catalog, c[0], r["name"], keys.get(c[0]), verified=True)
                    break
            out["pages_opened"] = opened
            tries, have = [0] * len(wanted), set()
            asked, swaps = set(), {}            # every ID sent to the cart; foreign line → the ID it replaced
            todo = [i for i in range(len(wanted)) if cand[i]]
            # Add everything in one request; whatever didn't land, retry with the next candidate.
            while todo and out["state"] == "ok":
                batch = [{"id": cand[i][tries[i]], "qty": wanted[i]["qty"]} for i in todo]
                asked.update(b["id"] for b in batch)
                page.evaluate(ADD_ITEMS, [ADD, batch])
                time.sleep(PAUSE)
                out["state"] = open_cart(page)
                if out["state"] != "ok":
                    break
                before, have = have, {l["id"] for l in page.evaluate(READ_CART)}
                foreign = have - asked - before
                missed = [i for i in todo if cand[i][tries[i]] not in have]
                for f in foreign:              # one ID missing and one stranger: that's the substitution
                    swaps[f] = ({"id": cand[missed[0]][tries[missed[0]]], "key": wanted[missed[0]]["key"]}
                                if len(missed) == 1 and len(foreign) == 1 else None)
                retry = []
                for i in todo:
                    if cand[i][tries[i]] not in have and tries[i] + 1 < len(cand[i]):
                        tries[i] += 1
                        retry.append(i)
                todo = retry
            # The cart was emptied first (set, fill): any line not asked for is the shop's stand-in for a dead ID.
            # Removed before the cart is read and before the search fallback (which must not take it for its find).
            guard = cmd in ("set", "fill")
            out["foreign"] = remove_foreign(page, asked, swaps, catalog) if guard and out["state"] == "ok" else []
            if out["state"] == "ok":
                out["cart"] = page.evaluate(READ_CART)
                out["total"] = cart_total(out["cart"])
                out["renamed"] += [c for l in out["cart"]
                                   if (c := remember(catalog, l["id"], l["name"], keys.get(l["id"]), verified=True))]
                save_catalog(catalog)
            if wanted and out["state"] == "ok":
                out["items"] = []
                for i, w in enumerate(wanted):
                    pid = cand[i][tries[i]] if cand[i] else None
                    landed = pid is not None and pid in have
                    item = {"key": w["key"], "names": w["names"], "qty": w["qty"],
                            "id": pid if landed else None, "replaced": landed and pid != w["ids"][0]}
                    if not landed:
                        # Known to the search = exists (out of stock). The rest: open the product page (404 = gone).
                        found = [(t, probe(page, t)) for t in w["ids"] if t not in stock and t not in dead]
                        item["gone_ids"] = [t for t in w["ids"] if t in dead] + \
                                           [t for t, r in found if r and not r["exists"]]
                        all_gone = len(item["gone_ids"]) == len(w["ids"])
                        item["problem"] = "gone" if all_gone else "out_of_stock"
                        search_replace(page, searcher, catalog, w, item, asked, swaps)
                    out["items"].append(item)
                if guard and out["state"] == "ok":          # stand-ins for IDs the search fallback tried
                    out["foreign"] += remove_foreign(page, asked, swaps, catalog)
                if any(i.get("search") for i in out["items"]) or out["foreign"]:
                    out["state"] = open_cart(page)
                    out["cart"] = page.evaluate(READ_CART)
                    out["total"] = cart_total(out["cart"])
                save_catalog(catalog)
                out["search"] = {"used": searcher.used, "unavailable": searcher.unavailable}
        finally:
            page.close()      # only our tab; the browser and its session stay
            browser.close()   # disconnects; a browser we attached to keeps running
    return out


def check_table():
    """Every product ID in products.yaml: the shop's search (12 IDs per request) refreshes the catalog (name, brand,
    category, size, price, stock). Product pages get opened (404 = gone) for IDs the search doesn't return, and for
    up to PAGE_CHECKS IDs it does return but that nothing verified lately (not in a cart, page not opened within
    VERIFY_MAX_AGE): never verified first, then the oldest. Doesn't touch the cart."""
    out = {"command": "check-table", "time": int(time.time()), "gone": [], "renamed": [], "checked": 0}
    with open(PRODUCTS) as f:
        data = yaml.safe_load(f) or {}
    pairs = [(key, str(i)) for key, prod in data.items()
             for i in (prod.get("id") if isinstance(prod.get("id"), list) else [prod.get("id")])]
    with open(LOCK_FILE, "w") as lock, sync_playwright() as p:
        fcntl.flock(lock, fcntl.LOCK_EX)
        browser = p.chromium.connect_over_cdp(CDP)
        page = browser.contexts[0].new_page()
        try:
            out["state"] = open_cart(page)
            catalog, searcher, found = load_catalog(), Searcher(page), {}
            ids = list(dict.fromkeys(pid for _, pid in pairs))
            for n in range(0, len(ids) if out["state"] == "ok" else 0, SEARCH_BATCH):
                try:
                    found.update({x["id"]: x for x in searcher(",".join(ids[n:n + SEARCH_BATCH]))})
                except SearchUnavailable:
                    break                                   # the rest is checked page by page below
            now = int(time.time())
            stale = sorted((pid for pid in ids if pid in found
                            and catalog.get(pid, {}).get("verified", 0) < now - VERIFY_MAX_AGE),
                           key=lambda pid: catalog.get(pid, {}).get("verified", 0))
            to_open = set(stale[:PAGE_CHECKS])
            out["pages"] = {"opened": 0, "unverified_left": max(0, len(stale) - PAGE_CHECKS)}
            for key, pid in (pairs if out["state"] == "ok" else []):
                out["checked"] += 1
                if pid in found:
                    if c := enrich(catalog, found[pid], key):
                        out["renamed"].append(c)
                    if pid not in to_open:
                        continue
                    to_open.discard(pid)                    # an ID listed under two keys: open its page once
                r = probe(page, pid)
                out["pages"]["opened"] += 1
                if r is None:
                    continue                                # no answer: neither gone nor fine, try next week
                if not r["exists"]:
                    out["gone"].append({"key": key, "id": pid, "in_search": pid in found})
                elif (c := remember(catalog, pid, r["name"], key, verified=True)) and pid not in found:
                    out["renamed"].append(c)
            save_catalog(catalog)
            out["search"] = {"used": searcher.used, "unavailable": searcher.unavailable, "found": len(found)}
        finally:
            page.close()
            browser.close()
    return out


def suggest(texts):
    """Dry run of the search fallback: for each products.yaml item, the top 3 search replacements (nothing is added)."""
    wanted, unknown = map_list(texts)
    out = {"command": "suggest", "time": int(time.time()), "unknown": unknown, "items": []}
    with open(LOCK_FILE, "w") as lock, sync_playwright() as p:
        fcntl.flock(lock, fcntl.LOCK_EX)
        browser = p.chromium.connect_over_cdp(CDP)
        page = browser.contexts[0].new_page()
        try:
            out["state"] = open_cart(page)
            catalog, searcher = load_catalog(), Searcher(page)
            for w in (wanted if out["state"] == "ok" else []):
                ref = next((dict(catalog[i], id=i) for i in w["ids"] if catalog.get(i, {}).get("name")), None)
                item = {"key": w["key"], "ref": ref}
                try:
                    ranked, item["queries"] = find_replacements(searcher, ref, set(w["ids"])) if ref else ([], [])
                    item["candidates"] = ranked[:3]
                except SearchUnavailable as e:
                    item["search_failed"] = str(e)
                out["items"].append(item)
            out["search"] = {"used": searcher.used, "unavailable": searcher.unavailable}
        finally:
            page.close()
            browser.close()
    return out


def read_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def log_run(entry):
    """Append to the run log; keep its last RUN_LOG_KEEP lines."""
    try:
        with open(RUN_LOG, "a") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        if os.path.getsize(RUN_LOG) > 400 * RUN_LOG_KEEP:
            with open(RUN_LOG) as f:
                lines = f.readlines()[-RUN_LOG_KEEP:]
            with open(RUN_LOG, "w") as f:
                f.writelines(lines)
    except OSError:
        pass


def safe_run(cmd, wanted=(), extra=None):
    prev, started = read_state(), time.time()
    RUN_INFO.clear()
    try:
        out = check_table() if cmd == "check-table" else suggest(extra.pop("texts")) if cmd == "suggest" \
            else run(cmd, wanted)
    except Exception as e:  # the browser is down, the page changed, ...
        out = {"command": cmd, "time": int(time.time()), "state": "error", "error": f"{type(e).__name__}: {e}"[:300]}
    out.update(extra or {})
    expires = RUN_INFO.get("session_expires")
    state = {k: out[k] for k in ("time", "state", "command", "error") if k in out}
    state.update(session_expires=expires, page=RUN_INFO.get("page"))
    try:
        with open(STATE_FILE, "w") as f:
            json.dump(state, f)
    except OSError:
        pass
    entry = dict(state, seconds=round(time.time() - started, 1))
    if expires and prev.get("session_expires"):
        entry["session_renewed"] = expires > prev["session_expires"] + 60   # the visit pushed the expiry further
    if out.get("state") == "ok" and prev.get("state") not in (None, "ok"):
        entry["recovered_from"] = prev.get("state")                        # e.g. the shop logged the bot back in
    if "cart" in out:
        entry.update(cart_lines=len(out["cart"]), total=out.get("total"))
    if RUN_INFO.get("catalog"):
        entry["catalog"] = RUN_INFO["catalog"]                             # the catalog file was unreadable
    log_run(entry)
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
        return self.reply(200, read_state() or {"state": "unknown"})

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
    cmds = ("status", "show", "add", "set", "clear", "fill", "check-table", "suggest", "serve")
    if not argv or argv[0] not in cmds:
        raise SystemExit(__doc__)
    cmd, args = argv[0], argv[1:]
    if cmd == "serve":
        # Threads: /state answers while a long run is going; shop runs still go one at a time (lock file).
        ThreadingHTTPServer(LISTEN, Api).serve_forever()
    if cmd == "fill":
        out = fill(args)
    elif cmd == "suggest":
        out = safe_run("suggest", (), {"texts": args})
    else:
        out = safe_run(cmd, parse_items(args) if cmd in ("add", "set") else ())
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0 if out["state"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
