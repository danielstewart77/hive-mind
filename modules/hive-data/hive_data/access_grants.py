"""Access to one named thing, a record apart from roles (feature 2.52).

An **access** is one named thing a mind may reach. The list is short and
fixed and lives here: `read-the-board`, and `change-shared-rules` (feature
1166), which only an administrator decides and which no group can be given.
The next is added to this list, and the record below is built for it.

Access sits beside roles and never inside them. Giving a mind an access
writes nothing to `board.roles`, `board.managed_minds` or `board.mind_roles`
and reads none of them: a mind that was not under role management stays not
under it, with exactly its skills it had, and a mind holding a role keeps
holding it whatever the access record says. The board's door is where the
two are weighed; this module answers the record's one question and nothing
else.

**The one question.** Does this mind have this access, and how? A mind has
an access when it was given it singly, or when a group it belongs to was
given it. A single decision can also mark an access as *taken away* from one
mind, and that beats every group and every role for that one mind until
somebody clears the decision, which puts the mind back to whatever its
groups and roles give. One mind and one access have at most one single
decision, in one of three states — given, taken away, or no row at all —
and the primary key is the at-most-one rule.

**Nothing is cached.** Every answer is read from the database as it stands
at the moment of the read, so an access taken away, a mind taken out of a
group or a group given an access is the answer on the very next question.
Nothing is restarted and nothing is refreshed.

**Filed under the mind's id.** A mind keeps its access and its groups
through a rename, because the record names the id, not the name, and an
access can be given or taken while a rename is under way. Removing a mind
from the hive removes its single decisions and its places in every group in
the same unit of work as the removal (`broker_ops.delete_mind`), so a mind
set up again later starts with none.

**Groups of minds and their roles.** The same groups carry what they were
given in roles (feature 2.52, story 1131): `give_group_role` puts a role
against the group, every mind in it holds it while it is in it, and a mind
that gets its first role through a group — by joining a group that holds a
role, or by the group being given one — comes under role management as it
would from a direct role, the entry written in the same unit of work as the
change that causes it. The single-access operations above still write
nothing to the role tables and read nothing from them; it is the group's
roles, a record beside access, that do.

Groups of minds are not the `core.groups` of people: a person is not a mind.

Every operation takes an optional `unit` and behaves as the `core` ones do.
A failure to read the record is raised to the caller, never turned into
"no access": the caller must be able to tell the two apart, and the board's
door refuses a mind whose lookup failed rather than letting it in.
"""

from __future__ import annotations

import time
from typing import Any

from . import _sql
from .core import _execute, _execute_returning, _fetch, _fetch_one
from .errors import Conflict, MissingReference, ValueRefused
from .schema import COLUMNS, qualified, select_list
from .unit import Unit

Row = dict[str, Any]

GROUPS = "board.mind_groups"
MEMBERS = "board.mind_group_members"
GROUP_ACCESS = "board.group_access"
MIND_ACCESS = "board.mind_access"

#: The first access on the hive's list: reading the board. The board's door
#: (the console's `console_access`) names it; a mind given it, directly or
#: through a group, reads its owner's board whatever its roles are.
READ_THE_BOARD = "read-the-board"

#: The accesses on the hive's list. The first and only name is reading the
#: board; a name not on this list is refused here, in words, and never
#: reaches the database. Adding a name is this line and nothing else.
#: Changing the hive-wide rules every mind reads into its prompt (feature
#: 1166): adding one, changing its wording, deleting one. The memory store
#: asks this record on every attempt.
CHANGE_SHARED_RULES = "change-shared-rules"

ACCESSES = (READ_THE_BOARD, CHANGE_SHARED_RULES)

#: Accesses only an administrator decides. Everywhere else a mind's owner and
#: the operator mind decide an access too; for these they are refused, because
#: the access reaches past the one mind it is given to. The record cannot see
#: who is asking, so the console's door enforces this and reads the set here.
ADMINISTRATOR_ONLY = frozenset({CHANGE_SHARED_RULES})

#: Accesses that are one mind's single decision and nothing else: a group
#: cannot be given one, and belonging to a group never confers one. A group
#: grant reaches every mind that joins later, which is not a decision anybody
#: made about that mind.
SINGLE_ONLY = frozenset({CHANGE_SHARED_RULES})

