# Email Copilot

An AI email assistant built on a RAG pipeline over Gmail. It summarises
threads, extracts action items, drafts replies, and answers questions about
your inbox — grounded in the actual emails, not in a model's guesses.

Multi-user from the ground up: each account signs in with Google, gets its own
isolated vector collection, and has new mail ingested automatically through
Gmail push notifications.

---

## What it does

| Feature | Endpoint | Description |
|---|---|---|
| **Summarise** | `POST /analyze` | Thread summary plus structured action items (owner, task, deadline) |
| **Draft replies** | `POST /reply` | Context-aware draft, shaped by free-text instructions |
| **Ask questions** | `POST /ask` | Grounded Q&A with source attribution |
| **Auto-ingest** | `POST /gmail/webhook` | New mail flows in via Gmail watch → Pub/Sub, no polling |

A question like *"did Alice confirm the revenue figures?"* retrieves only the
chunks that bear on it and answers from those, citing which senders
contributed. *"Summarise message 4"* skips retrieval entirely and fetches that
message by position. The routing between those two behaviours is the
interesting part — see below.

---

## Architecture

```
                         ┌──────────────────────┐
  Gmail ──watch──▶ Pub/Sub ──push──▶  /gmail/webhook
                         └──────────┬───────────┘
                                    │ per-user Gmail service
                                    ▼
   ingestion/   parse ──▶ chunk ──▶ embed ──▶ ChromaDB (per-user collection)
                                                       │
   retrieval/            embed query ──▶ search ──▶ rerank (3 filters)
                                                       │
   ai/          query router ──▶ context ──▶ gpt-4o-mini ──▶ result
                                                       │
   api/                    FastAPI routes ◀── auth middleware
```

Data flows one direction: `ingestion → storage → retrieval → ai → api`.
Lower layers never import from higher ones.

### Layers

| Folder | Responsibility |
|---|---|
| `ingestion/` | RFC 2822 parsing, hybrid chunking, embedding, pipeline orchestration |
| `storage/` | `VectorStore` abstract base + ChromaDB implementation (Repository Pattern) |
| `retrieval/` | Semantic search and three-filter reranking |
| `ai/` | Query router, thread fetcher, analyzer, responder, prompts |
| `api/` | FastAPI routes and dependency injection |
| `auth/` | Google OAuth flow and session middleware |
| `db/` | SQLAlchemy models and user/session CRUD |
| `gmail/` | OAuth, API client, thread normaliser, webhook receiver |
| `scheduler/` | Background Gmail watch renewal |

---

## Three design decisions worth explaining

### 1. A query router in front of retrieval

Naive RAG embeds the user's question and searches. That breaks on two common
question shapes. *"Briefly explain this email"* embeds close to nothing,
because it describes an action on the thread rather than a fact inside it —
every chunk scores below threshold and the system answers "I could not find
that information" about an email sitting right there. And *"summarise message
4"* is a positional lookup that similarity search handles badly.

`ai/query_router.py` classifies every question first, in strict precedence
order:

```
RECONSTRUCT   "explain from the start", "messages 1 to 5"
              → ordered chunk fetch, no embeddings

DIRECT        "message 4", "the last email", "what did alice say"
              → metadata lookup by position / sender, no embeddings

SIMILARITY    everything else
              → the RAG path, sub-classified narrow / broad / hybrid
```

Order matters. *"Summarise message 4"* contains "summarise", a broad-similarity
signal, so SIMILARITY must be checked last or it misroutes.

There's also a fallback: if the similarity path returns zero results after
reranking, it retries by fetching the whole thread rather than answering with a
non-answer.

### 2. Three-filter reranking

ChromaDB's raw results go through `retrieval/ranker.py` in this order:

1. **Score threshold** — drop anything below `0.35`, where
   `score = 1 - (cosine_distance / 2)`. Weak matches pollute the prompt.
2. **Deduplicate** — keep the best chunk per `(thread_id, email_position)`.
   A long email produces several chunks; only the strongest should reach the model.
3. **Cap** — truncate to 5 results to protect the token budget.

The order is deliberate: thresholding before deduplication means a weak chunk
can't win its email's slot, and capping last means the cut is applied to
already-filtered results.

The router adjusts the inputs — broad questions get `top_k=15, max_results=8`,
narrow ones `top_k=10, max_results=5`.

### 3. Per-user vector isolation

`user.collection_name` is a computed property on the `User` model, derived from
the primary key:

```python
f"email_chunks_{self.id.replace('-', '')}"
```

Each user's emails live in a separate ChromaDB collection rather than a shared
one filtered by `user_id`. The isolation is structural: there is no filter
clause to forget, so no code path can leak one user's mail into another's
results.

---

## Tech stack

