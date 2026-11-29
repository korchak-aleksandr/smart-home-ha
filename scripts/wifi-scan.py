#!/usr/bin/env python3
"""Scan the Wi-Fi neighbourhood and export per-channel interference for Grafana.

Installed as /usr/local/sbin/smart-home-wifi-scan, run by configs/systemd/wifi-scan.{service,timer} every 3 days at
night (docs/08-monitoring.md#wi-fi-channel-scan). Needs root (an active scan) and `iw`.

What it does:
  1. Scans twice with the server's Wi-Fi card and merges the results (strongest signal per access point).
  2. Finds the home router's radios: the access points with the SSID the server is connected to.
  3. Interference per channel = all *other* networks' power, summed in milliwatts and weighted by how much their
     channel overlaps (2.4 GHz: full weight on the same channel, none 20 MHz away; 5 GHz: networks inside the same
     80 MHz block). Lower is better; -100 dBm means nothing heard.
  4. 5 GHz candidates come from the country's rules (`iw reg get`): 80 MHz blocks without DFS (radar detection) that
     are allowed at full power (MIN_POWER_DBM). E.g. in the EU 149-161 is limited to 25 mW, so only 36-48 is left; in
     the US both are. Without readable rules the built-in table below is used.
  5. Verdict: the router's current channel is "ok" unless another candidate is quieter by more than MARGIN_DB.
     On 5 GHz a block that isn't a candidate (DFS or low power) is never "ok".
Metrics go to node_exporter's textfile collector. No neighbour names or MAC addresses are exported.

Settings (environment): WIFI_IFACE (default: first managed interface), TEXTFILE_DIR, WIFI_SCAN_MARGIN_DB (default 6).
"""
import math
import os
import re
import subprocess
import sys
import tempfile
import time

TEXTFILE_DIR = os.environ.get("TEXTFILE_DIR", "/var/lib/node_exporter/textfile")
OUT = os.path.join(TEXTFILE_DIR, "wifi_scan.prom")
MARGIN_DB = float(os.environ.get("WIFI_SCAN_MARGIN_DB", "6"))
CANDIDATES_24 = [1, 6, 11]                     # the only non-overlapping 20 MHz channels
BLOCKS_5 = {                                   # 80 MHz blocks: label → (low MHz, high MHz, DFS?); DFS is a fallback
    "36-48": (5170, 5250, False), "52-64": (5250, 5330, True), "100-112": (5490, 5570, True),
    "116-128": (5570, 5650, True), "132-144": (5650, 5730, True), "149-161": (5735, 5815, False),
}
MIN_POWER_DBM = 20                             # full power: ≥ 100 mW (EU 36-48: 23 dBm, EU 149-161: 13-14 dBm)
NOTHING = -100.0


def run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def iface():
    if os.environ.get("WIFI_IFACE"):
        return os.environ["WIFI_IFACE"]
    out = run(["iw", "dev"]).stdout
    names = re.findall(r"Interface (\S+)\n(?:.*\n)*?\s+type managed", out)
    if not names:
        sys.exit("no managed Wi-Fi interface found")
    return names[0]


def scan_once(dev):
    for _ in range(5):                         # "Device or resource busy" while the card is scanning by itself
        r = run(["iw", "dev", dev, "scan"])
        if r.returncode == 0:
            return parse(r.stdout)
        time.sleep(5)
    raise RuntimeError(f"iw scan failed: {r.stderr.strip()}")


def parse(text):
    nets, cur = {}, None
    for line in text.splitlines():
        m = re.match(r"BSS ([0-9a-f:]{17})", line)
        if m:
            cur = nets.setdefault(m.group(1), {"bssid": m.group(1), "ssid": "", "freq": 0.0, "signal": NOTHING, "second": 0})
            continue
        if cur is None:
            continue
        s = line.strip()
        if s.startswith("freq:"):
            cur["freq"] = float(s.split()[1])
        elif s.startswith("signal:"):
            cur["signal"] = float(s.split()[1])
        elif s.startswith("SSID:"):
            cur["ssid"] = s[5:].strip()
        elif s.startswith("* secondary channel offset:"):
            cur["second"] = {"above": 1, "below": -1}.get(s.split(":")[1].strip(), 0)
    return nets


