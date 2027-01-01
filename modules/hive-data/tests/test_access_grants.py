"""Access apart from roles: the record beside them (feature 2.52, story 1125).

Protected behaviours 2, 3 and 6 of feature 2.52 at the level of the record,
and the record's own done-means: one single decision per mind and access in
its three states, groups that take their members and what they were given
with them when deleted, minds that keep their access through a rename and
lose it to the hive's removal of them, and refusals that are plain
sentences, never raw database errors.

The scratch database is shared by the whole run, so every group here carries
a name of its own; the record is read fresh on every question, and no test
caches an answer for the next.
"""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path

import pytest

import hive_data
from hive_data import access_grants, broker_ops, core, roles
from hive_data.errors import (Conflict, HiveDataError, MissingReference,
                              ValueRefused)


def _tag() -> str:
    return uuid.uuid4().hex[:8]


async def test_a_mind_in_a_group_given_an_access_has_it_and_loses_it_on_leaving(connected):
    group = await access_grants.create_group(f"Code Minds {_tag()}")
    gid = group["row"]["id"]
    mind = f"mind-{_tag()}"
    await access_grants.add_member(gid, mind)
    await access_grants.give_group_access(gid, "read-the-board")

    holding = await access_grants.access_of(mind, "read-the-board")
    assert holding["has"] is True
    assert holding["given"] is False
    assert [g["id"] for g in holding["groups"]] == [gid]

    await access_grants.remove_member(gid, mind)

    left = await access_grants.access_of(mind, "read-the-board")
    assert left["has"] is False
    assert left["groups"] == []


async def test_a_single_access_taken_away_from_one_mind_stays_refused_while_the_group_keeps_it_for_the_others(connected):
    group = await access_grants.create_group(f"Readers {_tag()}")
    gid = group["row"]["id"]
    refused = f"mind-{_tag()}"
    kept = f"mind-{_tag()}"
    await access_grants.add_member(gid, refused)
    await access_grants.add_member(gid, kept)
    await access_grants.give_group_access(gid, "read-the-board")

    await access_grants.take_access_away(refused, "read-the-board")

    answer = await access_grants.access_of(refused, "read-the-board")
    assert answer["taken_away"] is True
    assert answer["has"] is False

    other = await access_grants.access_of(kept, "read-the-board")
    assert other["has"] is True
    assert [g["id"] for g in other["groups"]] == [gid]


async def test_giving_an_access_leaves_a_mind_not_under_role_management_with_its_skills_untouched(connected):
    mind = f"mind-{_tag()}"
    assert await roles.is_managed(mind) is False
    before = await roles.grants_for(mind)
    assert before["managed"] is False

    await access_grants.give_access(mind, "read-the-board")

    assert await roles.is_managed(mind) is False
    assert await roles.roles_of(mind) == []
    after = await roles.grants_for(mind)
    assert after["managed"] is False
    assert after["roles"] == []
    assert after["skills"] == []


async def test_giving_an_access_to_a_managed_mind_leaves_what_it_may_use_unchanged(connected):
    """Protected behaviour 2's "same skills" half, made non-vacuous: the
    mind above holds no roles, so its empty skills say nothing about what
    an access might have changed. Here a mind already under role management
    holds a role with skills and a built-in tool, and giving it read the
    board leaves exactly the grants its roles give — the access adds no
    skill, no tool, and puts the mind nowhere new."""
    made = await roles.create_role("Access Coder", slug="access-coder",
                                   skills=["code"], tools=["files"])
    mind = f"mind-{_tag()}"
    await roles.set_mind_roles(mind, [made["row"]["id"]])
    before = await roles.grants_for(mind)
    assert before["managed"] is True
    assert before["skills"] == ["code"]
    assert before["tools"] == ["files"]

    await access_grants.give_access(mind, "read-the-board")

    after = await roles.grants_for(mind)
    assert after == before
    assert await roles.is_managed(mind) is True


