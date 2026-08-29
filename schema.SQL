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

-- ─── Direct-to-storage uploads ───────────────────────────────────────────
-- Vercel serverless functions hard-cap request bodies at 4.5 MB — a fixed
-- platform limit that this app's own MAX_CONTENT_LENGTH setting in
-- index.py cannot raise. To support real documents past that size, the
-- browser uploads straight to this bucket with the public anon key, and
-- the backend (/api/upload/process in index.py) fetches the bytes itself
-- afterward using the service_role key — which has no such limit, since
-- that's an outbound request from our own function, not an inbound one.
insert into storage.buckets (id, name, public, file_size_limit)
values ('session-uploads', 'session-uploads', false, 20971520) -- 20 MB
on conflict (id) do update set file_size_limit = excluded.file_size_limit;

-- Ownership check for the policy below, exposed as a SECURITY DEFINER
-- function rather than letting the storage policy query "sessions"
-- directly: RLS on "sessions" (enabled above) denies the anon/authenticated
-- roles from reading that table at all — which is exactly what we want. A
-- SECURITY DEFINER function runs with the privileges of the function's
-- *owner*, not the caller, so it can still check ownership internally
-- without reopening direct table access to the browser the way a plain
-- policy subquery would.
create or replace function public.session_is_accessible(p_session_id uuid)
returns boolean
language sql
security definer
set search_path = public
as $$
  select exists (
    select 1 from sessions s
    where s.id = p_session_id
      and (s.user_id is null or s.user_id = auth.uid())
  );
$$;

revoke all on function public.session_is_accessible(uuid) from public;
grant execute on function public.session_is_accessible(uuid) to anon, authenticated;

-- Browsers may only INSERT, and only into a "<session_id>/..." path whose
-- session_is_accessible() check passes — the same guest-or-owner rule
-- authorize_session() already enforces in index.py for every other
-- session-scoped route, applied here at the storage layer since this
-- upload step bypasses index.py entirely. No SELECT/UPDATE/DELETE policy
-- is defined for anon/authenticated, so nobody can read a file back out of
-- the bucket directly through the client — only the backend's
-- service_role key can, which bypasses storage RLS the same way the
-- direct Postgres connection bypasses table RLS above.
create policy "session_uploads_insert"
on storage.objects for insert
to public
with check (
  bucket_id = 'session-uploads'
  and public.session_is_accessible(((storage.foldername(name))[1])::uuid)
);