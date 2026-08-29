"""
Wraps Gemini's embedding model. Document chunks and search queries are
embedded with different task_type values, which measurably improves
retrieval quality for asymmetric search (short query -> long chunk).
"""

# text-embedding-004 was deprecated by Google on 2026-01-14 and returns a
# 404 as of this fix. gemini-embedding-001 is the replacement. It defaults
# to 3072-dim output, so we explicitly truncate to 768 (via its native
# Matryoshka support) to match the existing "vector(768)" column in
# schema.SQL without requiring a DB migration.
EMBED_MODEL = "gemini-embedding-001"
EMBED_DIMENSIONS = 768


def embed_texts(client, texts, task_type="RETRIEVAL_DOCUMENT"):
    from google.genai import types
    from retry import call_with_retry
    # Batch in groups to stay well under request size limits.
    all_vectors = []
    batch_size = 32
    for i in range(0, len(texts), batch_size):
        batch = texts[i:i + batch_size]
        # max_retries=2 here, not the default 3: with retry.py now honoring
        # Google's suggested ~18-20s retryDelay on a 429 instead of a short
        # fixed backoff, 3 retries could alone consume up to 60s — this
        # function's entire Vercel time budget — before even reaching the
        # embedding calls that would actually make progress. A large
        # document loops through several of these batches; each one needs
        # to leave room for the others plus its own real call latency.
        result = call_with_retry(lambda: client.models.embed_content(
            model=EMBED_MODEL,
            contents=batch,
            config=types.EmbedContentConfig(
                task_type=task_type,
                output_dimensionality=EMBED_DIMENSIONS,
            ),
        ), max_retries=2)
        all_vectors.extend([e.values for e in result.embeddings])
    return all_vectors


def embed_query(client, text):
    return embed_texts(client, [text], task_type="RETRIEVAL_QUERY")[0]