def merge(*scans):
    out = {}
    for nets in scans:
        for b, n in nets.items():
            if b not in out or n["signal"] > out[b]["signal"]:
                out[b] = n
    return list(out.values())


def own_ssid(dev):
    m = re.search(r"SSID: (.*)", run(["iw", "dev", dev, "link"]).stdout)
    return m.group(1).strip() if m else None


def dbm_sum(powers):
    mw = sum(10 ** (p / 10) * w for p, w in powers if w > 0)
    return round(10 * math.log10(mw), 1) if mw > 0 else NOTHING


def reg_rules():
    """The country's rules from `iw reg get` (first section: the country the system uses), as
    [(low MHz, high MHz, max dBm, DFS?)], or [] if there are none to read."""
    rules = []
    for line in run(["iw", "reg", "get"]).stdout.split("phy#")[0].splitlines():
        m = re.match(r"\s*\((\d+) - (\d+) @ \d+\), \([^,]+, (\d+)\)", line)
        if m:
            rules.append((int(m.group(1)), int(m.group(2)), int(m.group(3)), "DFS" in line))
    return rules


def candidates_5(rules):
    """80 MHz blocks the router can use at full power without radar detection."""
    if not any(lo < 5900 and hi > 5000 for lo, hi, _, _ in rules):
        return [k for k, (_, _, dfs) in BLOCKS_5.items() if not dfs]
    cands = []
    for label, (lo, hi, _) in BLOCKS_5.items():
        rule = next((r for r in rules if r[0] <= lo and hi <= r[1]), None)   # not covered = not allowed here
        if rule and not rule[3] and rule[2] >= MIN_POWER_DBM:
            cands.append(label)
    return cands


def ch24(freq):
    return round((freq - 2407) / 5)


def interference_24(others, channel):
    powers, count = [], 0
    for n in others:
        segments = [ch24(n["freq"])] + ([ch24(n["freq"]) + 4 * n["second"]] if n["second"] else [])
        w = max(max(0.0, 1 - abs(seg - channel) * 5 / 20) for seg in segments)
        if w > 0:
            powers.append((n["signal"], w))
            count += 1
    return dbm_sum(powers), count


def block_5(freq):
    return next((k for k, (lo, hi, _) in BLOCKS_5.items() if lo <= freq < hi), None)


def write(lines):
    os.makedirs(TEXTFILE_DIR, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=TEXTFILE_DIR, prefix=".wifi_scan.")
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(lines) + "\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, OUT)                       # atomic: node_exporter never reads a half-written file


