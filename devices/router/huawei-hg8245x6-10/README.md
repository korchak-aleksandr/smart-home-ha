# Huawei HG8245X6-10 (fiber ONT)

A fiber optical network terminal with a built-in router and Wi-Fi. ISPs supply it, e.g. Cyta in
Cyprus (ISP-branded web UI).

## Web admin

- Address: `http://192.168.10.254` (Cyta default; check the sticker on the device)
- Login: the user name and password are printed on the sticker on the device. With an ISP account you
  get access to LAN settings, not to the ISP's WAN/PON provisioning.
- On the first login, a **setup wizard** (Wi-Fi configuration → Account management → Completion)
  opens. Click **Exit** to leave it without changing anything.

> ⚠️ Don't press **Reset** or restore factory defaults. On an ISP fiber terminal this can erase the
> ISP's provisioning, and internet stays down until the ISP restores it. Don't change *WAN*, *PON* or
> *VoIP* settings either.

## DHCP reservation

**LAN → DHCP Static IP → New** → enter *MAC Address* (`AA:BB:CC:DD:EE:FF` format) and *IP Address* →
**Apply**. The entry appears in the table. No reboot is needed.

The DHCP pool range is visible under **LAN → DHCP Server**.

## Wi-Fi security

The default was *WPA/WPA2 PreSharedKey* with *TKIP&AES*. Set, on **both** bands (each band has its own SSID page,
same SSID name):

| Setting | Value | Why |
|---------|-------|-----|
| Authentication Mode | **WPA2 PreSharedKey** | WPA1 exists only for TKIP |
| Encryption Mode | **AES** | TKIP (2003) is deprecated and insecure, and limits those clients to 54 Mbit/s. Every Wi-Fi certified device since ~2006 does AES. The page still says "TKIP&AES mode is recommended": ignore it. |
| Enable WPS | **off** | Push-button pairing isn't needed and has known weaknesses |

Not WPA3: some IoT devices (Tuya in particular) can't join WPA3 networks. Keep the SSID and password unchanged, or every
device must be set up again. Before **Apply**, unhide the key field and check it: a browser password manager may have
autofilled something else. Applying drops all Wi-Fi clients for a few seconds; they reconnect by themselves (check in HA).

## Wi-Fi drop-outs

Symptom: clients lose Wi-Fi for a minute or two, several at once, often in bursts at night. A device may not come back
by itself afterwards (restart it).

Diagnose on the server: `journalctl -u systemd-networkd | grep "Lost carrier"` for the server's own drops,
`journalctl | grep CTRL-EVENT-DISCONNECTED` for the reason, and `hass_entity_available` in Grafana for the devices.
`reason=4 locally_generated=1` (after `CTRL-EVENT-BEACON-LOSS`) means the server stopped hearing the access point; if
it then hops to the other band for a minute and back, the router restarted that radio. Automatic channel selection does this (the 2.4 GHz channel was
different after a drop-out); fix the channels.

**Fixed channels** (*WLAN → 2.4G / 5G Advanced Network Settings*):

| Setting | 2.4 GHz | 5 GHz | Why |
|---------|---------|-------|-----|
| Channel | **1, 6 or 11** (the quietest; mind Thread above 11) | **36** | No automatic moves, so no radio restarts |
| Channel Width | **20 MHz** | **80 MHz** | 40 MHz covers most of 2.4 GHz; 160 MHz at 36 reaches DFS channels 52–64, where a radar forces a one-minute silence |

**Band Steering: off** (5 GHz page). With it on, the router keeps pushing clients between the bands: the server's log
shows `disconnect from AP … for new auth` with a hop to 2.4 GHz and back a few seconds later, and each hop is a short
drop-out (it can also make avahi rename the server, see
[03, mDNS troubleshooting](../../../docs/03-ubuntu-install.md#mdns-troubleshooting)). After turning it off, drop-outs
became much rarer and the night-time bursts stopped. Keep one SSID for both bands anyway.

Apple devices don't need band steering: with one SSID on both bands, iPhones, iPads and Macs pick the band themselves
(5 GHz near the router, 2.4 GHz when the 5 GHz signal gets weak) and switch on their own. Without steering a device
that moved to 2.4 GHz may stay there for a while after coming back near the router, until it reconnects. Devices that
only have 2.4 GHz (most smart-home gadgets) aren't affected either way.

What's left after this: now and then the router restarts its whole Wi-Fi (both bands at once, all clients drop for a
minute or two). That's the router itself; a wired connection for the server avoids it.

Check now and then whether the channel is still good: [Wi-Fi channel scan](../../../docs/08-monitoring.md#wi-fi-channel-scan).

In *TKIP&AES* mode, modern clients use AES for their own traffic (`PTK=CCMP`), but the **group key** for broadcast and
multicast (ARP, mDNS, Matter, Tuya discovery) is TKIP for everyone (`GTK=TKIP`): mixed mode picks the weakest cipher any
client might need. With *AES* only, both are CCMP.
