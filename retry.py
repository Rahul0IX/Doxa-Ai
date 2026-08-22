"""
Retries a Gemini API call on transient errors: 503 (model overloaded) and
429 (rate limited). Both are usually resolved by waiting a moment and
trying again — they're not bugs in this app.

Backoff is kept short (1s, 2s, 4s = ~7s worst case) to stay well within
Vercel's function duration limit even after accounting for the actual
API call time on each attempt.
"""
import time

RETRYABLE_MARKERS = ("503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED")


def call_with_retry(fn, max_retries=3, base_delay=1):
    last_err = None
    for attempt in range(max_retries + 1):
        try:
            return fn()
        except Exception as e:
            last_err = e
            if attempt == max_retries or not any(m in str(e) for m in RETRYABLE_MARKERS):
                raise
            time.sleep(base_delay * (2 ** attempt))
    raise last_err


def start_stream_with_retry(make_iterator, max_retries=3, base_delay=1):
    """
    For streaming calls: `make_iterator` builds a *fresh* stream iterator
    each time it's called (a stale iterator can't be safely resumed after
    an error). Pulls the first chunk eagerly so a 503/429 on Google's side
    is caught and retried here — before any bytes have gone to the client —
    rather than surfacing mid-stream where we can no longer send a clean
    JSON error.

    Returns (iterator, first_chunk_or_None). first_chunk is None only if
    the model returned a genuinely empty stream (not an error).
    """
    last_err = None
    for attempt in range(max_retries + 1):
        try:
            it = make_iterator()
            try:
                first = next(it)
            except StopIteration:
                return it, None
            return it, first
        except Exception as e:
            last_err = e
            if attempt == max_retries or not any(m in str(e) for m in RETRYABLE_MARKERS):
                raise
            time.sleep(base_delay * (2 ** attempt))
    raise last_err