def main():
    now = int(time.time())
    head = ["# HELP wifi_scan_last_run_timestamp_seconds Last Wi-Fi neighbourhood scan.",
            "# TYPE wifi_scan_last_run_timestamp_seconds gauge", f"wifi_scan_last_run_timestamp_seconds {now}",
            "# HELP wifi_scan_success 1 if the last scan worked.", "# TYPE wifi_scan_success gauge"]
    try:
        dev = iface()
        nets = merge(scan_once(dev), (time.sleep(3), scan_once(dev))[1])
        ssid = own_ssid(dev)
        own = [n for n in nets if ssid and n["ssid"] == ssid]
        others = [n for n in nets if n not in own]
    except Exception as e:  # noqa: BLE001 - any failure is reported as a metric
        write(head + ["wifi_scan_success 0"])
        sys.exit(f"wifi scan failed: {e}")

    m = head + ["wifi_scan_success 1",
                "# HELP wifi_scan_networks Other networks heard, per band.", "# TYPE wifi_scan_networks gauge"]
    m.append(f'wifi_scan_networks{{band="2.4GHz"}} {sum(1 for n in others if n["freq"] < 3000)}')
    m.append(f'wifi_scan_networks{{band="5GHz"}} {sum(1 for n in others if 5000 < n["freq"] < 5900)}')
    rows = {k: [] for k in ("interference", "networks", "candidate", "own", "own_signal", "own_block",
                            "own_block_networks", "best", "ok")}

    # 2.4 GHz
    own24 = next((n for n in own if n["freq"] < 3000), None)
    cur24 = ch24(own24["freq"]) if own24 else None
    scores = {}
    for c in sorted(set(CANDIDATES_24 + ([cur24] if cur24 else []))):
        dbm, cnt = interference_24([n for n in others if n["freq"] < 3000], c)
        scores[c] = dbm
        rows["interference"].append(f'wifi_scan_channel_interference_dbm{{band="2.4GHz",channel="{c}"}} {dbm}')
        rows["networks"].append(f'wifi_scan_channel_networks{{band="2.4GHz",channel="{c}"}} {cnt}')
    best24 = min(CANDIDATES_24, key=lambda c: scores[c])
    rows["best"].append(f'wifi_scan_best_channel{{band="2.4GHz"}} {best24}')
    if own24:
        rows["own"].append(f'wifi_scan_own_channel{{band="2.4GHz"}} {cur24}')
        rows["own_signal"].append(f'wifi_scan_own_signal_dbm{{band="2.4GHz"}} {own24["signal"]}')
        rows["ok"].append(f'wifi_scan_own_channel_ok{{band="2.4GHz"}} {int(scores[cur24] <= scores[best24] + MARGIN_DB)}')

    # 5 GHz (80 MHz blocks)
    own5 = next((n for n in own if 5000 < n["freq"] < 5900), None)
    cands5 = candidates_5(reg_rules())
    scores5 = {}
    for label in BLOCKS_5:
        inside = [n for n in others if block_5(n["freq"]) == label]
        scores5[label] = dbm_sum([(n["signal"], 1.0) for n in inside])
        rows["interference"].append(f'wifi_scan_channel_interference_dbm{{band="5GHz",channel="{label}"}} {scores5[label]}')
        rows["networks"].append(f'wifi_scan_channel_networks{{band="5GHz",channel="{label}"}} {len(inside)}')
        rows["candidate"].append(f'wifi_scan_channel_candidate{{band="5GHz",channel="{label}"}} {int(label in cands5)}')
    best5 = min(cands5, key=lambda k: scores5[k]) if cands5 else None
    if best5:
        rows["best"].append(f'wifi_scan_best_channel{{band="5GHz"}} {best5.split("-")[0]}')
    b = own5 and block_5(own5["freq"])
    if own5:
        rows["own"].append(f'wifi_scan_own_channel{{band="5GHz"}} {round((own5["freq"] - 5000) / 5)}')
        rows["own_signal"].append(f'wifi_scan_own_signal_dbm{{band="5GHz"}} {own5["signal"]}')
    if b:
        rows["own_block"].append(f'wifi_scan_own_block_interference_dbm{{band="5GHz"}} {scores5[b]}')
        rows["own_block_networks"].append(f'wifi_scan_own_block_networks{{band="5GHz"}} {sum(1 for n in others if block_5(n["freq"]) == b)}')
        ok5 = b in cands5 and scores5[b] <= scores5[best5] + MARGIN_DB
        rows["ok"].append(f'wifi_scan_own_channel_ok{{band="5GHz"}} {int(ok5)}')

    meta = {
        "interference": ("wifi_scan_channel_interference_dbm", "Other networks' power on a channel (2.4 GHz) or 80 MHz block (5 GHz), overlap-weighted; -100 = none."),
        "networks": ("wifi_scan_channel_networks", "Other networks overlapping the channel or block."),
        "candidate": ("wifi_scan_channel_candidate", f"1 if the block is a candidate: no DFS and allowed at >= {MIN_POWER_DBM} dBm here."),
        "own": ("wifi_scan_own_channel", "The home router's primary channel."),
        "own_signal": ("wifi_scan_own_signal_dbm", "The home router's signal at the server."),
        "own_block": ("wifi_scan_own_block_interference_dbm", "Other networks' power inside the router's 80 MHz block; -100 = none."),
        "own_block_networks": ("wifi_scan_own_block_networks", "Other networks inside the router's 80 MHz block."),
        "best": ("wifi_scan_best_channel", "Quietest candidate channel (2.4 GHz: 1/6/11; 5 GHz: first channel of the quietest candidate block)."),
        "ok": ("wifi_scan_own_channel_ok", f"1 if the router's channel is a candidate within {MARGIN_DB:g} dB of the quietest one."),
    }
    for key, (name, help_) in meta.items():
        if rows[key]:
            m += [f"# HELP {name} {help_}", f"# TYPE {name} gauge"] + rows[key]
    write(m)
    print(f"ok: 2.4 GHz own={cur24} best={best24} scores={scores}; 5 GHz own={b} candidates={cands5} best={best5}")


if __name__ == "__main__":
    main()
