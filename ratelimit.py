"""
Sliding-window (in-memory) or fixed-window (Redis) rate limiter.

Caveat about the in-memory path: on serverless platforms like Vercel, each
function instance has its own memory, and instances are recycled/scaled
independently. It only sees traffic that lands on the *same warm instance*
— it does not coordinate across instances. It still raises the bar
significantly against casual abuse and costs nothing to run, but it is not
a hard guarantee under multi-instance scale-out.

If UPSTASH_REDIS_REST_URL and UPSTASH_REDIS_REST_TOKEN are set, this
switches to a Redis-backed fixed-window counter via Upstash's REST API
instead — one HTTPS call per check (INCR, then EXPIRE only on the first
hit in a window), no persistent connection needed, which is what makes it
usable from a serverless function. This is the real fix for production;
the in-memory path remains as a zero-config fallback for local dev or a
deployment that hasn't set up Redis yet.
"""
import os
import json
import time
import threading
import urllib.request
import urllib.error
from collections import defaultdict

_lock = threading.Lock()
_buckets = defaultdict(list)  # key -> [timestamps of recent requests]

_UPSTASH_URL = os.environ.get("UPSTASH_REDIS_REST_URL", "").rstrip("/")
_UPSTASH_TOKEN = os.environ.get("UPSTASH_REDIS_REST_TOKEN", "")


def _redis_configured() -> bool:
    return bool(_UPSTASH_URL and _UPSTASH_TOKEN)


def _is_rate_limited_redis(key: str, max_requests: int, window_seconds: int) -> bool:
    """
    Fixed-window counter: bucket by (key, current window number) so the
    counter naturally resets every window_seconds without needing a
    separate cleanup step. Uses Upstash's REST pipeline endpoint so INCR +
    EXPIRE happen in one round trip.
    """
    window = int(time.time() // window_seconds)
    redis_key = f"ratelimit:{key}:{window}"
    body = json.dumps([
        ["INCR", redis_key],
        ["EXPIRE", redis_key, window_seconds],
    ]).encode("utf-8")
    req = urllib.request.Request(
        f"{_UPSTASH_URL}/pipeline",
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {_UPSTASH_TOKEN}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=2) as resp:
            results = json.loads(resp.read())
        count = int(results[0]["result"])
        return count > max_requests
    except (urllib.error.URLError, TimeoutError, KeyError, ValueError, IndexError):
        # Redis unreachable — fail open to the in-memory limiter rather than
        # blocking every request (or, worse, letting every request through
        # unchecked) if Upstash has a bad moment.
        return _is_rate_limited_memory(key, max_requests, window_seconds)


def _is_rate_limited_memory(key: str, max_requests: int, window_seconds: int) -> bool:
    now = time.time()
    cutoff = now - window_seconds
    with _lock:
        bucket = _buckets[key]
        # Drop timestamps older than the window.
        while bucket and bucket[0] < cutoff:
            bucket.pop(0)
        if len(bucket) >= max_requests:
            return True
        bucket.append(now)
        return False


def is_rate_limited(key: str, max_requests: int, window_seconds: int) -> bool:
    """
    Returns True if `key` has already made >= max_requests within the last
    window_seconds, and records this call as a new request if not limited.
    Uses Redis when configured (see module docstring), otherwise the
    in-memory fallback.
    """
    if _redis_configured():
        return _is_rate_limited_redis(key, max_requests, window_seconds)
    return _is_rate_limited_memory(key, max_requests, window_seconds)


def client_key(request, user_id):
    """
    Prefer the authenticated user id when available (stable, can't be
    trivially rotated); fall back to the caller's IP for guests.

    IMPORTANT: this must read a header Vercel's edge sets itself, not the
    plain "X-Forwarded-For" — a client can send its own X-Forwarded-For on
    every request, and depending on proxy config that value (or its first,
    client-supplied hop) can win over the real one, letting a guest fake a
    new IP per request and dodge the rate limit entirely. Vercel guarantees
    x-vercel-forwarded-for reflects the real connecting client and is not
    something the client itself can override, so that's what we key on;
    X-Forwarded-For is only a fallback for local/non-Vercel dev.
    """
    if user_id:
        return f"user:{user_id}"
    ip = request.headers.get("X-Vercel-Forwarded-For", "").strip()
    if not ip:
        forwarded = request.headers.get("X-Forwarded-For", "")
        ip = forwarded.split(",")[0].strip() if forwarded else (request.remote_addr or "")
    return f"ip:{ip or 'unknown'}"