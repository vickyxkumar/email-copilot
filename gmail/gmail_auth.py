"""
FILE:    gmail/gmail_auth.py
PURPOSE: Handle OAuth2 authentication with Google.
         Gets and refreshes tokens for the Gmail and Pub/Sub APIs.
WHY:     Google requires OAuth2 for Gmail access. This file handles
         the entire auth flow so every other file just calls
         get_gmail_service() or get_credentials() and gets back
         a ready-to-use authenticated client.
FLOW:
         First run  → opens browser → you log in → token.json created
         Every run after → loads token.json → refreshes if expired
USED BY: gmail/gmail_client.py, gmail/gmail_webhook.py
DEPENDS: google-auth, google-auth-oauthlib, google-auth-httplib2,
         google-api-python-client
         .env → GOOGLE_CREDENTIALS_FILE, GOOGLE_TOKEN_FILE
"""

from __future__ import annotations

import os
import json
from pathlib import Path

from dotenv import load_dotenv
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

load_dotenv()


# ─────────────────────────────────────────────
#  SCOPES
# ─────────────────────────────────────────────

# OAuth2 scopes define what your app is allowed to do.
# We request the minimum needed — read-only Gmail access.
#
# gmail.readonly  → read emails, list history, watch inbox
# pubsub          → needed to call gmail.watch() which sets up push notifications
#
# WHY READONLY?
# We never send emails or modify labels from the backend.
# Requesting fewer permissions = users trust your app more.
# If you add send functionality later, add gmail.send scope.
SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/pubsub",
]


# ─────────────────────────────────────────────
#  CONFIG
# ─────────────────────────────────────────────

CREDENTIALS_FILE = os.getenv("GOOGLE_CREDENTIALS_FILE", "credentials.json")
TOKEN_FILE       = os.getenv("GOOGLE_TOKEN_FILE",       "token.json")


# ─────────────────────────────────────────────
#  CORE AUTH FUNCTIONS
# ─────────────────────────────────────────────

def get_credentials() -> Credentials:
    """
    Get valid Google OAuth2 credentials.

    HOW IT WORKS
    ------------
    1. If token.json exists → load it
    2. If the token is still valid → return it as-is
    3. If the token is expired but has a refresh token → refresh it silently
    4. If no token exists at all → open browser for user to log in
    5. Save the (new or refreshed) token to token.json for next time

    Returns
    -------
    google.oauth2.credentials.Credentials
        Valid, ready-to-use credentials object.

    Raises
    ------
    FileNotFoundError
        If credentials.json does not exist in the project root.
    """
    if not Path(CREDENTIALS_FILE).exists():
        raise FileNotFoundError(
            f"credentials.json not found at '{CREDENTIALS_FILE}'.\n"
            "Download it from Google Cloud Console:\n"
            "  APIs & Services → Credentials → OAuth 2.0 Client → Download JSON\n"
            f"Save it as '{CREDENTIALS_FILE}' in your project root."
        )

    creds = None

    # Step 1 — load existing token if it exists
    if Path(TOKEN_FILE).exists():
        creds = Credentials.from_authorized_user_file(TOKEN_FILE, SCOPES)

    # Step 2 — check if credentials are valid and refresh if needed
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            # Step 3 — token expired, refresh silently (no browser needed)
            print("[Auth] Token expired — refreshing silently...")
            creds.refresh(Request())
            print("[Auth] Token refreshed successfully.")
        else:
            # Step 4 — no valid token, run the browser-based OAuth flow
            print("[Auth] No valid token found — opening browser for login...")
            print("[Auth] A browser window will open. Log in with your Gmail account.")
            flow = InstalledAppFlow.from_client_secrets_file(
                CREDENTIALS_FILE, SCOPES
            )
            creds = flow.run_local_server(port=0)
            print("[Auth] Login successful.")

        # Step 5 — save token for next run
        _save_token(creds)

    return creds


def get_gmail_service():
    """
    Build and return an authenticated Gmail API service client.

    USAGE
    -----
        service = get_gmail_service()
        profile = service.users().getProfile(userId='me').execute()
        print(profile['emailAddress'])

    Returns
    -------
    googleapiclient.discovery.Resource
        Authenticated Gmail API v1 client.
    """
    creds = get_credentials()
    service = build("gmail", "v1", credentials=creds)
    return service


def get_pubsub_service():
    """
    Build and return an authenticated Pub/Sub API service client.

    Used by setup_gmail_watch() to verify the topic exists before
    subscribing Gmail to it.

    Returns
    -------
    googleapiclient.discovery.Resource
        Authenticated Pub/Sub v1 client.
    """
    creds = get_credentials()
    service = build("pubsub", "v1", credentials=creds)
    return service


