"""What an agent may use: the union of the roles it holds (feature 10.18).

Protected behaviours 1 and 2 of Role Management, at the one place both the
console and the gateway read them from: an agent holding several roles may
use exactly the union of what they grant and nothing else, and changing a
role changes what every agent holding it may use on the very next read.

The scratch database is shared by the whole run, so every role here carries a
name of its own; the general role is the one row every test shares, and each
test sets it to what that test needs.
"""

from __future__ import annotations

import asyncio
import uuid

from hive_data import roles


def _tag() -> str:
    return uuid.uuid4().hex[:8]


async def _general(**grants) -> int:
    row = await roles.role_by_slug(roles.GENERAL)
    if row is None:
        made = await roles.create_role("General")
        row = {"id": made["row"]["id"]}
    await roles.update_role(row["id"], **{"skills": [], "hooks": [],
                                          "tools": [], **grants})
    return row["id"]


async def _role(label: str, **grants) -> int:
    made = await roles.create_role(f"{label} {_tag()}", **grants)
    return made["row"]["id"]


async def test_an_agent_holding_two_roles_may_use_their_union_and_nothing_else(connected):
    await _general(skills=["memory"], hooks=["time_inject"])
    writer = await _role("Writer", skills=["remember", "pdf-formatter"],
                         tools=["files"])
    builder = await _role("Builder", skills=["code", "remember"],
                          hooks=["training_capture"], tools=["shell", "web"])
    await _role("Unheld", skills=["send-sms"], tools=["sub-minds"])
    mind = f"mind-{_tag()}"

    await roles.set_mind_roles(mind, [writer, builder])
    grants = await roles.grants_for(mind)

    assert grants["managed"] is True
    assert grants["skills"] == ["code", "memory", "pdf-formatter", "remember"]
    assert grants["hooks"] == ["time_inject", "training_capture"]
    assert grants["tools"] == ["shell", "files", "web"]


async def test_taking_one_role_away_keeps_what_the_other_still_grants(connected):
    await _general()
    writer = await _role("Writer", skills=["remember", "pdf-formatter"], tools=["files"])
    builder = await _role("Builder", skills=["code", "remember"], tools=["shell"])
    mind = f"mind-{_tag()}"
    await roles.set_mind_roles(mind, [writer, builder])

    await roles.set_mind_roles(mind, [builder])
    grants = await roles.grants_for(mind)

    assert grants["skills"] == ["code", "remember"]
    assert grants["tools"] == ["shell"]


async def test_changing_a_role_changes_every_agent_holding_it_on_the_next_read(connected):
    await _general()
    shared = await _role("Shared", skills=["remember"], tools=["files"])
    first, second = f"mind-{_tag()}", f"mind-{_tag()}"
    await roles.set_mind_roles(first, [shared])
    await roles.set_mind_roles(second, [shared])

    await roles.update_role(shared, skills=["remember", "code"], tools=["files", "web"])

    for mind in (first, second):
        grants = await roles.grants_for(mind)
        assert grants["skills"] == ["code", "remember"]
        assert grants["tools"] == ["files", "web"]

    await roles.update_role(shared, skills=["remember"], tools=[])
    for mind in (first, second):
        grants = await roles.grants_for(mind)
        assert grants["skills"] == ["remember"]
        assert grants["tools"] == []


async def test_a_change_to_the_general_role_reaches_every_managed_agent(connected):
    general = await _general(skills=["memory"])
    first, second = f"mind-{_tag()}", f"mind-{_tag()}"
    await roles.set_mind_roles(first, [])
    await roles.set_mind_roles(second, [await _role("Other", skills=["code"])])

    await roles.update_role(general, skills=["memory", "rotate-session"])

    assert (await roles.grants_for(first))["skills"] == ["memory", "rotate-session"]
    assert (await roles.grants_for(second))["skills"] == ["code", "memory", "rotate-session"]


async def test_deleting_the_only_role_an_agent_held_leaves_it_holding_general_alone(connected):
    await _general(skills=["memory"])
    only = await _role("Only", skills=["code"], tools=["shell", "files", "web"])
    mind = f"mind-{_tag()}"
    await roles.set_mind_roles(mind, [only])

    await roles.delete_role(only)
    grants = await roles.grants_for(mind)

    assert grants["managed"] is True
    assert grants["roles"] == [roles.GENERAL]
    assert grants["skills"] == ["memory"]
    assert grants["tools"] == []


