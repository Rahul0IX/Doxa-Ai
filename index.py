import os
import json
import logging
import traceback
import requests
from dotenv import load_dotenv
load_dotenv()

import jwt as pyjwt

log = logging.getLogger(__name__)
from flask import Flask, request, jsonify, Response
from werkzeug.exceptions import HTTPException
from google import genai
from google.genai import types

import db
from ingestion import extract_text, UnreadableFile
from chunking import chunk_pages
from embeddings import embed_texts, embed_query
from retry import call_with_retry, start_stream_with_retry, is_daily_quota_error
from ratelimit import is_rate_limited, client_key

app = Flask(__name__)

# Hard cap on request body size (uploads). This exists as defense-in-depth
# (so a huge file read via file.read() can't exhaust memory/time before our
# own validation runs) but is NOT the real ceiling in production: Vercel's
# serverless functions reject any request body over 4.5 MB at the platform
# level (413: FUNCTION_PAYLOAD_TOO_LARGE) before this Flask app — or this
# setting — ever sees the request. That platform limit can't be raised via
# vercel.json or any app config; it's fixed for this hosting model. We set
# this to match it (with a little headroom below 4.5 MB for multipart
# overhead) so that IF this app is ever run somewhere without that
# platform ceiling, behavior stays consistent — and so the error message
# below reflects the limit that will actually be hit, not a fictional one.
# Hard cap on request body size. This still guards ordinary JSON routes
# (defense-in-depth against a huge/malformed body before our own code runs)
# but no longer gates file uploads — see /api/upload/process below for why.
# Vercel's platform-level 4.5 MB cap on function request bodies applies
# regardless of this setting anyway, so raising this further wouldn't have
# helped file uploads even before that change.
app.config["MAX_CONTENT_LENGTH"] = 4 * 1024 * 1024

# Rate limits — see ratelimit.py for the in-memory/serverless caveat.
# Chat hits the Gemini generation API (cost per call); upload hits both
# Gemini (for images) and embeddings, and reads a full file into memory —
# both are worth throttling more than a typical read-only endpoint.
CHAT_RATE_LIMIT   = (20, 300)   # 20 requests / 5 minutes
UPLOAD_RATE_LIMIT = (10, 300)   # 10 uploads / 5 minutes


# Catch-all: without this, an unhandled exception in any route falls through
# to Flask's default HTML error page instead of JSON, which is what broke
# the error display for you earlier. This makes every route fail safely as
# JSON and prints the real traceback to the Vercel function logs.
@app.errorhandler(Exception)
def handle_error(e):
    if isinstance(e, HTTPException):
        # 413 (Request Entity Too Large) comes from MAX_CONTENT_LENGTH above
        # firing before our own code ever sees the request — give it a
        # clearer message than Werkzeug's default. In production this same
        # 413 usually comes from Vercel's own platform-level 4.5 MB cap
        # instead (which fires even earlier, before Flask is invoked at
        # all) — either way, the file was too big, so the message holds.
        if e.code == 413:
            return jsonify({"error": "File is too large — please stay under 4 MB."}), 413
        return jsonify({"error": e.description}), e.code
    traceback.print_exc()
    return jsonify({"error": str(e) or e.__class__.__name__}), 500


def _quota_error_response(e, context):
    """
    Builds a clean, *accurate* message for a Gemini 429. Accuracy matters
    here specifically: telling someone to "wait a minute" when it's really
    a daily quota (won't recover until midnight Pacific) is worse than
    saying nothing — it sends them straight back to retry and burn more of
    an already-exhausted allowance. See is_daily_quota_error() in retry.py.
    """
    print(f"Gemini quota exhausted during {context}: {e}")
    if is_daily_quota_error(e):
        message = (
            "This project's daily Gemini API quota has been used up. It resets "
            "at midnight Pacific Time — or, to avoid this going forward, the "
            "project's Gemini API key can have billing enabled for much higher "
            "limits."
        )
    else:
        message = (
            "The Gemini API's rate limit was hit (the free tier allows a "
            "limited number of requests per minute). Please wait about a "
            "minute and try again — or, if this keeps happening, the "
            "project's Gemini API key may need billing enabled for higher "
            "limits."
        )
    return jsonify({"error": message}), 429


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


