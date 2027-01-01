"""Access given and taken through the console (feature 2.52, story 1127).

Protected behaviours 2 and 3 of feature 2.52 at the wire: giving an access
to a mind that is not under role management leaves it not under it, with
the same skills, and a mind in a group that was given an access has it and
loses it on its very next attempt after leaving. Plus the routes' own
done-means: the owner decides their own mind's access, an administrator
decides any and makes the groups, the operator mind does all of it with its
own key, and a mind's own key decides no access unless it holds the operator
role.

The hive's own database is the boundary stood in for, exactly as the other
route suites have it: a claimed scratch database, the schemas applied, and
every write and read the real ones.
"""

import os
import sys

import pytest
from hive_site import testing
from starlette.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import accounts
import auth
import main as main_mod
from mind_key_support import a_mind_with_a_key, give_role


def _client(monkeypatch, *, admin=True, username="daniel"):
    monkeypatch.setenv("HIVE_SECRET_KEY", "test-secret")
    user = accounts.make_user(username, "secret-pass", is_admin=admin,
                              replace=True)
    client = TestClient(main_mod.app)
    client.cookies.set(auth.SESSION_COOKIE_NAME, accounts.session_token(user))
    return client


def _group(client, name):
    made = client.post("/api/access/groups", json={"name": name})
    assert made.status_code == 200, made.text
    return made.json()["group"]["id"]


def test_the_owner_gives_takes_and_clears_their_own_minds_access(monkeypatch, caplog):
    """Requirements 10 and 15: the owner decides their own mind's access —
    given, taken away, cleared — and the read names each state."""
    a_mind_with_a_key("nobody-presents-this", name="reader", owner="sloan")
    sloan = _client(monkeypatch, admin=False, username="sloan")

    granted = sloan.put("/api/minds/id-reader/access/read-the-board",
                        json={"decision": "given"})
    assert granted.status_code == 200, granted.text

    shown = sloan.get("/api/minds/id-reader/access").json()
    entry = shown["accesses"][0]
    assert entry["access"] == "read-the-board"
    assert entry["decision"] == "given"
    assert entry["has"] is True

    taken = sloan.put("/api/minds/id-reader/access/read-the-board",
                      json={"decision": "taken-away"})
    assert taken.status_code == 200, taken.text
    entry = sloan.get("/api/minds/id-reader/access").json()["accesses"][0]
    assert entry["decision"] == "taken-away"
    assert entry["has"] is False

    cleared = sloan.delete("/api/minds/id-reader/access/read-the-board")
    assert cleared.status_code == 200, cleared.text
    entry = sloan.get("/api/minds/id-reader/access").json()["accesses"][0]
    assert entry["decision"] is None
    assert entry["has"] is False

    # Each change is logged with who made it.
    assert "mind.access.given" in caplog.text
    assert "mind.access.taken_away" in caplog.text
    assert "mind.access.cleared" in caplog.text


def test_an_administrator_decides_any_minds_access_and_the_owner_undoes_it(monkeypatch):
    """Requirement 10: an administrator decides any mind's access, and an
    owner may undo an administrator's decision on their own mind."""
    a_mind_with_a_key("nobody-presents-this", name="reader", owner="sloan")
    daniel = _client(monkeypatch, admin=True)
    sloan = _client(monkeypatch, admin=False, username="sloan")

    made = daniel.put("/api/minds/id-reader/access/read-the-board",
                      json={"decision": "given"})
    assert made.status_code == 200, made.text
    assert sloan.get("/api/minds/id-reader/access").json()["accesses"][0]["has"] is True

    undone = sloan.put("/api/minds/id-reader/access/read-the-board",
                       json={"decision": "taken-away"})
    assert undone.status_code == 200, undone.text
    assert sloan.get("/api/minds/id-reader/access").json()["accesses"][0]["has"] is False


def test_a_person_who_owns_neither_is_refused(monkeypatch):
    """A person who does not own the mind and is not an administrator is
    refused — with the same answer a mind that is not there gets, so the
    refusal is no oracle for whether the id exists."""
    a_mind_with_a_key("nobody-presents-this", name="reader", owner="sloan")
    aiden = _client(monkeypatch, admin=False, username="aiden")

    refused = aiden.put("/api/minds/id-reader/access/read-the-board",
                        json={"decision": "given"})
    assert refused.status_code == 404
    assert refused.json()["detail"] == "No such mind."

    read = aiden.get("/api/minds/id-reader/access")
    assert read.status_code == 404
    assert read.json()["detail"] == "No such mind."

    # A mind that is not there is answered the same way: the two answers
    # are indistinguishable, so neither confirms the mind's existence.
    missing = aiden.get("/api/minds/id-no-such-mind/access")
    assert missing.status_code == 404
    assert missing.json() == read.json()