# ─────────────────────────────────────────────
#  GMAIL WATCH
# ─────────────────────────────────────────────

def setup_gmail_watch(project_id: str, topic_name: str) -> dict:
    """
    Tell Gmail to start pushing notifications to your Pub/Sub topic.

    This must be called:
      - Once when your server first starts
      - Every 7 days (Gmail watch expires after 7 days)

    When a new email arrives in Gmail after watch() is called:
      → Gmail publishes a notification to your Pub/Sub topic
      → Pub/Sub pushes it to your /gmail/webhook endpoint
      → Your server processes it

    Parameters
    ----------
    project_id : str
        Your Google Cloud Project ID.
        From .env: PUBSUB_PROJECT_ID
    topic_name : str
        The Pub/Sub topic name (not the full path).
        From .env: PUBSUB_TOPIC_NAME

    Returns
    -------
    dict with keys:
        historyId  : str  — the starting history cursor
        expiration : str  — Unix timestamp when watch expires (7 days)

    Raises
    ------
    HttpError if the Gmail API call fails.
    RuntimeError if topic_name or project_id are missing.

    IMPORTANT
    ---------
    The topic full path must be:
        projects/{project_id}/topics/{topic_name}
    Gmail will not accept a shortened path.
    """
    if not project_id or not topic_name:
        raise RuntimeError(
            "PUBSUB_PROJECT_ID and PUBSUB_TOPIC_NAME must be set in .env"
        )

    topic_path = f"projects/{project_id}/topics/{topic_name}"

    service = get_gmail_service()

    watch_request = {
        "labelIds"  : ["INBOX"],   # only watch INBOX, not Sent/Spam/Drafts
        "topicName" : topic_path,
    }

    print(f"[Auth] Setting up Gmail watch on topic: {topic_path}")

    try:
        response = service.users().watch(
            userId  = "me",
            body    = watch_request,
        ).execute()

        history_id = response.get("historyId")
        expiration = response.get("expiration")

        print(f"[Auth] Gmail watch active.")
        print(f"[Auth] Starting historyId: {history_id}")
        print(f"[Auth] Watch expires at:   {expiration} (Unix ms)")
        print(f"[Auth] You must call setup_gmail_watch() again before expiry.")

        return response

    except HttpError as e:
        raise HttpError(
            f"Failed to set up Gmail watch: {e}\n"
            "Common causes:\n"
            "  1. gmail-api-push@system.gserviceaccount.com not added as "
            "Pub/Sub Publisher on your topic\n"
            "  2. Cloud Pub/Sub API not enabled in your project\n"
            "  3. Topic path is wrong — check PUBSUB_PROJECT_ID and "
            "PUBSUB_TOPIC_NAME in .env",
            e.resp,
        )


def stop_gmail_watch() -> None:
    """
    Tell Gmail to stop pushing notifications.

    Call this when shutting down the server cleanly.
    Gmail stops automatically after 7 days anyway, but calling stop()
    immediately is good practice to avoid unexpected webhook calls.
    """
    service = get_gmail_service()
    service.users().stop(userId="me").execute()
    print("[Auth] Gmail watch stopped.")


# ─────────────────────────────────────────────
#  TOKEN UTILITIES
# ─────────────────────────────────────────────

def _save_token(creds: Credentials) -> None:
    """
    Save credentials to token.json for reuse on next run.
    token.json contains the access token and refresh token.

    SECURITY NOTE
    -------------
    token.json gives full access to the Gmail account it was created for.
    It is already in .gitignore — never commit it to version control.
    """
    with open(TOKEN_FILE, "w") as f:
        f.write(creds.to_json())
    print(f"[Auth] Token saved to {TOKEN_FILE}")


def get_authenticated_email() -> str:
    """
    Return the Gmail address of the authenticated user.
    Useful for logging and the /health endpoint.

    Returns
    -------
    str  e.g. "yourname@gmail.com"
         or "" if the call fails.
    """
    try:
        service = get_gmail_service()
        profile = service.users().getProfile(userId="me").execute()
        return profile.get("emailAddress", "")
    except Exception:
        return ""


def is_authenticated() -> bool:
    """
    Quick check — do we have a valid token right now?
    Used by the /health endpoint to report auth status.

    Returns
    -------
    bool  True if token exists and is valid or refreshable.
    """
    try:
        if not Path(TOKEN_FILE).exists():
            return False
        creds = Credentials.from_authorized_user_file(TOKEN_FILE, SCOPES)
        # Valid = not expired. Refreshable = has refresh_token even if expired.
        return creds.valid or bool(creds.refresh_token)
    except Exception:
        return False