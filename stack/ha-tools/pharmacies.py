#!/usr/bin/env python3
"""Pharmacies on duty (Cyprus) for Home Assistant: today and tomorrow, sorted by distance from home.

Runs inside the Home Assistant container from a command_line sensor (stack/ha-packages/pharmacies.yaml) and prints
one JSON object; Home Assistant keeps it as the sensor's attributes. Python standard library only.
Guide: docs/devices/pharmacies.md

Data:
  - Duty rota: the Ministry of Health's open data on data.gov.cy, one dataset per city.
  - Home: the location in Settings → System → General (read from /config/.storage/core.config).
  - Pharmacy locations: geocoded once per address and cached (/config/.pharmacies_cache.json). New pharmacies are
    looked up the first time they appear in the rota; a changed address is looked up again.
      1. Google Geocoding, if google_maps_api_key is set (precise for Greek addresses)
      2. OpenStreetMap: a pharmacy mapped with the same surname nearby, then the house, then the street (Photon and
         Nominatim), then the town centre
    Entries not from Google are looked up again when a Google key appears, and every 30 days otherwise.
  - Distance and driving time: Google Routes (with the key), else OSRM (free, no traffic), else straight line.
    Cached per pharmacy for 30 days (no live traffic, so they don't change).

Google guard: every Google request goes through google() below. It counts requests per day and month (in the cache
file) and refuses beyond GOOGLE_LIMITS, pauses Google for an hour after any error, and lets only one run at a time.
A bug here can't loop through the quota; the page falls back to OpenStreetMap/OSRM. Set quotas in Google Cloud too.

Settings in /config/secrets.yaml:
  pharmacies_resource_id: 468b39e8-811d-4586-8e5e-37533d801575   # data.gov.cy dataset of your city (docs: list)
  google_maps_api_key: ...                                        # optional; Geocoding API + Routes API enabled

Test: docker exec homeassistant python3 /config/tools/pharmacies.py | python3 -m json.tool
"""
import fcntl
import json
import math
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

CONFIG = os.environ.get("HA_CONFIG", "/config")
CACHE = os.path.join(CONFIG, ".pharmacies_cache.json")
UA = "smart-home-ha-pharmacies/1.0"
AREA_KM = 40                                   # pharmacies are looked for within this distance of home
TOWN_KM = 6                                    # a match further than this from the pharmacy's town centre is wrong
RETRY_DAYS = 30                                # look up approximate (non-Google) locations again after this
ROUTE_DAYS = 30                                # driving distances are reused this long
LAST_NIGHT_UNTIL = 8                           # before this hour, also list yesterday's pharmacies ("last night"):
                                               # the rota has dates, not duty hours, so a pharmacy on duty yesterday
                                               # may still be open after midnight
# Our own ceiling for Google, well inside its free monthly allowance (~10 000 per API). Normal use: a few geocoding
# requests a week (new pharmacies), a few route elements a day. Routes are counted per destination.
GOOGLE_LIMITS = {"geocoding": {"day": 40, "month": 400}, "routes": {"day": 60, "month": 600}}
GOOGLE_PAUSE = 3600                            # seconds without Google after an error (bad key, quota, outage)
DATAGOV = "https://www.data.gov.cy/api/action/datastore/search.json"
notes = []


# ---------- small helpers ----------

def http(url, params=None, data=None, headers=None, timeout=20):
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, data=json.dumps(data).encode() if data is not None else None,
                                 headers={"User-Agent": UA, **({"Content-Type": "application/json"} if data else {}),
                                          **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


_last_nominatim = [0.0]


def nominatim(params):
    """OpenStreetMap search; their policy: at most one request per second."""
    wait = 1.1 - (time.time() - _last_nominatim[0])
    if wait > 0:
        time.sleep(wait)
    _last_nominatim[0] = time.time()
    try:
        return http("https://nominatim.openstreetmap.org/search",
                    {**params, "format": "jsonv2", "limit": 1, "countrycodes": "cy", "viewbox": VIEWBOX, "bounded": 1})
    except Exception as e:                    # noqa: BLE001 - any failure means "not found here"
        notes.append(f"nominatim: {e}")
        return []


def km(a, b):
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * 6371 * math.asin(math.sqrt(h))


class GoogleRefused(Exception):
    """Our guard said no (limit reached or paused); not sent to Google."""


def save(cache):
    tmp = CACHE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False)
    os.replace(tmp, CACHE)