async def test_a_single_decision_clears_back_to_what_the_group_gives(connected):
    group = await access_grants.create_group(f"Clearers {_tag()}")
    gid = group["row"]["id"]
    mind = f"mind-{_tag()}"
    await access_grants.add_member(gid, mind)
    await access_grants.give_group_access(gid, "read-the-board")

    await access_grants.give_access(mind, "read-the-board")
    given = await access_grants.access_of(mind, "read-the-board")
    assert given["has"] is True
    assert given["given"] is True

    await access_grants.take_access_away(mind, "read-the-board")
    taken = await access_grants.access_of(mind, "read-the-board")
    assert taken["has"] is False
    assert taken["taken_away"] is True

    await access_grants.clear_access(mind, "read-the-board")
    cleared = await access_grants.access_of(mind, "read-the-board")
    assert cleared["has"] is True
    assert cleared["taken_away"] is False
    assert [g["id"] for g in cleared["groups"]] == [gid]


async def test_taking_one_source_away_leaves_the_access_held_through_the_other(connected):
    group = await access_grants.create_group(f"Both Sources {_tag()}")
    gid = group["row"]["id"]
    mind = f"mind-{_tag()}"
    await access_grants.give_access(mind, "read-the-board")
    await access_grants.add_member(gid, mind)
    await access_grants.give_group_access(gid, "read-the-board")

    both = await access_grants.access_of(mind, "read-the-board")
    assert both["has"] is True
    assert both["given"] is True
    assert [g["id"] for g in both["groups"]] == [gid]

    await access_grants.remove_member(gid, mind)
    direct = await access_grants.access_of(mind, "read-the-board")
    assert direct["has"] is True
    assert direct["given"] is True
    assert direct["groups"] == []

    await access_grants.clear_access(mind, "read-the-board")
    none = await access_grants.access_of(mind, "read-the-board")
    assert none["has"] is False


async def test_giving_an_access_a_mind_already_has_changes_nothing(connected, inspector, clock):
    mind = f"mind-{_tag()}"
    await access_grants.give_access(mind, "read-the-board", at=clock)
    stored = await inspector.fetchrow(
        'SELECT "decided_at" FROM board.mind_access WHERE "mind_id" = $1',
        mind)
    assert stored["decided_at"] == clock

    await access_grants.give_access(mind, "read-the-board", at=clock + 100)
    again = await inspector.fetchrow(
        'SELECT "decided_at" FROM board.mind_access WHERE "mind_id" = $1',
        mind)
    assert again["decided_at"] == clock

    group = await access_grants.create_group(f"Idempotent {_tag()}")
    gid = group["row"]["id"]
    await access_grants.add_member(gid, mind, at=clock)
    await access_grants.add_member(gid, mind, at=clock + 100)
    joined = await inspector.fetchrow(
        'SELECT "joined_at" FROM board.mind_group_members '
        'WHERE "group_id" = $1 AND "mind_id" = $2', gid, mind)
    assert joined["joined_at"] == clock
    assert await access_grants.members_of(gid) == [mind]


async def test_deleting_a_group_removes_its_members_and_what_it_was_given(connected):
    group = await access_grants.create_group(f"Temporary {_tag()}")
    gid = group["row"]["id"]
    mind = f"mind-{_tag()}"
    await access_grants.add_member(gid, mind)
    await access_grants.give_group_access(gid, "read-the-board")

    await access_grants.delete_group(gid)

    assert await access_grants.get_group(gid) is None
    assert await access_grants.members_of(gid) == []
    assert await access_grants.group_accesses(gid) == []
    answer = await access_grants.access_of(mind, "read-the-board")
    assert answer["has"] is False


async def test_a_group_with_no_members_may_still_hold_an_access(connected):
    group = await access_grants.create_group(f"Empty Holders {_tag()}")
    gid = group["row"]["id"]
    await access_grants.give_group_access(gid, "read-the-board")

    assert await access_grants.group_accesses(gid) == ["read-the-board"]
    assert await access_grants.members_of(gid) == []
    answer = await access_grants.access_of(f"mind-{_tag()}", "read-the-board")
    assert answer["has"] is False


