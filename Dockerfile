# ── Dockerfile ────────────────────────────────────────────────────────
# Multi-stage build:
#   Stage 1 (builder) — install dependencies into a venv
#   Stage 2 (runtime) — copy only what's needed, no build tools
#
# WHY MULTI-STAGE?
# sentence-transformers pulls in torch which is ~800MB.
# Keeping build tools out of the runtime image keeps it smaller and
# more secure — no pip, no gcc, no compiler in production.
# ──────────────────────────────────────────────────────────────────────

# ── Stage 1: builder ──────────────────────────────────────────────────
FROM python:3.13-slim AS builder

WORKDIR /build

# Install build dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    gcc \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements first — Docker caches this layer if requirements.txt
# hasn't changed, so rebuilds are fast when only code changes.
COPY requirements.txt .

# Install into an isolated venv so Stage 2 can copy it cleanly
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

RUN pip install --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt


# ── Stage 2: runtime ──────────────────────────────────────────────────
FROM python:3.13-slim AS runtime

WORKDIR /app

# Runtime system deps only — no build tools
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Copy the venv from builder
COPY --from=builder /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# Copy application code
COPY . .

# ── Persistent volume mount point ─────────────────────────────────────
# Fly.io will mount a persistent volume at /data.
# ChromaDB, gmail_history.json, and token.json all live here so they
# survive container restarts and deployments.
RUN mkdir -p /data

# ── Environment defaults ───────────────────────────────────────────────
# These are overridden by real values injected at runtime via Fly.io
# secrets / GitHub Actions secrets. Never hardcode real values here.
ENV CHROMA_DB_PATH=/data/chroma_data \
    GMAIL_HISTORY_FILE=/data/gmail_history.json \
    GOOGLE_TOKEN_FILE=/data/token.json \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# ── Port ───────────────────────────────────────────────────────────────
EXPOSE 8000

# ── Health check ──────────────────────────────────────────────────────
# Fly.io uses this to know when the container is ready and to detect
# crashes. /health is your existing endpoint.
HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 \
    CMD curl -f http://localhost:8000/health || exit 1

# ── Entrypoint ────────────────────────────────────────────────────────
# startup.sh reconstructs token.json + credentials.json from base64
# env vars before handing off to uvicorn.
COPY startup.sh /app/startup.sh
RUN chmod +x /app/startup.sh

CMD ["/app/startup.sh"]