"""
Thin data-access layer over Postgres (Supabase).

Uses a ThreadedConnectionPool so connections are reused across requests
instead of opened/closed on every call (fixes connection exhaustion on
Supabase's free tier which caps at 25 concurrent connections).
"""
import os
from dotenv import load_dotenv
load_dotenv()

import json
import psycopg2
import psycopg2.extras
import psycopg2.pool
from pgvector.psycopg2 import register_vector

# ---------------------------------------------------------------------------
# Connection pool — created lazily on first use.
# min=1 keeps one warm connection; max=5 stays well under Supabase free tier.
# ---------------------------------------------------------------------------
_pool: psycopg2.pool.ThreadedConnectionPool | None = None


def _get_pool() -> psycopg2.pool.ThreadedConnectionPool:
    global _pool
    if _pool is None:
        # The Vercel<->Supabase marketplace integration does NOT create a
        # var named SUPABASE_DB_URL — it auto-syncs POSTGRES_URL (pooled,
        # what we want for serverless) and POSTGRES_URL_NON_POOLING
        # (direct connection, port 5432, IPv6-only, wrong for Vercel).
        # Check every name that could plausibly hold the connection string,
        # pooled options first, so this works whether you set it manually
        # or via the integration.
        dsn = (
            os.environ.get("SUPABASE_DB_URL")
            or os.environ.get("POSTGRES_URL")
            or os.environ.get("POSTGRES_PRISMA_URL")
            or os.environ.get("POSTGRES_URL_NON_POOLING")
        )
        if not dsn:
            raise RuntimeError(
                "No database connection string found. Set SUPABASE_DB_URL "
                "(recommended: the pooler URI, port 6543) in Vercel's "
                "environment variables, or connect the Supabase integration "
                "so POSTGRES_URL is populated."
            )
        _pool = psycopg2.pool.ThreadedConnectionPool(minconn=1, maxconn=5, dsn=dsn)
    return _pool


def get_conn():
    """Borrow a connection from the pool. Always return it with put_conn()."""
    pool = _get_pool()
    conn = pool.getconn()
    psycopg2.extras.register_uuid(conn_or_curs=conn)
    # register_vector fixes the adapter so Python lists serialize to the
    # "[1,2,3]" format that pgvector expects, not Postgres array "{1,2,3}".
    register_vector(conn)
    return conn


def put_conn(conn):
    """Return a connection to the pool (or discard it on error)."""
    try:
        _get_pool().putconn(conn)
    except Exception:
        pass


def _rows_to_dicts(rows):
    """Convert RealDictRow / datetime objects to plain JSON-safe dicts."""
    result = []
    for row in rows:
        d = {}
        for k, v in row.items():
            if hasattr(v, "isoformat"):          # datetime, date, time
                d[k] = v.isoformat()
            elif hasattr(v, "__class__") and v.__class__.__name__ == "UUID":
                d[k] = str(v)
            else:
                d[k] = v
        result.append(d)
    return result


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------

def create_session(title="New Chat", user_id=None):
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "insert into sessions (title, user_id) values (%s, %s) "
                "returning id, title, user_id, created_at",
                (title, user_id),
            )
            row = cur.fetchone()
            conn.commit()
            return _rows_to_dicts([row])[0]
    finally:
        put_conn(conn)


def list_sessions(user_id):
    """Only ever called for a logged-in user — guest sessions are tracked
    client-side (sessionStorage) instead, so this always filters by owner."""
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "select id, title, created_at from sessions "
                "where user_id = %s order by created_at desc",
                (user_id,),
            )
            return _rows_to_dicts(cur.fetchall())
    finally:
        put_conn(conn)