# ── Auth ───────────────────────────────────────────────────────────────────
# Supabase issues its own JWTs on login. Depending on the project's Auth
# settings, those are signed one of two ways:
#
#   1. Legacy shared secret (HS256) — verify with SUPABASE_JWT_SECRET.
#   2. JWT signing keys (ES256/RS256), Supabase's newer default for projects
#      created after the "JWT signing keys" rollout — there is no shared
#      secret at all, and verification instead requires the project's
#      public keys, fetched from its JWKS endpoint.
#
# We don't run our own login system — we just verify the token Supabase
# already issued and trust its "sub" claim as the user id. Getting this
# wrong doesn't look like an auth error: get_current_user_id() just quietly
# returns None, every logged-in request gets treated as a guest, and chats
# silently stop attaching to the account (see sessions_create /
# sessions_list below). So this verifies against whichever method the
# project actually uses, and logs (rather than swallows) any failure that
# isn't simply "no token was sent".
#
# No token at all means "guest" — not an error. Guests are a legitimate,
# first-class way to use this app; they just don't get server-side history.
# Routes that require login check for that explicitly.

_jwk_client = None

def _get_jwk_client():
    global _jwk_client
    if _jwk_client is None:
        supabase_url = os.environ.get("SUPABASE_URL", "").rstrip("/")
        if not supabase_url:
            return None
        _jwk_client = pyjwt.PyJWKClient(
            f"{supabase_url}/auth/v1/.well-known/jwks.json"
        )
    return _jwk_client


def get_current_user_id():
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return None
    token = auth_header[len("Bearer "):].strip()
    if not token:
        return None

    secret = os.environ.get("SUPABASE_JWT_SECRET")
    if secret:
        try:
            payload = pyjwt.decode(
                token, secret, algorithms=["HS256"], audience="authenticated"
            )
            return payload.get("sub")
        except (pyjwt.InvalidSignatureError, pyjwt.InvalidAlgorithmError):
            # Wrong verification method for this token. InvalidSignatureError
            # is the "secret doesn't match" case; InvalidAlgorithmError is
            # what PyJWT actually raises when the token's own header says
            # "alg": "ES256" (or similar) and we only allowed HS256 here —
            # which is exactly what happens once a Supabase project has
            # moved to JWT signing keys. Either way, this SUPABASE_JWT_SECRET
            # path was simply the wrong tool for this token — fall through
            # and try JWKS below instead of giving up.
            pass
        except pyjwt.PyJWTError as e:
            log.warning("Supabase JWT (HS256) rejected: %s", e)
            return None

    try:
        jwk_client = _get_jwk_client()
        if jwk_client is None:
            if not secret:
                log.warning(
                    "No SUPABASE_JWT_SECRET and no SUPABASE_URL configured — "
                    "cannot verify Supabase tokens at all."
                )
            return None
        signing_key = jwk_client.get_signing_key_from_jwt(token)
        payload = pyjwt.decode(
            token,
            signing_key.key,
            algorithms=["ES256", "RS256"],
            audience="authenticated",
        )
        return payload.get("sub")
    except pyjwt.PyJWTError as e:
        log.warning("Supabase JWT (JWKS) rejected: %s", e)
        return None


def authorize_session(session_id):
    """
    Raises a (message, status) tuple via PermissionError/LookupError-style
    handling by returning None on success or a (jsonify, status) pair to
    return immediately. A session with user_id=NULL (guest-created) is
    accessible to anyone holding its UUID, matching the pre-accounts trust
    model. A session with a user_id requires the request's token to match
    that exact owner.
    """
    owner = db.get_session_owner(session_id)
    if owner == "missing":
        return jsonify({"error": "Session not found"}), 404
    if owner is None:
        return None  # guest session — open to whoever has the id
    if owner != get_current_user_id():
        return jsonify({"error": "Not authorized for this session"}), 403
    return None


@app.route("/api/config", methods=["GET"])
def config():
    """Public, non-secret config the frontend needs to talk to Supabase Auth
    directly (magic-link login). The anon key is designed to be public —
    Supabase's row-level security is what actually protects data, not
    keeping this key secret."""
    return jsonify({
        "supabase_url": os.environ.get("SUPABASE_URL"),
        "supabase_anon_key": os.environ.get("SUPABASE_ANON_KEY")
                             or os.environ.get("SUPABASE_PUBLISHABLE_KEY"),
    })


# ── Sessions ──────────────────────────────────────────────────────────────────

