"""
FILE:    api/main.py
PURPOSE: FastAPI application entry point — mounts all routes, configures
         CORS, and runs startup/shutdown tasks.
WHY:     main.py is the glue that connects everything. It creates the
         FastAPI app, adds middleware, mounts the API routes and Gmail
         webhook router, and manages the application lifecycle.
USAGE:
         # development
         uvicorn api.main:app --reload --port 8000

         # production
         uvicorn api.main:app --host 0.0.0.0 --port 8000 --workers 1

         WHY --workers 1?
         ChromaDB uses file locking — multiple workers would conflict.
         Single worker is correct for this architecture.
USED BY: nothing — this is the top-level entry point
DEPENDS: api/routes.py, api/dependencies.py, gmail/gmail_webhook.py
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

from dotenv import load_dotenv
from fastapi import FastAPI, APIRouter
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from api.dependencies import (
    get_analyzer,
    get_history_store,
    get_pipeline,
    get_ranker,
    get_responder,
    get_retriever,
    get_store,
)
from api.routes          import router       as api_router
from gmail.gmail_webhook import router       as gmail_router
from gmail.gmail_auth    import (
    setup_gmail_watch,
    get_authenticated_email,
    is_authenticated,
)

load_dotenv()


# ─────────────────────────────────────────────
#  CONFIGURATION
# ─────────────────────────────────────────────

PUBSUB_PROJECT_ID = os.getenv("PUBSUB_PROJECT_ID", "")
PUBSUB_TOPIC_NAME = os.getenv("PUBSUB_TOPIC_NAME", "")
AUTO_START_WATCH  = os.getenv("AUTO_START_WATCH", "true").lower() == "true"

# CORS origins — who is allowed to call this API
# During development: allow all origins
# In production: replace * with the extension's chrome-extension:// ID or addons://ID
ALLOWED_ORIGINS = os.getenv(
    "ALLOWED_ORIGINS",
    "*",  # allow all during development
).split(",")


# ─────────────────────────────────────────────
#  LIFESPAN — startup and shutdown
# ─────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    FastAPI lifespan context manager.
    Code before 'yield' runs on startup.
    Code after 'yield' runs on shutdown.

    WHY LIFESPAN INSTEAD OF @app.on_event?
    @app.on_event("startup") is deprecated in newer FastAPI.
    The lifespan pattern is the modern replacement — cleaner and
    supports async context managers properly.
    """

    # ── STARTUP ───────────────────────────────────────────────────
    print("=" * 55)
    print("  Email Copilot API — starting up")
    print("=" * 55)

    # Step 1 — warm up all shared instances
    # Calling get_*() here forces creation before the first request.
    # Without this, the first request to each endpoint would pay
    # the initialization cost (ChromaDB open, model load, etc.)
    print("[Startup] Warming up shared instances...")
    store     = get_store()
    pipeline  = get_pipeline()
    retriever = get_retriever()
    ranker    = get_ranker()
    analyzer  = get_analyzer()
    responder = get_responder()
    history   = get_history_store()

    print(f"[Startup] ChromaDB ready — {store.count()} chunks stored")

    # Step 2 — report Gmail auth status
    if is_authenticated():
        email = get_authenticated_email()
        print(f"[Startup] Gmail authenticated as: {email}")
    else:
        print("[Startup] WARNING: Gmail not authenticated.")
        print("[Startup]   Run: python -c \"from gmail.gmail_auth "
              "import get_credentials; get_credentials()\"")

    # Step 3 — start Gmail watch if configured and authenticated
    history_status = history.get_status()
    watch_active   = history_status.get("watch_active", False)

    if AUTO_START_WATCH and is_authenticated():
        if not watch_active or history.is_watch_expiring_soon():
            print("[Startup] Starting Gmail watch...")
            try:
                response   = setup_gmail_watch(
                    PUBSUB_PROJECT_ID,
                    PUBSUB_TOPIC_NAME,
                )
                history_id = str(response.get("historyId", ""))
                expiration = str(response.get("expiration", ""))

                if history_id:
                    history.set_history_id(history_id)
                if expiration:
                    email = get_authenticated_email()
                    history.set_watch_expiration(expiration, gmail_address=email)

                print(f"[Startup] Gmail watch active. "
                      f"Starting historyId: {history_id}")
            except Exception as e:
                print(f"[Startup] WARNING: Could not start Gmail watch: {e}")
                print("[Startup]   Call POST /gmail/watch/start manually.")
        else:
            print(f"[Startup] Gmail watch already active. "
                  f"historyId={history_status.get('history_id')}")

    print("[Startup] API ready.")
    print("=" * 55)

    # Hand control to FastAPI — app runs here
    yield

    # ── SHUTDOWN ──────────────────────────────────────────────────
    print()
    print("[Shutdown] Email Copilot API shutting down...")

    # Stop Gmail watch cleanly on shutdown
    if is_authenticated():
        try:
            from gmail.gmail_auth import stop_gmail_watch
            stop_gmail_watch()
            print("[Shutdown] Gmail watch stopped.")
        except Exception as e:
            print(f"[Shutdown] Could not stop Gmail watch: {e}")

    print("[Shutdown] Done.")


# ─────────────────────────────────────────────
#  APP
# ─────────────────────────────────────────────

app = FastAPI(
    title       = "Email Copilot API",
    description = (
        "AI-powered email assistant — summarises threads, extracts action "
        "items, generates replies, and answers questions about your emails."
    ),
    version     = "1.0.0",
    lifespan    = lifespan,
    docs_url    = "/docs",    # Swagger UI at http://localhost:8000/docs
    redoc_url   = "/redoc",   # ReDoc at http://localhost:8000/redoc
)


# ─────────────────────────────────────────────
#  MIDDLEWARE
# ─────────────────────────────────────────────

app.add_middleware(
    CORSMiddleware,
    allow_origins     = ALLOWED_ORIGINS,
    allow_credentials = True,
    allow_methods     = ["*"],
    allow_headers     = ["*"],
)

"""
WHY CORS?
The Chrome extension runs in the browser. When it calls your API,
the browser enforces CORS (Cross-Origin Resource Sharing) — it
checks if your server allows requests from the extension's origin.

During development: allow_origins=["*"] allows everything.

In production, replace "*" with your extension's ID:
  ALLOWED_ORIGINS=chrome-extension://your-extension-id-here
"""


# ─────────────────────────────────────────────
#  ROUTES
# ─────────────────────────────────────────────


# api_router = APIRouter(prefix="/api") #production way

# Main API routes — /ingest, /analyze, /reply, /ask, /health
app.include_router(api_router)

# Gmail webhook routes — /gmail/webhook, /gmail/watch/start, /gmail/status
app.include_router(gmail_router)


# ─────────────────────────────────────────────
#  ROOT ENDPOINT
# ─────────────────────────────────────────────

@app.get("/")
async def root():
    """
    Root endpoint — confirms the API is running.
    Useful for ngrok testing and uptime checks.
    """
    return JSONResponse({
        "name"   : "Email Copilot API",
        "version": "1.0.0",
        "status" : "running",
        "docs"   : "/docs",
    })