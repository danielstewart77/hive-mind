# Access: one named thing at a time, apart from roles

Feature 2.52. The record lives in `hive_data.access_grants` (module
`modules/hive-data/hive_data/access_grants.py`), in four tables added by
schema step `0029_access_grants.sql`: `board.mind_groups`,
`board.mind_group_members`, `board.group_access` and `board.mind_access`.

## What an access is

An access is one named thing a mind may reach, given to one mind or to a
named group of minds. The list of names is short, fixed, and kept in the
module (`ACCESSES`); the first and only name is `read-the-board`. The next
is added to that list and to nothing else — the record was built for it.

Access is a **second record beside roles**, and the separation is the
whole point. Roles and groups are a convenience for reaching the exact set
of permissions wanted; they are never a limiter. Giving a mind an access
writes nothing to `board.roles`, `board.managed_minds` or
`board.mind_roles`, and the record reads none of them. A mind that was not
under role management stays not under it, with exactly the skills it had;
a mind holding a role keeps holding it whatever the access record says.

## Why it is apart from roles

A role is a bundle: skills, hooks, built-in tools, given together, and the
first role a mind is given puts it under role management for good, which
narrows its skills to the union of its roles' grants. That shape cannot
give one mind one thing without deciding everything else about it. Access
decides one thing: it adds a single named reach on top of whatever roles
and groups already give, and it can be taken away from one mind even where
a role or a group gives it.

## The one question the record answers

Does this mind have this access, and how? A mind has an access when it was
given it singly, or when a group it belongs to was given it. One mind and
one access have at most one **single decision**, in one of three states:
given, taken away, or no row at all. A taken-away decision beats every
group and every role for that one mind, until somebody clears the decision,
which removes the row and puts the mind back to whatever its groups and
roles give. `access_of` answers the question with the sources: the single
decision, and the group rows whose giving the mind holds.

Nothing is cached and nothing is restarted: an access taken away, a mind
taken out of a group, or a group given an access is the answer on the very
next read, because every answer is a read of the rows as they stand.

## The tables

- `board.mind_groups (id, name, created_at)` — groups of minds. Not the
  `core.groups` of people: a person is not a mind. The name is unique
  ignoring case and surrounding space, as a role's name is; there is no
  slug, because nothing files an artifact under a group the way a role's
  repo copy is filed under its slug. A group is addressed by its id.
- `board.mind_group_members (group_id, mind_id, joined_at)` — who is in a
  group. `mind_id` is deliberately not a key into `core.minds`, following
  step 16's shape: a mind holds access before it has ever started, and a
  mind renamed keeps its rows, because the record is filed under the id.
- `board.group_access (group_id, access, given_at)` — what a group was
  given. A group with no members may still hold an access.
- `board.mind_access (mind_id, access, state, decided_at)` — the single
  decision, `state` one of `given` or `taken-away`. The primary key
  `(mind_id, access)` is the at-most-one-decision rule; clearing a decision
  is deleting the row.

Members and group access hang on the group by foreign key with cascade, so
deleting a group takes its members and what it was given with it. The mind
columns have no foreign key, so the operation that removes a mind clears
its rows itself: `broker_ops.delete_mind` calls `access_grants.clear_mind`
in the same unit of work as the removal, and a mind set up again later
starts with none. Its role rows are left as they are.

## What the door does with it

This record decides nothing on its own. The board's door (feature 2.52,
story 1126) weighs it against the roles: a taken-away decision refuses the
mind the whole board; otherwise a board role opens the door as it always
did; otherwise the access opens the board's reads to a mind that has it.
Roles, groups and access are the structure; each mind's decisions are made
for that mind and never by them.