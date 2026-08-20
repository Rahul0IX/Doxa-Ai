-- Run this once in your Supabase project's SQL editor (or any Postgres with pgvector).

create extension if not exists vector;
create extension if not exists pgcrypto;

create table if not exists sessions (
    id uuid primary key default gen_random_uuid(),
    title text not null default 'New Chat',
    created_at timestamptz not null default now()
);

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