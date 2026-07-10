"""
FILE:    auth/oauth_flow.py
PURPOSE: Google OAuth2 login flow — four endpoints that handle the
         complete authentication lifecycle.
ENDPOINTS:
         GET  /auth/login     → redirect user to Google login page
         GET  /auth/callback  → Google redirects back here with a code
                                exchange code → tokens → upsert user →
                                issue session → redirect to app
         POST /auth/logout    → deactivate current session
         GET  /auth/me        → return current user's profile
FLOW:
         1. User hits GET /auth/login
         2. Server generates a state token (CSRF protection) and
            redirects to Google's OAuth consent screen
         3. User approves permissions on Google
         4. Google redirects to GET /auth/callback?code=...&state=...
         5. Server validates state, exchanges code for tokens
         6. Server extracts user identity from id_token (no extra API call)
         7. Server upserts the user in PostgreSQL
         8. Server sets up Gmail watch for the user
         9. Server issues a session token and redirects to the app
WHY NO PASSWORD?
         Google handles identity verification. We never store passwords
         or implement password reset. Users who revoke Google access are
         automatically deactivated.
USED BY: api/main.py (router mounting)
DEPENDS: db/user_store.py, db/database.py,
         gmail/gmail_auth.py (watch setup)
"""

from __future__ import annotations

import json
import logging
import os
import secrets
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from google.auth.transport import requests as grequests
from google.oauth2 import id_token as google_id_token
from google_auth_oauthlib.flow import Flow
from sqlalchemy.ext.asyncio import AsyncSession

from db.database import get_db
from db.user_store import (
    create_session,
    deactivate_session,
    get_session_by_token,
    get_user_by_id,
    update_watch,
    upsert_user,
)

load_dotenv()
logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["auth"])


# ─────────────────────────────────────────────
#  CONFIGURATION
# ─────────────────────────────────────────────

# Scopes requested from Google.
# These cover both identity (openid, email, profile) AND
# Gmail access (readonly + pubsub for watch setup).
# The user sees all of these on the Google consent screen.
SCOPES = [
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/pubsub",
]

# Where Google redirects after the user approves permissions.
# Must exactly match one of the Authorised redirect URIs in
# Google Cloud Console → APIs & Services → Credentials → OAuth client.
REDIRECT_URI = os.getenv(
    "GOOGLE_REDIRECT_URI",
    "https://email-copilot.fly.dev/auth/callback",
)

# Where to send the user after successful login.
# In Phase 5 (Chrome extension) this will be a chrome-extension:// URL.
# For now it points to the Swagger UI so you can test immediately.
POST_LOGIN_REDIRECT = os.getenv(
    "POST_LOGIN_REDIRECT",
    "https://email-copilot.fly.dev/docs",
)

PUBSUB_PROJECT_ID = os.getenv("PUBSUB_PROJECT_ID", "")
PUBSUB_TOPIC_NAME = os.getenv("PUBSUB_TOPIC_NAME", "")


# ─────────────────────────────────────────────
#  HELPERS
# ─────────────────────────────────────────────

