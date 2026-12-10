#!/usr/bin/env bash
# Entrypoint for the DTEK Cookie Fetcher add-on.
# Starts Xvfb on :99, then runs fetcher.py.
set -euo pipefail

# ── Directories ───────────────────────────────────────────────────────────────
mkdir -p /data/browser-profile
mkdir -p /share/svitlo_yeah

# ── Virtual display ───────────────────────────────────────────────────────────
Xvfb :99 -screen 0 1280x900x24 -nolisten tcp -ac &
XVFB_PID=$!

# Give Xvfb time to initialise before Chromium tries to connect
sleep 2

export DISPLAY=:99
echo "[run.sh] Xvfb started (PID ${XVFB_PID}), DISPLAY=${DISPLAY}"

# ── Fetcher ───────────────────────────────────────────────────────────────────
# exec replaces the shell process so that SIGTERM from the supervisor
# reaches Python directly (clean shutdown).
exec python3 /app/fetcher.py
