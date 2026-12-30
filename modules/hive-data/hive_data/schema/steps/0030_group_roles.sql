--
-- Step 30: a role given to a group of minds (feature 2.52, story 1131).
--
-- A role can be given to a group as well as to a single mind. Every mind
-- in the group holds that role from the moment it joins until the moment
-- it leaves, exactly as if each had been given it directly: it counts in
-- what the mind may use, on the board's door, and everywhere a role is
-- read. `roles_of` and `holders` in `hive_data.roles` read the union of
-- the mind's own assignments and the assignments of the groups it is in.
--
-- The general role is never stored against a group — every managed mind
-- holds it already — and the operator role is refused against a group in
-- words: it carries host credentials that are prepared per mind, and a
-- group must not hand those out. Both refusals live in the module, not
-- here; this table takes any role the hive has.
--
-- `group_id` hangs on the group by foreign key with cascade, so a deleted
-- group is lost by its roles as it is by its members. `role_id` hangs on
-- the role by foreign key with cascade, the way `mind_roles.role_id` does
-- in step 16, so a role that is deleted is lost by every group that held
-- it, without an error.
--
-- A mind that gets its first role through a group comes under role
-- management as it would from a direct role: the entry in
-- `board.managed_minds` is written in the same unit of work as the joining
-- or the giving that causes it, and nothing ever removes a mind from that
-- table again.
--
-- Add-only: every statement creates something that is not there yet, and
-- no existing table is altered, so the previous release's writes still
-- pass. Run twice, the second run changes nothing.
--

SELECT pg_catalog.set_config('search_path', '', false);
SET LOCAL lock_timeout = '10s';

CREATE TABLE IF NOT EXISTS board.group_roles (
    group_id bigint NOT NULL,
    role_id bigint NOT NULL,
    given_at double precision NOT NULL,
    CONSTRAINT group_roles_pkey PRIMARY KEY (group_id, role_id),
    CONSTRAINT group_roles_group_fkey FOREIGN KEY (group_id)
        REFERENCES board.mind_groups (id) ON DELETE CASCADE,
    CONSTRAINT group_roles_role_fkey FOREIGN KEY (role_id)
        REFERENCES board.roles (id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS group_roles_role
    ON board.group_roles USING btree (role_id);