def _build_flow(state: str | None = None) -> Flow:
    """
    Build a Google OAuth Flow from environment variables.

    WHY from_client_config INSTEAD OF from_client_secrets_file?
    In production (Fly.io) there is no credentials.json file on disk.
    We store the client_id and client_secret as Fly.io secrets and
    reconstruct the config dict at runtime. No file required.

    If GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET are not set, falls
    back to loading credentials.json from GOOGLE_CREDENTIALS_FILE —
    useful for local development where the file exists.
    """
    client_id     = os.getenv("GOOGLE_CLIENT_ID",     "")
    client_secret = os.getenv("GOOGLE_CLIENT_SECRET", "")

    if client_id and client_secret:
        # Production path — build config from env vars
        client_config = {
            "web": {
                "client_id"    : client_id,
                "client_secret": client_secret,
                "redirect_uris": [REDIRECT_URI],
                "auth_uri"     : "https://accounts.google.com/o/oauth2/auth",
                "token_uri"    : "https://oauth2.googleapis.com/token",
            }
        }
        flow = Flow.from_client_config(
            client_config,
            scopes       = SCOPES,
            redirect_uri = REDIRECT_URI,
            state        = state,
        )
        # Tell the library to use PKCE — required for Web application clients
        # created after 2023. Generates code_verifier + code_challenge automatically.
        flow.code_challenge_method = "S256"
    else:
        # Local development fallback — use credentials.json file
        creds_file = os.getenv("GOOGLE_CREDENTIALS_FILE", "credentials.json")
        flow = Flow.from_client_secrets_file(
            creds_file,
            scopes       = SCOPES,
            redirect_uri = REDIRECT_URI,
            state        = state,
        )

    return flow


def _get_token_from_request(request: Request) -> str | None:
    """
    Extract the Bearer token from the Authorization header.

    Expected header format:
        Authorization: Bearer <session_token>

    Returns the raw token string or None if the header is absent
    or malformed.
    """
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return None
    return auth_header[len("Bearer "):].strip() or None


# ─────────────────────────────────────────────
#  ENDPOINTS
# ─────────────────────────────────────────────

@router.get("/login")
async def login(request: Request):
    """
    Step 1 — Generate the Google OAuth URL and redirect the user there.

    Generates a cryptographically random state token for CSRF protection
    and stores it in the session. Google will echo it back in the callback
    so we can verify the callback is genuine.

    The user is redirected to Google's consent screen where they:
      1. Log in with their Gmail account (if not already logged in)
      2. See the list of permissions being requested
      3. Click Allow

    Query params
    ------------
    next : optional redirect URL after login (default: POST_LOGIN_REDIRECT)
           Useful for the Chrome extension to specify its own callback URL.
    """
    # Generate state for CSRF protection
    state = secrets.token_urlsafe(32)

    # Store state in the server-side session
    # Using a simple cookie here — replace with Redis for multi-instance
    request.session["oauth_state"] = state

    # Optionally carry a 'next' redirect through the OAuth flow
    next_url = request.query_params.get("next", POST_LOGIN_REDIRECT)
    request.session["oauth_next"] = next_url

    flow     = _build_flow(state=state)
    auth_url, _ = flow.authorization_url(
        access_type              = "offline",   # get refresh_token
        prompt                   = "consent",   # always show consent (ensures refresh_token)
        include_granted_scopes   = "true",
    )

    # Store the code_verifier so the callback can send it during token exchange
    if hasattr(flow, 'code_verifier') and flow.code_verifier:
        request.session["oauth_code_verifier"] = flow.code_verifier

    logger.info(f"[OAuth] Login initiated → redirecting to Google")
    return RedirectResponse(url=auth_url)


