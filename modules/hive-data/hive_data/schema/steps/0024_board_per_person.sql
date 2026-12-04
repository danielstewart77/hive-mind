--
-- Step 24: every row on the board belongs to a person (feature 979, story 23).
--
-- Each person has a board of their own. The row gains an `owner`, the person's
-- username in lower case, the same key `core.minds.owner` already uses, and
-- every row that exists today is given to the hive's first administrator: the
-- earliest-made account in the administrators group. On this hive that is
-- Daniel; on another install it is whoever set it up. No name is written here.
--
-- Add-only. The column is nullable, so the release before this one, which
-- does not name it, still writes; a row it writes before the new release
-- takes over has no owner and is on nobody's board until it is given one.
-- Nothing is dropped, renamed or renumbered: an item's id and its permanent
-- number stay as they are, and the hierarchy numbers shown beside each row
-- are derived from the rows a person can see, so Daniel's do not move.
--
-- A hive that has rows on the board and no administrator has nobody to give
-- them to. That fails this step, loudly, and leaves nothing changed, rather
-- than leaving rows with no owner.
--
SELECT pg_catalog.set_config('search_path', '', false);
SET LOCAL lock_timeout = '10s';

ALTER TABLE board.work_items ADD COLUMN IF NOT EXISTS owner text;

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

  IF first_admin IS NULL THEN
    IF EXISTS (SELECT 1 FROM board.work_items WHERE owner IS NULL) THEN
      RAISE EXCEPTION
        'the board has rows and the hive has no administrator to own them; '
        'create the first administrator, then apply this step again';
    END IF;
  ELSE
    UPDATE board.work_items SET owner = first_admin WHERE owner IS NULL;
  END IF;
END
$step$;

CREATE INDEX IF NOT EXISTS board_work_items_owner
    ON board.work_items USING btree (owner);
