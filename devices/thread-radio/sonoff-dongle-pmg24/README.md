# SONOFF Dongle Plus MG24 (Dongle-PMG24)

USB radio stick with a Silicon Labs EFR32MG24 chip ("SONOFF Zigbee 3.0 USB Dongle Plus MG24"). It runs **one** of:
Zigbee coordinator (NCP), Zigbee router, **OpenThread RCP** (Thread border router radio), or multiprotocol RCP.

**Status:** ✅ works as the Thread radio of the OpenThread Border Router container. Firmware **OpenThread RCP 2.4.4**
(SONOFF build), 115200 baud. Setup: [06, Matter and Thread](../../../docs/06-home-assistant.md#10-matter-and-thread).

## Flash OpenThread RCP

It ships with Zigbee NCP firmware.

1. Plug it into a workstation. macOS 26 recognizes its USB-serial chip (Silicon Labs CP210x) with a built-in driver:
   it shows up as `/dev/cu.usbserial-*`. The flasher may still ask to install the Silicon Labs VCP driver; it isn't
   needed if the port is there.
2. Open the [SONOFF Dongle Flasher](https://dongle.sonoff.tech/sonoff-dongle-flasher/) in a Chromium-based browser
   (it uses WebSerial; Safari can't) → connect → it detects **Dongle-PMG24** and its current firmware.
3. **Change firmware** (the default proposal is a Zigbee update) → **OpenThread RCP** → vendor **Sonoff** →
   **2.4.4 Stable**. This build is offered at **115200** baud only; use the same value in the container
   (`BAUDRATE`). Flow control: off.
4. Flash, close the flasher tab (it holds the port), move the stick to the server.

Other firmware types in the same flasher: *Zigbee NCP* (for Zigbee2MQTT), *Zigbee Router*, *Multiprotocol RCP*
(deprecated by Home Assistant, unsupported by Zigbee2MQTT; avoid), and community builds by *Nerivec* (newer SDKs; an
alternative if the SONOFF build misbehaves).

**Switching back** to Zigbee is just another flash, any number of times. Each switch erases the radio's network: the
devices of the other protocol must be paired again. For Zigbee and Thread at the same time, use two sticks.

## On the server

- Detected by the kernel's `cp210x` driver: `/dev/ttyUSB0`, stable name
  `/dev/serial/by-id/usb-SONOFF_SONOFF_Dongle_Plus_MG24_<serial>-if00-port0` (goes into `THREAD_RADIO` in `.env`).
- Plugged directly into a USB 2.0 port of the mini PC, no extension cable: a sensor a couple of metres away links
  with full link quality.
