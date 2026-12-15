"""Google Sign-In: verify an ID token and resolve it to a local account.

The app obtains an ID token from Google and posts it here. We verify signature,
issuer, audience (our own OAuth client IDs) and the verified-email flag, then find or
create the user. A Google identity never takes over an existing password account.
"""
from __future__ import annotations

from google.auth.transport import requests as google_requests
from google.oauth2 import id_token as google_id_token

from ..config import get_settings

settings = get_settings()

GOOGLE_ISSUERS = {"accounts.google.com", "https://accounts.google.com"}
NO_PASSWORD = "!google-oauth"  # stored for accounts that only sign in with Google


class GoogleTokenError(Exception):
    """Token missing, malformed, expired, or issued for another app."""


class GoogleAccountConflict(Exception):
    """The Google identity collides with an existing local account."""

    def __init__(self, message: str) -> None:
        super().__init__(message)


def allowed_client_ids() -> list[str]:
    return [value.strip() for value in (settings.google_client_ids or "").split(",") if value.strip()]


def verify_id_token(token: str) -> dict:
    client_ids = allowed_client_ids()
    if not client_ids:
        raise GoogleTokenError("Google sign-in is not configured on this server")
    if not token or len(token) > 8192:
        raise GoogleTokenError("invalid Google token")
    try:
        payload = google_id_token.verify_oauth2_token(token, google_requests.Request(), audience=None)
    except Exception as exc:  # noqa: BLE001 - library raises several types
        raise GoogleTokenError("invalid or expired Google token") from exc

    if payload.get("iss") not in GOOGLE_ISSUERS:
        raise GoogleTokenError("unexpected token issuer")
    if payload.get("aud") not in client_ids:
        raise GoogleTokenError("token was issued for a different app")
    if not payload.get("sub"):
        raise GoogleTokenError("token has no subject")
    if not payload.get("email"):
        raise GoogleTokenError("Google account has no email")
    if not payload.get("email_verified") and not settings.google_allow_unverified_email:
        raise GoogleTokenError("Google email is not verified")
    return payload
