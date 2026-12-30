CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS memories (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    content TEXT NOT NULL,
    -- Dimension must match EMBEDDING_MODEL (1536 = OpenAI text-embedding-3-small,
    -- the default; 768 = nomic-embed-text). The server refuses to start on a
    -- mismatch. To switch an existing store, see migrations/002-nomic-768.sql.
    embedding vector(1536),
    embedding_model TEXT,
    source TEXT DEFAULT 'manual',
    tags TEXT[] DEFAULT '{}',
    metadata JSONB DEFAULT '{}',
    created_at TIMESTAMPTZ DEFAULT NOW(),
    updated_at TIMESTAMPTZ DEFAULT NOW()
);

-- HNSW index for semantic search (works on empty tables, unlike IVFFlat)
CREATE INDEX IF NOT EXISTS idx_memories_embedding
    ON memories USING hnsw (embedding vector_cosine_ops);

CREATE INDEX IF NOT EXISTS idx_memories_tags ON memories USING GIN (tags);

CREATE INDEX IF NOT EXISTS idx_memories_created_at ON memories (created_at DESC);

CREATE INDEX IF NOT EXISTS idx_memories_content_fts
    ON memories USING GIN (to_tsvector('english', content));

-- Event log for tool writes (migrations/003-memory-events.sql adds this to an existing store).
-- Append-only history of every change a tool makes to a memory. There is no
-- foreign key to memories on purpose: events must outlive a delete.
CREATE TABLE IF NOT EXISTS memory_events (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    seq BIGSERIAL NOT NULL UNIQUE,
    memory_id UUID NOT NULL,
    at TIMESTAMPTZ NOT NULL DEFAULT now(),
    op TEXT NOT NULL CHECK (op IN ('store', 'update', 'delete', 'resolve', 'unresolve', 'restore')),
    actor TEXT NOT NULL,
    before JSONB,
    after JSONB,
    CHECK (before IS NOT NULL OR after IS NOT NULL)
);

CREATE INDEX IF NOT EXISTS idx_memory_events_memory ON memory_events (memory_id, seq);

-- Triggers stop accidents and application bugs. The database owner can still
-- disable them (see "Event history" in the README for the purge procedure).
CREATE OR REPLACE FUNCTION memory_events_append_only() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'memory_events is append-only: % is not allowed', TG_OP;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE TRIGGER memory_events_no_update_delete
    BEFORE UPDATE OR DELETE ON memory_events
    FOR EACH ROW EXECUTE FUNCTION memory_events_append_only();

CREATE OR REPLACE TRIGGER memory_events_no_truncate
    BEFORE TRUNCATE ON memory_events
    FOR EACH STATEMENT EXECUTE FUNCTION memory_events_append_only();
