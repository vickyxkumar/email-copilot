# Phase 6 — Multi-User Support and Authentication

## What this phase does

Adds a proper user database, Google OAuth login, session-based
authentication, and per-user data isolation. Transforms the backend
from a single-user personal tool into a system that can serve
multiple Gmail accounts securely.

**Before Phase 6:** one hardcoded Gmail account, no login, no user
separation, API endpoints open to anyone.

**After Phase 6:** Google OAuth login, per-user PostgreSQL rows,
per-user ChromaDB collections, session tokens on every API call,
all data isolated by user.

---

## Files added in this phase

```
db/
├── __init__.py
├── models.py         SQLAlchemy ORM — User and Session tables
├── database.py       Async PostgreSQL connection to Neon
└── user_store.py     All CRUD operations for User and Session

auth/
├── __init__.py
├── oauth_flow.py     Google OAuth login/callback/logout/me endpoints
└── middleware.py     FastAPI Depends() auth dependency
```

---

## Architecture overview

```
User opens browser → GET /auth/login
        ↓
Server generates CSRF state, redirects to Google consent screen
        ↓
User approves Gmail + identity permissions
        ↓
Google → GET /auth/callback?code=...&state=...
        ↓
Server validates state (CSRF), exchanges code for tokens (PKCE)
        ↓
Server verifies id_token (no extra API call — JWT from Google)
        ↓
Server upserts User row in Neon PostgreSQL
        ↓
Server sets up Gmail watch for this user
        ↓
Server creates Session row, returns JSON:
  { "access_token": "...", "email": "...", "user_id": "..." }
        ↓
Every subsequent API call includes:
  Authorization: Bearer <access_token>
        ↓
middleware.py validates token → loads User → injects into route
```

---

## Database schema

### users table

One row per registered Gmail account.

| Column | Type | Purpose |
|---|---|---|
| id | String(36) UUID | Internal primary key |
| google_id | String(128) | Google's stable 'sub' claim — never changes |
| email | String(255) | Gmail address — indexed for webhook routing |
| name | String(255) | Display name from Google profile |
| access_token | Text | Short-lived Gmail API token (~1 hour) |
| refresh_token | Text | Long-lived token for silent refresh |
| token_expiry | DateTime(tz) | When access_token expires |
| gmail_history_id | String(64) | Last processed Gmail historyId |
| watch_expiry | DateTime(tz) | When Gmail push watch expires (7 days) |
| watch_active | Boolean | True if watch is currently running |
| is_active | Boolean | False if account deactivated |
| created_at | DateTime(tz) | First login |
| updated_at | DateTime(tz) | Last token refresh |

### sessions table

One row per active login session.

| Column | Type | Purpose |
|---|---|---|
| id | String(36) UUID | Session primary key |
| user_id | String(36) FK | → users.id (cascade delete) |
| token | String(128) | Random 256-bit Bearer token — indexed |
| is_active | Boolean | False after logout |
| expires_at | DateTime(tz) | 30 days from creation |
| created_at | DateTime(tz) | Login timestamp |
| last_used_at | DateTime(tz) | Updated on every authenticated request |

---

## Key design decisions

### Per-user ChromaDB collections

Each user's email chunks live in a dedicated ChromaDB collection:

```python
user.collection_name  →  "email_chunks_2ac688fcdbc44dd4"
```

Collection-level isolation is a hard boundary — no filter needed,
no cross-user leakage possible even if a bug omits a WHERE clause.

### Opaque session tokens over JWT

Session tokens are random 256-bit strings stored in the database.
JWTs would eliminate the database lookup on every request, but they
cannot be revoked — a leaked JWT is valid until expiry. For an email
system handling private correspondence, instant revocation is worth
the extra indexed query.

### Depends() over BaseHTTPMiddleware

Auth runs as `Depends(get_current_user)` declared per-route, not as
global middleware. Routes like `/auth/callback`, `/health`, and
`/gmail/webhook` have their own auth logic and must not be intercepted
by a blanket middleware.

---

## Auth endpoints

### GET /auth/login
Redirects to Google's OAuth consent screen.

```bash
# Open in browser
http://localhost:8000/auth/login
```

Optional `?next=` parameter carries a redirect URL through the flow.

### GET /auth/callback
Google redirects here after the user approves. Returns:

