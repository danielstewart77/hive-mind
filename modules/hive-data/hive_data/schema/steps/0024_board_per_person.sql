--
-- Step 24: every row on the board belongs to a person (feature 979, story 23).
--
-- Each person has a board of their own. The row gains an `owner`, the person's
-- username in lower case, the same key `core.minds.owner` already uses, and
-- every row that exists today is given to one person, who is never guessed.
-- No name is written here.
--
-- Whose board it is comes from the person running the migration: the setting
-- `hive.board_owner`, which `hive_data.migrate` fills from `--board-owner` or
-- `HIVE_BOARD_OWNER`. With no name given the step uses the hive's one enabled
-- administrator if there is exactly one, and refuses, naming every candidate,
-- if there are several or none. It never picks by who was made first. The
-- person named must be an enabled account in `core.users`.
--
-- The step says whose board the rows went to and how many there were (a
-- notice, which `hive_data.migrate` prints and returns), and `check` says the
-- same before anything is written.
--
-- Add-only. The column is nullable, so the release before this one, which
-- does not name it, still writes; a row it writes before the new release
-- takes over has no owner and is on nobody's board until it is given one.
-- Nothing is dropped, renamed or renumbered: an item's id and its permanent
-- number stay as they are, and the hierarchy numbers shown beside each row
-- are derived from the rows a person can see, so the owner's do not move.
--
-- A refusal rolls the whole step back: the column is not left behind.
--
SELECT pg_catalog.set_config('search_path', '', false);
SET LOCAL lock_timeout = '10s';

ALTER TABLE board.work_items ADD COLUMN IF NOT EXISTS owner text;

DO $step$
DECLARE
  wanted text := lower(btrim(coalesce(
    pg_catalog.current_setting('hive.board_owner', true), '')));
  orphans bigint;
  admins text[];
  chosen text;
BEGIN
  SELECT count(*) INTO orphans FROM board.work_items WHERE owner IS NULL;
  IF orphans = 0 THEN
    IF EXISTS (SELECT 1 FROM board.work_items) THEN
      RAISE NOTICE 'step 24: every board row already has an owner, so none were given to anyone';
    ELSE
      RAISE NOTICE 'step 24: the board has no rows, so none were given to anyone';
    END IF;
    RETURN;
  END IF;

  SELECT coalesce(array_agg(name ORDER BY name), ARRAY[]::text[]) INTO admins
    FROM (SELECT DISTINCT lower(btrim(u.username)) AS name
            FROM core.users AS u
            JOIN core.group_members AS m ON m.user_id = u.id
           WHERE m.group_name = 'admins' AND u.disabled_at IS NULL) AS a;

  IF wanted <> '' THEN
    SELECT lower(btrim(u.username)) INTO chosen
      FROM core.users AS u
     WHERE lower(btrim(u.username)) = wanted AND u.disabled_at IS NULL
     LIMIT 1;
    IF chosen IS NULL THEN
      RAISE EXCEPTION
        'the board owner was named as "%" but no enabled account in core.users '
        'has that name, so the % board rows were not given to anyone',
        wanted, orphans;
    END IF;
  ELSIF cardinality(admins) = 1 THEN
    chosen := admins[1];
  ELSIF cardinality(admins) = 0 THEN
    RAISE EXCEPTION
      'the board has % rows and the hive has no enabled administrator to own '
      'them; create one or name the owner with --board-owner, then apply again',
      orphans;
  ELSE
    RAISE EXCEPTION
      'the board has % rows and this hive has % administrators (%), so '
      'whose board they become has to be said: apply again with '
      '--board-owner NAME (or HIVE_BOARD_OWNER=NAME)',
      orphans, cardinality(admins), array_to_string(admins, ', ');
  END IF;

  UPDATE board.work_items SET owner = chosen WHERE owner IS NULL;
  RAISE NOTICE 'step 24: gave % board rows to %', orphans, chosen;
END
$step$;

CREATE INDEX IF NOT EXISTS board_work_items_owner
    ON board.work_items USING btree (owner);
