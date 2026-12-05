--
-- Step 25: every design session and design notice belongs to a person
-- (feature 980, story 970), and the canvas that exists today is given to one.
--
-- Each person has design sessions of their own. The session and the notice
-- gain an `owner`, the person's username in lower case, the same key
-- `core.minds.owner` and `board.work_items.owner` use. Every design session
-- and notice that exists today is given to one person, who is never guessed,
-- and so is the one canvas that exists today (the requirements say they are
-- Daniel's; no name is written here).
--
-- Whose they become is the same name step 24 reads, given once: the setting
-- `hive.board_owner`, which `hive_data.migrate` fills from `--board-owner` or
-- `HIVE_BOARD_OWNER`. With no name given the step uses the hive's one enabled
-- administrator if there is exactly one. It refuses, naming every candidate,
-- if there are several, and if there are none while design sessions or
-- notices exist. It never picks by who was made first, or by who owns a
-- session's mind. The person named must be an enabled account in
-- `core.users`.
--
-- The canvas is a file the site reads, not a row, so this step cannot see
-- whether one exists. It asks the question whenever the hive has several
-- administrators, and writes the answer as the setting
-- `canvas.existing_owner`, which the site reads to decide whose the file is.
-- A hive with no enabled administrator and no sessions or notices (an install
-- that has not made its first one yet) records no owner; it has no old canvas.
--
-- The step says whose they went to and how many (a notice, which
-- `hive_data.migrate` prints and returns), and `check` says the same before
-- anything is written.
--
-- Add-only. Both columns are nullable, so the release before this one, which
-- does not name them, still writes; a row it writes before the new release
-- takes over has no owner and is on nobody's list until it is given one.
-- Nothing is dropped, renamed or renumbered. A refusal rolls the whole step
-- back.
--
SELECT pg_catalog.set_config('search_path', '', false);
SET LOCAL lock_timeout = '10s';

ALTER TABLE board.design_sessions ADD COLUMN IF NOT EXISTS owner text;
ALTER TABLE board.design_notices ADD COLUMN IF NOT EXISTS owner text;

DO $step$
DECLARE
  wanted text := lower(btrim(coalesce(
    pg_catalog.current_setting('hive.board_owner', true), '')));
  sessions bigint;
  notices bigint;
  admins text[];
  chosen text;
BEGIN
  SELECT count(*) INTO sessions FROM board.design_sessions WHERE owner IS NULL;
  SELECT count(*) INTO notices FROM board.design_notices WHERE owner IS NULL;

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
        'the owner was named as "%" but no enabled account in core.users '
        'has that name, so the % design sessions, % notices and the canvas '
        'were not given to anyone', wanted, sessions, notices;
    END IF;
  ELSIF cardinality(admins) = 1 THEN
    chosen := admins[1];
  ELSIF cardinality(admins) > 1 THEN
    RAISE EXCEPTION
      'this hive has % administrators (%), so whose the existing design '
      'sessions, notices and canvas become has to be said: apply again with '
      '--board-owner NAME (or HIVE_BOARD_OWNER=NAME)',
      cardinality(admins), array_to_string(admins, ', ');
  ELSIF sessions + notices > 0 THEN
    RAISE EXCEPTION
      'there are % design sessions and % notices and the hive has no enabled '
      'administrator to own them; create one or name the owner with '
      '--board-owner, then apply again', sessions, notices;
  ELSE
    RAISE NOTICE 'step 25: there are no design sessions or notices and no '
                 'enabled administrator yet, so none were given to anyone';
    RETURN;
  END IF;

  UPDATE board.design_sessions SET owner = chosen WHERE owner IS NULL;
  UPDATE board.design_notices SET owner = chosen WHERE owner IS NULL;

  INSERT INTO core.settings (key, value, updated_at)
       VALUES ('canvas.existing_owner', chosen,
               extract(epoch FROM pg_catalog.clock_timestamp()))
  ON CONFLICT (key) DO UPDATE
        SET value = EXCLUDED.value, updated_at = EXCLUDED.updated_at;

  RAISE NOTICE 'step 25: gave % design sessions and % notices to %, and '
               'the canvas that existed before to %',
               sessions, notices, chosen, chosen;
END
$step$;

CREATE INDEX IF NOT EXISTS board_design_sessions_owner
    ON board.design_sessions USING btree (owner);
