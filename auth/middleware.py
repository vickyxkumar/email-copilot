"""
FILE:    auth/middleware.py
PURPOSE: FastAPI dependency functions that validate the Bearer session
         token and inject the authenticated User into route handlers.
WHY DEPENDS() OVER BaseHTTPMiddleware:
         BaseHTTPMiddleware runs on EVERY request — including
         /auth/callback, /health, and /gmail/webhook which have
         their own auth logic or no auth at all. Using Depends()
         makes auth opt-in per route: routes that need a user declare
         it, routes that don't are unaffected. This is the standard
         FastAPI pattern and the cleaner choice for a mixed-auth API.
USAGE IN ROUTES:
         from auth.middleware import get_current_user
         from db.models import User

         @router.post('/analyze')
         async def analyze(
             request : AnalyzeRequest,
             user    : User       = Depends(get_current_user),
             analyzer: EmailAnalyzer = Depends(dep_analyzer),
             db      : AsyncSession  = Depends(get_db),
         ):
             # user.id, user.email, user.collection_name all available
             ...
USED BY: api/routes.py (every protected endpoint)
DEPENDS: db/user_store.py, db/database.py
"""

from __future__ import annotations

import logging

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from db.database import get_db
from db.models import User
from db.user_store import get_session_by_token, get_user_by_id, touch_session

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────
#  BEARER SCHEME
# ─────────────────────────────────────────────

# auto_error=False means FastAPI returns None instead of a generic 401
# when the Authorization header is absent. We handle the missing-token
# case ourselves so we can provide a clear, consistent error message.
_bearer_scheme = HTTPBearer(auto_error=False)


# ─────────────────────────────────────────────
#  CORE DEPENDENCY
# ─────────────────────────────────────────────

async def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    db         : AsyncSession                        = Depends(get_db),
) -> User:
    """
    Validate the Bearer token and return the authenticated User.

    This is the primary auth dependency. Add it to any route that
    requires a logged-in user:
        user: User = Depends(get_current_user)

    AUTH CHAIN (in order)
    ─────────────────────
    1. Extract token from  Authorization: Bearer <token>
    2. Look up the Session row by token
    3. Check session.is_valid  (is_active=True AND not expired)
    4. Load the User row by session.user_id
    5. Check user.is_active
    6. Touch the session (update last_used_at)
    7. Return the User

    Any step failing raises HTTP 401 with a descriptive message.

    Parameters
    ----------
    credentials : HTTPAuthorizationCredentials | None
        Extracted by FastAPI's HTTPBearer scheme from the header.
        None if the Authorization header is absent or malformed.
    db : AsyncSession
        Injected by FastAPI's get_db dependency.

    Returns
    -------
    User  the authenticated, active user

    Raises
    ------
    HTTPException 401 if authentication fails for any reason.
    """
    # ── Step 1: token present ─────────────────────────────────────────
    if credentials is None or not credentials.credentials:
        raise HTTPException(
            status_code = status.HTTP_401_UNAUTHORIZED,
            detail      = (
                "Authentication required. "
                "Include your session token as: "
                "Authorization: Bearer <token>"
            ),
            headers     = {"WWW-Authenticate": "Bearer"},
        )

    token = credentials.credentials

    # ── Step 2: look up session ───────────────────────────────────────
    session = await get_session_by_token(db, token)
    if session is None:
        logger.warning(f"[Auth] Unknown token: {token[:10]}...")
        raise HTTPException(
            status_code = status.HTTP_401_UNAUTHORIZED,
            detail      = "Session not found. Please log in again.",
            headers     = {"WWW-Authenticate": "Bearer"},
        )

    # ── Step 3: session validity ──────────────────────────────────────
    # is_valid checks both is_active=True AND expires_at > now
    if not session.is_valid:
        reason = (
            "Session has expired."
            if session.is_active
            else "Session has been revoked."
        )
        logger.info(
            f"[Auth] Invalid session for user_id={session.user_id}: {reason}"
        )
        raise HTTPException(
            status_code = status.HTTP_401_UNAUTHORIZED,
            detail      = f"{reason} Please log in again.",
            headers     = {"WWW-Authenticate": "Bearer"},
        )

    # ── Step 4: load user ─────────────────────────────────────────────
    user = await get_user_by_id(db, session.user_id)
    if user is None:
        logger.error(
            f"[Auth] Session references non-existent user_id={session.user_id}"
        )
        raise HTTPException(
            status_code = status.HTTP_401_UNAUTHORIZED,
            detail      = "User account not found.",
            headers     = {"WWW-Authenticate": "Bearer"},
        )

    # ── Step 5: user active ───────────────────────────────────────────
    if not user.is_active:
        logger.info(f"[Auth] Deactivated user attempted access: {user.email}")
        raise HTTPException(
            status_code = status.HTTP_401_UNAUTHORIZED,
            detail      = (
                "Your account has been deactivated. "
                "Please contact support if this is unexpected."
            ),
            headers     = {"WWW-Authenticate": "Bearer"},
        )

    # ── Step 6: touch session ─────────────────────────────────────────
    # Updates last_used_at — used for idle-timeout and session auditing.
    # Fire-and-forget: if this fails we still let the request through.
    try:
        await touch_session(db, session.id)
    except Exception as e:
        logger.warning(f"[Auth] touch_session failed (non-fatal): {e}")

    logger.debug(f"[Auth] Authenticated: {user.email} (user_id={user.id})")

    # ── Step 7: return user ───────────────────────────────────────────
    return user


# ─────────────────────────────────────────────
#  OPTIONAL AUTH DEPENDENCY
# ─────────────────────────────────────────────

async def get_current_user_optional(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    db         : AsyncSession                        = Depends(get_db),
) -> User | None:
    """
    Like get_current_user but returns None instead of raising 401
    when no token is provided.

    Use for endpoints that work for both authenticated and anonymous
    users but provide richer responses when authenticated.

    Example
    -------
        @router.get('/health')
        async def health(
            user: User | None = Depends(get_current_user_optional),
        ):
            # basic health info for anonymous
            # per-user info when authenticated
            ...
    """
    if credentials is None or not credentials.credentials:
        return None
    try:
        return await get_current_user(credentials=credentials, db=db)
    except HTTPException:
        return None


# ─────────────────────────────────────────────
#  CONVENIENCE: EXTRACT USER FROM REQUEST STATE
# ─────────────────────────────────────────────

def get_user_from_state(request) -> User | None:
    """
    Read the user object from request.state if it was injected
    by an upstream middleware or dependency.

    Not used in the primary auth flow (Depends handles that), but
    useful for logging middleware or error handlers that need to
    identify the user without re-running the full auth chain.
    """
    return getattr(request.state, "user", None)