"""Abuse limits: how often one client may hit an endpoint, and how many model calls the
whole app may make in a day.

Counters live in memory, which is fine at one replica (same trade-off as the email send
limit): a restart resets them, and nobody outside can trigger a restart.
"""

import ipaddress
import time
from collections import deque

from fastapi import HTTPException, Request

from app.config import get_settings

HOUR_S = 3600
DAY_S = 24 * HOUR_S
LOGIN_WINDOW_S = 15 * 60
LOGIN_PER_CLIENT = 10
# Separate from the per-client limit so guessing one account from many addresses is
# capped too, but high enough that a stranger can't lock the owner out with a few tries.
LOGIN_PER_EMAIL = 50
REGISTER_PER_CLIENT = 10
_SWEEP_ABOVE = 10_000


class SlidingWindow:
    """Allows `limit` hits per key in any `window_s` seconds."""

    def __init__(self) -> None:
        self._hits: dict[str, tuple[float, deque[float]]] = {}

    def allow(self, key: str, limit: int, window_s: float) -> bool:
        now = time.monotonic()
        _, hits = self._hits.get(key, (window_s, deque()))
        while hits and now - hits[0] >= window_s:
            hits.popleft()
        allowed = len(hits) < limit
        if allowed:
            hits.append(now)
        self._hits[key] = (window_s, hits)
        if len(self._hits) > _SWEEP_ABOVE:
            self._hits = {
                k: (w, h) for k, (w, h) in self._hits.items() if h and now - h[-1] < w
            }
        return allowed

    def clear(self) -> None:
        self._hits.clear()


window = SlidingWindow()


class LLMBudgetExceeded(Exception):
    """The app has used up its model calls for the day."""


def client_key(request: Request) -> str:
    """The caller's address, for rate limiting.

    Cloudflare sets CF-Connecting-IP and refuses requests that try to send their own.
    X-Forwarded-For is not used: Cloudflare appends to whatever the client sent, so its
    first entry is the client's to choose. IPv6 is keyed by /64, because one home or
    server normally controls that whole range.
    """
    raw = request.headers.get("cf-connecting-ip") or (
        request.client.host if request.client else ""
    )
    try:
        address = ipaddress.ip_address(raw.strip())
    except ValueError:
        return "unknown"
    if address.version == 6:
        return str(ipaddress.ip_network((address, 64), strict=False))
    return str(address)


def _too_many() -> HTTPException:
    return HTTPException(status_code=429, detail="too many requests — try again later")


async def limit_ai(request: Request) -> None:
    """Dependency for every route that can reach the model."""
    limit = get_settings().llm_requests_per_client_hour
    if not window.allow(f"ai:{client_key(request)}", limit, HOUR_S):
        raise _too_many()


def limit_login(request: Request, email: str) -> None:
    if not window.allow(f"login:{client_key(request)}", LOGIN_PER_CLIENT, LOGIN_WINDOW_S):
        raise _too_many()
    if not window.allow(f"login-email:{email}", LOGIN_PER_EMAIL, LOGIN_WINDOW_S):
        raise _too_many()


def limit_register(request: Request) -> None:
    if not window.allow(f"register:{client_key(request)}", REGISTER_PER_CLIENT, HOUR_S):
        raise _too_many()


def spend_llm_call() -> None:
    """Count one model call against the app-wide daily budget, or refuse it."""
    if not window.allow("llm-calls", get_settings().llm_calls_per_day, DAY_S):
        raise LLMBudgetExceeded