@app.route("/api/sessions", methods=["GET"])
def sessions_list():
    user_id = get_current_user_id()
    if not user_id:
        # Guests don't get a server-side list — the frontend tracks its own
        # session ids in sessionStorage instead. An empty list here (rather
        # than an error) keeps the frontend simple for the "not logged in
        # yet" case.
        return jsonify([])
    return jsonify(db.list_sessions(user_id))


@app.route("/api/sessions", methods=["POST"])
def sessions_create():
    body = request.get_json(silent=True) or {}
    user_id = get_current_user_id()
    return jsonify(db.create_session(body.get("title", "New Chat"), user_id=user_id))


@app.route("/api/sessions/claim", methods=["POST"])
def sessions_claim():
    """
    Called right after login. Attaches any guest sessions the browser has
    been tracking locally (sessionStorage) to the now-authenticated
    account, so chats started before signing in don't disappear from the
    sidebar the moment you log in — see get_current_user_id()'s docstring
    for why guest sessions have user_id=NULL in the first place.
    """
    user_id = get_current_user_id()
    if not user_id:
        return jsonify({"error": "Login required"}), 401
    body = request.get_json(silent=True) or {}
    session_ids = body.get("session_ids") or []
    if not isinstance(session_ids, list) or len(session_ids) > 200:
        return jsonify({"error": "session_ids must be a list (max 200)"}), 400
    try:
        claimed = db.claim_sessions(session_ids, user_id)
    except Exception:
        # Most likely a malformed id in the list — nothing to claim safely.
        return jsonify({"error": "Could not claim sessions"}), 400
    return jsonify({"claimed": claimed})


@app.route("/api/sessions/<session_id>", methods=["GET"])
def session_detail(session_id):
    denied = authorize_session(session_id)
    if denied:
        return denied
    return jsonify({
        "messages": db.get_session_messages(session_id),
        "documents": db.get_session_documents(session_id),
    })


@app.route("/api/sessions/<session_id>", methods=["PATCH"])
def session_rename(session_id):
    denied = authorize_session(session_id)
    if denied:
        return denied
    body = request.get_json(silent=True) or {}
    title = (body.get("title") or "").strip()
    if not title:
        return jsonify({"error": "title is required"}), 400
    db.rename_session(session_id, title)
    return jsonify({"ok": True})


@app.route("/api/sessions/<session_id>", methods=["DELETE"])
def session_delete(session_id):
    denied = authorize_session(session_id)
    if denied:
        return denied
    db.delete_session(session_id)
    return jsonify({"ok": True})


# ── Upload / ingest ───────────────────────────────────────────────────────────

UPLOAD_BUCKET = "session-uploads"


def _storage_headers():
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
    if not key:
        raise RuntimeError(
            "SUPABASE_SERVICE_ROLE_KEY is not configured — required to fetch "
            "uploaded files back out of Supabase Storage server-side."
        )
    return {"Authorization": f"Bearer {key}", "apikey": key}


def _download_from_storage(bucket, path):
    supabase_url = os.environ.get("SUPABASE_URL", "").rstrip("/")
    resp = requests.get(
        f"{supabase_url}/storage/v1/object/{bucket}/{path}",
        headers=_storage_headers(),
        timeout=30,
    )
    resp.raise_for_status()
    return resp.content


def _delete_from_storage(bucket, path):
    supabase_url = os.environ.get("SUPABASE_URL", "").rstrip("/")
    try:
        requests.delete(
            f"{supabase_url}/storage/v1/object/{bucket}/{path}",
            headers=_storage_headers(),
            timeout=10,
        )
    except (requests.RequestException, RuntimeError) as e:
        # Non-fatal — the file has already been processed into chunks by the
        # time this runs; a leftover object in Storage is a cleanup nicety,
        # not a correctness issue, so this never fails the request.
        log.warning("Failed to delete storage object %s/%s: %s", bucket, path, e)


