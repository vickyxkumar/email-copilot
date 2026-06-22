"""
FILE:    api/models.py
PURPOSE: Pydantic request and response schemas for every API endpoint.
WHY:     Pydantic schemas give you three things for free:
         1. Automatic request validation — wrong types get a clean 422 error
         2. Auto-generated API docs at /docs (Swagger UI)
         3. Type safety — every endpoint knows exactly what it receives
            and returns
USED BY: api/routes.py
DEPENDS: pydantic (comes with FastAPI)
"""

from __future__ import annotations

from pydantic import BaseModel, Field
from typing import Optional


# ─────────────────────────────────────────────
#  SHARED BASE
# ─────────────────────────────────────────────

class BaseResponse(BaseModel):
    """
    Every response includes success and optional error.
    All response models inherit from this.
    """
    success: bool = True
    error  : str  = ""


# ─────────────────────────────────────────────
#  POST /ingest
# ─────────────────────────────────────────────

class IngestRequest(BaseModel):
    """
    Request body for POST /ingest.

    Fields
    ------
    raw_text  : the raw email thread text in RFC 2822 format.
                Can be one email or multiple separated by blank line + From:
    thread_id : unique ID for this thread.
                Use Gmail's threadId when coming from the Gmail layer.
                For manual testing use any string e.g. "thread_001"

    Example
    -------
    {
        "raw_text" : "From: Alice <alice@example.com>\\nTo: Bob...",
        "thread_id": "18f3a2b1c4d5e6f7"
    }
    """
    raw_text : str = Field(
        ...,
        description="Raw RFC 2822 email thread text",
        min_length=1,
    )
    thread_id: str = Field(
        ...,
        description="Unique thread identifier",
        min_length=1,
    )


class IngestResponse(BaseResponse):
    """
    Response body for POST /ingest.

    Fields
    ------
    thread_id        : echoed back for confirmation
    emails_processed : how many emails were parsed and chunked
    chunks_created   : new chunks written to ChromaDB
    chunks_skipped   : emails already ingested (incremental run)
    was_incremental  : True if this was an update, False if first ingest
    elapsed_seconds  : how long ingestion took
    """
    thread_id       : str   = ""
    emails_processed: int   = 0
    chunks_created  : int   = 0
    chunks_skipped  : int   = 0
    was_incremental : bool  = False
    elapsed_seconds : float = 0.0


# ─────────────────────────────────────────────
#  POST /analyze
# ─────────────────────────────────────────────

class AnalyzeRequest(BaseModel):
    """
    Request body for POST /analyze.

    Fields
    ------
    raw_text  : email thread text to analyse.
    thread_id : optional — used for logging only when sending raw text.
                If you want retrieval-based analysis (for threads already
                ingested), use thread_id only and omit raw_text.

    Two modes:
      raw_text only   → analyze_text() — direct, no retrieval
      thread_id only  → analyze_thread() — retrieval-based
      both            → raw_text takes priority

    Example
    -------
    {
        "raw_text" : "From: Alice...\\n\\nThe revenue figure is wrong.",
        "thread_id": "thread_001"
    }
    """
    raw_text : Optional[str] = Field(
        None,
        description="Raw email thread text. If omitted, thread_id is used for retrieval.",
    )
    thread_id: Optional[str] = Field(
        None,
        description="Thread ID for retrieval-based analysis.",
    )


class ActionItemSchema(BaseModel):
    """One extracted action item."""
    owner   : str = ""
    task    : str = ""
    deadline: str = ""
    raw     : str = ""


class AnalyzeResponse(BaseResponse):
    """
    Response body for POST /analyze.

    Fields
    ------
    summary      : 2-3 sentence summary of the thread
    action_items : list of extracted action items
    thread_id    : echoed back
    tokens_used  : total tokens consumed (for cost tracking)
    cost_usd     : estimated cost of this call in USD
    """
    summary     : str                    = ""
    action_items: list[ActionItemSchema] = []
    thread_id   : str                    = ""
    tokens_used : int                    = 0
    cost_usd    : float                  = 0.0


