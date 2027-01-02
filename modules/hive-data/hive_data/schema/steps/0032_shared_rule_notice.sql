--
-- Step 32: the notice of a change to a hive-wide rule waits for the mind's
-- own bot (feature 1166, story 1169).
--
-- The memory store holds no bot's token and sends nothing to Telegram. A
-- change to a hive-wide rule is told to the person who owns the mind that
-- made it by that mind's own bot, the way an approval request is (step 26):
-- the notice is written on the change's row in the same unit of work as the
-- change, the gateway hands it once to the mind's bot, and the bot says
-- whether Telegram took it.
--
-- `announce_state` is null for a row nobody put up (every row written
-- before this step, and every row the previous release writes), then
-- queued, sending, delivered, failed or unconfirmed (taken by the bot,
-- never reported on). `announce_text` is the notice. `announce_taken_at`
-- is when the bot took it, so one it never reported on can be recorded as
-- unconfirmed after a time. `announced_at` stays when it was delivered and
-- `announce_error` why it was not.
--
-- Add-only, all three nullable with no default and no backfill, so the
-- previous release's inserts, which name none of them, still land, and no
-- row that was already there is ever handed to a bot. Run twice, the second
-- run changes nothing.
--

SELECT pg_catalog.set_config('search_path', '', false);
SET LOCAL lock_timeout = '10s';

ALTER TABLE memory.shared_rule_changes
    ADD COLUMN IF NOT EXISTS announce_state text,
    ADD COLUMN IF NOT EXISTS announce_text text,
    ADD COLUMN IF NOT EXISTS announce_taken_at double precision;
