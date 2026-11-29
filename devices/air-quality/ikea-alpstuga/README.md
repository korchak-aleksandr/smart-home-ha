# IKEA ALPSTUGA air quality sensor

Small air quality sensor with a display: **CO₂** (NDIR), **PM2.5**, temperature, humidity, and IKEA's own air
quality rating. **Matter over Thread**, powered over USB-C.

**Status:** ✅ works locally through Home Assistant's Matter integration and the
[Thread border router](../../../docs/06-home-assistant.md#10-matter-and-thread). Tested with firmware `1.0.26`.

## Setup

1. Thread border router and Matter server running, Thread network marked preferred, credentials sent to the phone
   ([06, Matter and Thread](../../../docs/06-home-assistant.md#10-matter-and-thread)).
2. **Power it continuously** (USB-C from a charger, or a USB port that stays on, e.g. the always-on server). The CO₂
   sensor calibrates itself on the lowest values over days; power cuts restart that, and readings are off for a while
   after each start. A TV's USB port usually switches off in standby. On a PS5, the sensor rebooted whenever the console entered or left
   rest mode (observed here; Sony's docs don't mention it). Sony documents *Supply Power to USB Ports* (*Always* /
   *3 Hours*, *Adaptive* on CFI-2000) and that rest mode stops USB power after a while if no device is connected, and a
   power-only gadget like this sensor isn't a "device" to the console. Neither *Always* nor a rear port prevents it,
   so it can't be fixed on the console side: use an always-on charger or the server's USB port. Keep it 1–2 m away from devices that blow warm
   air (TV, console, PC): they skew temperature, humidity and CO₂.
3. Plug it in: it's ready to pair for 15 minutes (press its button to restart pairing).
4. HA app → *Add device → Add Matter device → "No, it's new"* → scan the QR code on the device. Done in 1–3 minutes.
5. Update its firmware from HA if offered (`update.*` entity).
6. Rename the entity IDs if HA generated them in a non-English language, so the metrics allow-list matches, e.g.
   `sensor.alpstuga_co2`, `sensor.alpstuga_pm25`, `sensor.alpstuga_temperature`, `sensor.alpstuga_humidity`.

## What you get

| Entity | Notes |
|--------|-------|
| CO₂ (ppm), PM2.5 (μg/m³), temperature, humidity | Main sensors. No PM10 and no VOC. |
| Air quality (enum: good, fair, ...) | IKEA's own rating |
| Display on/off | Configuration switch. **No brightness**: the device exposes only On/Off for the display over Matter (no Level Control). The buttons on the device switch readings and pair/reset. |
| Identify button, Thread network and fault diagnostics | Diagnostic (most disabled by default) |

**Clock:** the display button cycles through readings, one of them a clock. The sensor gets its time over Matter
(TimeSynchronization cluster: UTC time, time zone and DST from the controller); it has no NTP of its own. Without time sync from the
controller, the clock counts from power-on: the matter.js server needs `ENABLE_TIME_SYNC` (and `TZ`) ([06, containers](../../../docs/06-home-assistant.md#3-containers)).

Mains-powered, so it's a **Thread router**: it extends the mesh for battery devices.

After power-on, give the CO₂ reading a few hours to settle before trusting it. It feeds the
[indoor air quality index](../../../docs/devices/air-quality.md#indoor-air-quality-index) automatically.

## Display off while the TV is on and at night

[`display-automation.yaml`](display-automation.yaml), a Home Assistant package (install to
`homeassistant/config/packages/alpstuga_display.yaml`):

- **one rule:** the display is on only if the TV isn't on **and** it's outside quiet hours. Two separate automations
  would fight (the TV turned off at night would light the display);
- re-evaluated when the TV changes state, when the sensor comes back after a power cut (it restarts with the display
  on), at the start and end of quiet hours, when the hours are changed, and at HA start;
- quiet hours are two helpers (`input_datetime.quiet_hours_start` / `_end`) set in the HA UI, so the real schedule
  stays out of git. A window across midnight (e.g. 23:00–07:00) works too.

Needs a TV integration, see [TVs](../../../docs/devices/tv.md).