#: What a group may be given.
GROUP_ACCESSES = tuple(a for a in ACCESSES if a not in SINGLE_ONLY)

#: The two states a single decision can be in. "None" is not a state a row
#: holds: no row is the third state, and clearing a decision is the delete.
GIVEN = "given"
TAKEN_AWAY = "taken-away"

_GROUP_SETTABLE = frozenset({"name"})


def _access(value: str) -> str:
    """An access name from the hive's list, or a refusal naming the list."""
    text = str(value or "").strip()
    if text not in ACCESSES:
        raise ValueRefused(
            f"not an access on the hive's list: {value!r}. "
            f"The accesses are {', '.join(ACCESSES)}.")
    return text


def _mind_id(value: str) -> str:
    mind = str(value or "").strip()
    if not mind:
        raise ValueRefused("a mind id is required")
    return mind


def _group_name(value: str) -> str:
    text = " ".join(str(value or "").split())
    if not text:
        raise ValueRefused("a group needs a name")
    return text


def _group_columns(alias: str) -> str:
    return ", ".join(f'{alias}."{c}"' for c in COLUMNS[GROUPS])


async def _group_exists(unit: Unit, group_id: int) -> bool:
    row = await unit.fetch_one(
        f'SELECT "id" FROM {qualified(GROUPS)} WHERE "id" = $1', group_id)
    return row is not None


def _group_gone() -> MissingReference:
    return MissingReference("that group no longer exists")


# ------------------------------------------------------------------- groups

async def list_groups(*, unit: Unit | None = None) -> list[Row]:
    """Every group of minds, by name."""
    return await _fetch(
        unit, f"SELECT {select_list(GROUPS)} FROM {qualified(GROUPS)} "
        'ORDER BY lower("name"), "id"')


async def get_group(group_id: int, *, unit: Unit | None = None) -> Row | None:
    return await _fetch_one(
        unit, f"SELECT {select_list(GROUPS)} FROM {qualified(GROUPS)} "
        'WHERE "id" = $1', int(group_id))


async def create_group(name: str, *, at: float | None = None,
                       unit: Unit | None = None) -> Row:
    """Make a group of minds. A name another group has is a `Conflict`.

    The name is unique ignoring case and surrounding space, as a role's is.
    The refusal says `that name is taken` whether the collision is found
    before the write or by the index against a concurrent creation.
    """
    now = time.time() if at is None else at
    clean = _group_name(name)
    sql, args = _sql.insert(GROUPS, {"name": clean, "created_at": now},
                            returning=("id", "name", "created_at"))
    try:
        return await _execute_returning(unit, sql, *args)
    except Conflict:
        raise Conflict("that name is taken") from None


async def rename_group(group_id: int, name: str, *,
                       unit: Unit | None = None) -> Row:
    """Rename a group. A name another group has is a `Conflict`.

    The group is addressed by its id, so a rename under way is a rename of
    the name and nothing else: its members and what it was given stay.
    """
    gid = int(group_id)
    clean = _group_name(name)

    async def _write(u: Unit) -> Row:
        await u.hold(f"board:group:{gid}")
        if not await _group_exists(u, gid):
            raise _group_gone()
        sql, args = _sql.update(GROUPS, {"name": clean}, {"id": gid},
                                settable=_GROUP_SETTABLE,
                                returning=("id", "name", "created_at"))
        try:
            return await u.execute_returning(sql, *args)
        except Conflict:
            raise Conflict("that name is taken") from None

    if unit is not None:
        return await _write(unit)
    from .unit import transaction
    async with transaction() as u:
        return await _write(u)


