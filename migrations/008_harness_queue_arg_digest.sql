-- 008_harness_queue_arg_digest.sql
-- The digest of the request a queue entry was created from (easybutt0n-176):
-- 64 hex characters over the request fields that decide the work -- what was
-- ASKED, not who asked or when.  NULL on a row written before the column: the
-- digest records what was asked at enqueue time, and a backfill cannot know
-- that.  Safe to re-run (ADD COLUMN IF NOT EXISTS is a no-op once the column
-- exists): it only ADDS a nullable column -- no index, no backfill, no long lock.
ALTER TABLE harness.queue
    ADD COLUMN IF NOT EXISTS arg_digest VARCHAR(64);
