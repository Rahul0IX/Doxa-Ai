"""
Wraps Gemini's embedding model. Document chunks and search queries are
embedded with different task_type values, which measurably improves
retrieval quality for asymmetric search (short query -> long chunk).
"""

EMBED_MODEL = "text-embedding-004"


def embed_texts(client, texts, task_type="RETRIEVAL_DOCUMENT"):
    from google.genai import types
    # Batch in groups to stay well under request size limits.
    all_vectors = []
    batch_size = 32
    for i in range(0, len(texts), batch_size):
        batch = texts[i:i + batch_size]
        result = client.models.embed_content(
            model=EMBED_MODEL,
            contents=batch,
            config=types.EmbedContentConfig(task_type=task_type),
        )
        all_vectors.extend([e.values for e in result.embeddings])
    return all_vectors


def embed_query(client, text):
    return embed_texts(client, [text], task_type="RETRIEVAL_QUERY")[0]