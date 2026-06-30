"""
FILE:    db/database.py
PURPOSE: Async PostgreSQL connection, session factory, and table creation
         for Neon PostgreSQL.
WHY:     Centralises all database connection logic in one place.
         Every route that needs a database session imports get_db()
         from here — nothing else needs to know about SQLAlchemy internals.
DATABASE: Neon PostgreSQL (serverless)
         Connection string from DATABASE_URL environment variable.
         Format: postgresql://user:pass@host/db?sslmode=require
USED BY: db/user_store.py, auth/middleware.py, api/main.py (startup)
DEPENDS: sqlalchemy[asyncio], asyncpg
"""

from __future__ import annotations

import logging
import os
import re
from typing import AsyncGenerator

from dotenv import load_dotenv
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from db.models import Base

load_dotenv()

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────
#  URL HANDLING
# ─────────────────────────────────────────────

def _make_async_url(database_url: str) -> tuple[str, dict]:
    """
    Convert a standard PostgreSQL URL to the asyncpg async format
    and return the cleaned URL plus connect_args for SSL.

    WHY STRIP sslmode FROM URL?
    asyncpg does not accept sslmode= as a URL parameter — it raises:
        connect() got an unexpected keyword argument 'sslmode'
    The correct approach is to strip sslmode= from the URL entirely
    and pass ssl=True in connect_args instead.

    Parameters
    ----------
    database_url : str
        Raw DATABASE_URL from environment variable.
        e.g. postgresql://user:pass@host/db?sslmode=require

    Returns
    -------
    tuple[str, dict]
        (cleaned_url, connect_args)
        cleaned_url  — asyncpg-compatible URL without sslmode
        connect_args — {'ssl': True} to pass to create_async_engine
    """
    url = database_url.strip()

    # convert postgresql:// or postgres:// to postgresql+asyncpg://
    url = re.sub(r"^postgresql://", "postgresql+asyncpg://", url)
    url = re.sub(r"^postgres://",   "postgresql+asyncpg://", url)

    # strip sslmode=... from URL — asyncpg rejects it as a URL param
    url = re.sub(r"[?&]sslmode=[^&]*", "", url)
    url = url.rstrip("?")   # clean trailing ? if sslmode was the only param

    # always require SSL for Neon — passed separately via connect_args
    connect_args = {"ssl": True}

    return url, connect_args


# ─────────────────────────────────────────────
#  ENGINE AND SESSION FACTORY
# ─────────────────────────────────────────────

def _build_engine():
    """
    Build the async SQLAlchemy engine for Neon PostgreSQL.

    KEY DECISIONS
    -------------
    NullPool:
        Neon is a serverless database — connections are cheap to create
        and the database may scale to zero between uses. A connection pool
        would hold connections open unnecessarily and fail when Neon's
        compute wakes up on a cold start.
        NullPool creates a fresh connection for each request and closes it
        immediately after — the right behaviour for serverless databases.

    pool_pre_ping=False:
        Not needed with NullPool since we never reuse connections.

    echo=False:
        Set to True temporarily to see every SQL statement — useful for
        debugging but noisy in production.

    connect_args ssl:
        Neon requires SSL. asyncpg handles this via the sslmode=require
        parameter in the URL, but we also pass ssl=True explicitly as a
        belt-and-suspenders measure.
    """
    database_url = os.getenv("DATABASE_URL", "")

    if not database_url:
        raise EnvironmentError(
            "DATABASE_URL is not set.\n"
            "Add it to your .env file:\n"
            "  DATABASE_URL=postgresql://user:pass@host/db?sslmode=require\n"
            "Get it from: https://console.neon.tech → Connection Details"
        )

    async_url, connect_args = _make_async_url(database_url)

    engine = create_async_engine(
        async_url,
        poolclass    = NullPool,  # serverless — no persistent connections
        echo         = False,     # set True to log all SQL (development only)
        connect_args = connect_args,
    )

    logger.info("[Database] Async engine created (Neon PostgreSQL)")
    return engine


# ─────────────────────────────────────────────
#  SINGLETONS
# ─────────────────────────────────────────────

# Engine and session factory are module-level singletons.
# They are created once when this module is first imported
# and reused for the lifetime of the process.
#
# WHY NOT lru_cache LIKE dependencies.py?
# The engine must be created at import time (not lazily) so that
# create_tables() can be called from the FastAPI lifespan startup
# hook before any request arrives. Lazy creation would mean the
# first request pays the startup cost.

engine = _build_engine()

# async_sessionmaker creates AsyncSession objects.
# expire_on_commit=False: keeps ORM objects usable after commit()
# without hitting the database again — correct for async code where
# you often return the object to a route after committing.
AsyncSessionFactory = async_sessionmaker(
    engine,
    class_         = AsyncSession,
    expire_on_commit = False,
)


# ─────────────────────────────────────────────
#  FASTAPI DEPENDENCY
# ─────────────────────────────────────────────

async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """
    FastAPI dependency that yields one AsyncSession per request.

    USAGE IN ROUTES
    ---------------
        from fastapi import Depends
        from db.database import get_db
        from sqlalchemy.ext.asyncio import AsyncSession

        @router.get("/example")
        async def example(db: AsyncSession = Depends(get_db)):
            result = await db.execute(select(User))
            ...

    HOW IT WORKS
    ------------
    1. Opens a session from the factory (creates a DB connection)
    2. Yields it to the route handler
    3. Route handler does its work
    4. Session is automatically closed (connection returned/discarded)
       whether the route succeeds or raises an exception

    The 'async with' context manager handles:
    - Auto-close on success
    - Auto-rollback + close on exception
    - No connection leaks

    WHY NOT SESSION.COMMIT() HERE?
    Committing inside the dependency would commit on every request
    regardless of whether the route intended to. Routes that only
    read data don't need a commit. User_store.py commits explicitly
    after writes — that is the correct pattern.
    """
    async with AsyncSessionFactory() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise


# ─────────────────────────────────────────────
#  TABLE CREATION
# ─────────────────────────────────────────────

async def create_tables() -> None:
    """
    Create all tables defined in db/models.py if they don't exist.

    Called once from the FastAPI lifespan startup hook in api/main.py.
    Safe to call multiple times — uses CREATE TABLE IF NOT EXISTS
    semantics via checkfirst=True (SQLAlchemy default for create_all).

    WHY NOT ALEMBIC FOR NOW?
    Alembic handles schema migrations (adding columns, changing types).
    For Phase 6 we are creating the schema fresh — no existing data to
    migrate. Alembic will be added when the schema needs to change after
    real users are registered. At that point:
        alembic init alembic
        alembic revision --autogenerate -m "add column x"
        alembic upgrade head
    """
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    logger.info("[Database] Tables created / verified")


async def drop_tables() -> None:
    """
    Drop all tables. USE WITH EXTREME CAUTION.

    Only used in automated tests to reset state between test runs.
    Never call this in production.
    """
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    logger.info("[Database] All tables dropped")


async def check_connection() -> bool:
    """
    Verify the database connection is healthy.

    Called by GET /health to report database status.

    Returns
    -------
    bool
        True if the database is reachable, False if not.
    """
    try:
        from sqlalchemy import text
        async with AsyncSessionFactory() as session:
            await session.execute(text("SELECT 1"))
        return True
    except Exception as e:
        logger.error(f"[Database] Health check failed: {e}")
        return False