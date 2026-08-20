"""
Thin data-access layer over Postgres (Supabase). One connection per call —
serverless functions are short-lived, so we don't try to pool across
invocations.
"""
import os
import json
import psycopg2
import psycopg2.extras
from pgvector.psycopg2 import register_vector


def get_conn():
    dsn = os.environ.get("SUPABASE_DB_URL")
    if not dsn:
        raise RuntimeError("SUPABASE_DB_URL environment variable is not set")
    conn = psycopg2.connect(dsn)
    psycopg2.extras.register_uuid()
    # Without this, psycopg2 adapts Python lists to Postgres's "{1,2,3}"
    # array syntax, which pgvector's "vector" column type rejects (it wants
    # "[1,2,3]"). register_vector fixes the adapter so embeddings insert
    # and query correctly.
    register_vector(conn)
    return conn


def create_session(title="New Chat"):
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "insert into sessions (title) values (%s) "
                "returning id, title, created_at",
                (title,),
            )
            row = cur.fetchone()
            conn.commit()
            return row
    finally:
        conn.close()


def list_sessions():
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "select id, title, created_at from sessions "
                "order by created_at desc"
            )
            return cur.fetchall()
    finally:
        conn.close()


def rename_session(session_id, title):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "update sessions set title=%s where id=%s", (title, session_id)
            )
            conn.commit()
    finally:
        conn.close()


def delete_session(session_id):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("delete from sessions where id=%s", (session_id,))
            conn.commit()
    finally:
        conn.close()


def get_session_messages(session_id):
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "select role, content, sources, created_at from messages "
                "where session_id=%s order by created_at asc",
                (session_id,),
            )
            return cur.fetchall()
    finally:
        conn.close()


def get_session_documents(session_id):
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "select id, filename, mime_type, created_at from documents "
                "where session_id=%s order by created_at asc",
                (session_id,),
            )
            return cur.fetchall()
    finally:
        conn.close()


def add_message(session_id, role, content, sources=None):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "insert into messages (session_id, role, content, sources) "
                "values (%s, %s, %s, %s)",
                (session_id, role, content, json.dumps(sources) if sources else None),
            )
            conn.commit()
    finally:
        conn.close()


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
        conn.close()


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
        conn.close()



def search_chunks(session_id, query_embedding, top_k=6):
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                select c.content, c.page_number, d.filename,
                       1 - (c.embedding <=> %s::vector) as similarity
                from chunks c
                join documents d on d.id = c.document_id
                where c.session_id = %s
                order by c.embedding <=> %s::vector
                limit %s
                """,
                (query_embedding, session_id, query_embedding, top_k),
            )
            return cur.fetchall()
    finally:
        conn.close()