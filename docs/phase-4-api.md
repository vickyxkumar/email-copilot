# Phase 4 — API Layer and Gmail Integration

## What this phase does

Wraps the entire Phase 1-3 pipeline in FastAPI endpoints, and adds a
real-time Gmail integration that automatically ingests new emails the
moment they arrive — no polling, no manual upload.

**Input:** HTTP requests (from Chrome extension, curl, or Swagger UI)
and Gmail push notifications (from Google Cloud Pub/Sub)
**Output:** JSON responses + automatic ingestion of new Gmail messages

---

## Files built in this phase

```
api/
├── models.py         Pydantic request/response schemas for all 5 endpoints
├── dependencies.py    Shared singleton instances (store, pipeline, analyzer, etc.)
├── routes.py          5 thin HTTP endpoints
└── main.py            FastAPI app — CORS, lifespan, router mounting

gmail/
├── gmail_auth.py       OAuth2 — login, token refresh, watch management
├── gmail_client.py     Gmail API wrapper — fetch messages, list history
├── gmail_normalizer.py Gmail message → RFC 2822 raw text
├── history_store.py    Persist last historyId + watch expiry to disk
└── gmail_webhook.py     Pub/Sub receiver — triggers ingestion automatically
```

---

## Two integrated systems

### System A — REST API (manual/extension-driven)

```
Chrome extension or curl
        ↓
POST /ingest    → IngestionPipeline.ingest_thread()
POST /analyze   → EmailAnalyzer.analyze_text() / analyze_thread()
POST /reply     → EmailResponder.draft_reply_from_text() / draft_reply()
POST /ask       → EmailResponder.answer_from_text() / answer_question()
GET  /health    → system status
```

### System B — Gmail push notifications (automatic)

```
New email arrives in Gmail
        ↓
Gmail publishes to Pub/Sub topic
        ↓
Pub/Sub pushes POST to /gmail/webhook
        ↓
Webhook decodes notification → gets new historyId
        ↓
GmailClient.get_new_messages(since_history_id)
        ↓
GmailNormalizer.normalize_thread() → raw RFC 2822 text
        ↓
IngestionPipeline.ingest_thread()  ← same Phase 1 pipeline, unchanged
        ↓
HistoryStore.set_history_id()  ← saved only after success
```

Both systems converge on the same `IngestionPipeline` — the Gmail layer
is just an automatic trigger for the exact same ingestion code built in
Phase 1. Zero changes were made to Phase 1-3 to support Gmail.

---

## Why historyId instead of polling

Gmail does not support "check every N seconds for new mail" efficiently.
Instead it maintains a continuous event log, and every change (new message,
label change, deletion) gets a `historyId` — a strictly increasing cursor.

```
historyId 8850 → email opened
historyId 8855 → label changed
historyId 8859 → new email received        ← what we care about
historyId 8862 → another email received
```

When a notification arrives, we call:

```python
gmail.users().history().list(startHistoryId=last_saved_id)
```

This returns every event between our last known position and now — even
if the server was offline for hours, one call catches up on everything.
This is why `get_new_messages()` is built as a generator with pagination
support — a busy inbox could have 50+ events in one catch-up call.

---

## Key design decisions in the Gmail layer

### Save historyId only after successful ingestion

```python
# webhook flow — simplified
events = client.get_new_messages(since_history_id=last_id)
for event in events:
    normalize_and_ingest(event)      # if this crashes...
history_store.set_history_id(new_id) # ...this line never runs
```

If the server crashes mid-ingestion, the next webhook call re-processes
the same range. Because ingestion uses `upsert()` (Phase 1, Decision 4),
re-processing is always safe — no duplicate chunks are ever created.

### Deduplicate by thread, not by message

A burst of 3 replies to one thread triggers 3 separate history events,
but they all share the same `thread_id`. The webhook deduplicates by
`thread_id` before calling the normalizer — one full-thread fetch and
one `ingest_thread()` call, not three redundant ones.

### Background tasks for the webhook response

Google Pub/Sub requires an HTTP 200 within 10 seconds or it retries the
delivery. Ingestion (embedding + ChromaDB writes) can occasionally take
longer than that for large threads. The webhook returns 200 immediately
and processes ingestion in a FastAPI `BackgroundTask` afterward.

### Always return 200, even on errors

Pub/Sub retries on any non-2xx response. A malformed payload, an invalid
token, or a decode failure all still return HTTP 200 — the error is
logged server-side instead. This prevents Pub/Sub from retrying forever
on a permanently malformed message.

---