async def test_a_mind_keeps_its_access_through_a_rename(connected, a_mind):
    mind = a_mind
    group = await access_grants.create_group(f"Rename Keepers {_tag()}")
    gid = group["row"]["id"]
    await access_grants.give_access(mind, "read-the-board")
    await access_grants.add_member(gid, mind)
    await access_grants.give_group_access(gid, "read-the-board")

    before = await access_grants.access_of(mind, "read-the-board")
    row = await core.get_mind(mind)
    new_name = f"renamed-{_tag()}"
    await core.rename_mind(mind, row["name"], new_name)

    after = await core.get_mind(mind)
    assert after["name"] == new_name
    kept = await access_grants.access_of(mind, "read-the-board")
    assert kept == before


async def test_removing_a_mind_from_the_hive_removes_its_access_and_its_places_in_groups(connected, a_mind, inspector):
    mind = a_mind
    group = await access_grants.create_group(f"Removed Minds {_tag()}")
    gid = group["row"]["id"]
    await access_grants.give_access(mind, "read-the-board")
    await access_grants.add_member(gid, mind)
    await access_grants.give_group_access(gid, "read-the-board")

    await broker_ops.delete_mind(mind)

    assert await inspector.fetchval(
        'SELECT count(*) FROM board.mind_access WHERE "mind_id" = $1',
        mind) == 0
    assert await inspector.fetchval(
        'SELECT count(*) FROM board.mind_group_members WHERE "mind_id" = $1',
        mind) == 0
    assert await access_grants.group_accesses(gid) == ["read-the-board"]


async def test_a_name_not_on_the_list_of_accesses_is_refused_in_words(connected):
    with pytest.raises(ValueRefused) as refused:
        await access_grants.give_access(f"mind-{_tag()}", "write-the-board")
    assert "not an access on the hive's list" in str(refused.value)
    assert "read-the-board" in str(refused.value)


async def test_a_group_needs_a_name(connected):
    with pytest.raises(ValueRefused):
        await access_grants.create_group("   ")


async def test_a_group_name_that_is_taken_is_refused(connected):
    name = f"Shared Name {_tag()}"
    await access_grants.create_group(name)

    with pytest.raises(Conflict) as refused:
        await access_grants.create_group(name.upper())
    assert "that name is taken" in str(refused.value)

    with pytest.raises(Conflict):
        await access_grants.create_group(f"  {name}  ")

    other = await access_grants.create_group(f"Other Name {_tag()}")
    with pytest.raises(Conflict) as renamed:
        await access_grants.rename_group(other["row"]["id"], name)
    assert "that name is taken" in str(renamed.value)


async def test_a_group_that_no_longer_exists_is_refused_in_words(connected):
    with pytest.raises(MissingReference) as refused:
        await access_grants.add_member(999999, f"mind-{_tag()}")
    assert "that group no longer exists" in str(refused.value)

    group = await access_grants.create_group(f"Gone Soon {_tag()}")
    gid = group["row"]["id"]
    await access_grants.delete_group(gid)

    with pytest.raises(MissingReference) as added:
        await access_grants.add_member(gid, f"mind-{_tag()}")
    assert "that group no longer exists" in str(added.value)

    with pytest.raises(MissingReference):
        await access_grants.give_group_access(gid, "read-the-board")


async def test_two_groups_renamed_to_one_name_end_in_one_plain_refusal(connected):
    name = f"Same Name {_tag()}"
    first = await access_grants.create_group(f"Race One {_tag()}")
    second = await access_grants.create_group(f"Race Two {_tag()}")

    results = await asyncio.gather(
        access_grants.rename_group(first["row"]["id"], name),
        access_grants.rename_group(second["row"]["id"], name),
        return_exceptions=True)

    refused = [r for r in results if isinstance(r, BaseException)]
    assert len(refused) == 1
    assert isinstance(refused[0], Conflict)
    assert "that name is taken" in str(refused[0])
    groups = await access_grants.list_groups()
    assert sum(1 for g in groups if g["name"] == name) == 1