# ─────────────────────────────────────────────
#  POST /reply
# ─────────────────────────────────────────────

class ReplyRequest(BaseModel):
    """
    Request body for POST /reply.

    Fields
    ------
    raw_text     : email thread text to reply to.
    thread_id    : optional thread ID (for retrieval mode or logging).
    instructions : optional shaping instructions for the reply.
                   Examples:
                     "Keep it under 3 sentences"
                     "Be formal and apologise for the delay"
                     "Confirm attendance and ask for the Zoom link"
    sender_name  : name of the person sending the reply.
                   Used to personalise the closing e.g. "Dave"

    Example
    -------
    {
        "raw_text"    : "From: Alice...\\n\\nPlease review by Thursday.",
        "instructions": "Keep it brief and confirm you will review it",
        "sender_name" : "Bob"
    }
    """
    raw_text    : Optional[str] = Field(
        None,
        description="Raw email thread text.",
    )
    thread_id   : Optional[str] = Field(
        None,
        description="Thread ID for retrieval mode.",
    )
    instructions: str = Field(
        "",
        description="Optional instructions to shape the reply.",
    )
    sender_name : str = Field(
        "",
        description="Name of the person sending the reply.",
    )


class ReplyResponse(BaseResponse):
    """
    Response body for POST /reply.

    Fields
    ------
    draft       : the generated reply text, ready to paste into email
    thread_id   : echoed back
    tokens_used : total tokens consumed
    cost_usd    : estimated cost in USD
    """
    draft      : str   = ""
    thread_id  : str   = ""
    tokens_used: int   = 0
    cost_usd   : float = 0.0


# ─────────────────────────────────────────────
#  POST /ask
# ─────────────────────────────────────────────

class AskRequest(BaseModel):
    """
    Request body for POST /ask.

    Fields
    ------
    question  : plain-English question about the email thread.
                Examples:
                  "Did Alice confirm the revenue figures?"
                  "What is the deadline for the board meeting?"
                  "Has everyone submitted their assignment?"
    raw_text  : email thread text to search.
    thread_id : thread ID for retrieval-based Q&A (if thread is ingested).

    Two modes:
      raw_text + question   → answer_from_text() — no retrieval needed
      thread_id + question  → answer_question() — retrieval-based (RAG)

    Example
    -------
    {
        "question" : "What is the correct revenue figure?",
        "thread_id": "18f3a2b1c4d5e6f7"
    }
    """
    question : str = Field(
        ...,
        description="Plain-English question about the email thread.",
        min_length=1,
    )
    raw_text : Optional[str] = Field(
        None,
        description="Raw email thread text (direct mode).",
    )
    thread_id: Optional[str] = Field(
        None,
        description="Thread ID for retrieval-based Q&A.",
    )


class AskResponse(BaseResponse):
    """
    Response body for POST /ask.

    Fields
    ------
    answer      : the model's answer grounded in the email context
    sources     : list of sender names whose emails contributed context
    question    : echoed back for reference
    thread_id   : echoed back
    tokens_used : total tokens consumed
    cost_usd    : estimated cost in USD
    """
    answer     : str       = ""
    sources    : list[str] = []
    question   : str       = ""
    thread_id  : str       = ""
    tokens_used: int       = 0
    cost_usd   : float     = 0.0


# ─────────────────────────────────────────────
#  GET /health
# ─────────────────────────────────────────────

class HealthResponse(BaseModel):
    """
    Response body for GET /health.

    Fields
    ------
    status          : "ok" or "degraded"
    chunks_in_store : total chunks stored in ChromaDB
    gmail_connected : True if OAuth token is valid
    watch_active    : True if Gmail push notifications are active
    watch_expiring  : True if watch expires within 24 hours
    gmail_address   : authenticated Gmail address
    history_id      : last processed historyId
    version         : API version string
    """
    status         : str  = "ok"
    chunks_in_store: int  = 0
    gmail_connected: bool = False
    watch_active   : bool = False
    watch_expiring : bool = False
    gmail_address  : str  = ""
    history_id     : str  = ""
    version        : str  = "1.0.0"