def google(cache, api, count, request):
    """The only way to call Google: checks and counts the request (saved before it's sent), pauses after errors."""
    now = datetime.now()
    u = cache.setdefault("google_usage", {})
    day, month = now.strftime("%Y-%m-%d"), now.strftime("%Y-%m")
    c = u.setdefault(api, {})
    if c.get("day_key") != day:
        c.update(day_key=day, day=0)
    if c.get("month_key") != month:
        c.update(month_key=month, month=0)
    if time.time() < u.get("paused_until", 0):
        raise GoogleRefused(f"paused after an error until {datetime.fromtimestamp(u['paused_until']):%H:%M}")
    lim = GOOGLE_LIMITS[api]
    if c["day"] + count > lim["day"] or c["month"] + count > lim["month"]:
        raise GoogleRefused(f"our {api} limit reached ({c['day']}/{lim['day']} today, {c['month']}/{lim['month']} this month)")
    c["day"] += count
    c["month"] += count
    save(cache)                               # counted even if this run dies right after
    try:
        return request()
    except Exception:
        u["paused_until"] = time.time() + GOOGLE_PAUSE
        save(cache)
        raise


def secrets():
    out = {}
    try:
        for line in open(os.path.join(CONFIG, "secrets.yaml"), encoding="utf-8"):
            m = re.match(r"^([A-Za-z0-9_]+):\s*(.*?)\s*$", line)
            if m:
                out[m.group(1)] = m.group(2).strip("\"'")
    except OSError:
        pass
    return out


def home_location():
    """Rounded to ~100 m: it goes to the routing and map services, and distances barely change."""
    core = json.load(open(os.path.join(CONFIG, ".storage", "core.config"), encoding="utf-8"))["data"]
    return round(float(core["latitude"]), 3), round(float(core["longitude"]), 3)


def plain(s):
    """Lowercase without accents, for matching names."""
    return "".join(c for c in unicodedata.normalize("NFD", (s or "").lower()) if unicodedata.category(c) != "Mn")


# ---------- Greek → Latin (ELOT 743 style, the one used on Cypriot street signs) ----------

VOICED = set("αεηιουωβγδζλμνράέήίόύώϊϋΐΰ")
PAIRS = {"ου": "ou", "ού": "ou", "αι": "ai", "αί": "ai", "ει": "ei", "εί": "ei", "οι": "oi", "οί": "oi",
         "γγ": "ng", "γκ": "gk", "γξ": "nx", "γχ": "nch", "μπ": "mp", "ντ": "nt", "τσ": "ts", "τζ": "tz"}
SINGLE = dict(zip("αβγδεζηθικλμνξοπρστυφχψωάέήίόύώϊϋΐΰς",
                  ["a", "v", "g", "d", "e", "z", "i", "th", "i", "k", "l", "m", "n", "x", "o", "p", "r", "s", "t",
                   "y", "f", "ch", "ps", "o", "a", "e", "i", "i", "o", "y", "o", "i", "y", "i", "y", "s"]))


# Common words in addresses and directions, translated before the rest is transliterated.
WORDS = [(r"Λεωφ\.\s*", "Λεωφόρος "), (r"Αρχ\.\s*", "Αρχιεπισκόπου "), (r"\bΑγ\.\s*", "Αγίου "),
         (r"\b[Κκ]ατ(άστημα|\.)\s*", "shop "), (r"\bΔιαμ(έρισμα|\.)\s*", "apt. "),
         (r"\b[Έέ]ναντι\b", "opposite"), (r"\b[Δδ]ίπλα (από|στο|στην|στη)\b", "next to"),
         (r"\b[Ππ]ίσω από\b", "behind"), (r"\b[Μμ]προστά από\b", "in front of"), (r"\b[Ππ]λησίον\b", "near"),
         (r"\b[Γγ]ωνία\b", "corner"), (r"\bΕμπορικ(ό|ού) Κέντρ(ο|ου)\b", "shopping centre"),
         (r"\b[Μμ]έγαρο\b", "building"), (r"\bκαι\b", "&")]


def english(text):
    """Address or direction in Latin letters, with the common words translated."""
    for pattern, repl in WORDS:
        text = re.sub(pattern, repl, text or "")
    out = latin(text)
    return out[:1].upper() + out[1:]


