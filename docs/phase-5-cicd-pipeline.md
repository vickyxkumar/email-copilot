# Phase 5 — CI/CD Pipeline and Deployment

## What this phase does

Automates testing, building, and deploying the Email Copilot backend so
that every push to `main` is automatically tested and deployed to production
without manual intervention. Introduces persistent storage so ChromaDB
data, Gmail tokens, and history state survive container restarts and
deployments.

**Input:** a `git push origin main`
**Output:** tested, containerised, deployed app running on Fly.io with
persistent data intact

---

## Files added in this phase

```
email-copilot/
├── Dockerfile                      Multi-stage container build
├── .dockerignore                   Keeps secrets + cache out of image
├── startup.sh                      Token reconstruction + uvicorn start
├── fly.toml                        Fly.io app configuration
└── .github/
    └── workflows/
        ├── ci.yml                  CI — runs on every push
        └── cd.yml                  CD — deploys on push to main
```

---

## The full pipeline flow

```
Developer pushes to any branch
        ↓
GitHub Actions — ci.yml
  ├── python -m tests.test_ingestion   (mocked, fast)
  ├── python -m tests.test_retrieval   (mocked, fast)
  ├── router classification tests      (pure Python, instant)
  └── docker build + boot verify       (confirms Dockerfile is valid)
        ↓ all pass
Push to main only
        ↓
GitHub Actions — cd.yml
  ├── flyctl deploy --remote-only      (builds on Fly.io servers)
  └── GET /health → 200 check          (confirms deployment is live)
        ↓
Fly.io machine running in Tokyo (nrt)
  └── Persistent volume /data
      ├── chroma_data/                 ChromaDB — all ingested chunks
      ├── gmail_history.json           last historyId + watch expiry
      └── token.json                   OAuth access + refresh tokens
```

---

## Why each tool was chosen

### Fly.io over Hugging Face / Railway / Heroku

| Requirement | Why Fly.io wins |
|---|---|
| Always-on (no sleep) | `auto_stop_machines = false` — critical for Gmail webhook |
| Persistent storage | Native volumes, mounted at `/data` |
| Always HTTPS | Fly.io handles TLS termination automatically |
| Tokyo region | `nrt` region — low latency for your Gmail account |
| Free tier | Stays awake on free tier unlike HF Spaces |
| Docker native | Reads your Dockerfile directly |

Hugging Face Spaces was specifically ruled out because its free tier puts
apps to sleep after inactivity. A sleeping server misses Pub/Sub webhook
deliveries — Gmail retries a few times then gives up, silently dropping
emails from the ingestion pipeline.

### Multi-stage Dockerfile

```
Stage 1 (builder)    Stage 2 (runtime)
─────────────────    ─────────────────
python:3.13-slim     python:3.13-slim
gcc, build-essential (not copied)
pip install all deps
/opt/venv  ────────→ /opt/venv  (only the venv, not the build tools)
                     /app/      (your code)
                     /data/     (mount point for persistent volume)
```

sentence-transformers pulls in PyTorch (~800MB). The multi-stage build
keeps gcc and pip out of the runtime image — smaller, faster, more secure.

### startup.sh — file secret reconstruction

Secrets like `token.json` and `credentials.json` cannot be baked into the
Docker image (security risk) or stored as plain environment variables
(they are JSON files, not strings). The solution:

```bash
# Encode once locally
fly secrets set GOOGLE_TOKEN_B64=$(python -c "
    import base64
    print(base64.b64encode(open('token.json','rb').read()).decode())
")
```

`startup.sh` decodes them back to files on the persistent volume at every
container start:

```sh
echo "$GOOGLE_TOKEN_B64" | base64 -d > /data/token.json
```