**API** — FastAPI, uvicorn
**Vector store** — ChromaDB, behind a `VectorStore` interface so Pinecone can
swap in without touching callers
**Embeddings** — `all-MiniLM-L6-v2` via sentence-transformers (384-dim, runs
locally, no API cost)
**LLM** — OpenAI `gpt-4o-mini`
**User database** — Neon serverless PostgreSQL, SQLAlchemy async + asyncpg
**Auth** — Google OAuth 2.0 with PKCE → opaque session tokens
**Ingestion trigger** — Gmail watch → Google Cloud Pub/Sub → webhook
**CI/CD** — GitHub Actions, Docker

---

## Getting started

### Prerequisites

- Python 3.11+
- A Neon PostgreSQL database ([neon.tech](https://neon.tech), free tier is enough)
- An OpenAI API key
- A Google Cloud project with the Gmail API and Cloud Pub/Sub API enabled
- An OAuth 2.0 **Web application** client (not Desktop app)

### Install

```bash
git clone https://github.com/vickyxkumar/email-copilot.git
cd email-copilot

python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

cp .env.example .env    # then fill it in
```

### Configure

```bash
# Core
OPENAI_API_KEY=sk-...
DATABASE_URL=postgresql://user:pass@ep-xxx.aws.neon.tech/neondb?sslmode=require
CHROMA_DB_PATH=storage/chroma_data

# Google OAuth — must be a "Web application" client
GOOGLE_CLIENT_ID=xxx.apps.googleusercontent.com
GOOGLE_CLIENT_SECRET=
GOOGLE_REDIRECT_URI=http://localhost:8000/auth/callback

# Gmail push
PUBSUB_PROJECT_ID=
PUBSUB_TOPIC_NAME=gmail-notifications
WEBHOOK_VERIFY_TOKEN=

# Session — generate with:
#   python -c "import secrets; print(secrets.token_hex(32))"
SESSION_SECRET_KEY=

# Reranking
RANKER_MIN_SCORE=0.35
RANKER_MAX_RESULTS=5
```

Add `http://localhost:8000/auth/callback` to the authorised redirect URIs on
your OAuth client under **APIs & Services → Credentials**.

### Run

```bash
uvicorn api.main:app --reload --port 8000
```

A healthy start prints:

```
[Startup] Database: connected
[Startup] ChromaDB ready — 0 chunks in default collection
[Startup] Ranker ready — min_score=0.35 max_results=5
[Startup] Starting watch renewal scheduler (every 6h)...
[Startup] API ready.
```

> **`--workers 1` is required.** ChromaDB uses file locking and multiple
> workers corrupt the store. Lifting this constraint is what the planned
> Pinecone migration is for.

### Sign in

Open http://localhost:8000/auth/login, approve the Google consent screen, and
the callback returns your session token as JSON:

```json
{
  "status": "success",
  "access_token": "3D1l3IdG7sbERtEzPKJVg...",
  "user_id": "b1e9ae92-d953-4743-9500-1b8e564f9879",
  "email": "you@gmail.com"
}
```

Use it as `Authorization: Bearer <token>` on every protected endpoint.

### Gmail push notifications

For local development, expose the webhook with ngrok and create a Pub/Sub push
subscription pointing at it. Full walkthrough in
[`docs/pubsub-ngrok-console-setup.md`](docs/pubsub-ngrok-console-setup.md).

```bash
ngrok http 8000
# push endpoint: https://<id>.ngrok-free.app/gmail/webhook?token=<WEBHOOK_VERIFY_TOKEN>
```

---

## API reference

All endpoints except `/auth/login`, `/auth/callback`, `/health` and
`/gmail/webhook` require `Authorization: Bearer <token>`.

### Auth

| Method | Path | Description |
|---|---|---|
| `GET` | `/auth/login` | Redirect to Google consent screen |
| `GET` | `/auth/callback` | Exchange code, upsert user, return session token |
| `GET` | `/auth/me` | Current user profile |
| `POST` | `/auth/logout` | Revoke the current session |

### Core

```bash
# Ingest a thread
curl -X POST http://localhost:8000/ingest \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"raw_text": "From: alice@...", "thread_id": "thread_01"}'

# Summary + action items
curl -X POST http://localhost:8000/analyze \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"thread_id": "thread_01"}'

# Draft a reply
curl -X POST http://localhost:8000/reply \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"thread_id": "thread_01", "instructions": "Keep it under 3 sentences"}'

# Ask a question
curl -X POST http://localhost:8000/ask \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"question": "What is the deadline?", "thread_id": "thread_01"}'
```

`/ask` returns the answer, the senders that contributed context, and
`routing_used` — which of the three mechanisms handled the question:

```json
{
  "success": true,
  "answer": "The deadline is Thursday, before Friday's board meeting.",
  "sources": ["Alice Smith", "Sarah Lee"],
  "routing_used": "similarity_narrow",
  "tokens_used": 847,
  "cost_usd": 0.00013
}
```

Interactive docs at `/docs` once the server is running.

---

## Testing

```bash
python -m tests.test_ingestion    # 10 tests — mocked embeddings, no API calls
python -m tests.test_retrieval    # 18 tests — mocked embeddings, no API calls
python -m tests.test_ai           # 17 tests — real OpenAI calls, ~$0.01
```

CI runs the first two plus router classification assertions on every push.
`test_ai` is excluded because it costs money and model wording varies between
runs — run it manually before a release.

---

## Deployment

The repo ships with a multi-stage `Dockerfile` and GitHub Actions workflows:

- **`ci.yml`** — fast test suite plus a Docker build-and-boot check on every push
- **`cd.yml`** — deploys on merge to `main` after CI passes

Three files must survive restarts, so they live on a mounted volume rather than
in the image:

```
/data/chroma_data/        vector store
/data/token.json          OAuth tokens (decoded from a base64 secret at boot)
/data/credentials.json    OAuth client config
```

`startup.sh` reconstructs the two credential files from base64 environment
variables before launching uvicorn, which keeps secrets out of the image.

Full notes in [`docs/phase5-cicd-deployment.md`](docs/phase5-cicd-deployment.md).

---

## Project structure

```
email-copilot/
├── ai/
│   ├── query_router.py      three-mechanism classifier
│   ├── thread_fetcher.py    DIRECT + RECONSTRUCT executor
│   ├── analyzer.py          summary + action items
│   ├── responder.py         draft replies + Q&A
│   ├── openai_client.py     OpenAI wrapper, cost tracking
│   └── prompts.py           prompt builders
├── api/
│   ├── main.py              app entry point, lifespan, middleware
│   ├── routes.py            endpoints
│   ├── models.py            Pydantic schemas
│   └── dependencies.py      DI — singletons + per-user factories
├── auth/
│   ├── oauth_flow.py        Google OAuth endpoints
│   └── middleware.py        get_current_user dependency
├── db/
│   ├── models.py            User + Session ORM models
│   ├── database.py          async engine, session factory
│   └── user_store.py        CRUD
├── gmail/
│   ├── gmail_auth.py        OAuth, watch setup
│   ├── gmail_client.py      API wrapper
│   ├── gmail_normalizer.py  Gmail JSON → RFC 2822 text
│   └── gmail_webhook.py     Pub/Sub receiver, per-user routing
├── ingestion/
│   ├── parser.py            RFC 2822 parsing, quote stripping
│   ├── chunker.py           hybrid paragraph + sentence-window
│   ├── embedder.py          sentence-transformers wrapper
│   └── pipeline.py          orchestration, incremental detection
├── retrieval/
│   ├── retriever.py         search + context building
│   └── ranker.py            three-filter reranking
├── scheduler/
│   └── watch_renewal.py     background watch renewal
├── storage/
│   ├── vector_store.py      abstract base class
│   └── chroma_store.py      ChromaDB implementation
├── tests/
└── docs/                    phase docs + decision log
```

---

## Documentation

`docs/` holds a phase-by-phase build record and a decision log with 58 entries
covering every architectural choice, the alternatives considered, and the
reasoning:

| File | Covers |
|---|---|
| `decisions.md` | Every architectural decision, with alternatives and rationale |
| `phase1-ingestion.md` | Parsing, chunking, embedding |
| `phase2-retrieval.md` | Search and reranking |
| `phase3-ai.md` | AI layer and the query router |
| `phase4-api.md` | API and Gmail integration |
| `phase5-cicd-deployment.md` | CI/CD and deployment |
| `phase6-multiuser.md` | Auth, user database, per-user isolation |
| `pubsub-ngrok-console-setup.md` | Pub/Sub and ngrok setup |

`CLAUDE.md` is a condensed version for AI coding assistants — architecture,
invariants, and conventions in one file.

---

## Roadmap

- [x] Ingestion pipeline — parse, chunk, embed, store
- [x] Retrieval with three-filter reranking
- [x] AI layer — summarise, extract actions, draft replies, Q&A
- [x] Three-mechanism query router
- [x] REST API with Gmail push ingestion
- [x] CI/CD and containerised deployment
- [x] Multi-user Google OAuth with per-user vector isolation
- [ ] Deployment on an Oracle Cloud VM (systemd, nginx, Certbot)
- [x] Token-by-token answer streaming over SSE
- [ ] Attachment parsing (PDF, images)
- [ ] Hybrid keyword + semantic search for exact-ID lookups
- [ ] Rate limiting and structured logging
- [ ] Chrome extension
- [ ] ChromaDB → Pinecone, lifting the single-worker constraint

---

## Licence

MIT