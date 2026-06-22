"""
FILE:    api/dependencies.py
PURPOSE: Create shared instances once at startup and inject them into
         every route that needs them via FastAPI's dependency system.
WHY:     Without this file, every API request would create a new
         ChromaStore, IngestionPipeline, EmailAnalyzer, and EmailResponder.
         That means a new database connection, a new embedding model load,
         and a new OpenAI client on every single request.
         Instead, we create everything once here and reuse it forever.
PATTERN: FastAPI Dependency Injection — routes declare what they need
         as function parameters and FastAPI provides it automatically.
USED BY: api/routes.py
DEPENDS: all Phase 1-3 classes + gmail layer
"""

from __future__ import annotations

import os
from functools import lru_cache

from dotenv import load_dotenv

from ai.analyzer       import EmailAnalyzer
from ai.openai_client  import OpenAIConfig
from ai.responder      import EmailResponder
from gmail.gmail_client     import GmailClient
from gmail.gmail_normalizer import GmailNormalizer
from gmail.history_store    import HistoryStore
from ingestion.pipeline     import IngestionPipeline
from retrieval.ranker       import Ranker, RankerConfig
from retrieval.retriever    import Retriever
from storage.chroma_store   import ChromaStore

load_dotenv()


# ─────────────────────────────────────────────
#  CONFIGURATION
# ─────────────────────────────────────────────

CHROMA_DB_PATH   = os.getenv("CHROMA_DB_PATH",   "storage/chroma_data")
OPENAI_MODEL     = os.getenv("OPENAI_MODEL",      "gpt-4o-mini")
OPENAI_TEMP      = float(os.getenv("OPENAI_TEMPERATURE", "0.2"))
OPENAI_MAX_TOK   = int(os.getenv("OPENAI_MAX_TOKENS",    "1000"))


# ─────────────────────────────────────────────
#  SINGLETONS
#  Created once, reused forever.
#  @lru_cache(maxsize=None) guarantees each
#  function is called exactly once.
# ─────────────────────────────────────────────

@lru_cache(maxsize=None)
def get_store() -> ChromaStore:
    """
    ChromaDB store — one connection for the whole app.

    WHY SINGLETON?
    ChromaDB uses file locking on its data directory. Opening multiple
    connections to the same directory causes lock conflicts. One shared
    instance avoids this entirely.
    """
    print(f"[Dependencies] Opening ChromaStore at '{CHROMA_DB_PATH}'")
    return ChromaStore(persist_directory=CHROMA_DB_PATH)


@lru_cache(maxsize=None)
def get_pipeline() -> IngestionPipeline:
    """
    Ingestion pipeline — reuses the shared store.
    """
    print("[Dependencies] Creating IngestionPipeline")
    return IngestionPipeline(store=get_store())


@lru_cache(maxsize=None)
def get_retriever() -> Retriever:
    """
    Retriever — reuses the shared store.
    The embedding model loads once on first embed_query() call.
    """
    print("[Dependencies] Creating Retriever")
    return Retriever(store=get_store())


@lru_cache(maxsize=None)
def get_ranker() -> Ranker:
    """
    Ranker with default config.
    Override via RANKER_MIN_SCORE / RANKER_MAX_RESULTS in .env if needed.
    """
    config = RankerConfig(
        min_score   = float(os.getenv("RANKER_MIN_SCORE",   "0.35")),
        max_results = int(os.getenv("RANKER_MAX_RESULTS",   "5")),
        deduplicate = True,
    )
    print(f"[Dependencies] Creating Ranker "
          f"(min_score={config.min_score} max_results={config.max_results})")
    return Ranker(config=config)


@lru_cache(maxsize=None)
def get_openai_config() -> OpenAIConfig:
    """
    OpenAI config — single source of truth for model settings.
    Override any value via .env without touching code.
    """
    return OpenAIConfig(
        model       = OPENAI_MODEL,
        temperature = OPENAI_TEMP,
        max_tokens  = OPENAI_MAX_TOK,
    )


@lru_cache(maxsize=None)
def get_analyzer() -> EmailAnalyzer:
    """
    Email analyzer — reuses shared store and OpenAI config.
    """
    print("[Dependencies] Creating EmailAnalyzer")
    return EmailAnalyzer(
        store         = get_store(),
        openai_config = get_openai_config(),
    )


@lru_cache(maxsize=None)
def get_responder() -> EmailResponder:
    """
    Email responder — reuses shared store and OpenAI config.
    """
    print("[Dependencies] Creating EmailResponder")
    return EmailResponder(
        store         = get_store(),
        openai_config = get_openai_config(),
    )


@lru_cache(maxsize=None)
def get_gmail_client() -> GmailClient:
    """
    Gmail API client — one auth session for the whole app.
    """
    print("[Dependencies] Creating GmailClient")
    return GmailClient()


@lru_cache(maxsize=None)
def get_normalizer() -> GmailNormalizer:
    """
    Gmail normalizer — reuses shared Gmail client.
    """
    print("[Dependencies] Creating GmailNormalizer")
    return GmailNormalizer(gmail_client=get_gmail_client())


@lru_cache(maxsize=None)
def get_history_store() -> HistoryStore:
    """
    History store — one file handle for the whole app.
    """
    print("[Dependencies] Creating HistoryStore")
    return HistoryStore()


# ─────────────────────────────────────────────
#  FASTAPI DEPENDENCY FUNCTIONS
#  These are what routes.py actually imports.
#  FastAPI calls these as dependencies and injects
#  the return value into route function parameters.
#
#  Pattern in routes.py:
#    from fastapi import Depends
#    from api.dependencies import dep_pipeline
#
#    @router.post("/ingest")
#    async def ingest(
#        request  : IngestRequest,
#        pipeline : IngestionPipeline = Depends(dep_pipeline),
#    ):
#        result = pipeline.ingest_thread(...)
# ─────────────────────────────────────────────

def dep_store()         -> ChromaStore:        return get_store()
def dep_pipeline()      -> IngestionPipeline:  return get_pipeline()
def dep_retriever()     -> Retriever:          return get_retriever()
def dep_ranker()        -> Ranker:             return get_ranker()
def dep_analyzer()      -> EmailAnalyzer:      return get_analyzer()
def dep_responder()     -> EmailResponder:     return get_responder()
def dep_gmail_client()  -> GmailClient:        return get_gmail_client()
def dep_normalizer()    -> GmailNormalizer:    return get_normalizer()
def dep_history_store() -> HistoryStore:       return get_history_store()