def latin(text):
    out, s, i = [], text or "", 0
    while i < len(s):
        ch, low = s[i], s[i].lower()
        two = s[i:i + 2].lower()
        if two in ("αυ", "ευ", "ηυ", "αύ", "εύ", "ηύ"):            # av/ev before a voiced sound, af/ef otherwise
            nxt = s[i + 2:i + 3].lower()
            t = {"α": "a", "ε": "e", "η": "i"}[plain(two[0])] + ("v" if nxt in VOICED else "f")
            step = 2
        elif two in ("μπ", "ντ") and (i == 0 or not s[i - 1].isalpha()):
            t, step = ("b" if two == "μπ" else "d"), 2               # at the start of a word
        elif two in PAIRS:
            t, step = PAIRS[two], 2
        elif low in SINGLE:
            t, step = SINGLE[low], 1
        else:
            out.append(ch)
            i += 1
            continue
        if ch.isupper():
            t = t.capitalize()
        out.append(t)
        i += step
    return "".join(out)


# ---------- the rota ----------

def rota(resource, day):
    """Pharmacies on duty on one day (data.gov.cy writes the date in several formats)."""
    dates = ",".join(dict.fromkeys(day.strftime(f) for f in ("%-d/%-m/%Y", "%-d/%-m/%y", "%d/%m/%y", "%d/%m/%Y")))
    r = http(DATAGOV, {"resource_id": resource, "limit": 50, "filters[date]": dates})
    return r["result"]["records"]


def clean(v):
    v = (v or "").strip()
    return "" if v in ("0", "-") else re.sub(r"\s+", " ", v)


def street_and_number(address):
    """'Λεωφ. Μακαρίου 12, κατ. 3-4' → ('Μακαρίου', '12'). For '... & ...' the second part."""
    a = re.sub(r"\b(κατ|Κατ|KAT|Kat|Καταστ|Διαμ|SHOP|Shop)\.?\s*[\w\s+&-]*?(?=,|$)", "", address)
    a = (a.replace("Λεωφ.", "Λεωφόρος ").replace("Αρχ.", "Αρχιεπισκόπου ").replace("Γρηγ.", "Γρηγόρη ")
          .replace("Απ.", "Αποστόλου ").replace("Αγ.", "Αγίων "))
    part = a.split("&")[-1] if "&" in a else re.split(r",| και ", a)[0]
    part = re.sub(r"^\s*Λεωφόρος\s+", "", part.split(",")[0]).strip()
    m = re.match(r"(.*?)\s+(\d+[^\s,-]*)(?=[\s,-]|$)", part)      # the first number; text after it is a building
    return (re.sub(r"\s+", " ", m.group(1)).strip(), m.group(2)) if m else (re.sub(r"\s+", " ", part), None)


# ---------- geocoding ----------

RANK = {"exact": 3, "street": 2, "town": 1, None: 0}


def google_geocode(key, p, centre, cache):
    """Best Google match: tries the short "street number, town" first, then the full address."""
    street, number = street_and_number(p["address"])
    best = None
    for q in dict.fromkeys([f"{street} {number}, {p['town']}" if number else f"{street}, {p['town']}",
                            f"{p['address']}, {p['town']}"]):
        def request(q=q):
            r = http("https://maps.googleapis.com/maps/api/geocode/json",
                     {"address": f"{q}, Κύπρος", "components": "country:CY", "language": "el",
                      "bounds": f"{BOX[3]},{BOX[0]}|{BOX[1]},{BOX[2]}", "key": key})
            if r.get("status") not in ("OK", "ZERO_RESULTS"):
                raise RuntimeError(f"{r.get('status')}: {r.get('error_message', '')}".strip(": "))
            return r
        r = google(cache, "geocoding", 1, request)
        for res in r.get("results", []):
            loc = res["geometry"]["location"]
            xy = (loc["lat"], loc["lng"])
            if km(xy, centre) <= TOWN_KM:     # same rule as for OpenStreetMap: not a namesake street elsewhere
                t = res["geometry"].get("location_type")
                precision = {"ROOFTOP": "exact", "RANGE_INTERPOLATED": "exact", "GEOMETRIC_CENTER": "street"}.get(t, "town")
                if not best or RANK[precision] > RANK[best[1]]:
                    best = (xy, precision)
                break
        if best and best[1] == "exact":
            break
    return best


def town_centre(town, cache):
    towns = cache.setdefault("towns", {})
    if town not in towns:
        r = nominatim({"q": town})
        towns[town] = [float(r[0]["lat"]), float(r[0]["lon"])] if r else None
    return tuple(towns[town]) if towns[town] else None