This means token.json survives deployments (it's on the volume) and is
never visible in the Docker image or CI logs.

---

## Persistent volume — what lives where

```
Before this phase           After this phase
─────────────────           ────────────────
storage/chroma_data/        /data/chroma_data/       (volume, survives restarts)
gmail_history.json          /data/gmail_history.json (volume, survives restarts)
token.json                  /data/token.json         (volume, reconstructed by startup.sh)
```

The only config change needed: three environment variables in `fly.toml`:

```toml
[env]
  CHROMA_DB_PATH       = "/data/chroma_data"
  GMAIL_HISTORY_FILE   = "/data/gmail_history.json"
  GOOGLE_TOKEN_FILE    = "/data/token.json"
```

All Phase 1-4 code reads these paths from environment variables — zero
code changes needed to support persistent storage.

---

## CI pipeline in detail (ci.yml)

### Triggers
- Every push to any branch
- Every pull request targeting `main`

### Jobs

**Job 1: test**
```
1. Checkout code
2. Set up Python 3.13 with pip cache
3. pip install -r requirements.txt
4. Create fixture files (thread_01.txt through thread_04.txt)
   WHY: .dockerignore excludes fixtures from the image but CI needs them
5. python -m tests.test_ingestion    → 10 tests, mocked embeddings
6. python -m tests.test_retrieval    → 18 tests, mocked embeddings
7. Router classification tests       → 7 inline assertions, no deps
```

**Job 2: docker** (runs only after job 1 passes)
```
1. docker build → confirms Dockerfile syntax and layer caching
2. docker run with dummy env vars → confirms app boots without crashing
3. curl http://localhost:8000/ → confirms root endpoint responds
4. docker stop → clean up
```

### What CI does NOT run
`test_ai.py` is excluded from CI because it makes real OpenAI API calls.
Run it manually before any release:
```bash
python -m tests.test_ai
```
Cost per full run: ~$0.01 with gpt-4o-mini.

---

## CD pipeline in detail (cd.yml)

### Trigger
Push to `main` only (not feature branches).

### Flow
```
flyctl deploy --remote-only
```
`--remote-only` means the Docker build happens on Fly.io's own build
servers, not inside the GitHub Actions runner. This avoids RAM limits
on GitHub's free runners when building large images (sentence-transformers
+ PyTorch is ~1.5GB uncompressed).

After deploy, the pipeline polls `/health` every 5 seconds for up to 60
seconds, confirming:
- Container started
- ChromaDB connected
- Gmail authenticated

A non-200 health response fails the CD job and alerts via GitHub's
notification system.

---

## Setup — one-time steps

### 1. Install Fly.io CLI and create app
```bash
# Install (Windows)
powershell -Command "iwr https://fly.io/install.ps1 -useb | iex"

fly auth login
fly apps create email-copilot

# Create persistent volume (3GB, Tokyo region)
fly volumes create email_copilot_data --size 3 --region nrt
```

### 2. Upload secrets
```bash
fly secrets set OPENAI_API_KEY=sk-...
fly secrets set WEBHOOK_VERIFY_TOKEN=your-secret
fly secrets set PUBSUB_PROJECT_ID=your-project-id
fly secrets set PUBSUB_TOPIC_NAME=gmail-notifications

# File secrets (Windows PowerShell)
fly secrets set GOOGLE_TOKEN_B64=$(python -c "import base64; print(base64.b64encode(open('token.json','rb').read()).decode())")
fly secrets set GOOGLE_CREDS_B64=$(python -c "import base64; print(base64.b64encode(open('credentials.json','rb').read()).decode())")
```

### 3. Add FLY_API_TOKEN to GitHub
```bash
fly auth token    # copy the output
```
GitHub repo → Settings → Secrets → Actions → New secret:
- Name: `FLY_API_TOKEN`
- Value: the token

### 4. Set up branch protection
GitHub repo → Settings → Branches → Add rule for `main`:
- Require status checks: `Run fast test suite`, `Build Docker image`
- Require branches to be up to date before merging

### 5. First manual deploy
```bash
fly deploy
fly logs     # watch startup output
```

### 6. Update Pub/Sub webhook URL
```
https://email-copilot.fly.dev/gmail/webhook?token=YOUR_WEBHOOK_VERIFY_TOKEN
```

---

## After setup — the daily workflow

```bash
# feature development
git checkout -b feature/my-change
# ... make changes ...
git push origin feature/my-change
# CI runs automatically — check GitHub Actions tab

# merge to main
git checkout main
git merge feature/my-change
git push origin main
# CI runs → CD runs → deployed automatically
```

---

## Monitoring after deploy

```bash
fly logs                    # live log stream
fly status                  # machine status
fly ssh console             # SSH into the running container

# Check the app directly
curl https://email-copilot.fly.dev/health
curl https://email-copilot.fly.dev/gmail/status
```

---

## Known limitations (addressed in future phases)

| Limitation | Phase |
|---|---|
| Single user only — one OAuth token, one Gmail account | Phase 6 (multi-user) |
| No rate limiting — any caller can hit /analyze on your bill | Phase 6 (API auth) |
| Gmail watch renewal still manual (7-day expiry) | Phase 6 (scheduler) |
| `--workers 1` limits concurrency due to ChromaDB file locking | Phase 6 (Pinecone swap) |
| No structured logging — print() statements only | Phase 6 |
| test_ai not in CI — real API calls excluded | Future |

---

## What comes next — Phase 6 (multi-user + security)

Phase 6 adds the infrastructure needed to open the system beyond a single
user:

- Per-user OAuth token storage (database, not a single file)
- API key authentication on every endpoint (stops unauthorized callers)
- Rate limiting per user
- Automated Gmail watch renewal via a scheduler
- Structured logging (replace print() with a proper logger)
- Swap ChromaDB for Pinecone to remove the single-worker constraint