async def delete_group(group_id: int, *, unit: Unit | None = None) -> Row:
    """Delete a group: its members and what it was given go with it.

    Both hang on the group by foreign key with cascade, so a deleted group
    is lost by every mind that was in it and holds nothing of its own.

    It answers with the members it took and whether the group held any
    role, read under the group's hold in the same unit of work as the
    deletion, so the console brings exactly those minds' skills folders
    into line and cannot reconcile against a member list a second
    administrator changed in between.
    """
    from . import roles

    gid = int(group_id)

    async def _write(u: Unit) -> Row:
        await u.hold(f"board:group:{gid}")
        if not await _group_exists(u, gid):
            raise _group_gone()
        members = await u.fetch(
            f'SELECT "mind_id" FROM {qualified(MEMBERS)} '
            'WHERE "group_id" = $1 ORDER BY "mind_id"', gid)
        holding = await u.fetch(
            f'SELECT "role_id" FROM {qualified(roles.GROUP_ROLES)} '
            'WHERE "group_id" = $1', gid)
        written = await u.execute(
            f"DELETE FROM {qualified(GROUPS)} WHERE \"id\" = $1", gid)
        written["members"] = [m["mind_id"] for m in members]
        written["held_roles"] = bool(holding)
        return written

    if unit is not None:
        return await _write(unit)
    from .unit import transaction
    async with transaction() as u:
        return await _write(u)


# --------------------------------------------------------------- membership

async def add_member(group_id: int, mind_id: str, *,
                     at: float | None = None,
                     unit: Unit | None = None) -> None:
    """Put a mind in a group. Adding one already in succeeds, unchanged.

    A group that no longer exists is refused in words, never as a raw
    database error: the group's hold is taken first, so a delete racing the
    add either completes before it — and the add finds the group gone and is
    refused — or waits for it and the member goes with the group by cascade.

    A group that holds a role puts the mind under role management, exactly
    as a direct role would, and the entry is written in the same unit of
    work as the joining (feature 2.52): the mind holds the group's roles
    from the moment it joins.
    """
    gid = int(group_id)
    mind = _mind_id(mind_id)
    now = time.time() if at is None else at

    async def _write(u: Unit) -> None:
        await u.hold(f"board:group:{gid}")
        if not await _group_exists(u, gid):
            raise _group_gone()
        await u.execute(
            f'INSERT INTO {qualified(MEMBERS)} '
            f'("group_id", "mind_id", "joined_at") VALUES ($1, $2, $3) '
            "ON CONFLICT DO NOTHING", gid, mind, now)
        from . import roles
        holding = await u.fetch(
            f'SELECT "role_id" FROM {qualified(roles.GROUP_ROLES)} '
            'WHERE "group_id" = $1', gid)
        if holding:
            await roles.ensure_managed(mind, at=now, unit=u)

    if unit is not None:
        await _write(unit)
        return
    from .unit import transaction
    async with transaction() as u:
        await _write(u)


async def remove_member(group_id: int, mind_id: str, *,
                        unit: Unit | None = None) -> None:
    """Take a mind out of a group. A mind not in it is already out.

    On the mind's next read of the record, whatever the group was given no
    longer reaches it; nothing is restarted.
    """
    gid = int(group_id)
    mind = _mind_id(mind_id)

    async def _write(u: Unit) -> None:
        await u.hold(f"board:group:{gid}")
        if not await _group_exists(u, gid):
            raise _group_gone()
        await u.execute(
            f"DELETE FROM {qualified(MEMBERS)} "
            'WHERE "group_id" = $1 AND "mind_id" = $2', gid, mind)

    if unit is not None:
        await _write(unit)
        return
    from .unit import transaction
    async with transaction() as u:
        await _write(u)


async def members_of(group_id: int, *, unit: Unit | None = None) -> list[str]:
    """Every mind in a group, by id."""
    rows = await _fetch(
        unit, f'SELECT "mind_id" FROM {qualified(MEMBERS)} '
        'WHERE "group_id" = $1 ORDER BY "mind_id"', int(group_id))
    return [r["mind_id"] for r in rows]


async def groups_of_mind(mind_id: str, *, unit: Unit | None = None) -> list[Row]:
    """Every group a mind belongs to, the group rows themselves."""
    mind = _mind_id(mind_id)
    rows = await _fetch(
        unit, f"SELECT {_group_columns('g')} "
        f"FROM {qualified(GROUPS)} AS g "
        f"JOIN {qualified(MEMBERS)} AS m ON m.\"group_id\" = g.\"id\" "
        'WHERE m."mind_id" = $1 ORDER BY lower(g."name"), g."id"', mind)
    return rows