def osm_pharmacies(cache):
    """Pharmacies mapped in OpenStreetMap around home (refreshed weekly)."""
    o = cache.get("osm_pharmacies")
    if o and time.time() - o["ts"] < 7 * 86400:
        return o["items"]
    q = (f'[out:json][timeout:60];(node["amenity"="pharmacy"](around:{AREA_KM * 1000},{HOME[0]},{HOME[1]});'
         f'way["amenity"="pharmacy"](around:{AREA_KM * 1000},{HOME[0]},{HOME[1]}););out center tags;')
    try:
        req = urllib.request.Request("https://overpass-api.de/api/interpreter",
                                     data=urllib.parse.urlencode({"data": q}).encode(), headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=90) as r:
            els = json.loads(r.read().decode())["elements"]
        items = [{"names": " ".join(filter(None, (e.get("tags", {}).get(k) for k in ("name", "name:en", "name:el")))),
                  "xy": [e.get("lat") or e["center"]["lat"], e.get("lon") or e["center"]["lon"]]} for e in els]
        cache["osm_pharmacies"] = {"ts": time.time(), "items": items}
        return items
    except Exception as e:                    # noqa: BLE001
        notes.append(f"overpass: {e}")
        return (o or {}).get("items", [])


def photon(q, centre):
    d = TOWN_KM / 111
    e = TOWN_KM / (111 * math.cos(math.radians(centre[0])))
    try:
        r = http("https://photon.komoot.io/api/",
                 {"q": q, "limit": 1, "bbox": f"{centre[1] - e},{centre[0] - d},{centre[1] + e},{centre[0] + d}"})
    except Exception as ex:                   # noqa: BLE001
        notes.append(f"photon: {ex}")
        return None
    f = (r.get("features") or [None])[0]
    if not f:
        return None
    c = f["geometry"]["coordinates"]
    return (c[1], c[0]), bool(f["properties"].get("housenumber"))


def osm_geocode(p, cache):
    town = p["town"]
    centre = town_centre(town, cache) or HOME
    near = lambda xy: km(xy, centre) <= TOWN_KM           # noqa: E731
    street, number = street_and_number(p["address"])
    # 1. a pharmacy on the map with the same surname in this town
    keys = {plain(p["surname"])[:6], latin(p["surname"]).lower()[:6]} - {""}
    hits = [tuple(o["xy"]) for o in osm_pharmacies(cache)
            if near(tuple(o["xy"])) and any(k in plain(o["names"]) or k in plain(latin(o["names"])) for k in keys)]
    if len(hits) == 1:
        return hits[0], "exact", "osm-pharmacy"
    # 2. the house
    if number:
        r = photon(f"{street} {number}", centre)
        if r and r[1] and near(r[0]):
            return r[0], "exact", "photon"
        n = nominatim({"street": f"{number} {street}", "city": town})
        if n and n[0].get("addresstype") in ("building", "house", "place", "shop", "amenity", "office", "healthcare"):
            xy = (float(n[0]["lat"]), float(n[0]["lon"]))
            if near(xy):
                return xy, "exact", "nominatim"
    # 3. the street
    r = photon(street, centre)
    if r and near(r[0]):
        return r[0], "street", "photon"
    n = nominatim({"street": street, "city": town}) or nominatim({"q": f"{street}, {town}"})
    if n:
        xy = (float(n[0]["lat"]), float(n[0]["lon"]))
        if near(xy):
            return xy, "street", "nominatim"
    # 4. the town
    return (centre, "town", "town-centre") if centre != HOME else (None, None, None)


def locate(p, cache, key):
    """Cached location of a pharmacy, looked up if new, moved, approximate and due, or Google became available.
    The more precise of Google's and OpenStreetMap's answers wins (Google may know only the village)."""
    places = cache.setdefault("places", {})
    entry = places.get(p["reg"])
    fresh = bool(entry) and entry["address"] == p["address"]
    due = not fresh or (entry["precision"] != "exact" and time.time() - entry["ts"] >= RETRY_DAYS * 86400)
    if fresh and entry["source"] == "google" and entry["precision"] != "exact" and not entry.get("google_ts"):
        due = True                            # from an older version that let Google's village guess win
    google_due = bool(key) and not (fresh and entry.get("google_ts"))
    if not due and not google_due:
        return entry
    centre = town_centre(p["town"], cache) or HOME
    found = []                                # (xy, precision, source)
    google_ok = False
    if google_due:
        try:
            g = google_geocode(key, p, centre, cache)
            google_ok = True
            if g:
                found.append((g[0], g[1], "google"))
        except Exception as e:                # noqa: BLE001 - bad key, quota, our limit: fall back to OpenStreetMap
            if not any(n.startswith("google") for n in notes):
                notes.append(f"google geocoding: {e}")
    if fresh and not due:
        found.append((tuple(entry["xy"]), entry["precision"], entry["source"]))
    elif not (found and found[0][1] == "exact"):
        xy, precision, source = osm_geocode(p, cache)
        if xy:
            found.append((xy, precision, source))
    if not found:
        return entry if fresh else None
    xy, precision, source = max(found, key=lambda f: RANK[f[1]])   # first (Google) wins a tie
    entry = {"address": p["address"], "xy": list(xy), "precision": precision, "source": source,
             "ts": time.time() if (not fresh or due or source == "google") else entry["ts"]}
    if google_ok or (fresh and places[p["reg"]].get("google_ts")):
        entry["google_ts"] = time.time()     # Google has been asked for this address; don't ask again
    places[p["reg"]] = entry
    return entry


