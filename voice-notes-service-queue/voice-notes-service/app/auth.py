"""Bearer-token authentication. Tokens map to an opaque ``user_id`` that owns tasks.

Integration note: behind an API gateway that already authenticates end users, give the gateway ONE service token per
tenant (``VQ_API_TOKENS=gateway-secret:tenant-a``) -- or one token per end user. Task ownership is always the user_id
the token maps to; other users' tasks are indistinguishable from non-existent ones (404).
"""
from __future__ import annotations

import hmac

from .config import Settings


class AuthError(Exception):
    pass


def _bearer(header: str | None) -> str:
    if not header:
        raise AuthError("Missing Authorization header")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise AuthError("Authorization must be 'Bearer <token>'")
    return token.strip()


def _lookup(table: dict[str, str], token: str) -> str | None:
    found = None
    for known, user in table.items():  # constant-time compare against every entry (no early exit)
        if hmac.compare_digest(known.encode(), token.encode()):
            found = user
    return found


def authenticate_user(settings: Settings, authorization: str | None) -> str:
    if settings.auth_mode == "none":
        return "dev-user"
    user = _lookup(settings.api_tokens, _bearer(authorization))
    if user is None:
        raise AuthError("Invalid token")
    return user


def authenticate_admin(settings: Settings, authorization: str | None) -> None:
    if not settings.admin_token:
        if settings.auth_mode == "none":
            return
        raise AuthError("Admin endpoints are disabled (VQ_ADMIN_TOKEN is not set)")
    if not hmac.compare_digest(settings.admin_token.encode(), _bearer(authorization).encode()):
        raise AuthError("Invalid admin token")
