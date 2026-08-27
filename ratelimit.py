"""
Minimal in-memory sliding-window rate limiter.

Caveat (read before trusting this in production): on serverless platforms
like Vercel, each function instance has its own memory, and instances are
recycled/scaled independently. This limiter only sees traffic that lands on
the *same warm instance* — it does not coordinate across instances the way
a shared store (Redis/Upstash) would. It still raises the bar significantly
against casual abuse and costs nothing to run, but it is not a hard
guarantee under multi-instance scale-out. For a strict guarantee, swap the
in-memory dict below for a Redis-backed counter (e.g. Upstash's REST API,
which works fine from serverless functions).
"""
import time
import threading
from collections import defaultdict

_lock = threading.Lock()
_buckets = defaultdict(list)  # key -> [timestamps of recent requests]


def is_rate_limited(key: str, max_requests: int, window_seconds: int) -> bool:
    """
    Returns True if `key` has already made >= max_requests within the last
    window_seconds, and records this call as a new request if not limited.
    """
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


def client_key(request, user_id):
    """
    Prefer the authenticated user id when available (stable, can't be
    trivially rotated); fall back to the caller's IP for guests. Vercel
    (and most proxies) put the real client IP in X-Forwarded-For.
    """
    if user_id:
        return f"user:{user_id}"
    forwarded = request.headers.get("X-Forwarded-For", "")
    ip = forwarded.split(",")[0].strip() if forwarded else request.remote_addr
    return f"ip:{ip or 'unknown'}"