# ---------- routing ----------

def routes(key, dests, cache):
    """[(km, minutes, source)] from home to each destination; cached, then Google, then OSRM, then a straight line."""
    store = cache.setdefault("routes", {})
    home = f"{HOME[0]},{HOME[1]}"
    ids = [f"{d[0]:.5f},{d[1]:.5f}" for d in dests]
    out = {}
    for i in ids:
        r = store.get(i)
        if r and r["home"] == home and time.time() - r["ts"] < ROUTE_DAYS * 86400 and (r["source"] == "google" or not key):
            out[i] = (r["km"], r["min"], r["source"])
    todo = [(i, d) for i, d in zip(ids, dests) if i not in out]
    if key and todo:
        try:
            body = {"origins": [{"waypoint": {"location": {"latLng": {"latitude": HOME[0], "longitude": HOME[1]}}}}],
                    "destinations": [{"waypoint": {"location": {"latLng": {"latitude": d[0], "longitude": d[1]}}}}
                                     for _, d in todo],
                    "travelMode": "DRIVE"}
            rows = google(cache, "routes", len(todo), lambda: http(
                "https://routes.googleapis.com/distanceMatrix/v2:computeRouteMatrix", data=body,
                headers={"X-Goog-Api-Key": key, "X-Goog-FieldMask": "destinationIndex,distanceMeters,duration,condition"}))
            for r in rows:
                if r.get("condition") == "ROUTE_EXISTS" and "distanceMeters" in r:
                    i = todo[r["destinationIndex"]][0]
                    out[i] = (r["distanceMeters"] / 1000, int(r["duration"].rstrip("s")) / 60, "google")
        except Exception as e:                # noqa: BLE001
            notes.append(f"google routes: {e}")
    for i, d in todo:
        if i in out:
            continue
        try:
            r = http(f"https://router.project-osrm.org/route/v1/driving/{HOME[1]},{HOME[0]};{d[1]},{d[0]}",
                     {"overview": "false"})
            out[i] = (r["routes"][0]["distance"] / 1000, r["routes"][0]["duration"] / 60, "osrm")
        except Exception as e:                # noqa: BLE001
            notes.append(f"osrm: {e}")
            out[i] = (km(HOME, d) * 1.3, None, "line")   # roads are ~30 % longer than a straight line
    for i, d in todo:
        if out[i][2] != "line":
            store[i] = {"home": home, "km": out[i][0], "min": out[i][1], "source": out[i][2], "ts": time.time()}
    return [out[i] for i in ids]


# ---------- output ----------