def test_a_minds_own_key_decides_no_access_unless_it_holds_the_operator_role(monkeypatch):
    """Requirement 10: a mind's own key cannot give itself or any mind an
    access unless it holds the operator role. The operator's reach is every
    mind on the hive — and the operator role alone: a mind holding a board
    role, and not operator, is refused as a mind holding no role at all is."""
    a_mind_with_a_key("a-plain-minds-key", name="plain", owner="daniel")
    a_mind_with_a_key("an-operators-key", name="operator-mind", owner="daniel")
    give_role("operator-mind", "operator")
    a_mind_with_a_key("a-board-role-key", name="board-role-mind", owner="daniel")
    give_role("board-role-mind", "board-planner")
    client = TestClient(main_mod.app)

    plain = client.put("/api/minds/id-plain/access/read-the-board",
                       json={"decision": "given"},
                       headers={"Authorization": "Bearer a-plain-minds-key"})
    assert plain.status_code == 401, plain.text

    board_role = client.put("/api/minds/id-plain/access/read-the-board",
                            json={"decision": "given"},
                            headers={"Authorization": "Bearer a-board-role-key"})
    assert board_role.status_code == 401, board_role.text

    operator = client.put("/api/minds/id-plain/access/read-the-board",
                          json={"decision": "given"},
                          headers={"Authorization": "Bearer an-operators-key"})
    assert operator.status_code == 200, operator.text
    shown = client.get("/api/minds/id-plain/access",
                       headers={"Authorization": "Bearer an-operators-key"})
    assert shown.json()["accesses"][0]["has"] is True


def test_the_group_routes_are_administrators_and_the_operators(monkeypatch):
    """The groups page is administrators only, reading included: a person
    must not see a mind they do not own, and the groups listing is where
    every member of every group lives."""
    sloan = _client(monkeypatch, admin=False, username="sloan")
    daniel = _client(monkeypatch, admin=True)

    refused = sloan.get("/api/access/groups")
    assert refused.status_code == 403

    listing = daniel.get("/api/access/groups")
    assert listing.status_code == 200, listing.text


def test_a_group_is_made_renamed_deleted_and_a_taken_name_is_refused(monkeypatch):
    """An administrator makes, renames and deletes groups of minds. A name
    another group has is refused in words, as is a group that no longer
    exists."""
    daniel = _client(monkeypatch, admin=True)
    gid = _group(daniel, "Code minds")

    again = daniel.post("/api/access/groups", json={"name": "CODE MINDS "})
    assert again.status_code == 409
    assert again.json()["detail"] == "that name is taken"

    renamed = daniel.put(f"/api/access/groups/{gid}",
                         json={"name": "Code minds renamed"})
    assert renamed.status_code == 200, renamed.text

    gone = daniel.delete(f"/api/access/groups/{gid}")
    assert gone.status_code == 200, gone.text
    twice = daniel.delete(f"/api/access/groups/{gid}")
    assert twice.status_code == 404
    assert "no longer exists" in twice.json()["detail"]


def test_a_group_given_an_access_reaches_its_members_and_leaves_with_them(monkeypatch):
    """Protected behaviour 3 at the wire: a mind in a group that was given
    an access has it, and loses it on its very next attempt after leaving —
    the leaving here is through the route, as the owner does it."""
    a_mind_with_a_key("nobody-presents-this", name="reader", owner="sloan")
    daniel = _client(monkeypatch, admin=True)
    sloan = _client(monkeypatch, admin=False, username="sloan")

    gid = _group(daniel, "Readers")
    given = daniel.post(f"/api/access/groups/{gid}/access",
                        json={"access": "read-the-board"})
    assert given.status_code == 200, given.text
    joined = daniel.post(f"/api/access/groups/{gid}/members",
                         json={"mind_id": "id-reader"})
    assert joined.status_code == 200, joined.text

    entry = sloan.get("/api/minds/id-reader/access").json()["accesses"][0]
    assert entry["has"] is True
    assert [g["id"] for g in entry["groups"]] == [gid]

    left = sloan.delete(f"/api/access/groups/{gid}/members/id-reader")
    assert left.status_code == 200, left.text

    after = sloan.get("/api/minds/id-reader/access").json()["accesses"][0]
    assert after["has"] is False
    assert after["groups"] == []