@app.route("/api/upload/process", methods=["POST"])
def upload_process():
    """
    The browser has already uploaded the raw file straight to Supabase
    Storage (bypassing this backend entirely — see app.js) because Vercel
    serverless functions hard-cap request bodies at 4.5 MB, a platform
    limit that can't be configured around. This endpoint receives a small
    JSON pointer to where that file landed, fetches it server-side (no
    size limit on our own outbound requests), and runs the same
    extract -> chunk -> embed -> store pipeline the old multipart
    /api/upload route used to run directly on the request body.
    """
    body = request.get_json(silent=True) or {}
    session_id = body.get("session_id")
    storage_path = body.get("storage_path")
    filename = body.get("filename")
    mime_type = body.get("mime_type")
    if not session_id or not storage_path or not filename:
        return jsonify({"error": "session_id, storage_path and filename are required"}), 400

    # The storage RLS policy (see schema.sql) already namespaces uploads
    # under "<session_id>/...". Checking it again here means a forged path
    # can't be used to make this endpoint fetch and ingest some other
    # session's file out of the shared bucket.
    #
    # The prefix check alone isn't enough: "<session_id>/../../elsewhere"
    # starts with the right prefix but escapes the namespace once it's
    # interpolated into the Storage URL, so reject traversal outright. Only
    # a conservative character set is allowed through — these paths are
    # always generated by app.js as "<uuid>/<uuid><ext>", never typed.
    if (
        not storage_path.startswith(f"{session_id}/")
        or ".." in storage_path
        or "\\" in storage_path
        or storage_path.startswith("/")
        or "//" in storage_path
    ):
        return jsonify({"error": "storage_path does not match session_id"}), 400

    # Rate limit *before* authorize_session(), which is a database
    # round-trip: otherwise an unauthenticated flood still costs a query
    # per request even though every one of them gets thrown away.
    key = client_key(request, get_current_user_id())
    limit, window = UPLOAD_RATE_LIMIT
    if is_rate_limited(key, limit, window):
        return jsonify({
            "error": f"Too many uploads — limit is {limit} per "
                     f"{window // 60} minutes. Please wait and try again."
        }), 429

    denied = authorize_session(session_id)
    if denied:
        return denied

    # From here on the object in Storage is ours to clean up on *every*
    # exit path — including a failed download or an ingestion error, not
    # just the happy path. Anything that returns before this point has not
    # yet claimed the object (the uploader can still retry against it), so
    # those earlier returns deliberately leave it alone.
    try:
        try:
            file_bytes = _download_from_storage(UPLOAD_BUCKET, storage_path)
        except (requests.RequestException, RuntimeError) as e:
            return jsonify({"error": f"Could not fetch uploaded file: {e}"}), 502

        client = get_client()

        pages = extract_text(client, filename, mime_type, file_bytes)
        if not pages:
            return jsonify({
                "error": f"Couldn't extract readable text from {filename}. "
                         f"It may be a scanned/image-only PDF or an unsupported "
                         f"format."
            }), 422

        chunks = chunk_pages(pages)
        vectors = embed_texts(client, [c["content"] for c in chunks])

        doc_id = db.add_document(session_id, filename, mime_type)
        db.add_chunks(doc_id, session_id, [
            {"content": c["content"], "page_number": c["page_number"], "embedding": v}
            for c, v in zip(chunks, vectors)
        ])

        return jsonify({"ok": True, "filename": filename, "chunks": len(chunks), "document_id": str(doc_id)})
    except UnreadableFile as e:
        # Content didn't match its claimed extension/MIME type (corrupted,
        # renamed, or mismatched upload) — caught before it reaches a
        # parser, a garbled decode, or a wasted Gemini call. A clean 422,
        # not the generic 500 below.
        return jsonify({"error": str(e)}), 422
    except Exception as e:
        if "RESOURCE_EXHAUSTED" in str(e) or "429" in str(e):
            # Raw Gemini 429 bodies are a wall of nested JSON that is
            # unreadable in a chat bubble. _quota_error_response gives a
            # plain, accurate (per-minute vs per-day) explanation; full
            # detail still goes to the server logs.
            return _quota_error_response(e, "upload processing")
        return jsonify({"error": str(e)}), 500
    finally:
        # The raw file only ever existed to get processed into chunks — no
        # reason to keep a second copy sitting in Storage afterward, win or
        # lose. This now also covers the failed-download (502) path, which
        # previously returned before this block existed and left the object
        # behind forever.
        _delete_from_storage(UPLOAD_BUCKET, storage_path)


@app.route("/api/documents/<document_id>", methods=["DELETE"])
def document_delete(document_id):
    """
    Files now start uploading and get ingested as soon as they're attached
    (see app.js), not only once Send is clicked — so removing the file
    pill before sending has to actually undo the ingestion server-side,
    not just clear the UI, or the session's RAG context would keep using
    content the user believed they'd removed.
    """
    session_id = db.get_document_session_id(document_id)
    if not session_id:
        return jsonify({"error": "Document not found"}), 404
    denied = authorize_session(session_id)
    if denied:
        return denied
    db.delete_document(document_id)
    return jsonify({"ok": True})


