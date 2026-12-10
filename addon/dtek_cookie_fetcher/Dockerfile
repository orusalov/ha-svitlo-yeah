# DTEK Cookie Fetcher — HA local add-on
#
# Supported platforms: linux/aarch64 (Raspberry Pi 4/5), linux/amd64
#
# Uses the SYSTEM Chromium from apt instead of Playwright's bundled binary.
# This avoids the `playwright install-deps` failures that occur in the HA
# Supervisor build environment and produces a smaller image (~80 MB vs ~250 MB).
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
# `chromium` pulls in all its own dependencies automatically.
# `xvfb` provides the virtual X11 display for headed (non-headless) mode.
RUN apt-get update && apt-get install -y --no-install-recommends \
        chromium \
        xvfb \
        x11-utils \
        fonts-liberation \
        fonts-noto \
    && rm -rf /var/lib/apt/lists/*

# ── Python deps ───────────────────────────────────────────────────────────────
# PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1 — do not download bundled Chromium;
# we tell Playwright to use the system binary via executable_path instead.
ENV PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1
RUN pip install --no-cache-dir playwright playwright-stealth aiohttp

# ── App ───────────────────────────────────────────────────────────────────────
WORKDIR /app
COPY run.sh    /app/run.sh
COPY fetcher.py /app/fetcher.py
RUN chmod +x /app/run.sh

# /data  — HA supervisor mounts this; contains options.json + browser profile
# /share — HA shared volume; cookies JSON is written here
VOLUME ["/data", "/share"]

CMD ["/app/run.sh"]
