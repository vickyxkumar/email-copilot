"""
FILE:    api/routes.py
PURPOSE: Five FastAPI endpoints — thin HTTP wrappers around Phase 1-3.
WHY:     Routes have one job: receive a validated request, call the right
         Phase 1-3 method, and return a typed response. No business logic
         lives here — that all lives in analyzer.py, responder.py etc.
ENDPOINTS:
         POST /ingest   → IngestionPipeline.ingest_thread()
         POST /analyze  → EmailAnalyzer.analyze_text() or analyze_thread()
         POST /reply    → EmailResponder.draft_reply_from_text() or draft_reply()
         POST /ask      → EmailResponder.answer_from_text() or answer_question()
         GET  /health   → store status + gmail status
USED BY: api/main.py
DEPENDS: api/models.py, api/dependencies.py
"""

from __future__ import annotations

from fastapi import APIRouter, Depends

from ai.analyzer       import EmailAnalyzer
from ai.responder      import EmailResponder
from gmail.gmail_auth  import get_authenticated_email, is_authenticated
from gmail.history_store import HistoryStore
from ingestion.pipeline  import IngestionPipeline
from storage.chroma_store import ChromaStore

from api.dependencies import (
    dep_analyzer,
    dep_history_store,
    dep_pipeline,
    dep_responder,
    dep_store,
)
from api.models import (
    ActionItemSchema,
    AnalyzeRequest,
    AnalyzeResponse,
    AskRequest,
    AskResponse,
    HealthResponse,
    IngestRequest,
    IngestResponse,
    ReplyRequest,
    ReplyResponse,
)

router = APIRouter()


# ─────────────────────────────────────────────
#  POST /ingest
# ─────────────────────────────────────────────

@router.post("/ingest", response_model=IngestResponse)
async def ingest(
    request : IngestRequest,
    pipeline: IngestionPipeline = Depends(dep_pipeline),
) -> IngestResponse:
    """
    Ingest a raw email thread into ChromaDB.

    Accepts raw RFC 2822 email text and a thread_id.
    Automatically detects full ingest vs incremental update.

    Called by:
      - Chrome extension when user opens an email
      - Gmail webhook after normalizing a new message
      - Manual testing via /docs
    """
    try:
        result = pipeline.ingest_thread(
            raw       = request.raw_text,
            thread_id = request.thread_id,
        )

        if result.errors:
            return IngestResponse(
                success          = False,
                error            = " | ".join(result.errors),
                thread_id        = request.thread_id,
                emails_processed = result.emails_processed,
                chunks_created   = result.chunks_created,
                chunks_skipped   = result.chunks_skipped,
                was_incremental  = result.was_incremental,
                elapsed_seconds  = result.elapsed_seconds,
            )

        return IngestResponse(
            success          = True,
            thread_id        = result.thread_id,
            emails_processed = result.emails_processed,
            chunks_created   = result.chunks_created,
            chunks_skipped   = result.chunks_skipped,
            was_incremental  = result.was_incremental,
            elapsed_seconds  = result.elapsed_seconds,
        )

    except Exception as e:
        return IngestResponse(
            success   = False,
            error     = str(e),
            thread_id = request.thread_id,
        )


# ─────────────────────────────────────────────
#  POST /analyze
# ─────────────────────────────────────────────

@router.post("/analyze", response_model=AnalyzeResponse)
async def analyze(
    request : AnalyzeRequest,
    analyzer: EmailAnalyzer = Depends(dep_analyzer),
) -> AnalyzeResponse:
    """
    Analyse an email thread — returns summary and action items.

    Two modes:
      raw_text provided  → analyze_text() — direct, no retrieval
      thread_id only     → analyze_thread() — retrieval-based (RAG)

    Called by:
      - Chrome extension when user clicks "Summarise"
      - After ingestion to immediately show the user what's in the thread
    """
    try:
        print(request.thread_id)
        # Determine mode
        if request.raw_text and request.raw_text.strip():
            # Direct mode — analyse the provided text
            result = analyzer.analyze_text(
                text      = request.raw_text,
                thread_id = request.thread_id or "unknown",
            )
        elif request.thread_id:
            # Retrieval mode — fetch relevant chunks from ChromaDB
            result = analyzer.analyze_thread(
                thread_id = request.thread_id,
            )
        else:
            return AnalyzeResponse(
                success = False,
                error   = "Provide either raw_text or thread_id.",
            )

        if not result.success:
            return AnalyzeResponse(
                success   = False,
                error     = result.error,
                thread_id = result.thread_id,
            )

        # Convert ActionItem objects to Pydantic schemas
        action_schemas = [
            ActionItemSchema(
                owner    = item.owner,
                task     = item.task,
                deadline = item.deadline,
                raw      = item.raw,
            )
            for item in result.action_items
        ]

        return AnalyzeResponse(
            success      = True,
            summary      = result.summary,
            action_items = action_schemas,
            thread_id    = result.thread_id,
            tokens_used  = result.ai_response.total_tokens if result.ai_response else 0,
            cost_usd     = result.ai_response.cost_estimate_usd if result.ai_response else 0.0,
        )

    except Exception as e:
        return AnalyzeResponse(
            success = False,
            error   = str(e),
        )