def test_a_person_who_does_not_own_the_mind_cannot_take_it_out_of_a_group(monkeypatch):
    """A mind's owner can always take their own mind out of a group; a
    person who does not own it is refused with the same answer a mind that
    is not there gets, so the refusal is no oracle for the mind's
    existence."""
    a_mind_with_a_key("nobody-presents-this", name="reader", owner="sloan")
    daniel = _client(monkeypatch, admin=True)
    aiden = _client(monkeypatch, admin=False, username="aiden")
    gid = _group(daniel, "Readers")
    daniel.post(f"/api/access/groups/{gid}/members",
                json={"mind_id": "id-reader"})

    refused = aiden.delete(f"/api/access/groups/{gid}/members/id-reader")
    assert refused.status_code == 404
    assert refused.json()["detail"] == "No such mind."


def test_giving_an_access_leaves_the_mind_not_under_role_management(monkeypatch):
    """Protected behaviour 2 at the wire: giving an access to a mind that is
    not under role management leaves it not under role management, with the
    same skills."""
    from hive_data import roles

    a_mind_with_a_key("nobody-presents-this", name="reader", owner="sloan")
    sloan = _client(monkeypatch, admin=False, username="sloan")
    assert testing.run(roles.is_managed("id-reader")) is False

    given = sloan.put("/api/minds/id-reader/access/read-the-board",
                      json={"decision": "given"})
    assert given.status_code == 200, given.text

    assert testing.run(roles.is_managed("id-reader")) is False
    grants = testing.run(roles.grants_for("id-reader"))
    assert grants["managed"] is False
    assert grants["skills"] == []


def test_a_role_given_to_a_group_is_listed_beside_the_minds_direct_ones(monkeypatch):
    """The one exception story 1127 owns: the mind's roles read lists the
    roles that come through a group separately, each with its group, and the
    save neither stores nor removes them."""
    from hive_data import access_grants, roles

    a_mind_with_a_key("nobody-presents-this", name="planner", owner="daniel")
    give_role("planner", "board-planner")
    push = testing.run(roles.create_role("Board Push", slug="board-push",
                                         skills=["board"],
                                         tools=["shell"]))
    push_id = push["row"]["id"]

    daniel = _client(monkeypatch, admin=True)
    gid = _group(daniel, "Planners")
    joined = daniel.post(f"/api/access/groups/{gid}/members",
                         json={"mind_id": "id-planner"})
    assert joined.status_code == 200, joined.text
    given = daniel.post(f"/api/access/groups/{gid}/roles",
                        json={"role_id": push_id})
    assert given.status_code == 200, given.text

    async def registry():
        return [{"name": "planner", "id": "id-planner", "owner": "daniel"}]

    monkeypatch.setattr(main_mod, "_broker_minds_safe", registry)
    planner_role = testing.run(roles.role_by_slug("board-planner"))

    shown = daniel.get("/api/minds/planner/roles").json()
    direct = {r["slug"] for r in shown["roles"]}
    assert "board-planner" in direct
    assert "board-push" not in direct, (
        "a role that comes through a group must not be listed as given "
        "directly: the section's save would copy it onto the mind for good")
    through = {r["slug"]: r for r in shown["group_roles"]}
    assert "board-push" in through
    assert [g["id"] for g in through["board-push"]["groups"]] == [gid]

    # The save sends the direct roles and neither stores nor removes the
    # group's.
    saved = daniel.put("/api/minds/planner/roles",
                       json={"role_ids": [planner_role["id"]]})
    assert saved.status_code == 200, saved.text
    still = daniel.get("/api/minds/planner/roles").json()
    assert "board-push" in {r["slug"] for r in still["group_roles"]}


