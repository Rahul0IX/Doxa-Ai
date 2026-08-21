import os
import traceback
from dotenv import load_dotenv
load_dotenv()

from flask import Flask, request, jsonify
from werkzeug.exceptions import HTTPException
from google import genai
from google.genai import types

import db
from ingestion import extract_text
from chunking import chunk_pages
from embeddings import embed_texts, embed_query

app = Flask(__name__)


# Catch-all: without this, an unhandled exception in any route falls through
# to Flask's default HTML error page instead of JSON, which is what broke
# the error display for you earlier. This makes every route fail safely as
# JSON and prints the real traceback to the Vercel function logs.
@app.errorhandler(Exception)
def handle_error(e):
    if isinstance(e, HTTPException):
        return jsonify({"error": e.description}), e.code
    traceback.print_exc()
    return jsonify({"error": str(e) or e.__class__.__name__}), 500


# ── Gemini client — created once at module level, not per-request ────────────
# This avoids the overhead of re-instantiating the client on every API call.
_gemini_client: genai.Client | None = None


def get_client() -> genai.Client:
    global _gemini_client
    if _gemini_client is None:
        key = os.environ.get("GEMINI_API_KEY")
        if not key:
            raise RuntimeError("GEMINI_API_KEY is not set")
        _gemini_client = genai.Client(api_key=key)
    return _gemini_client


# TEMPORARY DIAGNOSTIC — remove this route once the DB connection is
# confirmed working. It never returns the password: everything between
# ":" and "@" in the credentials section is replaced with "***".
def _mask_dsn(dsn):
    if not dsn:
        return None
    if "@" in dsn and "://" in dsn:
        scheme_and_creds, rest = dsn.split("@", 1)
        scheme, creds = scheme_and_creds.split("://", 1)
        user = creds.split(":", 1)[0] if ":" in creds else creds
        return f"{scheme}://{user}:***@{rest}"
    return "***"


@app.route("/api/debug-env", methods=["GET"])
def debug_env():
    candidates = [
        "SUPABASE_DB_URL",
        "POSTGRES_URL",
        "POSTGRES_PRISMA_URL",
        "POSTGRES_URL_NON_POOLING",
    ]
    found = {name: os.environ.get(name) is not None for name in candidates}
    chosen_name = next((n for n in candidates if os.environ.get(n)), None)
    chosen_value = os.environ.get(chosen_name) if chosen_name else None
    return jsonify({
        "which_vars_are_set": found,
        "the_one_actually_used": chosen_name,
        "masked_value_being_used": _mask_dsn(chosen_value),
        "gemini_key_set": os.environ.get("GEMINI_API_KEY") is not None,
    })


# ── Sessions ──────────────────────────────────────────────────────────────────

@app.route("/api/sessions", methods=["GET"])
def sessions_list():
    return jsonify(db.list_sessions())


@app.route("/api/sessions", methods=["POST"])
def sessions_create():
    body = request.get_json(silent=True) or {}
    return jsonify(db.create_session(body.get("title", "New Chat")))


@app.route("/api/sessions/<session_id>", methods=["GET"])
def session_detail(session_id):
    return jsonify({
        "messages": db.get_session_messages(session_id),
        "documents": db.get_session_documents(session_id),
    })


@app.route("/api/sessions/<session_id>", methods=["PATCH"])
def session_rename(session_id):
    body = request.get_json(silent=True) or {}
    title = (body.get("title") or "").strip()
    if not title:
        return jsonify({"error": "title is required"}), 400
    db.rename_session(session_id, title)
    return jsonify({"ok": True})


@app.route("/api/sessions/<session_id>", methods=["DELETE"])
def session_delete(session_id):
    db.delete_session(session_id)
    return jsonify({"ok": True})


# ── Upload / ingest ───────────────────────────────────────────────────────────

@app.route("/api/upload", methods=["POST"])
def upload():
    session_id = request.form.get("session_id")
    file = request.files.get("file")
    if not session_id or not file:
        return jsonify({"error": "session_id and file are required"}), 400

    try:
        client = get_client()
        file_bytes = file.read()

        pages = extract_text(client, file.filename, file.mimetype, file_bytes)
        if not pages:
            return jsonify({
                "error": f"Couldn't extract readable text from {file.filename}. "
                         f"It may be a scanned/image-only PDF or an unsupported "
                         f"format."
            }), 422

        chunks = chunk_pages(pages)
        vectors = embed_texts(client, [c["content"] for c in chunks])

        doc_id = db.add_document(session_id, file.filename, file.mimetype)
        db.add_chunks(doc_id, session_id, [
            {"content": c["content"], "page_number": c["page_number"], "embedding": v}
            for c, v in zip(chunks, vectors)
        ])

        return jsonify({"ok": True, "filename": file.filename, "chunks": len(chunks)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ── Chat (retrieve + generate) ────────────────────────────────────────────────

@app.route("/api/chat", methods=["POST"])
def chat():
    body = request.get_json(silent=True) or {}
    session_id = body.get("session_id")
    message = (body.get("message") or "").strip()
    if not session_id or not message:
        return jsonify({"error": "session_id and message are required"}), 400

    try:
        client = get_client()

        # 1. Retrieve relevant chunks for this query.
        query_vec = embed_query(client, message)
        matches = db.search_chunks(session_id, query_vec, top_k=6)

        context_blocks, sources = [], []
        for m in matches:
            loc = m["filename"] + (f", page {m['page_number']}" if m["page_number"] else "")
            context_blocks.append(f"[Source: {loc}]\n{m['content']}")
            sources.append({"filename": m["filename"], "page": m["page_number"]})

        context_text = "\n\n---\n\n".join(context_blocks) if context_blocks \
            else "(No relevant document content was retrieved for this question.)"

        # 2. Build conversation history from *raw* user/model messages only.
        #    We deliberately exclude the RAG-augmented prompt that was sent to
        #    Gemini — passing that back would bloat the context window and leak
        #    internal prompting details on subsequent turns.
        history_rows = db.get_session_messages(session_id)
        contents = [
            types.Content(
                role=("model" if row["role"] == "model" else "user"),
                parts=[types.Part.from_text(text=row["content"])],
            )
            for row in history_rows
        ]

        # 3. Append the augmented prompt as the final user turn.
        rag_prompt = (
            "You are a careful document analyst. Answer the question using "
            "the retrieved context below. If the context doesn't contain the "
            "answer, say so plainly instead of guessing. Cite which document "
            "(and page, if given) each part of your answer comes from.\n\n"
            f"Retrieved context:\n{context_text}\n\n"
            f"Question: {message}"
        )
        contents.append(
            types.Content(role="user", parts=[types.Part.from_text(text=rag_prompt)])
        )

        response = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=contents,
        )
        reply = response.text

        # 4. Persist the *raw* user message and the model reply to history.
        #    Storing the raw message (not the RAG-augmented prompt) keeps the
        #    history clean for future turns.
        db.add_message(session_id, "user", message)
        db.add_message(session_id, "model", reply, sources=sources)

        return jsonify({"reply": reply, "sources": sources})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


if __name__ == '__main__':
    app.run(debug=True)
