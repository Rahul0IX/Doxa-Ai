"""
Retries a Gemini API call on transient errors: 503 (model overloaded) and
429 (rate limited). Both are usually resolved by waiting a moment and
trying again — they're not bugs in this app.

For 429s specifically, Google's own error body includes a suggested wait —
e.g. "'retryDelay': '18s'" — which is a far better signal than a blind
exponential backoff: a fixed 1s/2s/4s schedule (fine for a transient 503)
is nowhere near long enough to outlast a per-minute quota window, so
retrying on it used to just burn the whole retry budget in ~7s and fail
anyway, without ever waiting as long as Google itself said was needed.
This parses that suggested delay and uses it directly when present,
capped so a single wait can't consume the entire request's time budget
(Vercel's maxDuration is 60s — see vercel.json).
"""
import re
import time

RETRYABLE_MARKERS = ("503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED")
_RETRY_DELAY_RE = re.compile(r"retryDelay['\"]?\s*[:=]\s*['\"]?(\d+(?:\.\d+)?)s")
MAX_SUGGESTED_DELAY = 20  # seconds — cap even if Google suggests longer


def _suggested_delay(err):
    match = _RETRY_DELAY_RE.search(str(err))
    if not match:
        return None
    return min(float(match.group(1)), MAX_SUGGESTED_DELAY)


def call_with_retry(fn, max_retries=3, base_delay=1):
    last_err = None
    for attempt in range(max_retries + 1):
        try:
            return fn()
        except Exception as e:
            last_err = e
            if attempt == max_retries or not any(m in str(e) for m in RETRYABLE_MARKERS):
                raise
            delay = _suggested_delay(e)
            time.sleep(delay if delay is not None else base_delay * (2 ** attempt))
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
            delay = _suggested_delay(e)
            time.sleep(delay if delay is not None else base_delay * (2 ** attempt))
    raise last_err