def test_the_undo_of_a_failed_creation_clears_the_minds_access_rows():
    """A mind whose creation fails leaves no group membership behind and
    loses its single decisions as part of the undo (feature 2.52)."""
    import mind_creation
    from hive_data import access_grants

    async def make():
        group = await access_grants.create_group("Doomed group")
        gid = group["row"]["id"]
        await access_grants.add_member(gid, "id-doomed")
        await access_grants.give_access("id-doomed", "read-the-board")
        return gid

    gid = testing.run(make())
    creation = mind_creation.Creation("doomed", "id-doomed", "daniel",
                                      done=["roles"])
    # As the real flow does: the record is opened before anything is written
    # for the Mind, and struck as each step is taken back.
    creation.begin()

    async def never_called(name, mind_id):
        raise AssertionError("the gateway step was not recorded, so it is not undone")

    leftovers = testing.run(
        mind_creation.unmake(creation, never_called))

    assert leftovers == []
    assert testing.run(access_grants.members_of(gid)) == []
    answer = testing.run(
        access_grants.access_of("id-doomed", "read-the-board"))
    assert answer["has"] is False
    assert answer["groups"] == []


def test_a_group_with_roles_brought_into_line_when_a_member_joins(monkeypatch):
    """Whenever a mind gains a role through a group — it joins a group that
    holds a role — the console brings its skills folder into line as a
    direct role change does, and reports what came of it."""
    a_mind_with_a_key("nobody-presents-this", name="joiner", owner="daniel")
    from hive_data import roles

    push = testing.run(roles.create_role("Join Group Role", slug="join-group-role"))
    daniel = _client(monkeypatch, admin=True)
    gid = _group(daniel, "Joiners")
    given = daniel.post(f"/api/access/groups/{gid}/roles",
                        json={"role_id": push["row"]["id"]})
    assert given.status_code == 200, given.text

    joined = daniel.post(f"/api/access/groups/{gid}/members",
                         json={"mind_id": "id-joiner"})
    assert joined.status_code == 200, joined.text
    answer = joined.json()
    assert answer["ok"] is True
    # The mind is under role management now, as a direct role would make it.
    from hive_data import roles as roles_mod
    assert testing.run(roles_mod.is_managed("id-joiner")) is True

def test_the_minds_page_carries_the_access_section(monkeypatch):
    """The mind's own page has an Access section beside its Roles section,
    and it says plainly that access is separate from roles."""
    from unittest.mock import AsyncMock

    import route_access

    a_mind_with_a_key("nobody-presents-this", name="reader", owner="sloan")
    # The registry the owner rule reads: the mind belongs to sloan.
    monkeypatch.setattr(route_access, "registered_minds", AsyncMock(
        return_value=[{"name": "reader", "id": "id-reader",
                       "mind_id": "id-reader", "owner": "sloan"}]))
    sloan = _client(monkeypatch, admin=False, username="sloan")
    page = sloan.get("/minds/id-reader")
    assert page.status_code == 200, page.text
    assert 'id="mind-access"' in page.text
    assert "Access is separate from roles" in page.text
    assert "does not put it under role management" in page.text


def test_the_groups_page_is_administrators_only(monkeypatch):
    """The groups page is administrators only, reading included: a person
    who is not an administrator sees neither the page nor its members."""
    daniel = _client(monkeypatch, admin=True)
    sloan = _client(monkeypatch, admin=False, username="sloan")

    page = daniel.get("/access")
    assert page.status_code == 200, page.text
    assert "Groups of minds" in page.text

    refused = sloan.get("/access")
    assert refused.status_code == 403


def test_the_nav_links_the_groups_page_for_admins_alone(monkeypatch):
    """A person who is not an administrator sees no groups page: the link
    is not in their navigation either."""
    daniel = _client(monkeypatch, admin=True)
    sloan = _client(monkeypatch, admin=False, username="sloan")

    assert 'href="/access"' in daniel.get("/overview").text
    assert 'href="/access"' not in sloan.get("/overview").text