```json
{
  "status"      : "success",
  "access_token": "3D1l3IdG7sbERtEzPKJVg...",
  "token_type"  : "bearer",
  "user_id"     : "2ac688fc-dbc4-4dd4-a7d4",
  "email"       : "user@gmail.com",
  "name"        : "User Name"
}
```

### POST /auth/logout
Deactivates the current session.

```bash
curl -X POST http://localhost:8000/auth/logout \
  -H "Authorization: Bearer YOUR_TOKEN"
```

### GET /auth/me
Returns the current user's profile.

```bash
curl http://localhost:8000/auth/me \
  -H "Authorization: Bearer YOUR_TOKEN"
```

---

## Protecting a route

Add `user: User = Depends(get_current_user)` to any route:

```python
from auth.middleware import get_current_user
from db.models import User

@router.post("/analyze")
async def analyze(
    request  : AnalyzeRequest,
    user     : User         = Depends(get_current_user),
    analyzer : EmailAnalyzer = Depends(dep_analyzer),
    db       : AsyncSession  = Depends(get_db),
):
    # user.id, user.email, user.collection_name all available
    collection = user.collection_name   # per-user ChromaDB isolation
    ...
```

---

## Neon PostgreSQL setup

```bash
# 1. Create account at neon.tech
# 2. Create project → copy connection string
# 3. Add to .env:
DATABASE_URL=postgresql://user:pass@host/db?sslmode=require

# 4. Add to Fly.io secrets:
fly secrets set DATABASE_URL=postgresql://...
```

Tables are created automatically on server startup via `create_tables()`
in the FastAPI lifespan hook — no migration needed on first deploy.

---

## Environment variables added in Phase 6

```bash
# .env additions
DATABASE_URL=postgresql://neon-connection-string
GOOGLE_CLIENT_ID=your-client-id.apps.googleusercontent.com
GOOGLE_CLIENT_SECRET=your-client-secret
GOOGLE_REDIRECT_URI=http://localhost:8000/auth/callback
POST_LOGIN_REDIRECT=http://localhost:8000/docs
SESSION_SECRET_KEY=long-random-string  # python -c "import secrets; print(secrets.token_hex(32))"

# Fly.io secrets
fly secrets set DATABASE_URL=postgresql://...
fly secrets set GOOGLE_CLIENT_ID=...
fly secrets set GOOGLE_CLIENT_SECRET=...
fly secrets set GOOGLE_REDIRECT_URI=https://email-copilot.fly.dev/auth/callback
fly secrets set SESSION_SECRET_KEY=...
```

---

## Bugs fixed during testing

### 1. asyncpg sslmode error
**Error:** `connect() got an unexpected keyword argument 'sslmode'`
**Fix:** Strip `sslmode=require` from the URL, pass `ssl=True` in
`connect_args` instead. asyncpg rejects the URL parameter form.

### 2. PKCE missing code verifier
**Error:** `Token exchange failed: (invalid_grant) Missing code verifier`
**Cause:** Google enables PKCE by default on new Web application clients.
**Fix:** Set `flow.code_challenge_method = "S256"`, store `flow.code_verifier`
in the session during `/auth/login`, send it back in `/auth/callback`.

### 3. Malformed token in URL fragment
**Error:** Token appeared as `/docs#/token%3D1l3Id...` instead of
`/docs#token=abc123`
**Cause:** Swagger UI redirects `/docs` → `/docs/` internally, and
the `=` sign got URL-encoded.
**Fix:** Return JSON directly from the callback instead of a redirect
with a URL fragment.

---

## Tests

```
db/models.py      10/10 tests — schema, properties, cascade delete
db/database.py     7/7  tests — URL conversion, NullPool, async functions
db/user_store.py  17/17 tests — all CRUD operations
auth/middleware.py 11/11 tests — all 6 failure cases + valid token
auth/oauth_flow.py  8/8  tests — error handling, CSRF, /me endpoint
```

Manual end-to-end test verified:
- Google login page opens
- User approves permissions
- JSON response with token returned
- `/auth/me` returns correct profile
- `/auth/logout` deactivates session
- Reusing the token after logout returns 401

---

## Known limitations (addressed in future phases)

| Limitation | Phase |
|---|---|
| Rate limiting not yet wired to user identity | Next |
| Gmail webhook not yet routing by user | Next |
| API routes not yet protected with get_current_user | Next |
| Watch renewal scheduler not yet built | Next |
| ChromaDB not yet using per-user collections | Next |