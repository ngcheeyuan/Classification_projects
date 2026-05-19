"""OAuth2 helper for Gmail API access."""

import json
from pathlib import Path

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]
CREDENTIALS_FILE = Path(__file__).parent.parent / "config" / "gmail_credentials.json"
TOKEN_FILE = Path(__file__).parent.parent / "config" / "gmail_token.json"


def get_gmail_service():
    """
    Returns an authenticated Gmail API service resource.

    On first call, opens a browser for OAuth consent and saves the token.
    Subsequent calls silently refresh the token if expired.
    Requires config/gmail_credentials.json from Google Cloud Console.
    """
    if not CREDENTIALS_FILE.exists():
        raise FileNotFoundError(
            f"Missing {CREDENTIALS_FILE}.\n"
            "Download OAuth 2.0 credentials from Google Cloud Console "
            "(APIs & Services → Credentials → OAuth 2.0 Client IDs) "
            "and save as config/gmail_credentials.json."
        )

    creds = None
    if TOKEN_FILE.exists():
        creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)

    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except RefreshError:
            TOKEN_FILE.unlink(missing_ok=True)
            creds = None

    if not creds or not creds.valid:
        flow = InstalledAppFlow.from_client_secrets_file(str(CREDENTIALS_FILE), SCOPES)
        creds = flow.run_local_server(port=0)

    TOKEN_FILE.write_text(creds.to_json())
    return build("gmail", "v1", credentials=creds)
