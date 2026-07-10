"""
FILE:    api/dependencies.py
PURPOSE: Create shared singleton instances and per-user scoped instances
         for FastAPI dependency injection.
CHANGES FROM PHASE 4:
         - get_user_store(user) — returns a ChromaStore scoped to the
           authenticated user's collection. NOT a singleton — each user
           gets their own isolated collection.
         - get_user_pipeline(user) — returns an IngestionPipeline backed
           by the user's ChromaStore.
         - get_user_retriever(user) — returns a Retriever backed by the
           user's ChromaStore.
         - All existing singletons (get_store, get_pipeline etc.) are
           kept for backward compatibility with unauthenticated paths
           like /health.
USED BY: api/routes.py
DEPENDS: all Phase 1-3 classes + gmail layer + auth/middleware.py
"""

from __future__ import annotations

import os
from functools import lru_cache

from dotenv import load_dotenv

from ai.analyzer       import EmailAnalyzer
from ai.openai_client  import OpenAIConfig
from ai.responder      import EmailResponder
from db.models         import User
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
#  SHARED SINGLETONS
#  Created once, reused for the lifetime of the process.
#  Used by /health and other unauthenticated endpoints.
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
    print(f"[Dependencies] Opening default ChromaStore at '{CHROMA_DB_PATH}'")
    return ChromaStore(persist_directory=CHROMA_DB_PATH)


@lru_cache(maxsize=None)
def get_pipeline() -> IngestionPipeline:
    """
    Ingestion pipeline — reuses the shared store.
    """
    print("[Dependencies] Creating deafult IngestionPipeline")
    return IngestionPipeline(store=get_store())


@lru_cache(maxsize=None)
def get_retriever() -> Retriever:
    """
    Retriever — reuses the shared store.
    The embedding model loads once on first embed_query() call.
    """
    print("[Dependencies] Creating default Retriever")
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
    print("[Dependencies] Creating default EmailAnalyzer")
    return EmailAnalyzer(
        store         = get_store(),
        openai_config = get_openai_config(),
    )


@lru_cache(maxsize=None)
def get_responder() -> EmailResponder:
    """
    Email responder — reuses shared store and OpenAI config.
    """
    print("[Dependencies] Creating default EmailResponder")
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
    print("[Dependencies] Creating HistoryStore")
    return HistoryStore()


# ─────────────────────────────────────────────
#  PER-USER FACTORIES
#  NOT singletons — each user gets their own isolated instance.
#  Called from routes that have an authenticated user.
# ─────────────────────────────────────────────

def get_user_store(user: User) -> ChromaStore:
    """
    Return a ChromaStore scoped to this user's collection.

    WHY NOT A SINGLETON?
    Each user's emails live in a different ChromaDB collection
    (user.collection_name = "email_chunks_{user_id}"). Singletons
    share one collection — wrong for multi-user. We create a fresh
    ChromaStore instance per request pointing at the user's collection.

    ChromaStore is lightweight — it holds a reference to an existing
    collection, it does not re-open the database on each call.
    """
    return ChromaStore(
        persist_directory = CHROMA_DB_PATH,
        collection_name   = user.collection_name,
    )


def get_user_pipeline(user: User) -> IngestionPipeline:
    """
    Return an IngestionPipeline backed by the user's ChromaStore.
    Used by the /ingest endpoint and the Gmail webhook.
    """
    return IngestionPipeline(
        store         = get_user_store(user),
        embedder_config = None,   # uses default (all-MiniLM-L6-v2)
    )


def get_user_retriever(user: User) -> Retriever:
    """
    Return a Retriever backed by the user's ChromaStore.
    Used by /analyze, /reply, /ask.
    """
    return Retriever(store=get_user_store(user))


def get_user_analyzer(user: User) -> EmailAnalyzer:
    """
    Return an EmailAnalyzer backed by the user's ChromaStore.
    """
    return EmailAnalyzer(
        store         = get_user_store(user),
        openai_config = get_openai_config(),
    )


def get_user_responder(user: User) -> EmailResponder:
    """
    Return an EmailResponder backed by the user's ChromaStore.
    """
    return EmailResponder(
        store         = get_user_store(user),
        openai_config = get_openai_config(),
    )


# ─────────────────────────────────────────────
#  FASTAPI DEPENDENCY WRAPPERS
#  dep_* functions are what routes.py imports.
# ─────────────────────────────────────────────

def dep_store()         -> ChromaStore:       return get_store()
def dep_pipeline()      -> IngestionPipeline: return get_pipeline()
def dep_retriever()     -> Retriever:         return get_retriever()
def dep_ranker()        -> Ranker:            return get_ranker()
def dep_analyzer()      -> EmailAnalyzer:     return get_analyzer()
def dep_responder()     -> EmailResponder:    return get_responder()
def dep_gmail_client()  -> GmailClient:       return get_gmail_client()
def dep_normalizer()    -> GmailNormalizer:   return get_normalizer()
def dep_history_store() -> HistoryStore:      return get_history_store()