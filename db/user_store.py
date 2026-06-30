"""
FILE:    db/user_store.py
PURPOSE: All database read/write operations for User and Session.
WHY:     Nothing outside this file touches SQLAlchemy directly.
         Routes, middleware, and the Gmail layer call these functions
         instead — if the schema changes, only this file changes.
         This is the Repository Pattern applied to the user database,
         mirroring how chroma_store.py wraps ChromaDB.
USED BY: auth/oauth_flow.py, auth/middleware.py,
         gmail/gmail_client.py (token refresh),
         gmail/gmail_webhook.py (user routing),
         scheduler/watch_renewal.py
DEPENDS: db/models.py, db/database.py (AsyncSession)
"""

from __future__ import annotations

import logging
import secrets
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from db.models import Session, User

logger = logging.getLogger(__name__)

# Session tokens last 30 days by default
SESSION_TTL_DAYS = 30


# ─────────────────────────────────────────────
#  USER — CREATE / READ
# ─────────────────────────────────────────────

async def create_user(
    db           : AsyncSession,
    google_id    : str,
    email        : str,
    name         : str,
    access_token : str,
    refresh_token: str,
    token_expiry : datetime,
    picture_url  : str = "",
) -> User:
    """
    Create a new user row after their first Google OAuth login.

    Called by auth/oauth_flow.py when the Google callback is received
    for an email address not yet in the database.

    Parameters
    ----------
    db            : AsyncSession from get_db()
    google_id     : Google's stable 'sub' claim from the id_token
    email         : Gmail address
    name          : display name from Google profile
    access_token  : short-lived Gmail API token
    refresh_token : long-lived refresh token
    token_expiry  : UTC datetime when access_token expires
    picture_url   : Google profile photo URL (optional)

    Returns
    -------
    User  the newly created and committed user row
    """
    user = User(
        google_id     = google_id,
        email         = email.lower().strip(),
        name          = name,
        picture_url   = picture_url or None,
        access_token  = access_token,
        refresh_token = refresh_token,
        token_expiry  = token_expiry,
        is_active     = True,
        watch_active  = False,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    logger.info(f"[UserStore] Created user: {user.email} (id={user.id})")
    return user


async def get_user_by_google_id(
    db: AsyncSession, google_id: str
) -> User | None:
    """
    Look up a user by their Google sub claim.

    Called by auth/oauth_flow.py on every OAuth callback — if found,
    we update their tokens; if not found, we create a new row.

    Parameters
    ----------
    google_id : str  Google's stable user identifier

    Returns
    -------
    User or None if not registered yet
    """
    result = await db.execute(
        select(User).where(User.google_id == google_id)
    )
    return result.scalar_one_or_none()


async def get_user_by_email(
    db: AsyncSession, email: str
) -> User | None:
    """
    Look up a user by Gmail address.

    Called by gmail/gmail_webhook.py — Pub/Sub notifications contain
    the emailAddress field, which we use to find the right user row
    and load their tokens, history_id, and ChromaDB collection.

    Parameters
    ----------
    email : str  Gmail address (case-insensitive)

    Returns
    -------
    User or None if not registered
    """
    result = await db.execute(
        select(User).where(User.email == email.lower().strip())
    )
    return result.scalar_one_or_none()


async def get_user_by_id(
    db: AsyncSession, user_id: str
) -> User | None:
    """
    Look up a user by our internal UUID.

    Called by auth/middleware.py after validating a session token —
    the session row contains user_id, which we use to load the full
    user object and inject it into the request.

    Parameters
    ----------
    user_id : str  internal UUID

    Returns
    -------
    User or None if not found
    """
    result = await db.execute(
        select(User).where(User.id == user_id)
    )
    return result.scalar_one_or_none()


async def get_all_active_users(db: AsyncSession) -> list[User]:
    """
    Return all users with is_active=True.

    Called by scheduler/watch_renewal.py every 6 hours to check
    which users have watches expiring soon and need renewal.

    Returns
    -------
    list[User]  may be empty if no users are registered yet
    """
    result = await db.execute(
        select(User).where(User.is_active == True)
    )
    return list(result.scalars().all())


# ─────────────────────────────────────────────
#  USER — UPDATE
# ─────────────────────────────────────────────

async def upsert_user(
    db           : AsyncSession,
    google_id    : str,
    email        : str,
    name         : str,
    access_token : str,
    refresh_token: str,
    token_expiry : datetime,
    picture_url  : str = "",
) -> tuple[User, bool]:
    """
    Create a new user or update an existing one.

    The single entry point for auth/oauth_flow.py — handles both first
    login (create) and returning login (update tokens). Returns the user
    and a boolean indicating whether it was just created.

    Parameters
    ----------
    (same as create_user)

    Returns
    -------
    tuple[User, bool]  (user, was_created)
        was_created=True  → first login, new row created
        was_created=False → returning login, tokens updated
    """
    existing = await get_user_by_google_id(db, google_id)

    if existing is None:
        user = await create_user(
            db, google_id, email, name,
            access_token, refresh_token, token_expiry, picture_url,
        )
        return user, True

    # Returning user — update tokens and profile
    await db.execute(
        update(User)
        .where(User.id == existing.id)
        .values(
            email         = email.lower().strip(),
            name          = name,
            picture_url   = picture_url or existing.picture_url,
            access_token  = access_token,
            refresh_token = refresh_token,
            token_expiry  = token_expiry,
            is_active     = True,   # re-activate if previously deactivated
        )
    )
    await db.commit()
    await db.refresh(existing)
    logger.info(f"[UserStore] Updated tokens for: {existing.email}")
    return existing, False


async def update_tokens(
    db           : AsyncSession,
    user_id      : str,
    access_token : str,
    refresh_token: str,
    token_expiry : datetime,
) -> None:
    """
    Update a user's OAuth tokens after a silent refresh.

    Called by gmail/gmail_client.py when it detects the access_token
    has expired and successfully gets a new one using the refresh_token.

    Parameters
    ----------
    user_id      : str       internal user UUID
    access_token : str       new short-lived token
    refresh_token: str       new refresh token (Google rotates these)
    token_expiry : datetime  UTC expiry of the new access_token
    """
    await db.execute(
        update(User)
        .where(User.id == user_id)
        .values(
            access_token  = access_token,
            refresh_token = refresh_token,
            token_expiry  = token_expiry,
        )
    )
    await db.commit()
    logger.debug(f"[UserStore] Tokens refreshed for user_id={user_id}")


async def update_history_id(
    db        : AsyncSession,
    user_id   : str,
    history_id: str,
) -> None:
    """
    Update a user's last processed Gmail historyId.

    Called by gmail/gmail_webhook.py after successfully ingesting
    all new messages for a webhook notification.
    Saved AFTER ingestion (not before) so a crash mid-ingest
    triggers a retry on the next notification.

    Parameters
    ----------
    user_id    : str  internal user UUID
    history_id : str  the new historyId to save
    """
    await db.execute(
        update(User)
        .where(User.id == user_id)
        .values(gmail_history_id=history_id)
    )
    await db.commit()
    logger.debug(
        f"[UserStore] historyId updated for user_id={user_id}: {history_id}"
    )


async def update_watch(
    db        : AsyncSession,
    user_id   : str,
    history_id: str,
    expiry    : datetime,
    active    : bool = True,
) -> None:
    """
    Update a user's Gmail watch state after calling gmail.watch().

    Called by auth/oauth_flow.py (first watch setup) and
    scheduler/watch_renewal.py (periodic renewal).

    Parameters
    ----------
    user_id    : str       internal user UUID
    history_id : str       starting historyId from the watch() response
    expiry     : datetime  UTC expiry (7 days from now)
    active     : bool      True = watch is running, False = stopped
    """
    await db.execute(
        update(User)
        .where(User.id == user_id)
        .values(
            gmail_history_id = history_id,
            watch_expiry     = expiry,
            watch_active     = active,
        )
    )
    await db.commit()
    logger.info(
        f"[UserStore] Watch updated for user_id={user_id} "
        f"active={active} expiry={expiry.isoformat()}"
    )


async def deactivate_user(db: AsyncSession, user_id: str) -> None:
    """
    Deactivate a user (soft delete).

    Deactivated users cannot authenticate and are skipped by the
    scheduler. Their data is preserved — use delete_user() if you
    want permanent removal.

    Called when a user revokes Gmail access via the Google account
    security page — the webhook will start returning auth errors,
    which triggers deactivation.
    """
    await db.execute(
        update(User).where(User.id == user_id).values(
            is_active    = False,
            watch_active = False,
        )
    )
    await db.commit()
    logger.info(f"[UserStore] Deactivated user_id={user_id}")


async def delete_user(db: AsyncSession, user_id: str) -> None:
    """
    Permanently delete a user and all their sessions (cascade).

    NOTE: This does NOT delete their ChromaDB collection.
    The caller must delete the ChromaDB collection separately:
        store = ChromaStore(collection_name=user.collection_name)
        store.delete_all()

    Called when a user explicitly requests account deletion.
    """
    user = await get_user_by_id(db, user_id)
    if user:
        await db.delete(user)
        await db.commit()
        logger.info(f"[UserStore] Deleted user_id={user_id}")


# ─────────────────────────────────────────────
#  SESSION — CREATE / READ / DELETE
# ─────────────────────────────────────────────

async def create_session(
    db      : AsyncSession,
    user_id : str,
    ttl_days: int = SESSION_TTL_DAYS,
) -> Session:
    """
    Issue a new session token for a user after successful OAuth login.

    Generates a cryptographically random token (256 bits of entropy)
    and stores it in the sessions table. The token is returned to the
    caller and sent to the client as:
        Authorization: Bearer <token>

    Parameters
    ----------
    db       : AsyncSession
    user_id  : str  internal user UUID
    ttl_days : int  how many days until the session expires (default 30)

    Returns
    -------
    Session  the newly created session row (includes the token)
    """
    token = secrets.token_urlsafe(32)   # 32 bytes = 256 bits of entropy
    expires_at = datetime.now(timezone.utc) + timedelta(days=ttl_days)

    session = Session(
        user_id    = user_id,
        token      = token,
        expires_at = expires_at,
        is_active  = True,
    )
    db.add(session)
    await db.commit()
    await db.refresh(session)
    logger.info(
        f"[UserStore] Session created for user_id={user_id} "
        f"expires={expires_at.date()}"
    )
    return session


async def get_session_by_token(
    db: AsyncSession, token: str
) -> Session | None:
    """
    Look up a session by its token string.

    Called on every authenticated API request by auth/middleware.py.
    Returns the session row (which contains user_id) or None if the
    token is invalid, expired, or deactivated.

    The caller should check session.is_valid before using the session.

    Parameters
    ----------
    token : str  the raw token from the Authorization header

    Returns
    -------
    Session or None
    """
    result = await db.execute(
        select(Session).where(Session.token == token)
    )
    return result.scalar_one_or_none()


async def touch_session(db: AsyncSession, session_id: str) -> None:
    """
    Update last_used_at for a session.

    Called by auth/middleware.py on every authenticated request.
    Enables idle-timeout logic and "active sessions" display in future.

    Parameters
    ----------
    session_id : str  the session UUID (not the token)
    """
    await db.execute(
        update(Session)
        .where(Session.id == session_id)
        .values(last_used_at=datetime.now(timezone.utc))
    )
    await db.commit()


async def deactivate_session(db: AsyncSession, token: str) -> None:
    """
    Deactivate a single session (logout from one device).

    The session row is kept for audit purposes — is_active=False
    means it will fail the is_valid check on every subsequent request.

    Parameters
    ----------
    token : str  the token from the Authorization header
    """
    await db.execute(
        update(Session)
        .where(Session.token == token)
        .values(is_active=False)
    )
    await db.commit()
    logger.info("[UserStore] Session deactivated")


async def deactivate_all_sessions(
    db: AsyncSession, user_id: str
) -> None:
    """
    Deactivate ALL sessions for a user (logout from all devices).

    Called when suspicious activity is detected or when the user
    explicitly requests "sign out everywhere".

    Parameters
    ----------
    user_id : str  internal user UUID
    """
    await db.execute(
        update(Session)
        .where(Session.user_id == user_id)
        .values(is_active=False)
    )
    await db.commit()
    logger.info(
        f"[UserStore] All sessions deactivated for user_id={user_id}"
    )