async def test_a_group_deleted_while_a_member_is_added_ends_plainly(connected):
    group = await access_grants.create_group(f"Race Delete {_tag()}")
    gid = group["row"]["id"]
    mind = f"mind-{_tag()}"

    results = await asyncio.gather(
        access_grants.add_member(gid, mind),
        access_grants.delete_group(gid),
        return_exceptions=True)

    errors = [r for r in results if isinstance(r, BaseException)]
    for error in errors:
        assert isinstance(error, MissingReference)
        assert "that group no longer exists" in str(error)
    assert await access_grants.get_group(gid) is None


async def test_a_failed_read_of_the_record_is_raised_not_answered_as_no_access(connected, inspector):
    step = (Path(hive_data.__file__).parent / "schema" / "steps"
            / "0029_access_grants.sql").read_text()
    await inspector.execute("DROP TABLE board.mind_access")
    try:
        with pytest.raises(HiveDataError):
            await access_grants.access_of(f"mind-{_tag()}", "read-the-board")
    finally:
        # The step is add-only and every statement is IF NOT EXISTS, so
        # running it whole restores the dropped table and changes nothing
        # else.
        await inspector.execute(step)

async def test_access_of_reads_the_decision_and_the_groups_in_one_statement(connected, monkeypatch):
    """The answer cannot mix a taken-away decision with the state before
    it: the single decision and the group holdings are read in one
    statement, so a decision written while the question is being asked
    cannot split the answer. What went out is the assertion — one read,
    not two — and the answer is still the true one."""
    from hive_data import access_grants

    group = await access_grants.create_group(f"One Read {_tag()}")
    gid = group["row"]["id"]
    mind = f"mind-{_tag()}"
    await access_grants.add_member(gid, mind)
    await access_grants.give_group_access(gid, "read-the-board")

    statements = []
    real_fetch = access_grants._fetch
    real_one = access_grants._fetch_one

    async def recording_fetch(unit, sql, *args):
        statements.append(sql)
        return await real_fetch(unit, sql, *args)

    async def recording_one(unit, sql, *args):
        statements.append(sql)
        return await real_one(unit, sql, *args)

    monkeypatch.setattr(access_grants, "_fetch", recording_fetch)
    monkeypatch.setattr(access_grants, "_fetch_one", recording_one)
    answer = await access_grants.access_of(mind, "read-the-board")

    assert len(statements) == 1, statements
    assert answer["has"] is True
    assert answer["taken_away"] is False
    assert [g["id"] for g in answer["groups"]] == [gid]


# ---- the right to change shared rules (feature 1166) ----------------------


async def test_the_right_to_change_shared_rules_is_one_minds_and_never_a_groups(connected, inspector):
    """Requirement 10: the right is given to one mind at a time. A group is
    refused it in words, and a mind does not come to hold it by belonging to
    a group, even where a row says the group has it."""
    right = access_grants.CHANGE_SHARED_RULES
    group = await access_grants.create_group(f"Rule Writers {_tag()}")
    gid = group["row"]["id"]
    member = f"mind-{_tag()}"
    alone = f"mind-{_tag()}"
    await access_grants.add_member(gid, member)

    with pytest.raises(ValueRefused) as refused:
        await access_grants.give_group_access(gid, right)
    assert "never to a group" in str(refused.value)
    assert await access_grants.group_accesses(gid) == []

    # A row written past the module, as an older release or a hand might.
    await inspector.execute(
        "INSERT INTO board.group_access (group_id, access, given_at) "
        "VALUES ($1, $2, 1.0)", gid, right)
    through_the_group = await access_grants.access_of(member, right)
    assert through_the_group["has"] is False
    assert through_the_group["groups"] == []

    await access_grants.give_access(alone, right)
    assert (await access_grants.access_of(alone, right))["has"] is True
    await access_grants.take_access_away(alone, right)
    assert (await access_grants.access_of(alone, right))["has"] is False