# ----------------------------------------------------------- group access

async def give_group_access(group_id: int, access: str, *,
                            at: float | None = None,
                            unit: Unit | None = None) -> None:
    """Give a group an access. Giving one it already has changes nothing.

    Every mind in the group holds it from this moment; the group keeps it
    after its members leave, and a group with no members may hold one.
    """
    gid = int(group_id)
    acc = _access(access)
    if acc in SINGLE_ONLY:
        raise ValueRefused(
            f"{acc} is given to one mind at a time, on that mind's page, "
            "and never to a group.")
    now = time.time() if at is None else at

    async def _write(u: Unit) -> None:
        await u.hold(f"board:group:{gid}")
        if not await _group_exists(u, gid):
            raise _group_gone()
        await u.execute(
            f'INSERT INTO {qualified(GROUP_ACCESS)} '
            f'("group_id", "access", "given_at") VALUES ($1, $2, $3) '
            "ON CONFLICT DO NOTHING", gid, acc, now)

    if unit is not None:
        await _write(unit)
        return
    from .unit import transaction
    async with transaction() as u:
        await _write(u)


async def take_group_access(group_id: int, access: str, *,
                           unit: Unit | None = None) -> None:
    """Take an access away from a group. Every member loses it on their
    next read of the record; nothing is restarted."""
    gid = int(group_id)
    acc = _access(access)

    async def _write(u: Unit) -> None:
        await u.hold(f"board:group:{gid}")
        if not await _group_exists(u, gid):
            raise _group_gone()
        await u.execute(
            f"DELETE FROM {qualified(GROUP_ACCESS)} "
            'WHERE "group_id" = $1 AND "access" = $2', gid, acc)

    if unit is not None:
        await _write(unit)
        return
    from .unit import transaction
    async with transaction() as u:
        await _write(u)


async def group_accesses(group_id: int, *, unit: Unit | None = None) -> list[str]:
    """Every access a group was given, by name."""
    rows = await _fetch(
        unit, f'SELECT "access" FROM {qualified(GROUP_ACCESS)} '
        'WHERE "group_id" = $1 ORDER BY "access"', int(group_id))
    return [r["access"] for r in rows]


# ----------------------------------------------------------- group roles

async def give_group_role(group_id: int, role_id: int, *,
                          at: float | None = None,
                          unit: Unit | None = None) -> list[str]:
    """Give a group of minds a role. Giving one it already has changes
    nothing.

    Every mind in the group holds the role from this moment, exactly as if
    each had been given it directly: it counts in what the mind may use, on
    the board's door, and everywhere a role is read. A mind that gets its
    first role through the group comes under role management as it would
    from a direct role, and the entry is written in the same unit of work
    as the giving (feature 2.52).

    The general role is never stored against a group — every managed mind
    holds it already — and the operator role is refused in words: it
    carries host credentials that are prepared per mind, and a group must
    not hand those out.

    It answers with the minds in the group, read under the group's hold in
    the same unit of work as the giving, so the console brings exactly
    those minds' skills folders into line and cannot reconcile against a
    member list a second administrator changed in between.
    """
    from . import roles

    gid = int(group_id)
    rid = int(role_id)
    now = time.time() if at is None else at

    async def _write(u: Unit) -> list[str]:
        await u.hold(f"board:group:{gid}")
        if not await _group_exists(u, gid):
            raise _group_gone()
        role = await u.fetch_one(
            f'SELECT "slug" FROM {qualified(roles.ROLES)} WHERE "id" = $1',
            rid)
        if role is None:
            raise MissingReference("that role does not exist")
        if role["slug"] == roles.GENERAL:
            raise ValueRefused(
                "the general role is held by every managed mind already, "
                "and is never given to a group")
        if role["slug"] == roles.OPERATOR:
            raise ValueRefused(
                "the operator role is not given to a group: it carries host "
                "credentials that are prepared per mind, and a group would "
                "hand those out")
        await u.execute(
            f'INSERT INTO {qualified(roles.GROUP_ROLES)} '
            f'("group_id", "role_id", "given_at") VALUES ($1, $2, $3) '
            "ON CONFLICT DO NOTHING", gid, rid, now)
        members = await u.fetch(
            f'SELECT "mind_id" FROM {qualified(MEMBERS)} '
            'WHERE "group_id" = $1 ORDER BY "mind_id"', gid)
        for member in members:
            await roles.ensure_managed(member["mind_id"], at=now, unit=u)
        return [m["mind_id"] for m in members]

    if unit is not None:
        return await _write(unit)
    from .unit import transaction
    async with transaction() as u:
        return await _write(u)