# ─────────────────────────────────────────────
#  POST /reply
# ─────────────────────────────────────────────

@router.post("/reply", response_model=ReplyResponse)
async def reply(
    request  : ReplyRequest,
    responder: EmailResponder = Depends(dep_responder),
) -> ReplyResponse:
    """
    Generate a draft reply to an email thread.

    Two modes:
      raw_text provided  → draft_reply_from_text() — direct
      thread_id only     → draft_reply() — retrieval-based

    Optional fields:
      instructions → shape the reply e.g. "Be brief and formal"
      sender_name  → personalise the closing e.g. "Alice"

    Called by:
      - Chrome extension when user clicks "Draft Reply"
    """
    try:
        if request.raw_text and request.raw_text.strip():
            result = responder.draft_reply_from_text(
                text         = request.raw_text,
                instructions = request.instructions,
                sender_name  = request.sender_name,
                thread_id    = request.thread_id or "unknown",
            )
        elif request.thread_id:
            result = responder.draft_reply(
                thread_id    = request.thread_id,
                instructions = request.instructions,
                sender_name  = request.sender_name,
            )
        else:
            return ReplyResponse(
                success = False,
                error   = "Provide either raw_text or thread_id.",
            )

        if not result.success:
            return ReplyResponse(
                success   = False,
                error     = result.error,
                thread_id = request.thread_id or "",
            )

        return ReplyResponse(
            success     = True,
            draft       = result.draft,
            thread_id   = request.thread_id or "",
            tokens_used = result.ai_response.total_tokens if result.ai_response else 0,
            cost_usd    = result.ai_response.cost_estimate_usd if result.ai_response else 0.0,
        )

    except Exception as e:
        return ReplyResponse(
            success = False,
            error   = str(e),
        )


# ─────────────────────────────────────────────
#  POST /ask
# ─────────────────────────────────────────────

@router.post("/ask", response_model=AskResponse)
async def ask(
    request  : AskRequest,
    responder: EmailResponder = Depends(dep_responder),
) -> AskResponse:
    """
    Answer a specific question about an email thread.

    Two modes:
      raw_text + question   → answer_from_text() — no retrieval
      thread_id + question  → answer_question() — RAG (recommended)

    The RAG mode uses the question itself as the retrieval query —
    only the most relevant chunks are sent to the model.

    Called by:
      - Chrome extension when user types a question in the sidebar
    """
    try:
        if request.raw_text and request.raw_text.strip():
            result = responder.answer_from_text(
                question  = request.question,
                text      = request.raw_text,
                thread_id = request.thread_id or "unknown",
            )
        elif request.thread_id:
            result = responder.answer_question(
                question  = request.question,
                thread_id = request.thread_id,
            )
        else:
            return AskResponse(
                success  = False,
                error    = "Provide either raw_text or thread_id.",
                question = request.question,
            )

        if not result.success:
            return AskResponse(
                success   = False,
                error     = result.error,
                question  = result.question,
                thread_id = request.thread_id or "",
            )

        return AskResponse(
            success     = True,
            answer      = result.answer,
            sources     = result.sources,
            question    = result.question,
            thread_id   = request.thread_id or "",
            tokens_used = result.ai_response.total_tokens if result.ai_response else 0,
            cost_usd    = result.ai_response.cost_estimate_usd if result.ai_response else 0.0,
        )

    except Exception as e:
        return AskResponse(
            success  = False,
            error    = str(e),
            question = request.question,
        )


# ─────────────────────────────────────────────
#  GET /health
# ─────────────────────────────────────────────

@router.get("/health", response_model=HealthResponse)
async def health(
    store        : ChromaStore   = Depends(dep_store),
    history_store: HistoryStore  = Depends(dep_history_store),
) -> HealthResponse:
    """
    System health check.

    Returns the status of all components:
      - ChromaDB chunk count
      - Gmail OAuth connection
      - Gmail watch status and expiry
      - Last processed historyId

    Called by:
      - Chrome extension on startup to show connection status
      - Monitoring / uptime checks
    """
    try:
        gmail_status    = history_store.get_status()
        gmail_connected = is_authenticated()
        gmail_address   = get_authenticated_email() if gmail_connected else ""

        # Determine overall status
        # degraded = Gmail not connected OR watch not active
        overall = "ok"
        if not gmail_connected or not gmail_status.get("watch_active"):
            overall = "degraded"

        return HealthResponse(
            status          = overall,
            chunks_in_store = store.count(),
            gmail_connected = gmail_connected,
            watch_active    = gmail_status.get("watch_active", False),
            watch_expiring  = history_store.is_watch_expiring_soon(),
            gmail_address   = gmail_address,
            history_id      = gmail_status.get("history_id") or "",
            version         = "1.0.0",
        )

    except Exception as e:
        return HealthResponse(
            status = "error",
            error  = str(e),
        )