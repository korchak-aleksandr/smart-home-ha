# Pharmacies on duty (Cyprus)

Goal: a page in Home Assistant with today's and tomorrow's pharmacies on duty in your city, nearest (by driving time) first, each
with the driving distance from home and one-tap **Route** (Google Maps) and **Call** links. The same list as the
pharmacy apps, from the official source.

Files: [`stack/ha-tools/pharmacies.py`](../../stack/ha-tools/pharmacies.py) (fetches, locates and sorts),
[`stack/ha-packages/pharmacies.yaml`](../../stack/ha-packages/pharmacies.yaml) (sensor, midnight refresh, page
registration), [`stack/ha-dashboards/pharmacies.yaml`](../../stack/ha-dashboards/pharmacies.yaml) (the page),
[`stack/ha-templates/pharmacies_texts.example.jinja`](../../stack/ha-templates/pharmacies_texts.example.jinja) (every
word on the page: copy it once and change the wording or language in your copy).

## Sources

| Data | Source |
|------|--------|
| Duty rota (date, name, address, directions, phone) | Ministry of Health, open data on [data.gov.cy](https://www.data.gov.cy/), one dataset per city, filled weeks ahead. No key. Greek only. |
| Home | *Settings → System → General → location*, rounded to ~100 m before it goes to any service |
| Pharmacy locations | [Google Geocoding](https://developers.google.com/maps/documentation/geocoding) with a key; otherwise [OpenStreetMap](https://www.openstreetmap.org/) ([Overpass](https://overpass-api.de/), [Photon](https://photon.komoot.io/), [Nominatim](https://nominatim.org/)) |
| Driving distance and time | [Google Routes](https://developers.google.com/maps/documentation/routes) with a key; otherwise [OSRM](https://project-osrm.org/) (free, no traffic) |

Datasets (`pharmacies_resource_id`):

| City | Resource ID |
|------|-------------|
| Nicosia | `468b39e8-811d-4586-8e5e-37533d801575` |
| Limassol | `97282b19-bc01-48e4-983e-5ff65a1fb135` |
| Larnaca | `84ff41ba-65b8-4ec7-9f31-8130fbe2d1b1` |
| Paphos | `802df2db-2b28-4bb3-b355-e437acdf728d` |
| Paralimni (Famagusta) | `cdf7ff43-1928-4e6a-a3b9-ff4228cefbfe` |

Check one: `curl -s 'https://www.data.gov.cy/api/action/datastore/search.json?resource_id=<ID>&limit=3'`.

## How it works

The package runs the script at HA start, at 00:01 (the new date), at 08:00 and at noon, and every hour while the last
run failed (data.gov.cy unreachable). The rota is published weeks ahead and doesn't change during the day, so more
frequent runs would only repeat the same answer. The script prints one JSON object that becomes the attributes of
`sensor.pharmacies_on_duty` (state: the number of pharmacies today).

**The page:** today on top; folded under it, tomorrow, and between midnight and 08:00 also **last night**
(yesterday's date). The rota lists dates, not duty hours, so a pharmacy on duty yesterday evening may still be open
after midnight; the folded block keeps it one tap away without guessing.


- **Locations are looked up once per pharmacy** and kept in `homeassistant/config/.pharmacies_cache.json` (part of
  the backup). A pharmacy that appears in the rota for the first time, or whose address changed, is looked up on that
  run. Later runs take a second.
- **Lookup order:**
  1. Google Geocoding, if a key is set (asked once per address). If Google only knows the street or the village and
     OpenStreetMap has the exact spot, OpenStreetMap's answer is kept: the more precise one wins.
  2. OpenStreetMap: a pharmacy on the map with the same surname in that town, then the house number, then the street,
     then the town centre. Every match must lie within a few km of the town centre, so a street with the same name in
     another village isn't taken.
- **Precision is kept with each location.** The page puts `~` before a distance when the location is only the street
  or the town. For those, the Route link passes a short address ("street number, town", without shop numbers or building
  names, which make Google Maps fail) as text, and Google Maps finds it itself. For exact
  locations the link uses the coordinates.
- **Without Google,** expect roughly a third of the pharmacies exact, a half street-level (off by up to a few hundred
  metres, more on long avenues), and the rest at the town centre. Fine for picking the nearest of three. With Google
  nearly all are exact.
- **Driving distances are cached** per pharmacy for 30 days: without live traffic they don't change. A new
  pharmacy costs one route request, a known one none.
- **Approximate locations are looked up again** every 30 days (OpenStreetMap improves), and all of them at once as
  soon as a Google key appears.
- **Names and addresses** are transliterated to Latin letters (ELOT 743, as on Cypriot street signs), and common words
  in directions are translated ("Έναντι" → "opposite", "κατ." → "shop"). The Greek name stays under it: shop signs are
  in Greek.
- **Failures:** if data.gov.cy is down, the last list of the same day stays and the script retries hourly. If Google fails (bad key, quota), the
  script falls back to OpenStreetMap and OSRM, and the page says so under the list.

## Setup

1. **Secrets** (`homeassistant/config/secrets.yaml`, your city stays out of git):
   ```yaml
   pharmacies_resource_id: 468b39e8-811d-4586-8e5e-37533d801575   # example: Nicosia (table above)
   # google_maps_api_key: ...                                      # optional, see below
   ```
2. **Install** (packages must be enabled once, see [08, HA metrics](../08-monitoring.md#3-home-assistant-metrics)):
   ```bash
   scp stack/ha-tools/pharmacies.py homeserver:/tmp/
   scp stack/ha-packages/pharmacies.yaml homeserver:/tmp/pkg-pharmacies.yaml
   scp stack/ha-dashboards/pharmacies.yaml homeserver:/tmp/dash-pharmacies.yaml
   scp stack/ha-templates/pharmacies_texts.example.jinja homeserver:/tmp/pharmacies_texts.jinja
   ssh homeserver 'C=/opt/smart-home/homeassistant/config
     sudo install -D -m 644 /tmp/pharmacies.py $C/tools/pharmacies.py
     sudo install -D -m 644 /tmp/pkg-pharmacies.yaml $C/packages/pharmacies.yaml
     sudo install -D -m 644 /tmp/dash-pharmacies.yaml $C/dashboards/pharmacies.yaml
     sudo install -D -m 644 /tmp/pharmacies_texts.jinja $C/custom_templates/pharmacies_texts.jinja   # first time only
     docker exec homeassistant python3 /config/tools/pharmacies.py | head -c 300; echo
     cd /opt/smart-home && docker compose restart homeassistant'
   ```
   The test run prints the start of the JSON. The first run takes up to a minute (it looks up each pharmacy).
3. **Shortcut on the home page:** *Edit* → *Summaries* → add a **shortcut**: label "Pharmacies", icon
   `mdi:medical-bag`, path `/pharmacies-on-duty/list`.

After editing the script, copy it again: the next run uses it, with no restart. After editing the package, restart HA.

## Google key (optional, for exact locations and distances)

Both APIs used here are in Google's free monthly allowance: this setup needs a few dozen geocoding requests once,
then a handful a month, and a couple of route requests per run.

1. [Google Cloud Console](https://console.cloud.google.com/) → create a project (e.g. "home-assistant").
2. *Billing* → link a billing account. Google requires a card even for the free allowance.
3. *APIs & Services → Library*: enable **Geocoding API** and **Routes API**.
4. *APIs & Services → Credentials → Create credentials → API key*. Then *Edit API key*:
   - *API restrictions → Restrict key*: tick only Geocoding API and Routes API.
   - *Application restrictions*: *IP addresses* with your public IP, if it's static; otherwise leave none (the key
     lives only on your server).
5. *Billing → Budgets & alerts*: a budget of e.g. 1 € with an e-mail alert, as a safety net.
6. Put the key into `secrets.yaml`, read in your own terminal (don't paste keys into chats):
   ```yaml
   google_maps_api_key: AIza...
   ```
   Nothing else to change. On the next run (or *Settings → Entities → Pharmacies on duty → Update*) all locations are
   looked up via Google, and the page footer shows "Locations and routes: Google". If it says *Google key not
   working*, see `notes` in the sensor's attributes (*Developer tools → States*).

## Google guard: limits on our side

A bug (ours or a changed API) must not be able to run through the quota, so Google is limited twice: by our script
and by Google Cloud.

**In the script** (`GOOGLE_LIMITS` at the top of `pharmacies.py`), every Google request goes through one function:

| What | How |
|------|-----|
| Daily and monthly limits | geocoding 40/day, 400/month; routes 60/day, 600/month (counted per destination). Normal use is a few a day. Over the limit, the request isn't sent and the page uses OpenStreetMap/OSRM. |
| Counted before sending | the counter is saved before each request, so even a crashing run is counted |
| Pause after an error | any Google error (bad key, quota, outage) pauses Google for an hour instead of retrying on every run |
| One run at a time | a lock file: a manual update during a scheduled run waits for it and then reads the cache |
| Visible | the page footer shows today's requests against our limits; the sensor attribute `google_usage` has day and month |

Status in the footer: *Google key not working* (Google returned an error), *Google paused or our daily limit
reached* (our guard), nothing when all is fine.

**In Google Cloud** (the second wall, it holds even if the script is replaced):

Set them near the free allowance (about 10,000 a month per API, so about 300 a day): looser than the script's
limits, so they only act if something else goes wrong.

1. *APIs & Services → Enabled APIs & services → Geocoding API → Quotas & System Limits*: edit the per-day request
   quota → e.g. 300.
2. Same for *Routes API*: the per-day route matrix quota → e.g. 300; a per-minute one can go down to e.g. 10 (a run
   asks for a few elements at most).
3. The key restricted to these two APIs, and a budget alert (see *Google key* above). A budget only sends e-mails,
   and *spend cap enforcement* in budgets doesn't cover Maps APIs: the quotas are what stop requests.

## Limitations

- Only the five cities above have datasets. The rota covers the whole district (villages included).
- Duty hours aren't in the data: in winter pharmacies on duty usually open until 22:00, in summer until 23:00.
- OSRM is a free demo server without traffic; the time is a typical drive. Google's time has no live traffic either
  (that tier isn't free).
- Requests to OpenStreetMap follow their usage policies: at most one lookup per second, results cached, a few
  requests a day.
