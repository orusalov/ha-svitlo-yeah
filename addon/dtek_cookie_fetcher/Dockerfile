# DTEK Cookie Fetcher — HA local add-on
#
# Supported platforms: linux/aarch64 (Raspberry Pi 4/5), linux/amd64
#
# The add-on is installed via Home Assistant Settings → Add-ons → … → Install
# from local folder.  It is built automatically by the HA supervisor.
#
# Manual build / test outside HA:
#   docker build -t dtek-cookie-fetcher .
#   docker run --rm \
#     -p 8099:8099 \
#     -v dtek-data:/data \
#     -v $(pwd)/share:/share \
#     dtek-cookie-fetcher

FROM python:3.12-slim

# ── System packages ───────────────────────────────────────────────────────────
# Xvfb provides the virtual X11 display needed by headed Chromium.
# playwright install-deps handles all Chromium system deps (arch-aware).
RUN apt-get update && apt-get install -y --no-install-recommends \
        xvfb \
        x11-utils \
        fonts-liberation \
        fonts-noto \
    && rm -rf /var/lib/apt/lists/*

# ── Python deps ───────────────────────────────────────────────────────────────
RUN pip install --no-cache-dir playwright playwright-stealth aiohttp

# ── Chromium browser ──────────────────────────────────────────────────────────
# Use python3 -m playwright (not bare `playwright`) — the CLI shim may not be
# in PATH in all base images, but the module is always importable after pip.
# install-deps: installs OS packages for Chromium (arch-aware, runs apt).
# install:      downloads the matching Chromium binary (~200 MB on arm64).
RUN python3 -m playwright install-deps chromium
RUN python3 -m playwright install chromium

# ── App ───────────────────────────────────────────────────────────────────────
WORKDIR /app
COPY run.sh   /app/run.sh
COPY fetcher.py /app/fetcher.py
RUN chmod +x /app/run.sh

# /data  — HA supervisor mounts this; contains options.json + browser profile
# /share — HA shared volume; cookies JSON is written here
VOLUME ["/data", "/share"]

CMD ["/app/run.sh"]
