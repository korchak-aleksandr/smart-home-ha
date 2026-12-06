# Grocery bot: an ordinary Chromium with a persistent profile, a virtual screen you can open in a browser (noVNC),
# and a script that drives the open browser over the DevTools protocol. Guide: docs/devices/groceries.md
FROM mcr.microsoft.com/playwright/python:v1.65.2-noble

# x11vnc + noVNC: look at the bot's screen to pass the shop's human check or log in (SMS code).
RUN apt-get update \
 && apt-get install -y --no-install-recommends x11vnc novnc websockify \
 && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir --break-system-packages playwright==1.65.2

COPY entrypoint.sh bot.py /app/
USER pwuser
ENTRYPOINT ["/app/entrypoint.sh"]
