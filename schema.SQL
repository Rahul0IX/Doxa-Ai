-- Run this once in your Supabase project's SQL editor (or any Postgres with pgvector).

create extension if not exists vector;
create extension if not exists pgcrypto;

create table if not exists sessions (
    id uuid primary key default gen_random_uuid(),
    title text not null default 'New Chat',
    -- NULL = an anonymous/guest session. Guest sessions aren't listed by
    -- GET /api/sessions (the frontend tracks its own guest session IDs in
    -- sessionStorage, which clears when the tab closes) and aren't
    -- ownership-checked — anyone holding the UUID can access them, the
    -- same trust model the whole app used before accounts existed.
    -- Logged-in sessions are strictly scoped to their owner.
    user_id uuid references auth.users(id) on delete cascade,
    created_at timestamptz not null default now()
);

-- ─── Migration safety net ─────────────────────────────────────────────────
-- If "sessions" already existed from before accounts were added, the
-- CREATE TABLE IF NOT EXISTS above is a no-op and user_id is never added.
-- This runs unconditionally right after, so user_id is guaranteed to exist
-- before anything below (including the index at the bottom) references it —
-- on a fresh database this is just a harmless no-op.
alter table sessions add column if not exists user_id uuid references auth.users(id) on delete cascade;

create table if not exists documents (
    id uuid primary key default gen_random_uuid(),
    session_id uuid not null references sessions(id) on delete cascade,
    filename text not null,
    mime_type text,
    created_at timestamptz not null default now()
);

create table if not exists chunks (
    id uuid primary key default gen_random_uuid(),
    document_id uuid not null references documents(id) on delete cascade,
    session_id uuid not null references sessions(id) on delete cascade,
    content text not null,
    page_number int,
    embedding vector(768),
    created_at timestamptz not null default now()
);

create table if not exists messages (
    id uuid primary key default gen_random_uuid(),
    session_id uuid not null references sessions(id) on delete cascade,
    role text not null check (role in ('user','model')),
    content text not null,
    sources jsonb,
    created_at timestamptz not null default now()
);

-- Vector similarity index (cosine distance). Rebuild with a higher "lists"
-- value once you have many thousands of chunks.
create index if not exists chunks_embedding_idx
    on chunks using ivfflat (embedding vector_cosine_ops) with (lists = 100);

create index if not exists chunks_session_idx on chunks (session_id);
create index if not exists messages_session_idx on messages (session_id);
create index if not exists documents_session_idx on documents (session_id);
create index if not exists sessions_user_idx on sessions (user_id);

-- ─── Row-Level Security ─────────────────────────────────────────────────
-- CRITICAL: without this, these tables are reachable through Supabase's
-- auto-generated REST API (PostgREST) using nothing but the public anon
-- key — the same key /api/config hands to every browser tab. That's fine
-- for the *pieces* Supabase's own model expects to be public (auth), but
-- these tables are not: anyone with that key could otherwise read or
-- delete every user's sessions, messages, documents and chunks directly,
-- completely bypassing index.py's authorize_session() checks, since those
-- only run for requests that go through our own Flask routes.
--
-- Enabling RLS with zero policies denies PostgREST's anon/authenticated
-- roles entirely (safe default — this backend was never meant to be
-- queried straight from the browser). It does NOT affect this app: index.py
-- talks to Postgres directly over SUPABASE_DB_URL/POSTGRES_URL using the
-- privileged database role from that connection string, which — like any
-- normal Postgres superuser/owner role — bypasses RLS regardless of
-- whether policies exist. Ownership checks stay exactly where they already
-- are: in authorize_session() in index.py.
alter table sessions  enable row level security;
alter table documents enable row level security;
alter table chunks    enable row level security;
alter table messages  enable row level security;