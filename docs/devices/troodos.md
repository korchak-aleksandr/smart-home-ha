# Troodos: mountain roads, pistes and webcam (Cyprus)

Goal: one page in Home Assistant instead of the ski federation's site: can we drive up (roads), is there skiing
(pistes, snow, temperature), and what it looks like right now (webcam). No notifications, just a page to glance at.

Files: [`stack/ha-packages/troodos.yaml`](../../stack/ha-packages/troodos.yaml) (data and page registration),
[`stack/ha-dashboards/troodos.yaml`](../../stack/ha-dashboards/troodos.yaml) (the page),
[`stack/ha-templates/troodos_texts.example.jinja`](../../stack/ha-templates/troodos_texts.example.jinja) (every word on
the page).

## Sources

| Data | Source |
|------|--------|
| Road and piste status, snow depth, temperature | [Cyprus Ski Federation: Piste & Road Conditions](https://www.cyprusski.com/piste-road-conditions), updated by hand a few times a day in season. No API: read from the HTML. |
| Webcam | The North Face camera on [the federation's site](https://www.cyprusski.com/north-face-camera), a still picture from meteology.gr replaced every minute |

## How it works

- **One request an hour** (built-in `scrape` integration): 6 roads, 7 pistes, temperature, snow depth and the
  site's own "Updated" time.
- **Three road levels instead of the site's wording:** 🟢 open, 🟡 4×4 or snow chains only, 🔴 closed. A status the
  site adds later shows as is, in grey, until it's mapped in the package.
- **`sensor.troodos_conditions`** holds everything the page shows (state: the worst road level). It's a trigger-based
  template sensor, so it keeps the last good answer when the site is down, also across restarts; the page then says
  the data is old. The site's "Updated" time is always shown.
- **Webcam without a camera integration:** a markdown card shows the picture with a 5-minute time stamp in the URL,
  so the browser loads a new frame every 5 minutes while the page is open (more often only makes the picture blink).
  Tap it to open the federation's page.
- **The road you usually take** goes on top: set `my_road()` in your copy of the texts (e.g. `platres_troodos` when
  you come from the Limassol side, `karvounas_troodos` from Nicosia). Empty: the page shows the worst road on top.

## Setup

1. Copy the files (packages must be enabled once, see
   [08, HA metrics](../08-monitoring.md#3-home-assistant-metrics)):
   ```bash
   scp stack/ha-packages/troodos.yaml homeserver:/tmp/pkg-troodos.yaml
   scp stack/ha-dashboards/troodos.yaml homeserver:/tmp/dash-troodos.yaml
   scp stack/ha-templates/troodos_texts.example.jinja homeserver:/tmp/troodos_texts.jinja
   ssh homeserver 'C=/opt/smart-home/homeassistant/config
     sudo install -D -m 644 /tmp/pkg-troodos.yaml $C/packages/troodos.yaml
     sudo install -D -m 644 /tmp/dash-troodos.yaml $C/dashboards/troodos.yaml
     sudo install -D -m 644 /tmp/troodos_texts.jinja $C/custom_templates/troodos_texts.jinja   # first time only
     cd /opt/smart-home && docker compose restart homeassistant'
   ```
   `install -D` creates missing directories; the texts file is copied once, after that it's yours (translate it, set
   `my_road()`), and updates of the page don't overwrite it.
2. **Shortcut on the Home page:** *Edit* → *Summaries* → add a **shortcut**: label "Troodos", icon
   `mdi:image-filter-hdr`, path `/troodos-conditions/status`.

## Limitations

- The federation updates by hand: between updates the real road state can differ (snow falls, police close a road).
- Out of season everything is closed and the page says so; the data stays useful from the first snow.
- If the site changes its HTML, the `scrape` selectors in the package change with it (one CSS class per road or piste).
