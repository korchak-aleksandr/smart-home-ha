# TVs

A TV in Home Assistant is a `media_player`: on/off state, volume, input, current app, and actions to control it.

## What it's good for

- **Automations on its state:** TV on → dim a display or the lights, pause the robot vacuum, quiet the dehumidifier;
  TV off → undo it. Example: [sensor display off while the TV is on](../../devices/air-quality/ikea-alpstuga/README.md#display-off-while-the-tv-is-on-and-at-night).
- **Notifications on the screen:** "CO₂ high, open a window", "backup failed", a doorbell later.
- **Turn it off** when everyone leaves, or with a "good night" scene.
- **A remote in HA:** volume, inputs, launching apps, a media player card.

## Integration options

| Option | Verdict |
|--------|---------|
| The brand's **local** integration (e.g. [LG webOS TV](https://www.home-assistant.io/integrations/webostv/), Samsung Smart TV, Android TV Remote) | ✅ IoT class Local Push: state changes arrive instantly over the LAN, full control |
| Matter on the TV | ❌ for control: TVs with "Matter" typically act as a Matter **hub** for the vendor's app, not as a device HA controls |
| Brand cloud integrations | Avoid when a local one exists |

## Common setup steps

1. **Reserve the TV's IP** on the router: the integration stores the address.
2. Turn on the TV's **network control** setting (LG: *LG Connect Apps*) and, to turn it on from HA, **turn on via
   Wi-Fi / network** (Wake-on-LAN). Without it, HA can only turn the TV off.
3. Add the integration with the TV on, then **accept the pairing prompt** on the TV with the remote.
   Turning it **on** usually needs Wake-on-LAN (the TV's API is off when the TV is): see the model card.
4. Rename the entity to something short (`media_player.tv`): integrations often put the model and serial suffix in it.

A TV that's off usually shows as `unavailable` (no connection), not `off`. Write automations as "not on" rather than
"is off".

## Examples

- [LG OLED C6 (webOS 26)](../../devices/tv/lg-oled-c6/README.md)
