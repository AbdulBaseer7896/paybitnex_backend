"""
Google OAuth token verification utility for PaidiX.
Supports both Google ID tokens (JWT) and Google OAuth2 access tokens (ya29.*).
"""
import logging
import requests
from django.conf import settings
from google.oauth2 import id_token
from google.auth.transport import requests as google_requests

logger = logging.getLogger(__name__)

GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v3/userinfo"


def _verify_with_userinfo(token_str: str) -> dict:
    """Fallback: Verify OAuth2 access token via Google userinfo endpoint."""
    try:
        resp = requests.get(
            GOOGLE_USERINFO_URL,
            headers={"Authorization": f"Bearer {token_str}"},
            timeout=5,
        )
        if resp.status_code == 200:
            data = resp.json()
            return {
                "google_id": data.get("sub"),
                "email": data.get("email"),
                "email_verified": data.get("email_verified", True),
                "name": data.get("name"),
                "given_name": data.get("given_name"),
                "family_name": data.get("family_name"),
                "picture": data.get("picture"),
            }
        logger.warning("Google userinfo verification failed with status: %s", resp.status_code)
    except Exception as exc:
        logger.warning("Google userinfo request failed: %s", exc)
    return {}


def verify_google_token(token_str: str) -> dict:
    """
    Verify a Google OAuth token and return user profile data:
    {
        "google_id": str,
        "email": str,
        "email_verified": bool,
        "name": str,
        "given_name": str,
        "family_name": str,
        "picture": str,
    }

    Raises:
        ValueError: If token is invalid, expired, or missing required fields.
    """
    token_str = (token_str or "").strip()
    if not token_str:
        raise ValueError("Token is required")

    # If it's a bearer access token (starts with ya29.), check userinfo endpoint directly
    if token_str.startswith("ya29."):
        data = _verify_with_userinfo(token_str)
        if not data or not data.get("google_id"):
            raise ValueError("Invalid or expired Google access token")
        return data

    # Configured client ID(s)
    raw_client_ids = getattr(settings, "GOOGLE_CLIENT_ID", "") or ""
    allowed_audiences = [cid.strip() for cid in raw_client_ids.split(",") if cid.strip()]

    # First attempt standard ID token verification
    try:
        req = google_requests.Request()
        if len(allowed_audiences) == 1:
            id_info = id_token.verify_oauth2_token(token_str, req, audience=allowed_audiences[0])
        else:
            id_info = id_token.verify_oauth2_token(token_str, req)
            if allowed_audiences and id_info.get("aud") not in allowed_audiences:
                raise ValueError(
                    f"Token audience '{id_info.get('aud')}' is not in allowed client IDs"
                )

        # Confirm issuer
        issuer = id_info.get("iss", "")
        if issuer not in ("accounts.google.com", "https://accounts.google.com"):
            raise ValueError(f"Invalid token issuer: {issuer}")

        return {
            "google_id": id_info.get("sub"),
            "email": id_info.get("email"),
            "email_verified": id_info.get("email_verified", True),
            "name": id_info.get("name"),
            "given_name": id_info.get("given_name"),
            "family_name": id_info.get("family_name"),
            "picture": id_info.get("picture"),
        }
    except ValueError as ve:
        # Check if userinfo endpoint accepts it as an access token before failing
        data = _verify_with_userinfo(token_str)
        if data and data.get("google_id"):
            return data
        logger.warning("Google ID token verification failed: %s", ve)
        raise ValueError("Invalid or expired Google token") from ve
    except Exception as exc:
        logger.exception("Unexpected error during Google token verification: %s", exc)
        raise ValueError("Failed to verify Google token") from exc