@router.get("/callback")
async def callback(
    request: Request,
    code    : str | None = None,
    state   : str | None = None,
    error   : str | None = None,
    db      : AsyncSession = Depends(get_db),
):
    """
    Step 2 — Google redirects here after the user approves permissions.

    WHAT HAPPENS HERE (in order):
    1. Check for errors (user denied, scope mismatch, etc.)
    2. Validate the state token (CSRF check)
    3. Exchange the authorization code for tokens
    4. Extract user identity from the id_token (no extra API call)
    5. Upsert the user in PostgreSQL
    6. Set up Gmail watch for new emails (if not already active)
    7. Issue a session token
    8. Redirect to POST_LOGIN_REDIRECT with session token in URL fragment

    WHY FRAGMENT (#) NOT QUERY PARAM (?)?
    The session token in a query param (?token=...) appears in server
    logs and browser history — a security risk. The URL fragment
    (#token=...) never leaves the browser and is not logged anywhere.
    The Chrome extension's JavaScript reads it from window.location.hash.

    Query params (from Google)
    --------------------------
    code  : authorization code to exchange for tokens
    state : echoed back state token for CSRF verification
    error : set if user denied access or something went wrong
    """
    # ── Error from Google ─────────────────────────────────────────────
    if error:
        logger.warning(f"[OAuth] Callback error from Google: {error}")
        raise HTTPException(
            status_code = 400,
            detail      = f"Google OAuth error: {error}",
        )

    if not code:
        raise HTTPException(
            status_code = 400,
            detail      = "Missing authorization code in callback.",
        )

    # ── CSRF state validation ─────────────────────────────────────────
    expected_state = request.session.get("oauth_state")
    if not expected_state or state != expected_state:
        logger.warning(
            f"[OAuth] State mismatch — possible CSRF attack. "
            f"expected={expected_state!r} got={state!r}"
        )
        raise HTTPException(
            status_code = 400,
            detail      = "Invalid state parameter. Please try logging in again.",
        )

    next_url = request.session.pop("oauth_next", POST_LOGIN_REDIRECT)
    request.session.pop("oauth_state", None)

    # ── Exchange code for tokens ──────────────────────────────────────
    try:
        flow = _build_flow(state=state)
        # Retrieve and send the code_verifier stored during /auth/login
        code_verifier = request.session.pop("oauth_code_verifier", None)
        if code_verifier:
            flow.fetch_token(code=code, code_verifier=code_verifier)
        else:
            flow.fetch_token(code=code)
        credentials = flow.credentials
    except Exception as e:
        logger.error(f"[OAuth] Token exchange failed: {e}")
        raise HTTPException(
            status_code = 400,
            detail      = f"Token exchange failed: {str(e)}",
        )

    # ── Extract user identity from id_token ───────────────────────────
    # The id_token is a signed JWT from Google containing the user's
    # identity. Verifying it here confirms it was issued by Google
    # for our client_id — no separate userinfo API call needed.
    try:
        claims = google_id_token.verify_oauth2_token(
            credentials.id_token,
            grequests.Request(),
            audience = os.getenv("GOOGLE_CLIENT_ID", ""),
        )
    except Exception as e:
        logger.error(f"[OAuth] id_token verification failed: {e}")
        raise HTTPException(
            status_code = 400,
            detail      = "Could not verify Google identity token.",
        )

    google_id   = claims["sub"]
    email       = claims["email"]
    name        = claims.get("name", "")
    picture_url = claims.get("picture", "")

    if not claims.get("email_verified", False):
        raise HTTPException(
            status_code = 400,
            detail      = "Google email address is not verified.",
        )

    # ── Calculate token expiry ────────────────────────────────────────
    expires_in   = credentials.token.get("expires_in", 3600) if isinstance(
        credentials.token, dict
    ) else 3600
    token_expiry = datetime.now(timezone.utc) + timedelta(seconds=expires_in)

    # ── Upsert user in PostgreSQL ─────────────────────────────────────
    user, was_created = await upsert_user(
        db            = db,
        google_id     = google_id,
        email         = email,
        name          = name,
        access_token  = credentials.token if isinstance(
            credentials.token, str
        ) else credentials.token.get("access_token", ""),
        refresh_token = credentials.refresh_token or "",
        token_expiry  = token_expiry,
        picture_url   = picture_url,
    )

    action = "registered" if was_created else "logged in"
    logger.info(f"[OAuth] User {action}: {email} (id={user.id})")

    # ── Set up Gmail watch (first login only, or if not active) ───────
    if (was_created or not user.watch_active) and PUBSUB_PROJECT_ID:
        try:
            from gmail.gmail_auth import setup_gmail_watch
            # Build temporary credentials for this user's Gmail watch
            from google.oauth2.credentials import Credentials as GCredentials
            g_creds = GCredentials(
                token         = user.access_token,
                refresh_token = user.refresh_token,
                token_uri     = "https://oauth2.googleapis.com/token",
                client_id     = os.getenv("GOOGLE_CLIENT_ID", ""),
                client_secret = os.getenv("GOOGLE_CLIENT_SECRET", ""),
            )
            watch_response = setup_gmail_watch(
                PUBSUB_PROJECT_ID,
                PUBSUB_TOPIC_NAME,
                credentials=g_creds,
            )
            watch_expiry = datetime.fromtimestamp(
                int(watch_response.get("expiration", 0)) / 1000,
                tz=timezone.utc,
            )
            await update_watch(
                db         = db,
                user_id    = user.id,
                history_id = str(watch_response.get("historyId", "")),
                expiry     = watch_expiry,
                active     = True,
            )
            logger.info(f"[OAuth] Gmail watch set up for {email}")
        except Exception as e:
            # Watch setup failure is non-fatal — user is still logged in.
            # They can manually trigger watch via POST /gmail/watch/start.
            logger.warning(f"[OAuth] Gmail watch setup failed for {email}: {e}")

    # ── Issue session token ───────────────────────────────────────────
    session = await create_session(db, user.id)

    # Return JSON with the token — extension reads this directly
    response = JSONResponse({
        "status"      : "success",
        "access_token": session.token,
        "token_type"  : "bearer",
        "user_id"     : user.id,
        "email"       : user.email,
        "name"        : user.name,
        "picture_url" : user.picture_url or "",
    })

    # Also set it as a cookie so the browser has it too
    # SameSite=None + Secure=False for localhost dev
    # SameSite=None + Secure=True for production (Fly.io)
    is_production = os.getenv("ENVIRONMENT", "development") == "production"

    response.set_cookie(
        key      = "access_token",
        value    = session.token,
        max_age  = 60 * 60 * 24 * 30,   # 30 days — matches session TTL
        httponly = False,                  # extension JS needs to read it
        secure   = is_production,          # True on Fly.io, False on localhost
        samesite = "lax",                  # allows cross-site in extension context
    )

    return response



