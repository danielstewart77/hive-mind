--
-- Step 28: a turn stopped on request is recorded as its own outcome
-- (feature 834, story 1068).
--
-- The gateway records how a watched turn ended in core.session_stops, and
-- owes each armed watch a wake for it in core.session_wakes. Step 17 wrote
-- both `outcome` columns with a CHECK allowing only 'ended' and 'died'. A
-- turn cut short by a request to stop is now recorded as 'stopped', so the
-- conversation watching it is told in plain words that it was stopped on
-- request, never as a turn that merely ended or a mind that died. Without
-- this step the 'stopped' insert is refused by the check, the stop is never
-- recorded, and the watcher is woken for nothing. This step widens both
-- checks to allow 'stopped'.
--
-- Why the previous release's writes still pass this new CHECK: the widened
-- check allows everything the narrow one allowed — 'ended' and 'died' — and
-- adds 'stopped' to what it permits. The previous release writes only the
-- two outcomes the narrow check allowed, so every row it can write the
-- widened check accepts too: the new check refuses nothing the old one
-- accepted.
--
-- The two old checks were written inline and unnamed, so they carry the
-- names PostgreSQL generated for them. This step drops whichever outcome
-- check on either table is still the narrow one — matched on what it allows,
-- not on its name — and puts the widened check in its place under a name of
-- this step's own. A check that already allows 'stopped' is left alone, so a
-- second run drops nothing and adds nothing.
--

SELECT pg_catalog.set_config('search_path', '', false);
SET LOCAL lock_timeout = '10s';

DO $$
DECLARE
    rec record;
BEGIN
    -- Drop whichever outcome check is still the narrow one, whatever it is
    -- named: it allows 'ended' and 'died' and no other value.
    FOR rec IN
        SELECT t.relname AS tbl, c.conname
        FROM pg_catalog.pg_constraint c
        JOIN pg_catalog.pg_class t ON t.oid = c.conrelid
        JOIN pg_catalog.pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'core'
          AND t.relname IN ('session_stops', 'session_wakes')
          AND c.contype = 'c'
          AND pg_catalog.pg_get_constraintdef(c.oid) ILIKE '%ended%'
          AND pg_catalog.pg_get_constraintdef(c.oid) ILIKE '%died%'
          AND pg_catalog.pg_get_constraintdef(c.oid) NOT ILIKE '%stopped%'
    LOOP
        EXECUTE pg_catalog.format(
            'ALTER TABLE core.%I DROP CONSTRAINT %I', rec.tbl, rec.conname);
    END LOOP;

    -- Put the widened check on each table if it is not there already.
    IF NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_constraint c
            JOIN pg_catalog.pg_class t ON t.oid = c.conrelid
            JOIN pg_catalog.pg_namespace n ON n.oid = t.relnamespace
            WHERE n.nspname = 'core' AND t.relname = 'session_stops'
              AND c.conname = 'session_stops_outcome_check') THEN
        ALTER TABLE core.session_stops
            ADD CONSTRAINT session_stops_outcome_check
            CHECK (outcome IN ('ended', 'died', 'stopped'));
    END IF;
    IF NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_constraint c
            JOIN pg_catalog.pg_class t ON t.oid = c.conrelid
            JOIN pg_catalog.pg_namespace n ON n.oid = t.relnamespace
            WHERE n.nspname = 'core' AND t.relname = 'session_wakes'
              AND c.conname = 'session_wakes_outcome_check') THEN
        ALTER TABLE core.session_wakes
            ADD CONSTRAINT session_wakes_outcome_check
            CHECK (outcome IN ('ended', 'died', 'stopped'));
    END IF;
END
$$;