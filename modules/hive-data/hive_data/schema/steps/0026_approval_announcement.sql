--
-- Step 26: an approval request records how its announcement went (feature
-- 981, story 973).
--
-- A request for approval is announced, on chat, to the person who owns the
-- mind that asked, by that mind's own bot. The tools write the notice they
-- want sent; the mind's bot collects it from the gateway and says whether
-- Telegram took it. These columns are where that is kept, so a request
-- that could not be announced says so and why, where the log and the
-- mind that asked can read it. The hive site does not show it.
--
-- `announce_state` is null for a request nobody announced (decided before
-- this step, or raised by a service rather than a mind), then queued, sending,
-- delivered, failed or unconfirmed (taken by the bot, never reported on).
-- `announce_text` is the notice. `announce_detail` is why
-- a failed one failed.
--
-- `announce_at` is when the bot took the notice, so one it never reported on
-- can be recorded as unconfirmed after a time.
--
-- Add-only, all four nullable with no default, so the previous release's
-- inserts, which name none of them, still land. Run twice, the second run
-- changes nothing.
--
ALTER TABLE tools.hitl_requests
    ADD COLUMN IF NOT EXISTS announce_state text,
    ADD COLUMN IF NOT EXISTS announce_text text,
    ADD COLUMN IF NOT EXISTS announce_detail text,
    ADD COLUMN IF NOT EXISTS announce_at bigint;
