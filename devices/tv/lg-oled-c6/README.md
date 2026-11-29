# LG OLED evo C6 (2026, webOS 26)

**Status:** ✅ works locally with the official [LG webOS TV](https://www.home-assistant.io/integrations/webostv/)
integration (IoT class Local Push). Tested with a 65" OLED65C64LA, Home Assistant 2026.11.

## Setup

1. Reserve the TV's IP on the router ([03, DHCP reservation](../../../docs/03-ubuntu-install.md#fallback-reserve-the-ip-address-on-the-router)).
2. Turn the TV on. On the server, find it: `avahi-browse -rt _airplay._tcp` lists it as `[LG] webOS TV <model>` with
   its address. Home Assistant may not offer it under *Discovered*; add it by hand.
3. *Add integration → LG webOS TV* → the IP → **accept the prompt on the TV** with the remote (about a minute to do so).
4. Rename: the entity comes as `media_player.lg_webos_tv_<model>_<suffix>`, the device as `LG webOS TV <model>.<suffix>`.
   Here: `media_player.tv`, device "TV" (in your language), area: the room it's in.
5. **Turn on from HA** (webOS can't be turned on over its API, the TV is off):
   1. On the TV: enable *turn on via Wi-Fi* (it was on by default here).
   2. *Add integration → Wake on LAN*: the TV's MAC (`ip neigh show <TV IP>` on the server while the TV is on) and the
      LAN broadcast address (e.g. `192.168.1.255`). It creates a button; rename it to `button.tv_wake_on_lan` so the
      MAC doesn't end up in automations.
   3. Install [`turn-on.yaml`](turn-on.yaml) as `homeassistant/config/packages/tv_turn_on.yaml` and reload
      automations: the webOS trigger "turn on requested" presses the Wake on LAN button.

   Works over Wi-Fi.

## Behavior

- On → `on` immediately; off (remote) → `unavailable` within a second: the TV closes the connection. Once a turn-on
  automation exists, the integration shows the TV as `off` instead (available, so it accepts *turn on*). HA doesn't send
  commands to `unavailable` entities: a turn-on right after creating the automation can be ignored until the state
  switches to `off`.
- Works from HA: volume (set, step, mute), source (inputs and apps), play/pause/stop/next, notifications on the
  screen (`notify.<tv>`), remote buttons (`webostv.button`), sound output (`webostv.select_sound_output`), off and on.
- The TV supports Matter, but as a hub for LG ThinQ (Matter Wi-Fi devices), not as a device for HA. The webOS
  integration is the way to control it.

Used by: [air sensor display off while the TV is on](../../air-quality/ikea-alpstuga/README.md#display-off-while-the-tv-is-on-and-at-night).