## OAuth2 and token lifecycle

```
First run
  → opens browser → user logs in → token.json created

Every run after
  → loads token.json
  → if expired but has refresh_token → silently refreshes
  → if no valid token at all → browser login again
```

Scopes requested are read-only:
```
gmail.readonly   — read emails, list history, set up watch
pubsub           — required for gmail.watch() to publish to your topic
```

No send or modify permissions are requested — the system only reads.

---

## Gmail watch lifecycle

`gmail.users().watch()` expires after exactly 7 days. After that, Gmail
silently stops sending push notifications — no error, just silence.

```python
history_store.is_watch_expiring_soon(within_hours=24)
```

This check should run periodically (e.g. a daily cron job or a startup
check) so the watch is renewed before it lapses. `POST /gmail/watch/start`
can be called manually or wired into a scheduler later.

---

## API layer details

### The Repository-style two-mode pattern

`/analyze`, `/reply`, and `/ask` all accept either `raw_text` or
`thread_id`:

```
raw_text provided  → direct mode, no retrieval, works without ingestion
thread_id only     → RAG mode, uses ChromaDB, requires prior ingestion
```

This mirrors the two-mode design already built into `analyzer.py` and
`responder.py` in Phase 3 — the routes layer is a thin pass-through, not
a place where new logic was added.

### Dependency injection avoids duplicate connections

```python
@lru_cache(maxsize=None)
def get_store() -> ChromaStore:
    return ChromaStore(persist_directory=CHROMA_DB_PATH)
```

Every route requests `Depends(dep_store)` rather than creating its own
`ChromaStore()`. Without this, every HTTP request would open a new
ChromaDB connection, triggering file-lock conflicts. `lru_cache` ensures
exactly one instance for the lifetime of the server process.

### Startup warms every singleton before the first request

```python
@asynccontextmanager
async def lifespan(app: FastAPI):
    store     = get_store()
    pipeline  = get_pipeline()
    ...
    yield
```

Calling each `get_*()` function during startup means the embedding model
loads once at boot, not on the first user request. The first real API
call is fast because all the slow initialization already happened.

---

## Running and testing

### Start the stack

```bash
# Terminal 1 — expose your server publicly
ngrok http 8000

# Terminal 2 — run the API
uvicorn api.main:app --reload --port 8000
```

### Manual endpoint testing

Swagger UI at `http://localhost:8000/docs` — every endpoint documented
and testable directly from the browser.

```bash
curl http://localhost:8000/health
curl -X POST http://localhost:8000/gmail/watch/start
curl http://localhost:8000/gmail/status
```

### Real Gmail end-to-end test — verified working

1. ngrok exposes local server → public HTTPS URL
2. Pub/Sub subscription points to `{ngrok_url}/gmail/webhook?token=...`
3. Server starts, authenticates, and ngrok begins receiving traffic
4. `POST /gmail/watch/start` activates push notifications and saves
   expiration to `gmail_history.json`
5. A real email sent to the watched Gmail account triggers, within
   seconds:
   ```
   [Webhook] Notification for ... historyId=XXXX
   [Webhook] Found 1 new message event(s)
   [Webhook] Ingested thread ...: 1 emails, N chunks created
   [HistoryStore] historyId updated: 8859 → XXXX
   ```
6. `GET /health` shows `chunks_in_store` incremented

This full loop — real inbox to searchable ChromaDB chunks with zero
manual steps — was tested and confirmed working.

---

## Known limitations (addressed in future phases)

| Limitation | Notes |
|---|---|
| Single user only | OAuth token is for one Gmail account. Multi-user needs per-user token storage |
| Watch renewal is manual | `is_watch_expiring_soon()` exists but nothing calls it on a schedule yet |
| No retry queue for failed ingestion | A permanently failing thread is logged but not retried automatically |
| Attachments still not parsed | Gmail normalizer extracts body text only |
| CORS wide open in dev | `ALLOWED_ORIGINS=*` must be restricted to the extension ID before production |

---

## What comes next — Phase 5 (Chrome Extension)

Phase 5 builds the browser extension that calls these exact endpoints:

```
Extension opens Gmail
        ↓
Content script reads the open email's thread_id from the page
        ↓
Calls POST /analyze with thread_id  → shows summary + action items
Calls POST /ask with a typed question → shows grounded answer
Calls POST /reply with instructions  → shows draft, user can edit and send
```

Because ingestion now happens automatically via the Gmail webhook, the
extension never needs to call `/ingest` itself — by the time the user
opens an email, it's likely already searchable in ChromaDB.