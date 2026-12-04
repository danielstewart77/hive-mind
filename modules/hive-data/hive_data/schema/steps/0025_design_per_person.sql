--
-- Step 25: every design session and design notice belongs to a person
-- (feature 980, story 970).
--
-- Each person has design sessions of their own. The session and the notice
-- gain an `owner`, the person's username in lower case, the same key
-- `core.minds.owner` and `board.work_items.owner` use. Every row that exists
-- today is given an owner: a session that names a mind goes to that mind's
-- owner; a session with no mind, or whose mind has no owner, goes to the
-- hive's first administrator, the earliest-made account in the administrators
-- group (on this hive that is Daniel; on another install, whoever set it
-- up). A notice goes to its session's owner. No name is written here.
--
-- Add-only. Both columns are nullable, so the release before this one, which
-- does not name them, still writes; a row it writes before the new release
-- takes over has no owner and is on nobody's list until it is given one.
-- Nothing is dropped, renamed or renumbered.
--
-- A hive with design sessions that cannot be given to anyone (no mind owner
-- and no administrator) fails this step, loudly, and leaves nothing changed,
-- rather than leaving sessions with no owner.
--
SELECT pg_catalog.set_config('search_path', '', false);
SET LOCAL lock_timeout = '10s';

ALTER TABLE board.design_sessions ADD COLUMN IF NOT EXISTS owner text;
ALTER TABLE board.design_notices ADD COLUMN IF NOT EXISTS owner text;

DO $step$
DECLARE
  first_admin text;
BEGIN
  SELECT lower(btrim(u.username)) INTO first_admin
    FROM core.users AS u
    JOIN core.group_members AS m ON m.user_id = u.id
   WHERE m.group_name = 'admins'
   ORDER BY u.created_at, u.id
   LIMIT 1;

  UPDATE board.design_sessions AS s
     SET owner = lower(btrim(m.owner))
    FROM core.minds AS m
   WHERE s.owner IS NULL
     AND s.mind_id = m.mind_id
     AND btrim(coalesce(m.owner, '')) <> '';

  IF first_admin IS NULL THEN
    IF EXISTS (SELECT 1 FROM board.design_sessions WHERE owner IS NULL) THEN
      RAISE EXCEPTION
        'design sessions exist that belong to nobody and the hive has no '
        'administrator to own them; create the first administrator, then '
        'apply this step again';
    END IF;
  ELSE
    UPDATE board.design_sessions SET owner = first_admin WHERE owner IS NULL;
  END IF;

  UPDATE board.design_notices AS n
     SET owner = s.owner
    FROM board.design_sessions AS s
   WHERE n.owner IS NULL AND n.design_id = s.id;

  -- A notice whose session is gone has nothing to deliver and no one to
  -- belong to; it is given to the first administrator rather than dropped.
  IF first_admin IS NOT NULL THEN
    UPDATE board.design_notices SET owner = first_admin WHERE owner IS NULL;
  ELSIF EXISTS (SELECT 1 FROM board.design_notices WHERE owner IS NULL) THEN
    RAISE EXCEPTION
      'design notices exist that belong to nobody and the hive has no '
      'administrator to own them; create the first administrator, then '
      'apply this step again';
  END IF;
END
$step$;

CREATE INDEX IF NOT EXISTS board_design_sessions_owner
    ON board.design_sessions USING btree (owner);