async def test_the_general_role_cannot_be_deleted(connected):
    general = await _general()

    result = await roles.delete_role(general)

    assert result["rows"] == 0
    assert await roles.get_role(general) is not None


async def test_an_agent_never_given_roles_is_not_under_role_management(connected):
    await _general(skills=["memory"])

    grants = await roles.grants_for(f"mind-{_tag()}")

    assert grants["managed"] is False
    assert grants["roles"] == []


async def test_two_roles_cannot_share_a_name(connected):
    import hive_data
    import pytest

    name = f"Planner {_tag()}"
    await roles.create_role(name)
    with pytest.raises(hive_data.Conflict):
        await roles.create_role(name.upper())


async def test_renaming_a_role_keeps_its_slug(connected):
    made = await roles.create_role(f"Chief of Staff {_tag()}")
    role_id = made["row"]["id"]
    before = (await roles.get_role(role_id))["slug"]

    await roles.update_role(role_id, name="Atlas's job")

    after = await roles.get_role(role_id)
    assert after["name"] == "Atlas's job"
    assert after["slug"] == before


async def test_a_role_cannot_be_renamed_to_another_roles_name(connected):
    import hive_data
    import pytest

    taken = f"Developer {_tag()}"
    await roles.create_role(taken)
    other = (await roles.create_role(f"Other {_tag()}"))["row"]["id"]

    with pytest.raises(hive_data.Conflict):
        await roles.update_role(other, name=f"  {taken.lower()} ")


# ── a role given to a group of minds (feature 2.52, story 1131) ─────────

async def test_a_mind_in_a_group_given_a_role_holds_it_and_stops_holding_it_on_leaving(connected):
    """Protected behaviour 7: a mind in a group that was given a role holds
    that role, and stops holding it on leaving the group."""
    from hive_data import access_grants

    await _general()
    writer = await _role("Group Writer", skills=["remember"], tools=["files"])
    group = await access_grants.create_group(f"Group holders {_tag()}")
    gid = group["row"]["id"]
    mind = f"mind-{_tag()}"

    await access_grants.add_member(gid, mind)
    await access_grants.give_group_role(gid, writer)

    held = await roles.roles_of(mind)
    assert any(slug.startswith("group-writer-") for slug in
               {r["slug"] for r in held}), held
    assert (await roles.grants_for(mind))["skills"] == ["remember"]

    await access_grants.remove_member(gid, mind)

    left = await roles.roles_of(mind)
    assert not any(slug.startswith("group-writer-") for slug in
                   {r["slug"] for r in left}), left
    assert (await roles.grants_for(mind))["skills"] == []


async def test_a_mind_holding_a_role_directly_and_through_a_group_keeps_it_when_one_of_the_two_goes(connected):
    """A role held both directly and through a group is held by whichever
    remains: losing the group leaves the direct holding, and losing the
    direct holding leaves the group's."""
    from hive_data import access_grants

    await _general()
    planner = await _role("Both Ways", skills=["code"], tools=["shell"])
    group = await access_grants.create_group(f"Both Ways Group {_tag()}")
    gid = group["row"]["id"]
    mind = f"mind-{_tag()}"
    await roles.set_mind_roles(mind, [planner])
    await access_grants.add_member(gid, mind)
    await access_grants.give_group_role(gid, planner)

    await access_grants.remove_member(gid, mind)
    direct = await roles.roles_of(mind)
    row = next(r for r in direct if r["slug"].startswith("both-ways-"))
    assert row["held"] == {"direct": True, "groups": []}

    await roles.set_mind_roles(mind, [])
    through = await roles.roles_of(mind)
    assert not any(slug.startswith("both-ways-") for slug in
                   {r["slug"] for r in through}), through


