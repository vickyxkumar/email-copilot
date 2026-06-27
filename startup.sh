#!/bin/sh
# ── startup.sh ────────────────────────────────────────────────────────
# Runs inside the container before uvicorn starts.
# Handles two things that can't live in the Dockerfile:
#   1. Reconstruct token.json from base64 env var (if present)
#   2. Reconstruct credentials.json from base64 env var (if present)
#
# WHY A SEPARATE SCRIPT?
# token.json and credentials.json are secrets — they can't be baked into
# the Docker image. Storing them as base64-encoded Fly.io secrets and
# decoding them at startup is the standard approach for file-based secrets.
#
# HOW TO ENCODE LOCALLY:
#   fly secrets set GOOGLE_TOKEN_B64=$(base64 -w 0 token.json)
#   fly secrets set GOOGLE_CREDS_B64=$(base64 -w 0 credentials.json)
# ──────────────────────────────────────────────────────────────────────

set -e

echo "[Startup] Email Copilot startup script"

# ── Ensure /data directory exists ─────────────────────────────────────
mkdir -p /data

# ── Reconstruct token.json from base64 env var ────────────────────────
if [ -n "$GOOGLE_TOKEN_B64" ]; then
    echo "[Startup] Reconstructing token.json from GOOGLE_TOKEN_B64..."
    echo "$GOOGLE_TOKEN_B64" | base64 -d > "${GOOGLE_TOKEN_FILE:-/data/token.json}"
    echo "[Startup] token.json written to ${GOOGLE_TOKEN_FILE:-/data/token.json}"
else
    echo "[Startup] GOOGLE_TOKEN_B64 not set — using existing token.json if present"
fi

# ── Reconstruct credentials.json from base64 env var ──────────────────
if [ -n "$GOOGLE_CREDS_B64" ]; then
    echo "[Startup] Reconstructing credentials.json from GOOGLE_CREDS_B64..."
    echo "$GOOGLE_CREDS_B64" | base64 -d > "${GOOGLE_CREDENTIALS_FILE:-/data/credentials.json}"
    echo "[Startup] credentials.json written"
else
    echo "[Startup] GOOGLE_CREDS_B64 not set — using existing credentials.json if present"
fi

# ── Start uvicorn ──────────────────────────────────────────────────────
echo "[Startup] Starting uvicorn..."
exec uvicorn api.main:app \
    --host 0.0.0.0 \
    --port 8000 \
    --workers 1 \
    --timeout-keep-alive 75