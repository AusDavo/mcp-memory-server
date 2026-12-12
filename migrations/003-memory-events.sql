-- 003: append-only event history for every memory mutation.
--
-- Adds memory_events and backfills one 'store' event per existing memory
-- (actor 'backfill'). Run BEFORE deploying the server version that writes
-- events: that version refuses to start without the table. Safe to rerun.
-- Take a backup first. For a complete log, stop the server while it runs.
--
--   docker exec -i mcp-memory-db psql -U memory memory -v ON_ERROR_STOP=1 \
--     < migrations/003-memory-events.sql

BEGIN;

-- Append-only history of every change a tool makes to a memory. There is no
-- foreign key to memories on purpose: events must outlive a delete.
CREATE TABLE IF NOT EXISTS memory_events (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    seq BIGSERIAL NOT NULL UNIQUE,
    memory_id UUID NOT NULL,
    at TIMESTAMPTZ NOT NULL DEFAULT now(),
    op TEXT NOT NULL CHECK (op IN ('store', 'update', 'delete', 'resolve', 'unresolve')),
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

-- Backfill: one store event per memory that has no event yet. A rerun adds
-- nothing for memories that already have any event. created_at is nullable,
-- hence the COALESCE (at is NOT NULL). The key list matches _SNAPSHOT_SQL in
-- server.py.
INSERT INTO memory_events (memory_id, at, op, actor, before, after)
SELECT m.id, COALESCE(m.created_at, now()), 'store', 'backfill', NULL,
       jsonb_build_object(
           'id', m.id, 'content', m.content, 'source', m.source,
           'tags', to_jsonb(m.tags), 'metadata', m.metadata,
           'created_at', m.created_at, 'updated_at', m.updated_at,
           'embedding_model', m.embedding_model)
FROM memories m
WHERE NOT EXISTS (SELECT 1 FROM memory_events e WHERE e.memory_id = m.id)
ORDER BY m.created_at, m.id;

COMMIT;
