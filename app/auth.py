"""Minimal single-password authentication.

This is deliberately simple: one shared password (``APP_PASSWORD``) gates the
whole app, backed by a signed, HttpOnly session cookie. It is *not* a
multi-user identity system. The threat model is "stop a casual device on my LAN
from clicking the delete button", not "withstand a determined attacker". For
internet exposure, put this behind a real reverse proxy with its own auth and
TLS (see the README).
"""

import hmac
import time
import base64
import hashlib
from typing import Optional

from fastapi import Request

COOKIE_NAME = "pumw_session"
SESSION_TTL_SECONDS = 7 * 24 * 3600  # 7 days


def _sign(value: str, secret: str) -> str:
    sig = hmac.new(secret.encode(), value.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(sig).decode().rstrip("=")


def make_session_token(secret: str) -> str:
    """Create a signed token of the form ``<issued_at>.<signature>``."""
    issued = str(int(time.time()))
    return f"{issued}.{_sign(issued, secret)}"


def verify_session_token(token: Optional[str], secret: str) -> bool:
    if not token or "." not in token:
        return False
    issued, sig = token.rsplit(".", 1)
    if not hmac.compare_digest(sig, _sign(issued, secret)):
        return False
    try:
        if int(time.time()) - int(issued) > SESSION_TTL_SECONDS:
            return False
    except ValueError:
        return False
    return True


def check_password(supplied: str, expected: str) -> bool:
    if not expected:
        # No password configured -> deny by default (fail closed).
        return False
    return hmac.compare_digest(supplied.encode(), expected.encode())


def is_authenticated(request: Request, secret: str) -> bool:
    token = request.cookies.get(COOKIE_NAME)
    return verify_session_token(token, secret)
