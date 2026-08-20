"""
Splits extracted text into overlapping chunks for embedding.

Sizes are in characters (roughly 4 chars/token), so chunk_chars=3200 is
~800 tokens and overlap_chars=400 is ~100 tokens. Overlap keeps a sentence
that straddles a chunk boundary from losing context on either side.
"""


def chunk_pages(pages, chunk_chars=3200, overlap_chars=400):
    chunks = []
    for page in pages:
        text = page["content"]
        page_number = page.get("page_number")
        n = len(text)

        if n <= chunk_chars:
            chunks.append({"content": text, "page_number": page_number})
            continue

        start = 0
        while start < n:
            end = min(start + chunk_chars, n)
            chunks.append({"content": text[start:end], "page_number": page_number})
            if end == n:
                break
            start = end - overlap_chars
    return chunks