# ── Chat (retrieve + generate) ────────────────────────────────────────────────

@app.route("/api/chat", methods=["POST"])
def chat():
    body = request.get_json(silent=True) or {}
    session_id = body.get("session_id")
    message = (body.get("message") or "").strip()
    if not session_id or not message:
        return jsonify({"error": "session_id and message are required"}), 400

    # Rate limit *before* authorize_session(), which is a database
    # round-trip: otherwise an unauthenticated flood still costs a query
    # per request even though every one of them gets thrown away.
    key = client_key(request, get_current_user_id())
    limit, window = CHAT_RATE_LIMIT
    if is_rate_limited(key, limit, window):
        return jsonify({
            "error": f"Too many messages — limit is {limit} per "
                     f"{window // 60} minutes. Please wait and try again."
        }), 429

    denied = authorize_session(session_id)
    if denied:
        return denied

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
            "You are a helpful, friendly document analyst having an ongoing "
            "conversation. Respond naturally to greetings, thanks, and small "
            "talk without mentioning documents or context. For actual "
            "questions about the uploaded document(s), answer using the "
            "retrieved context below and cite which document (and page, if "
            "given) each part of your answer comes from. If the question is "
            "genuinely about the document(s) but the context doesn't contain "
            "the answer, say so plainly instead of guessing — but only apply "
            "that honesty rule to real document questions, not to casual "
            "conversation.\n\n"
            f"Retrieved context:\n{context_text}\n\n"
            f"Question: {message}"
        )
        contents.append(
            types.Content(role="user", parts=[types.Part.from_text(text=rag_prompt)])
        )

        # 4. Open the stream. Retries happen here, before any bytes reach the
        #    client, so a transient 503/429 still surfaces as a clean JSON
        #    error via the normal except block below rather than mid-stream.
        def make_iterator():
            return client.models.generate_content_stream(
                model="gemini-2.5-flash",
                contents=contents,
            )

        stream_iter, first_chunk = start_stream_with_retry(make_iterator)

    except Exception as e:
        if "RESOURCE_EXHAUSTED" in str(e) or "429" in str(e):
            # Raw Gemini 429 bodies are a wall of nested JSON that is
            # unreadable in a chat bubble. _quota_error_response gives a
            # plain, accurate (per-minute vs per-day) explanation; full
            # detail still goes to the server logs.
            return _quota_error_response(e, "chat")
        return jsonify({"error": str(e)}), 500

    def event_stream():
        full_text = ""
        try:
            if first_chunk is not None and first_chunk.text:
                full_text += first_chunk.text
                yield f"data: {json.dumps({'delta': first_chunk.text})}\n\n"
            for chunk in stream_iter:
                if chunk.text:
                    full_text += chunk.text
                    yield f"data: {json.dumps({'delta': chunk.text})}\n\n"
        except GeneratorExit:
            # Client disconnected mid-stream (tab closed, network dropped).
            # `finally` below still persists whatever text we'd generated so
            # far — re-raise without trying to yield again, since yielding
            # after GeneratorExit raises RuntimeError.
            raise
        except Exception as e:
            # Already streaming — can't fall back to a JSON error response at
            # this point, so send an error event and let the frontend show
            # whatever text arrived plus this message.
            yield f"data: {json.dumps({'error': str(e)})}\n\n"
        finally:
            # 5. Persist the *raw* user message and the model reply to
            #    history — in `finally` so a chat turn the user actually
            #    watched stream in is saved even if the connection drops
            #    before the stream finishes, not just on a clean finish.
            #    Storing the raw message (not the RAG-augmented prompt)
            #    keeps the history clean for future turns.
            db.add_message(session_id, "user", message)
            # Only persist a model turn that actually has content. A stream
            # that errored or was cut before producing any text would
            # otherwise store an empty message — which shows up as a blank
            # bubble in history *and* gets replayed into the context of
            # every subsequent turn as an empty model reply.
            if full_text.strip():
                db.add_message(session_id, "model", full_text, sources=sources)

        yield f"data: {json.dumps({'done': True, 'sources': sources})}\n\n"

    return Response(
        event_stream(),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            # Tells Vercel/any intermediate proxy not to buffer the whole
            # response before forwarding — without this, streaming can
            # silently degrade to "arrives all at once" once deployed even
            # though it streams fine locally.
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


if __name__ == '__main__':
    app.run(debug=True)