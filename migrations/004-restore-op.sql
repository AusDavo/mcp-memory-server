-- 004: let memory_events record a 'restore'.
--
-- Run before deploying the version with restore_memory. Until then a restore
-- fails and changes nothing; every other tool works. Safe to rerun, and the
-- old version runs fine with it applied.
--
--   docker exec -i mcp-memory-db psql -U memory memory -v ON_ERROR_STOP=1 \
--     < migrations/004-restore-op.sql

BEGIN;
ALTER TABLE memory_events DROP CONSTRAINT IF EXISTS memory_events_op_check;
ALTER TABLE memory_events ADD CONSTRAINT memory_events_op_check
    CHECK (op IN ('store', 'update', 'delete', 'resolve', 'unresolve', 'restore'));
COMMIT;