async def test_the_reading_of_a_minds_roles_says_which_were_given_directly_and_which_come_through_which_group(connected):
    """The read of a mind's roles tells the two apart: a direct holding says
    so, a group's names its group, and a role held both ways names both."""
    from hive_data import access_grants

    await _general()
    first = await _role("Said Directly", skills=["memory"])
    second = await _role("Said By Group", skills=["code"])
    both = await _role("Said Both Ways", skills=["remember"])
    group = await access_grants.create_group(f"Sources {_tag()}")
    gid = group["row"]["id"]
    other = await access_grants.create_group(f"Second Group {_tag()}")
    oid = other["row"]["id"]
    mind = f"mind-{_tag()}"
    await roles.set_mind_roles(mind, [first, both])
    await access_grants.add_member(gid, mind)
    await access_grants.add_member(oid, mind)
    await access_grants.give_group_role(gid, both)
    await access_grants.give_group_role(oid, second)

    by_slug = {r["slug"]: r for r in await roles.roles_of(mind)}
    said_directly = next(r for r in by_slug.values()
                         if r["slug"].startswith("said-directly-"))
    said_by_group = next(r for r in by_slug.values()
                         if r["slug"].startswith("said-by-group-"))
    said_both = next(r for r in by_slug.values()
                     if r["slug"].startswith("said-both-ways-"))
    assert said_directly["held"] == {"direct": True, "groups": []}
    by_group = said_by_group["held"]
    assert by_group["direct"] is False
    assert [g["id"] for g in by_group["groups"]] == [oid]
    assert by_group["groups"][0]["name"].startswith("Second Group ")
    assert said_both["held"]["direct"] is True
    assert [g["id"] for g in said_both["held"]["groups"]] == [gid]
    assert said_both["held"]["groups"][0]["name"].startswith("Sources ")


async def test_a_mind_that_gets_its_first_role_through_a_group_comes_under_role_management_and_stays(connected):
    """A mind that gets its first role through a group comes under role
    management as it would from a direct role, and stays under it
    afterwards, as the approved rule for roles has it (feature 772). A
    group with no roles gives no role and puts nobody under management."""
    from hive_data import access_grants

    await _general()
    planner = await _role("Management Entry", skills=["code"])
    group = await access_grants.create_group(f"Managed By Joining {_tag()}")
    gid = group["row"]["id"]
    mind = f"mind-{_tag()}"
    assert await roles.is_managed(mind) is False

    # Joining a group that holds no roles changes nothing about management.
    await access_grants.add_member(gid, mind)
    assert await roles.is_managed(mind) is False

    # The group being given a role its members already in puts them under
    # management, in the same unit of work as the giving.
    await access_grants.give_group_role(gid, planner)
    assert await roles.is_managed(mind) is True
    assert any(slug.startswith("management-entry-") for slug in
               {r["slug"] for r in await roles.roles_of(mind)})

    # Leaving the group ends the holding; the management stays.
    await access_grants.remove_member(gid, mind)
    assert await roles.is_managed(mind) is True
    assert not any(slug.startswith("management-entry-") for slug in
                   {r["slug"] for r in await roles.roles_of(mind)})

    # A mind joining a group that already holds a role comes under
    # management by the joining, in the same unit of work.
    newcomer = f"mind-{_tag()}"
    assert await roles.is_managed(newcomer) is False
    await access_grants.add_member(gid, newcomer)
    assert await roles.is_managed(newcomer) is True
    assert any(slug.startswith("management-entry-") for slug in
               {r["slug"] for r in await roles.roles_of(newcomer)})


async def test_a_deleted_role_is_lost_by_every_group_that_held_it_without_an_error(connected):
    """A role that is deleted is lost by every group that held it, without
    an error: the holding goes by cascade, the way a mind's direct holding
    of a deleted role does."""
    from hive_data import access_grants

    await _general()
    doomed = await _role("Doomed Role", skills=["memory"])
    group = await access_grants.create_group(f"Doomed Group {_tag()}")
    gid = group["row"]["id"]
    mind = f"mind-{_tag()}"
    await access_grants.add_member(gid, mind)
    await access_grants.give_group_role(gid, doomed)
    assert any(slug.startswith("doomed-role-") for slug in
               {r["slug"] for r in await roles.roles_of(mind)})

    await roles.delete_role(doomed)

    assert await roles.get_role(doomed) is None
    assert not any(slug.startswith("doomed-role-") for slug in
                   {r["slug"] for r in await roles.roles_of(mind)})
    assert await roles.holders(doomed) == []
    assert await access_grants.group_roles(gid) == []


async def test_a_deleted_group_loses_its_roles_with_it(connected):
    """Leaving the group, the group losing the role, or the group being
    deleted ends the holding on the mind's next attempt."""
    from hive_data import access_grants

    await _general()
    writer = await _role("Deleted Group Writer", skills=["remember"])
    group = await access_grants.create_group(f"Deleted {_tag()}")
    gid = group["row"]["id"]
    mind = f"mind-{_tag()}"
    await access_grants.add_member(gid, mind)
    await access_grants.give_group_role(gid, writer)

    await access_grants.delete_group(gid)

    assert not any(slug.startswith("deleted-group-writer-") for slug in
                   {r["slug"] for r in await roles.roles_of(mind)})
    assert (await roles.grants_for(mind))["skills"] == []