async def take_group_role(group_id: int, role_id: int, *,
                          unit: Unit | None = None) -> list[str]:
    """Take a role away from a group. Every mind in it loses the role on
    its next read, unless it holds it directly or through another group;
    nothing is restarted. The mind is never taken out of role management:
    a mind under role management stays under it.

    It answers with the minds in the group, read under the group's hold in
    the same unit of work as the taking, so the console brings exactly
    those minds' skills folders into line and cannot reconcile against a
    member list a second administrator changed in between.
    """
    from . import roles

    gid = int(group_id)
    rid = int(role_id)

    async def _write(u: Unit) -> list[str]:
        await u.hold(f"board:group:{gid}")
        if not await _group_exists(u, gid):
            raise _group_gone()
        members = await u.fetch(
            f'SELECT "mind_id" FROM {qualified(MEMBERS)} '
            'WHERE "group_id" = $1 ORDER BY "mind_id"', gid)
        await u.execute(
            f"DELETE FROM {qualified(roles.GROUP_ROLES)} "
            'WHERE "group_id" = $1 AND "role_id" = $2', gid, rid)
        return [m["mind_id"] for m in members]

    if unit is not None:
        return await _write(unit)
    from .unit import transaction
    async with transaction() as u:
        return await _write(u)


async def group_roles(group_id: int, *, unit: Unit | None = None) -> list[Row]:
    """Every role a group was given, the role rows themselves."""
    from . import roles

    rows = await _fetch(
        unit,
        f"SELECT {roles._role_columns('r')} "
        f"FROM {qualified(roles.ROLES)} AS r "
        f"JOIN {qualified(roles.GROUP_ROLES)} AS gr ON gr.\"role_id\" = r.\"id\" "
        'WHERE gr."group_id" = $1 ORDER BY lower(r."name"), r."id"',
        int(group_id))
    return rows


# ------------------------------------------------------- single decisions

async def give_access(mind_id: str, access: str, *,
                      at: float | None = None,
                      unit: Unit | None = None) -> None:
    """Give one mind one access, on its own.

    Writes nothing to the role tables: the mind is not put under role
    management and its skills are exactly what they were. Giving an access
    the mind already holds as a single decision succeeds, unchanged. An
    access taken away from the mind is given again — the decision is the
    mind's to make, and it can be made again.
    """
    mind = _mind_id(mind_id)
    acc = _access(access)
    now = time.time() if at is None else at
    sql = (
        f'INSERT INTO {qualified(MIND_ACCESS)} '
        f'("mind_id", "access", "state", "decided_at") '
        f"VALUES ($1, $2, '{GIVEN}', $3) "
        f'ON CONFLICT ("mind_id", "access") DO UPDATE '
        f'SET "state" = \'{GIVEN}\', "decided_at" = $3 '
        f'WHERE {qualified(MIND_ACCESS)}."state" <> \'{GIVEN}\'')
    await _execute(unit, sql, mind, acc, now)


async def take_access_away(mind_id: str, access: str, *,
                           at: float | None = None,
                           unit: Unit | None = None) -> None:
    """Mark one access as taken away from one mind, on its own.

    The decision beats every group and every role for that mind: it is
    refused the access on its very next attempt, nothing being restarted.
    Taking away an access already taken away succeeds, unchanged.
    """
    mind = _mind_id(mind_id)
    acc = _access(access)
    now = time.time() if at is None else at
    sql = (
        f'INSERT INTO {qualified(MIND_ACCESS)} '
        f'("mind_id", "access", "state", "decided_at") '
        f"VALUES ($1, $2, '{TAKEN_AWAY}', $3) "
        f'ON CONFLICT ("mind_id", "access") DO UPDATE '
        f'SET "state" = \'{TAKEN_AWAY}\', "decided_at" = $3 '
        f'WHERE {qualified(MIND_ACCESS)}."state" <> \'{TAKEN_AWAY}\'')
    await _execute(unit, sql, mind, acc, now)


