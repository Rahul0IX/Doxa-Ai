"""
Wraps Gemini's embedding model. Document chunks and search queries are
embedded with different task_type values, which measurably improves
retrieval quality for asymmetric search (short query -> long chunk).
"""

# text-embedding-004 was deprecated by Google on 2026-01-14 and returns a
# 404 as of this fix. gemini-embedding-001 is the replacement. It defaults
# to 3072-dim output, so we explicitly truncate to 768 (via its native
# Matryoshka support) to match the existing "vector(768)" column in
# schema.sql without requiring a DB migration.
EMBED_MODEL = "gemini-embedding-001"
EMBED_DIMENSIONS = 768

# gemini-embedding-001 enforces TWO per-request limits, and the token one
# binds long before the text-count one:
#   - up to 250 input texts per request
#   - up to 20,000 tokens per request
# Chunks are ~3200 chars ~= 800 tokens each (see chunking.py), so a fixed
# batch of 32 texts is ~25,600 tokens - already past the token limit. That
# didn't show up as a hard 400 only because quota 429s tend to fire first,
# and because many real chunks (short pages, end-of-page fragments) come in
# well under full size, so batches often landed under the cap by luck.
#
# So batching is done by *token budget*, not a fixed count: pack texts until
# the next one would cross the budget, then send. Full-size chunks land
# ~22 per request; short ones pack many more - both safely under the limit.
# That also minimizes the number of requests, which is what actually
# matters against the free tier's per-minute *request* quota.
MAX_TOKENS_PER_REQUEST = 18000   # 20,000 hard limit, less a safety margin
MAX_TEXTS_PER_REQUEST = 250      # documented per-request text cap
PER_TEXT_TOKEN_CAP = 2048        # only the first 2048 tokens of each text count
CHARS_PER_TOKEN = 4              # same approximation chunking.py uses


def _estimate_tokens(text):
    """Rough token count for batch packing. Capped at PER_TEXT_TOKEN_CAP
    because the model only reads the first 2048 tokens of any single input,
    so a longer text can't contribute more than that to the request total."""
    return min(len(text) // CHARS_PER_TOKEN + 1, PER_TEXT_TOKEN_CAP)


def _build_batches(texts):
    """Greedily packs texts into batches that respect both per-request
    limits. A single text whose own estimate exceeds the budget still goes
    out alone rather than being dropped - the model truncates it to 2048
    tokens, which is what would have happened anyway."""
    batches = []
    current, current_tokens = [], 0
    for text in texts:
        tokens = _estimate_tokens(text)
        too_many_tokens = current and current_tokens + tokens > MAX_TOKENS_PER_REQUEST
        too_many_texts = len(current) >= MAX_TEXTS_PER_REQUEST
        if too_many_tokens or too_many_texts:
            batches.append(current)
            current, current_tokens = [], 0
        current.append(text)
        current_tokens += tokens
    if current:
        batches.append(current)
    return batches


def embed_texts(client, texts, task_type="RETRIEVAL_DOCUMENT"):
    from google.genai import types
    from retry import call_with_retry

    all_vectors = []
    for batch in _build_batches(texts):
        # max_retries=2 here, not the default 3: with retry.py honoring
        # Google's suggested ~18-20s retryDelay on a 429 instead of a short
        # fixed backoff, 3 retries could alone consume up to 60s - this
        # function's entire Vercel time budget - before even reaching the
        # embedding calls that would actually make progress. A large
        # document loops through several of these batches; each one needs
        # to leave room for the others plus its own real call latency.
        #
        # b=batch binds the current batch as a default arg: without it the
        # lambda would close over the loop variable and a retried call
        # could re-send whatever batch the loop had moved on to.
        result = call_with_retry(lambda b=batch: client.models.embed_content(
            model=EMBED_MODEL,
            contents=b,
            config=types.EmbedContentConfig(
                task_type=task_type,
                output_dimensionality=EMBED_DIMENSIONS,
            ),
        ), max_retries=2)
        all_vectors.extend([e.values for e in result.embeddings])
    return all_vectors


def embed_query(client, text):
    return embed_texts(client, [text], task_type="RETRIEVAL_QUERY")[0]