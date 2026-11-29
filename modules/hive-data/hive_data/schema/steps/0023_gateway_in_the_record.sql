--
-- Step 23: the gateway's memory-store key joins the one record of keys
-- (feature 834, story 947).
--
-- The memory store recognises a service only from `core.credentials`. An
-- install made before that switch entered the gateway (holder `hive-comms`,
-- role service) in the memory store's own old table, which the store no
-- longer reads, so the gateway was refused and sessions started without a
-- soul or memories. This copies that one live entry across, with the same key,
-- the holder written in lower case as the record looks holders up.
--
-- Add-only. A holder or a key already in the record is left exactly as it is
-- (ON CONFLICT DO NOTHING), so a hive where the entry was made by hand, or
-- where this step already ran, changes nothing. A revoked or ended entry is
-- not copied. A hive without the old table, or without that entry, copies
-- nothing. Only `hive-comms` is copied: no other service's key moves. The
-- previous release does not read the new row and its writes still land.
--
SELECT pg_catalog.set_config('search_path', '', false);

DO $step$
BEGIN
  IF to_regclass('memory.credentials') IS NOT NULL THEN
    INSERT INTO core.credentials (holder, username, role, token_sha, created_at)
    SELECT lower(m.holder), m.username, 'service', m.token_sha, m.created_at
      FROM memory.credentials m
     WHERE lower(m.holder) = 'hive-comms' AND m.role = 'service'
       AND m.revoked_at IS NULL
    ON CONFLICT DO NOTHING;
  END IF;
END
$step$;