def test_a_mind_that_changes_owner_keeps_its_access_and_reads_its_new_owner_s_board(monkeypatch):
    """Requirement 11: a mind that changes owner keeps its access and
    anything taken away from it — the record is filed under the mind's id —
    and then reads its new owner's board."""
    from hive_data import core

    a_mind_with_a_key("a-reader-key", name="reader", owner="sloan")
    sloan = _client(monkeypatch, admin=False, username="sloan")
    given = sloan.put("/api/minds/id-reader/access/read-the-board",
                      json={"decision": "given"})
    assert given.status_code == 200, given.text

    # The owner moves, as the gateway records it on the mind's row.
    row = testing.run(core.get_mind("id-reader"))
    testing.run(core.upsert_mind(
        mind_id="id-reader", name=row["name"],
        gateway_url=row["gateway_url"], model=row["model"],
        harness=row["harness"], registered_at=row["registered_at"],
        last_seen=row["last_seen"], owner="daniel"))

    daniel = _client(monkeypatch, admin=True)
    kept = daniel.get("/api/minds/id-reader/access").json()
    assert kept["owner"] == "daniel"
    assert kept["accesses"][0]["has"] is True

    # And the mind's own key now reads its new owner's board.
    item_id = daniel.post("/api/kanban/epics",
                          json={"title": "On daniel's board"}).json()["id"]
    mind = TestClient(main_mod.app)
    listing = mind.get("/api/kanban/data",
                       headers={"Authorization": "Bearer a-reader-key"})
    assert listing.status_code == 200, listing.text
    assert [row["id"] for row in listing.json()["epics"]] == [item_id]


def test_a_mind_reading_through_a_role_is_told_it_has_the_access_and_through_which_role(monkeypatch):
    """Requirement 16 names a role first among the sources of an access,
    and requirement 8 says the role opens the board: a mind under role
    management holding board-planner, with no single decision and in no
    group, reads the board through that role, and its access read says so —
    it has read the board and through the role — never that it holds no
    role that opens one. The access read and the board's door agree."""
    a_mind_with_a_key("a-planner-key", name="planner-mind", owner="sloan")
    give_role("planner-mind", "board-planner")
    sloan = _client(monkeypatch, admin=False, username="sloan")

    # The door lets the mind read the board through the role.
    mind = TestClient(main_mod.app)
    board = mind.get("/api/kanban/data",
                     headers={"Authorization": "Bearer a-planner-key"})
    assert board.status_code == 200, board.text

    # And the access read names the role as the source, not "no role".
    shown = sloan.get("/api/minds/id-planner-mind/access").json()
    entry = next(a for a in shown["accesses"]
                 if a["access"] == "read-the-board")
    assert entry["has"] is True
    assert [r["slug"] for r in entry["roles"]] == ["board-planner"]
    assert entry["given"] is False
    assert entry["taken_away"] is False
    assert entry["groups"] == []


def test_giving_and_taking_an_access_through_the_route_leaves_the_minds_container_alone(monkeypatch):
    """Protected behaviour 2's other half: the access routes give and take
    the single decision and nothing else. They do not call the role attach
    that re-makes a mind's container — every answer is the decision and
    nothing more, where a roles save answers with the attachments it
    changed (feature 2.52, story 1128).

    The witness is the attach itself, stood in for by a spy that records
    the calls it receives: the three access decisions leave the record
    empty, and a roles save at the end — which calls the very function the
    spy stands in for — proves the spy is wired to what the routes call,
    so the empty record is a fact about the routes and not about a dead
    witness. A route that grew a call to the attach fails on the record;
    the exact answers above fail a route that answered with attachments."""
    a_mind_with_a_key("nobody-presents-this", name="reader", owner="sloan")
    sloan = _client(monkeypatch, admin=False, username="sloan")
    url = "/api/minds/id-reader/access/read-the-board"

    calls = []

    async def _spy(name, mind_id, user):
        calls.append(name)
        return {"attachments": {"changed": False, "recreated": False,
                                "detail": "the spy saw it"}}

    monkeypatch.setattr(main_mod, "_attach_for_roles", _spy)

    given = sloan.put(url, json={"decision": "given"})
    assert given.status_code == 200, given.text
    assert given.json() == {"ok": True, "access": "read-the-board",
                            "decision": "given"}

    taken = sloan.put(url, json={"decision": "taken-away"})
    assert taken.status_code == 200, taken.text
    assert taken.json() == {"ok": True, "access": "read-the-board",
                            "decision": "taken-away"}

    cleared = sloan.delete(url)
    assert cleared.status_code == 200, cleared.text
    assert cleared.json() == {"ok": True, "access": "read-the-board",
                              "decision": None}
    assert calls == [], (
        "an access decision called the role attach that re-makes the "
        "container: " + repr(calls))

    # The proof the spy is wired: a roles save calls the attach the spy
    # stands in for, and is seen. Without this the empty record above
    # would be satisfied by a spy nothing could reach. The roles route is
    # the owner class, so the middleware resolves the mind through the
    # registry and the route reads it too; both are stood in for as the
    # other tests stand comms.
    from unittest.mock import AsyncMock

    import route_access

    async def registry():
        return [{"name": "reader", "id": "id-reader",
                 "mind_id": "id-reader", "owner": "sloan"}]

    monkeypatch.setattr(route_access, "registered_minds", AsyncMock(
        return_value=[{"name": "reader", "id": "id-reader",
                       "mind_id": "id-reader", "owner": "sloan"}]))
    monkeypatch.setattr(main_mod, "_broker_minds_safe", registry)
    saved = sloan.put("/api/minds/reader/roles", json={"role_ids": []})
    assert saved.status_code == 200, saved.text
    assert calls == ["reader"], (
        "the spy is not wired to the attach the roles save calls, so the "
        "empty record above proves nothing: " + repr(calls))