def day_list(records, cache, key, default_town):
    items = []
    for r in records:
        p = {"reg": str(r.get("reg__no_") or ""), "surname": clean(r.get("surmame")), "first": clean(r.get("name")),
             "address": clean(r.get("address")), "note": clean(r.get("additional_address_info")),
             "town": clean(r.get("muniuciplity__community")) or default_town, "phone": clean(r.get("pharmacy_tel__no_"))}
        if not p["reg"]:
            p["reg"] = plain(p["surname"] + p["address"])
        place = locate(p, cache, key) if p["address"] else None
        name = f'{p["surname"]} {p["first"]}'.strip()
        phone = re.sub(r"\D", "", p["phone"])
        exact = bool(place and place["precision"] == "exact")
        # Google Maps finds a short "street number, town" itself, but not one with shop numbers, abbreviations or
        # building names attached; for exact locations the coordinates are used instead.
        street, number = street_and_number(p["address"])
        query = f'{street} {number}, {p["town"]}' if number else f'{street}, {p["town"]}'
        dest = f'{place["xy"][0]:.6f},{place["xy"][1]:.6f}' if exact else query
        items.append({
            "name": name, "name_latin": latin(name),
            "address": p["address"], "address_latin": english(p["address"]),
            "note": p["note"], "note_latin": english(p["note"]),
            "town": p["town"], "town_latin": latin(p["town"]),
            "phone": phone, "phone_display": f"{phone[:2]} {phone[2:]}" if len(phone) == 8 else phone,
            "tel": f"tel:+357{phone}" if len(phone) == 8 else (f"tel:{phone}" if phone else ""),
            "maps_url": "https://www.google.com/maps/dir/?api=1&travelmode=driving&destination="
                        + urllib.parse.quote(dest),
            "precision": place["precision"] if place else None,
            "location_source": place["source"] if place else None,
            "_xy": place["xy"] if place else None,
        })
    with_xy = [i for i in items if i["_xy"]]
    for i, (dist, mins, src) in zip(with_xy, routes(key, [i["_xy"] for i in with_xy], cache)):
        i.update(distance_km=round(dist, 1), duration_min=round(mins) if mins is not None else None,
                 distance_source=src, approx=i["precision"] != "exact" or src == "line")
    for i in items:
        i.pop("_xy")
    # Nearest by driving time: a longer motorway route can be the quicker one.
    items.sort(key=lambda i: (i.get("distance_km") is None,
                              i["duration_min"] if i.get("duration_min") is not None else (i.get("distance_km") or 0) * 1.5))
    return items


def main():
    global HOME, BOX, VIEWBOX
    s = secrets()
    resource, key = s.get("pharmacies_resource_id"), s.get("google_maps_api_key") or None
    if not resource:
        print(json.dumps({"error": "pharmacies_resource_id is missing in secrets.yaml"}))
        return
    HOME = home_location()
    d = AREA_KM / 111
    e = AREA_KM / (111 * math.cos(math.radians(HOME[0])))
    BOX = (HOME[1] - e, HOME[0] + d, HOME[1] + e, HOME[0] - d)            # left, top, right, bottom
    VIEWBOX = ",".join(f"{v:.4f}" for v in BOX)
    # One run at a time (the timer and a manual "update" can overlap): the second waits, then uses the fresh cache.
    lock = open(CACHE + ".lock", "w")
    for _ in range(180):
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            time.sleep(1)
    else:
        print(json.dumps({"error": "another run is still busy"}))
        return
    try:
        cache = json.load(open(CACHE, encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}

    today = datetime.now().date()
    out = {"updated": datetime.now().astimezone().isoformat(timespec="seconds")}
    try:
        wanted = {"today": today, "tomorrow": today + timedelta(days=1)}
        if datetime.now().hour < LAST_NIGHT_UNTIL:
            wanted["last_night"] = today - timedelta(days=1)
        days = {name: (day, rota(resource, day)) for name, day in wanted.items()}
    except Exception as ex:                   # noqa: BLE001 - keep showing the last good list
        last = cache.get("last_output")
        if last and last.get("today", {}).get("date") == today.isoformat():
            last["notes"] = [f"data.gov.cy: {ex} (showing the list from {last['updated']})"]
            print(json.dumps(last, ensure_ascii=False))
        else:
            print(json.dumps({"error": f"data.gov.cy: {ex}"}))
        return
    towns = [clean(r.get("muniuciplity__community")) for _, recs in days.values() for r in recs]
    default_town = max(set(t for t in towns if t), key=towns.count, default="")
    for name, (day, recs) in days.items():
        out[name] = {"date": day.isoformat(), "pharmacies": day_list(recs, cache, key, default_town)}
    g_notes = [n for n in notes if n.startswith("google")]
    out["google"] = ("off" if not key else "on" if not g_notes else
                     "limited" if all("limit reached" in n or "paused" in n for n in g_notes) else "failing")
    usage = cache.get("google_usage", {})
    out["google_usage"] = {api: {"today": usage.get(api, {}).get("day", 0) if usage.get(api, {}).get("day_key") == today.isoformat() else 0,
                                 "month": usage.get(api, {}).get("month", 0) if usage.get(api, {}).get("month_key") == today.strftime("%Y-%m") else 0,
                                 "limit_day": lim["day"], "limit_month": lim["month"]}
                           for api, lim in GOOGLE_LIMITS.items()}
    out["notes"] = list(dict.fromkeys(notes))[:5]
    cache["last_output"] = out
    save(cache)
    print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    sys.exit(main())