async def clear_access(mind_id: str, access: str, *,
                       unit: Unit | None = None) -> None:
    """Clear the single decision, putting the mind back to what its groups
    and roles give. A mind with no decision has nothing to clear."""
    mind = _mind_id(mind_id)
    acc = _access(access)
    await _execute(
        unit,
        f"DELETE FROM {qualified(MIND_ACCESS)} "
        'WHERE "mind_id" = $1 AND "access" = $2', mind, acc)


# ---------------------------------------------------------- the one question

async def access_of(mind_id: str, access: str, *,
                    unit: Unit | None = None) -> Row:
    """Does this mind have this access, and how?

    `{"mind_id", "access", "taken_away", "given", "groups", "has"}`.
    `taken_away` is the single decision beating everything; `given` is the
    single decision; `groups` are the groups whose giving the mind holds,
    the group rows themselves; `has` is the answer — given singly or
    through a group, unless taken away from this one mind. Read fresh on
    every call; nothing is cached.

    The single decision and the group holdings are read in ONE statement,
    so the answer cannot mix a decision written mid-read with the state
    before it: a taken-away decision landed while this question was being
    asked is either in the answer or not in it, and the next question
    reads whatever stands then.
    """
    mind = _mind_id(mind_id)
    acc = _access(access)
    rows = await _fetch(
        unit,
        f"SELECT 'decision' AS \"kind\", ma.\"state\" AS \"state\", "
        f"NULL::bigint AS \"group_id\", NULL::text AS \"group_name\", "
        f"NULL::double precision AS \"created_at\" "
        f"FROM {qualified(MIND_ACCESS)} AS ma "
        'WHERE ma."mind_id" = $1 AND ma."access" = $2 '
        "UNION ALL "
        f"SELECT 'group', NULL::text, g.\"id\", g.\"name\", g.\"created_at\" "
        f"FROM {qualified(GROUPS)} AS g "
        f"JOIN {qualified(MEMBERS)} AS m ON m.\"group_id\" = g.\"id\" "
        f"JOIN {qualified(GROUP_ACCESS)} AS ga ON ga.\"group_id\" = g.\"id\" "
        'WHERE m."mind_id" = $1 AND ga."access" = $2 '
        "ORDER BY 1",
        mind, acc)
    state = None
    groups: list[Row] = []
    for row in rows:
        if row["kind"] == "decision":
            state = row["state"]
        else:
            groups.append({"id": row["group_id"], "name": row["group_name"],
                           "created_at": row["created_at"]})
    groups.sort(key=lambda g: (str(g["name"]).lower(), g["id"]))
    if state == TAKEN_AWAY:
        return {"mind_id": mind, "access": acc, "taken_away": True,
                "given": False, "groups": [], "has": False}
    given = state == GIVEN
    if acc in SINGLE_ONLY:
        # Never through a group, even were a row to exist for one.
        groups = []
    return {"mind_id": mind, "access": acc, "taken_away": False,
            "given": given, "groups": groups,
            "has": given or bool(groups)}


# ------------------------------------------------------- the mind's removal

async def clear_mind(mind_id: str, *, unit: Unit | None = None) -> None:
    """Every row this record keeps about one mind, gone in one unit.

    Called by the operation that removes a mind from the hive, in the same
    unit of work as the removal: its single decisions and its places in
    every group, so a mind set up again later starts with none. The group's
    own access is not touched — the group keeps what it was given for the
    minds still in it.
    """
    mind = _mind_id(mind_id)

    async def _write(u: Unit) -> None:
        await u.execute(
            f"DELETE FROM {qualified(MIND_ACCESS)} WHERE \"mind_id\" = $1",
            mind)
        await u.execute(
            f"DELETE FROM {qualified(MEMBERS)} WHERE \"mind_id\" = $1",
            mind)

    if unit is not None:
        await _write(unit)
        return
    from .unit import transaction
    async with transaction() as u:
        await _write(u)