@router.post("/logout")
async def logout(
    request: Request,
    db     : AsyncSession = Depends(get_db),
):
    """
    Deactivate the current session (logout from this device).

    Requires the session token in the Authorization header:
        Authorization: Bearer <session_token>

    The session row is kept in the database for audit purposes but
    marked as is_active=False so all subsequent requests are rejected.
    """
    token = _get_token_from_request(request)
    if not token:
        raise HTTPException(
            status_code = 401,
            detail      = "No session token provided.",
        )

    await deactivate_session(db, token)
    logger.info("[OAuth] User logged out")
    return JSONResponse({"status": "logged_out"})


@router.get("/me")
async def me(
    request: Request,
    db     : AsyncSession = Depends(get_db),
):
    """
    Return the current user's profile.

    Requires a valid session token in the Authorization header.
    Used by the Chrome extension on startup to verify the session
    is still valid and display the user's name and avatar.

    Returns
    -------
    JSON with: user_id, email, name, picture_url,
               watch_active, gmail_history_id, created_at
    """
    token = _get_token_from_request(request)
    if not token:
        raise HTTPException(
            status_code = 401,
            detail      = "Authorization header missing or malformed.",
        )

    session = await get_session_by_token(db, token)
    if not session or not session.is_valid:
        raise HTTPException(
            status_code = 401,
            detail      = "Session token is invalid or expired.",
        )

    user = await get_user_by_id(db, session.user_id)
    if not user or not user.is_active:
        raise HTTPException(
            status_code = 401,
            detail      = "User account not found or deactivated.",
        )

    return JSONResponse({
        "user_id"         : user.id,
        "email"           : user.email,
        "name"            : user.name,
        "picture_url"     : user.picture_url,
        "watch_active"    : user.watch_active,
        "gmail_history_id": user.gmail_history_id,
        "created_at"      : user.created_at.isoformat() if user.created_at else None,
    })