#!/bin/sh
# Starts the virtual screen, the VNC/noVNC viewer (localhost only) and Chromium as an ordinary browser.
# The script (bot.py) attaches to Chromium over the DevTools port only while it works; the browser isn't launched
# by an automation framework. If Chromium exits (window closed in noVNC), the container restarts.
set -eu
export DISPLAY=:99
PROFILE=/data/profile
mkdir -p "$PROFILE" /data/state
rm -f "$PROFILE"/Singleton*                 # stale locks after an unclean stop

Xvfb :99 -screen 0 1366x900x24 -nolisten tcp >/dev/null 2>&1 &
sleep 1
# VNC and noVNC listen on 127.0.0.1 only: open them through an SSH tunnel (docs/devices/groceries.md).
x11vnc -display :99 -localhost -rfbport 5900 -forever -shared -nopw -quiet >/dev/null 2>&1 &
websockify --web /usr/share/novnc 127.0.0.1:6080 127.0.0.1:5900 >/dev/null 2>&1 &
# HTTP API for Home Assistant (127.0.0.1:8099); restarted if it dies. It attaches to Chromium only per request.
(while true; do python3 /app/bot.py serve; sleep 5; done) &

CHROME=$(ls -d /ms-playwright/chromium-*/chrome-linux64/chrome | head -n 1)
# --no-sandbox: Chromium's sandbox needs user namespaces, which Docker's default profile blocks; the browser opens
# one shop only. DevTools on 127.0.0.1: whoever reaches it controls the logged-in browser, so never expose it.
# --disable-field-trial-config: no built-in feature experiments (this build's test config passes the JavaScript engine
# a flag it doesn't know, printed on every page); Playwright starts its browsers the same way.
exec "$CHROME" \
  --user-data-dir="$PROFILE" \
  --remote-debugging-address=127.0.0.1 --remote-debugging-port=9222 \
  --no-sandbox --disable-dev-shm-usage \
  --disable-field-trial-config \
  --no-first-run --no-default-browser-check \
  --lang=en-GB --window-position=0,0 --window-size=1366,900 \
  --disk-cache-size=52428800 \
  "${START_URL:-about:blank}"