# ---- the right to change shared rules (feature 1166) ----------------------


def test_only_an_administrator_gives_takes_away_and_clears_the_right_to_change_shared_rules(monkeypatch):
    """Requirements 1 and 9: an administrator grants and withdraws the right
    on the mind's page, and no mind holds it until then. The mind's owner
    who is not an administrator, and the operator mind, are refused: the
    right decides what every mind on the hive is told."""
    right = "change-shared-rules"
    a_mind_with_a_key("nobody-presents-this", name="writer", owner="sloan")
    a_mind_with_a_key("an-operators-key", name="operator-mind", owner="daniel")
    give_role("operator-mind", "operator")
    daniel = _client(monkeypatch, admin=True)
    sloan = _client(monkeypatch, admin=False, username="sloan")
    operator = {"Authorization": "Bearer an-operators-key"}
    bare = TestClient(main_mod.app)

    def entry(client, **kw):
        shown = client.get("/api/minds/id-writer/access", **kw).json()
        return next(a for a in shown["accesses"] if a["access"] == right)

    assert entry(daniel)["has"] is False
    assert entry(daniel)["may_decide"] is True
    assert entry(sloan)["may_decide"] is False
    assert entry(bare, headers=operator)["may_decide"] is False

    by_owner = sloan.put(f"/api/minds/id-writer/access/{right}",
                         json={"decision": "given"})
    by_operator = bare.put(f"/api/minds/id-writer/access/{right}",
                           json={"decision": "given"}, headers=operator)
    by_operator_to_itself = bare.put(
        f"/api/minds/id-operator-mind/access/{right}",
        json={"decision": "given"}, headers=operator)
    for refused in (by_owner, by_operator, by_operator_to_itself):
        assert refused.status_code == 403, refused.text
        assert "Only an administrator" in refused.json()["detail"]
    assert entry(daniel)["has"] is False

    granted = daniel.put(f"/api/minds/id-writer/access/{right}",
                         json={"decision": "given"})
    assert granted.status_code == 200, granted.text
    assert entry(daniel)["has"] is True

    # The owner cannot undo it either way, though they undo any other access.
    assert sloan.put(f"/api/minds/id-writer/access/{right}",
                     json={"decision": "taken-away"}).status_code == 403
    assert sloan.delete(f"/api/minds/id-writer/access/{right}").status_code == 403
    assert entry(daniel)["has"] is True

    withdrawn = daniel.delete(f"/api/minds/id-writer/access/{right}")
    assert withdrawn.status_code == 200, withdrawn.text
    assert entry(daniel)["has"] is False


def test_a_group_cannot_be_given_the_right_to_change_shared_rules(monkeypatch):
    """Requirement 10: the right is never a group's. The groups page does
    not offer it, and asking for it is refused with the reason."""
    right = "change-shared-rules"
    a_mind_with_a_key("nobody-presents-this", name="member", owner="daniel")
    daniel = _client(monkeypatch, admin=True)
    gid = _group(daniel, "Rule Writers")
    joined = daniel.post(f"/api/access/groups/{gid}/members",
                         json={"mind_id": "id-member"})
    assert joined.status_code == 200, joined.text

    offered = daniel.get("/api/access/groups").json()["accesses"]
    refused = daniel.post(f"/api/access/groups/{gid}/access",
                          json={"access": right})

    assert right not in offered
    assert "read-the-board" in offered
    assert refused.status_code == 400, refused.text
    assert "never to a group" in refused.json()["detail"]
    shown = daniel.get("/api/minds/id-member/access").json()
    assert next(a for a in shown["accesses"] if a["access"] == right)["has"] is False
