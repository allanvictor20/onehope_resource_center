"""
app/api/deps.py
───────────────
Checks that run before an endpoint: who is signed in, whether they're an
administrator, and whether they're asking too quickly.
"""

import logging

from fastapi import Depends, Header, HTTPException, Request

from app.services import Services

try:
    from google.oauth2 import id_token as google_id_token
    from google.auth.transport import requests as google_requests
    GOOGLE_AUTH_AVAILABLE = True
except ImportError:                 # pragma: no cover
    GOOGLE_AUTH_AVAILABLE = False

logger = logging.getLogger(__name__)


def get_services(request: Request) -> Services:
    services = getattr(request.app.state, "services", None)
    if services is None:
        raise HTTPException(status_code=503, detail="The server is still starting. Please try again in a moment.")
    return services


def verify_google_token(authorization: str = Header(default=None),
                        services: Services = Depends(get_services)) -> dict:
    settings = services.settings
    if settings.auth_disabled:
        return {"email": "dev@localhost", "auth_disabled": True}

    if not settings.google_client_id:
        logger.error("GOOGLE_CLIENT_ID is not set — refusing requests. Set AUTH_DISABLED=true for local dev only.")
        raise HTTPException(status_code=503, detail="Sign-in is not configured on the server.")

    if not GOOGLE_AUTH_AVAILABLE:
        raise HTTPException(status_code=500, detail="google-auth library not installed.")

    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Please sign in.")
    token = authorization[len("Bearer "):].strip()

    try:
        info = google_id_token.verify_oauth2_token(
            token, google_requests.Request(), settings.google_client_id, clock_skew_in_seconds=10,
        )
    except Exception as e:
        logger.info(f"Rejected token: {e}")
        raise HTTPException(status_code=401, detail="Your session has expired. Please sign in again.")

    email = (info.get("email") or "").lower()
    if not info.get("email_verified", False):
        raise HTTPException(status_code=403, detail="Email not verified by Google.")

    # Check the Google Workspace 'hd' claim when present; fall back to the address.
    domain = settings.allowed_domain
    if domain and info.get("hd", "").lower() != domain and not email.endswith(f"@{domain}"):
        raise HTTPException(status_code=403, detail=f"Access restricted to @{domain} accounts.")

    return info


def user_email(user: dict) -> str:
    return (user.get("email") or "anon").lower()


def is_admin(user: dict, services: Services) -> bool:
    return bool(user.get("auth_disabled")) or (user.get("email") or "").lower() in services.settings.admin_emails


def require_admin(user: dict = Depends(verify_google_token),
                  services: Services = Depends(get_services)) -> dict:
    if not is_admin(user, services):
        raise HTTPException(status_code=403, detail="Only administrators can refresh the index.")
    return user


def check_rate_limit(user: dict = Depends(verify_google_token),
                     services: Services = Depends(get_services)) -> dict:
    retry = services.rate_limiter.check(user_email(user), services.settings.rate_limit_per_minute)
    if retry is not None:
        raise HTTPException(
            status_code=429,
            detail=f"You're sending messages too quickly. Please wait {retry} seconds.",
            headers={"Retry-After": str(retry)},
        )
    return user