async def test_the_general_role_is_never_stored_against_a_group(connected):
    from hive_data import access_grants
    import hive_data
    import pytest

    general = await roles.role_by_slug(roles.GENERAL)
    assert general is not None
    group = await access_grants.create_group(f"No General {_tag()}")

    with pytest.raises(hive_data.ValueRefused) as refused:
        await access_grants.give_group_role(group["row"]["id"], general["id"])
    assert "general" in str(refused.value).lower()
    assert await access_grants.group_roles(group["row"]["id"]) == []


async def test_the_operator_role_is_not_given_to_a_group_and_is_refused_in_words(connected):
    """The operator role carries host credentials that are prepared per
    mind, and a group must not hand those out; it is refused in words."""
    from hive_data import access_grants
    import hive_data
    import pytest

    operator = await roles.create_role("Operator", slug=roles.OPERATOR)
    group = await access_grants.create_group(f"No Operator {_tag()}")

    with pytest.raises(hive_data.ValueRefused) as refused:
        await access_grants.give_group_role(group["row"]["id"], operator["row"]["id"])
    assert "operator" in str(refused.value).lower()
    assert await access_grants.group_roles(group["row"]["id"]) == []


async def test_holders_counts_the_minds_in_the_groups_that_hold_the_role(connected):
    """`holders` is the one read that answers who holds a role: direct
    holders and the members of the groups holding it, each mind once."""
    from hive_data import access_grants

    await _general()
    shared = await _role("Shared Role", skills=["memory"])
    group = await access_grants.create_group(f"Holders {_tag()}")
    gid = group["row"]["id"]
    in_group = f"mind-{_tag()}"
    direct = f"mind-{_tag()}"
    both = f"mind-{_tag()}"
    await access_grants.add_member(gid, in_group)
    await access_grants.add_member(gid, both)
    await access_grants.give_group_role(gid, shared)
    await roles.set_mind_roles(direct, [shared])
    await roles.set_mind_roles(both, [shared])

    assert await roles.holders(shared) == sorted([in_group, direct, both])


async def test_joining_a_group_and_giving_it_a_role_cannot_slip_past_each_other(connected):
    """Both changes are held one at a time per group, and the entry under
    role management is written in the same unit of work as the change that
    causes it: whichever of the two lands first, the mind ends up under
    role management and holding the role, and no raw error is said."""
    from hive_data import access_grants

    await _general()
    for attempt in range(3):
        planner = await _role(f"Race {attempt}", skills=["code"])
        group = await access_grants.create_group(f"Race Group {attempt} {_tag()}")
        gid = group["row"]["id"]
        mind = f"mind-{_tag()}"
        results = await asyncio.gather(
            access_grants.add_member(gid, mind),
            access_grants.give_group_role(gid, planner),
            return_exceptions=True)
        for result in results:
            assert not isinstance(result, BaseException), result
        assert await roles.is_managed(mind) is True
        slugs = {r["slug"] for r in await roles.roles_of(mind)}
        assert any(slug.startswith(f"race-{attempt}-") for slug in slugs), slugs


async def test_the_group_role_operations_report_the_minds_they_touched(connected):
    """The console reconciles the skills folders of exactly the minds a
    group-role change touched, read under the group's hold in the same unit
    of work as the change, so a second administrator cannot change the
    membership between a read of the members and the write (feature 2.52,
    the reconcile race). The operations answer with the members: giving and
    taking a role name the minds in the group, and a deletion names the
    minds it took and whether the group held a role."""
    from hive_data import access_grants

    await _general()
    writer = await _role("Reported Writer", skills=["remember"])
    group = await access_grants.create_group(f"Reported {_tag()}")
    gid = group["row"]["id"]
    first = f"mind-{_tag()}"
    second = f"mind-{_tag()}"
    await access_grants.add_member(gid, first)
    await access_grants.add_member(gid, second)

    given = await access_grants.give_group_role(gid, writer)
    assert given == sorted([first, second])

    taken = await access_grants.take_group_role(gid, writer)
    assert taken == sorted([first, second])

    # A group that still holds a role reports it, so the console knows the
    # deletion takes roles from the minds it names.
    await access_grants.give_group_role(gid, writer)
    removed = await access_grants.delete_group(gid)
    assert removed["members"] == sorted([first, second])
    assert removed["held_roles"] is True