def get_session_owner(session_id):
    """Returns the owning user_id (or None for a guest session), or the
    sentinel string "missing" if no session with this id exists at all —
    distinct from None so callers can tell "guest session" apart from
    "doesn't exist"."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("select user_id from sessions where id=%s", (session_id,))
            row = cur.fetchone()
            if row is None:
                return "missing"
            return str(row[0]) if row[0] is not None else None
    finally:
        put_conn(conn)


def claim_sessions(session_ids, user_id):
    """
    Attaches guest sessions (user_id IS NULL) to a newly logged-in account,
    so chats started before login don't become invisible once you sign in.
    Only claims sessions that are still unowned — never reassigns a session
    another account already owns, and silently ignores ids that don't exist
    or aren't guest sessions. Returns the list of ids actually claimed.
    """
    if not session_ids:
        return []
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "update sessions set user_id = %s "
                "where id = any(%s) and user_id is null "
                "returning id",
                (user_id, session_ids),
            )
            claimed = [str(row[0]) for row in cur.fetchall()]
            conn.commit()
            return claimed
    finally:
        put_conn(conn)


def rename_session(session_id, title):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "update sessions set title=%s where id=%s", (title, session_id)
            )
            conn.commit()
    finally:
        put_conn(conn)


def delete_session(session_id):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("delete from sessions where id=%s", (session_id,))
            conn.commit()
    finally:
        put_conn(conn)


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------

def get_session_messages(session_id):
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "select role, content, sources, created_at from messages "
                "where session_id=%s order by created_at asc",
                (session_id,),
            )
            rows = _rows_to_dicts(cur.fetchall())
            # sources is stored as jsonb — psycopg2 already parses it to a
            # Python object. If it somehow arrives as a string, decode it.
            for row in rows:
                if isinstance(row.get("sources"), str):
                    try:
                        row["sources"] = json.loads(row["sources"])
                    except (ValueError, TypeError):
                        row["sources"] = None
            return rows
    finally:
        put_conn(conn)


def add_message(session_id, role, content, sources=None):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "insert into messages (session_id, role, content, sources) "
                "values (%s, %s, %s, %s)",
                (session_id, role, content,
                 json.dumps(sources) if sources is not None else None),
            )
            conn.commit()
    finally:
        put_conn(conn)


# ---------------------------------------------------------------------------
# Documents
# ---------------------------------------------------------------------------

def get_session_documents(session_id):
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "select id, filename, mime_type, created_at from documents "
                "where session_id=%s order by created_at asc",
                (session_id,),
            )
            return _rows_to_dicts(cur.fetchall())
    finally:
        put_conn(conn)


def add_document(session_id, filename, mime_type):
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "insert into documents (session_id, filename, mime_type) "
                "values (%s, %s, %s) returning id",
                (session_id, filename, mime_type),
            )
            row = cur.fetchone()
            conn.commit()
            return row["id"]
    finally:
        put_conn(conn)


def get_document_session_id(document_id):
    """Looks up which session a document belongs to, so a delete route can
    run authorize_session() against the right session before touching it —
    the document id alone isn't proof of access."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("select session_id from documents where id=%s", (document_id,))
            row = cur.fetchone()
            return row[0] if row else None
    finally:
        put_conn(conn)


def delete_document(document_id):
    """Deletes the document row; its chunks cascade-delete with it
    (chunks.document_id references documents(id) on delete cascade)."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("delete from documents where id=%s", (document_id,))
            conn.commit()
    finally:
        put_conn(conn)


# ---------------------------------------------------------------------------
# Chunks
# ---------------------------------------------------------------------------

def add_chunks(document_id, session_id, rows):
    """rows: list of dicts {content, page_number, embedding}"""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            psycopg2.extras.execute_values(
                cur,
                "insert into chunks (document_id, session_id, content, "
                "page_number, embedding) values %s",
                [
                    (document_id, session_id, r["content"],
                     r.get("page_number"), r["embedding"])
                    for r in rows
                ],
            )
            conn.commit()
    finally:
        put_conn(conn)


def search_chunks(session_id, query_embedding, top_k=6):
    """
    Uses a CTE so Postgres computes the cosine distance only once per row
    instead of twice (once for the SELECT alias, once for ORDER BY).
    """
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                with ranked as (
                    select c.content,
                           c.page_number,
                           d.filename,
                           (c.embedding <=> %s::vector) as distance
                    from chunks c
                    join documents d on d.id = c.document_id
                    where c.session_id = %s
                )
                select content,
                       page_number,
                       filename,
                       1 - distance as similarity
                from ranked
                order by distance
                limit %s
                """,
                (query_embedding, session_id, top_k),
            )
            return _rows_to_dicts(cur.fetchall())
    finally:
        put_conn(conn)