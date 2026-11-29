"""API keys, webhook signatures, admin auth helpers."""
from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from collections import defaultdict, deque

from . import config


def hash_key(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def new_api_key() -> str:
    return "pgk_" + secrets.token_urlsafe(32)


def new_webhook_secret() -> str:
    return "whsec_" + secrets.token_urlsafe(24)


def sign(secret: str, body: bytes) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def check_admin_password(username: str, password: str) -> bool:
    if not config.ADMIN_PASSWORD:
        return False
    u = hmac.compare_digest(username.encode(), config.ADMIN_USERNAME.encode())
    p = hmac.compare_digest(password.encode(), config.ADMIN_PASSWORD.encode())
    return u and p


def csrf_token(session: dict) -> str:
    tok = session.get("csrf")
    if not tok:
        tok = secrets.token_urlsafe(24)
        session["csrf"] = tok
    return tok


def csrf_ok(session: dict, submitted: str | None) -> bool:
    tok = session.get("csrf")
    return bool(tok and submitted and hmac.compare_digest(tok, submitted))


class RateLimiter:
    """Simple in-memory sliding-window limiter (per process)."""

    def __init__(self, limit: int, window_seconds: float):
        self.limit = limit
        self.window = window_seconds
        self.hits: dict[str, deque] = defaultdict(deque)

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        q = self.hits[key]
        while q and now - q[0] > self.window:
            q.popleft()
        if len(q) >= self.limit:
            return False
        q.append(now)
        return True


login_limiter = RateLimiter(limit=8, window_seconds=600)
api_limiter = RateLimiter(limit=120, window_seconds=60)
public_limiter = RateLimiter(limit=120, window_seconds=60)
