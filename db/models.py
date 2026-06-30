"""
FILE:    db/models.py
PURPOSE: SQLAlchemy ORM models for the user database.
         Defines two tables: users and sessions.
WHY:     Phase 5 stored everything in flat files (token.json,
         gmail_history.json) — fine for one user, broken for many.
         A proper database gives each user isolated state and makes
         every layer (Gmail, ChromaDB, webhook) user-aware.
DATABASE: PostgreSQL on Neon (prod) / SQLite (tests)
         Both work identically via SQLAlchemy — the only difference
         is the DATABASE_URL environment variable.
USED BY: db/database.py, db/user_store.py, auth/middleware.py
DEPENDS: sqlalchemy
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    String,
    Text,
    func,
)
from sqlalchemy.orm import DeclarativeBase, relationship


# ─────────────────────────────────────────────
#  BASE
# ─────────────────────────────────────────────

class Base(DeclarativeBase):
    """
    SQLAlchemy declarative base.
    All models inherit from this so metadata.create_all() creates
    every table in one call.
    """
    pass


# ─────────────────────────────────────────────
#  USER TABLE
# ─────────────────────────────────────────────

class User(Base):
    """
    One row per registered user.

    A user is created the first time someone completes the Google
    OAuth flow. Their tokens, Gmail state, and watch status all live
    here — replacing the single-user token.json and gmail_history.json
    files from Phase 5.

    Columns
    -------
    id               : our internal UUID — used everywhere as the user key
    google_id        : Google's stable user identifier (the 'sub' claim
                       from the id_token). Never changes even if the user
                       changes their email address.
    email            : Gmail address — indexed for webhook user lookup
                       (Pub/Sub notification contains emailAddress, we
                       look up the user by this field)
    name             : display name from Google profile
    picture_url      : Google profile photo URL (for future UI)

    OAuth tokens
    ------------
    access_token     : short-lived token (~1 hour) for Gmail API calls.
                       Refreshed automatically by GmailClient before expiry.
    refresh_token    : long-lived token. Used to get a new access_token
                       without the user logging in again. Must be stored
                       securely — it grants permanent Gmail access.
    token_expiry     : when the current access_token expires (UTC).
                       GmailClient checks this before every API call.

    Gmail watch state
    -----------------
    gmail_history_id : last processed Gmail historyId for this user.
                       Replaces the single-user gmail_history.json file.
    watch_expiry     : when this user's Gmail push watch expires (7 days).
                       Scheduler checks this and renews before expiry.
    watch_active     : True if watch is currently set up and not expired.

    Account state
    -------------
    is_active        : False if user revoked access or was deactivated.
                       Inactive users are skipped by the scheduler and
                       rejected by the middleware.
    created_at       : first login timestamp
    updated_at       : last token refresh or profile update
    """

    __tablename__ = "users"

    # ── Identity ──────────────────────────────────────────────────────
    id        = Column(
        String(36),
        primary_key = True,
        default     = lambda: str(uuid.uuid4()),
        comment     = "Internal UUID — our primary key for this user",
    )
    google_id = Column(
        String(128),
        unique   = True,
        nullable = False,
        index    = True,
        comment  = "Google's stable 'sub' claim — never changes",
    )
    email = Column(
        String(255),
        unique   = True,
        nullable = False,
        index    = True,
        comment  = "Gmail address — used for webhook user routing",
    )
    name        = Column(String(255), nullable=True)
    picture_url = Column(Text,        nullable=True)

    # ── OAuth tokens ──────────────────────────────────────────────────
    access_token  = Column(Text, nullable=False,
                           comment="Short-lived Gmail API token (~1hr)")
    refresh_token = Column(Text, nullable=False,
                           comment="Long-lived token for silent refresh")
    token_expiry  = Column(
        DateTime(timezone=True),
        nullable = True,
        comment  = "UTC expiry of current access_token",
    )

    # ── Gmail watch state ─────────────────────────────────────────────
    gmail_history_id = Column(
        String(64),
        nullable = True,
        comment  = "Last processed Gmail historyId for this user",
    )
    watch_expiry = Column(
        DateTime(timezone=True),
        nullable = True,
        comment  = "UTC expiry of Gmail push watch (7-day lifetime)",
    )
    watch_active = Column(
        Boolean,
        default  = False,
        nullable = False,
        comment  = "True if Gmail watch is currently active",
    )

    # ── Account state ─────────────────────────────────────────────────
    is_active  = Column(Boolean, default=True,  nullable=False)
    created_at = Column(
        DateTime(timezone=True),
        server_default = func.now(),
        nullable       = False,
    )
    updated_at = Column(
        DateTime(timezone=True),
        server_default = func.now(),
        onupdate       = func.now(),
        nullable       = False,
    )

    # ── Relationships ──────────────────────────────────────────────────
    sessions = relationship(
        "Session",
        back_populates = "user",
        cascade        = "all, delete-orphan",
        lazy           = "select",
    )

    # ── Helpers ───────────────────────────────────────────────────────

    @property
    def collection_name(self) -> str:
        """
        The ChromaDB collection name for this user's email chunks.

        WHY PER-USER COLLECTION?
        Isolates data at the database level — no WHERE user_id clause
        needed on every query, and no risk of User A seeing User B's
        emails if a bug accidentally omits a filter.

        Format: email_chunks_{uuid_no_dashes}
        Example: email_chunks_2ac688fcdbc44dd4a7d4a229f1a20265
        """
        return f"email_chunks_{self.id.replace('-', '')}"

    @property
    def needs_token_refresh(self) -> bool:
        """
        True if the access token has expired or is about to expire.
        Refreshes 5 minutes early to avoid API calls failing mid-request.

        WHY TIMEZONE NORMALISATION?
        SQLite stores datetimes as naive (no tz). PostgreSQL stores them
        as tz-aware. Normalising to UTC-aware before comparing makes this
        property work identically in tests (SQLite) and production (Neon).
        """
        if not self.token_expiry:
            return True
        from datetime import timedelta
        now    = datetime.now(timezone.utc)
        expiry = self.token_expiry
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
        return now >= expiry - timedelta(minutes=5)

    @property
    def watch_is_expiring_soon(self) -> bool:
        """
        True if Gmail watch expires within 24 hours.
        Used by the scheduler to decide whether to renew.
        """
        if not self.watch_expiry or not self.watch_active:
            return True
        from datetime import timedelta
        now    = datetime.now(timezone.utc)
        expiry = self.watch_expiry
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
        return now >= expiry - timedelta(hours=24)

    def __repr__(self) -> str:
        return (
            f"User(id={self.id!r} email={self.email!r} "
            f"watch_active={self.watch_active})"
        )


# ─────────────────────────────────────────────
#  SESSION TABLE
# ─────────────────────────────────────────────

class Session(Base):
    """
    One row per active login session.

    When a user completes Google OAuth, the server issues a session
    token — a cryptographically random string stored here. Every API
    request includes this token in the Authorization header.
    The middleware looks it up here to identify the user.

    WHY A SEPARATE SESSIONS TABLE?
    A single user can have multiple active sessions (laptop, phone,
    extension). Storing sessions separately means:
      - Logout from one device without affecting others
      - Revoke all sessions on suspicious activity
      - Audit last-used timestamps per session

    Columns
    -------
    id           : session UUID
    user_id      : foreign key → users.id (cascade delete)
    token        : the random string sent in Authorization header.
                   Indexed for fast lookup on every request.
    is_active    : False if the session was explicitly logged out.
    expires_at   : UTC expiry. Sessions last 30 days by default.
    created_at   : when the session was created (login timestamp)
    last_used_at : updated on every authenticated request — useful
                   for "show active sessions" and idle timeout.
    """

    __tablename__ = "sessions"

    id      = Column(
        String(36),
        primary_key = True,
        default     = lambda: str(uuid.uuid4()),
    )
    user_id = Column(
        String(36),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable = False,
        index    = True,
    )
    token = Column(
        String(128),
        unique   = True,
        nullable = False,
        index    = True,
        comment  = "Sent as: Authorization: Bearer <token>",
    )
    is_active    = Column(Boolean, default=True, nullable=False)
    expires_at   = Column(DateTime(timezone=True), nullable=False)
    created_at   = Column(
        DateTime(timezone=True),
        server_default = func.now(),
        nullable       = False,
    )
    last_used_at = Column(
        DateTime(timezone=True),
        server_default = func.now(),
        nullable       = False,
    )

    # ── Relationship ──────────────────────────────────────────────────
    user = relationship("User", back_populates="sessions")

    # ── Helpers ───────────────────────────────────────────────────────

    @property
    def is_valid(self) -> bool:
        """
        True if this session can be used to authenticate a request.
        A session is valid when it is active AND not expired.
        """
        now     = datetime.now(timezone.utc)
        expiry  = self.expires_at
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
        return self.is_active and expiry > now

    def __repr__(self) -> str:
        return (
            f"Session(id={self.id!r} user_id={self.user_id!r} "
            f"is_active={self.is_active} "
            f"expires_at={self.expires_at!r})"
        )