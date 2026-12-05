"""Each person has a board of their own (feature 979, story 23): what one
person adds is not on another's board, and a mind writes to its owner's."""
import hashlib
import time

import pytest
from starlette.testclient import TestClient

import auth
import accounts
import main as main_mod
from hive_site.testing import run


def _signed_in(username, *, is_admin):
    user = accounts.make_user(username, "secret-pass", is_admin=is_admin, replace=True)
    client = TestClient(main_mod.app)
    client.cookies.set(auth.SESSION_COOKIE_NAME, accounts.session_token(user))
    return client


def _a_mind_of(owner, name, key):
    """A mind recorded with `key` as its own key and the board role, owned by
    `owner`. Only the hive's database is stood in for; recognition is real."""
    from hive_data import core, roles

    async def _make():
        await core.upsert_mind(mind_id=f"id-{name}", name=name,
                               gateway_url="http://x:1", model="m",
                               harness="dsh", registered_at=1.0,
                               last_seen=1.0, owner=owner)
        await core.upsert_credential(
            holder=name, username=owner, role="mind",
            token_sha=hashlib.sha256(key.encode()).hexdigest(),
            created_at=time.time())
        role = await roles.role_by_slug("board-push")
        if role is None:
            await roles.create_role("Board Push", slug="board-push")
            role = await roles.role_by_slug("board-push")
        await roles.set_mind_roles(f"id-{name}", [role["id"]])

    run(_make())


@pytest.fixture
def two_people(monkeypatch):
    monkeypatch.setenv("HIVE_SECRET_KEY", "test-secret")
    return _signed_in("daniel", is_admin=True), _signed_in("sloan", is_admin=False)


def _titles(client):
    data = client.get("/api/kanban/data").json()
    return sorted(row["title"] for kind in data.values() for row in kind)


def test_a_story_a_second_person_creates_is_not_on_daniels_board_and_his_is_not_on_theirs(two_people):
    daniel, sloan = two_people
    epic = daniel.post("/api/kanban/epics", json={"title": "Daniel's epic"}).json()
    daniel.post("/api/kanban/stories",
                json={"title": "Daniel's story", "epic_id": epic["id"]})

    # A new person starts empty, and is let in to the board at all.
    assert _titles(sloan) == []

    mine = sloan.post("/api/kanban/epics", json={"title": "Sloan's epic"}).json()
    sloan.post("/api/kanban/stories",
               json={"title": "Sloan's story", "epic_id": mine["id"]})

    assert _titles(sloan) == ["Sloan's epic", "Sloan's story"]
    assert _titles(daniel) == ["Daniel's epic", "Daniel's story"]
    # Numbered from the start on their own board, whatever Daniel holds.
    assert sloan.get("/api/kanban/numbers").json() == {
        mine["id"]: "1", sloan.get("/api/kanban/data").json()["stories"][0]["id"]: "1.1"}
    # Nor can they reach his by its id, or write under it.
    assert sloan.get(f"/api/kanban/relations/{epic['id']}").status_code == 404
    assert sloan.patch(f"/api/kanban/epics/{epic['id']}",
                       json={"title": "taken"}).status_code == 404
    assert sloan.post("/api/kanban/stories",
                      json={"title": "under his", "epic_id": epic["id"]}).status_code == 404
    assert _titles(daniel) == ["Daniel's epic", "Daniel's story"]


def test_a_mind_writing_with_its_own_key_writes_to_its_owners_board_and_is_refused_another_persons_item(two_people):
    daniel, sloan = two_people
    _a_mind_of("sloan", "sloans-mind", "sloans-key")
    sloans = {"Authorization": "Bearer sloans-key"}
    mind = TestClient(main_mod.app)
    daniels_epic = daniel.post("/api/kanban/epics", json={"title": "Daniel's epic"}).json()

    made = mind.post("/api/kanban/epics", json={"title": "From Sloan's mind"},
                     headers=sloans)
    assert made.status_code == 200, made.text

    assert _titles(sloan) == ["From Sloan's mind"]
    assert _titles(daniel) == ["Daniel's epic"]
    assert [e["title"] for e in mind.get("/api/kanban/data", headers=sloans).json()["epics"]] \
        == ["From Sloan's mind"]
    assert mind.patch(f"/api/kanban/epics/{daniels_epic['id']}",
                      json={"title": "taken"}, headers=sloans).status_code == 404
    assert _titles(daniel) == ["Daniel's epic"]


def test_an_administrator_opens_another_persons_item_and_its_relations_by_id_and_it_is_not_in_their_lists(two_people):
    daniel, sloan = two_people
    epic = sloan.post("/api/kanban/epics", json={"title": "Sloan's epic"}).json()
    story = sloan.post("/api/kanban/stories",
                       json={"title": "Sloan's story", "epic_id": epic["id"]}).json()

    assert daniel.get(f"/kanban/item/{story['id']}").status_code == 200
    relations = daniel.get(f"/api/kanban/relations/{story['id']}")
    assert relations.status_code == 200, relations.text
    assert relations.json()["parent"]["id"] == epic["id"]
    assert _titles(daniel) == []
    # And the other way round is refused: a non-administrator never opens his.
    mine = daniel.post("/api/kanban/epics", json={"title": "Daniel's"}).json()
    assert sloan.get(f"/kanban/item/{mine['id']}").status_code == 404


def test_a_request_naming_another_persons_item_as_parent_is_refused_like_every_other_route(two_people):
    daniel, sloan = two_people
    daniels = daniel.post("/api/kanban/epics", json={"title": "Daniel's epic"}).json()
    mine = sloan.post("/api/kanban/epics", json={"title": "Sloan's epic"}).json()
    story = sloan.post("/api/kanban/stories",
                       json={"title": "Sloan's story", "epic_id": mine["id"]}).json()

    refused = sloan.patch(f"/api/kanban/stories/{story['id']}",
                          json={"parent": daniels["id"]})

    assert refused.status_code == 404, refused.text
    assert sloan.get(f"/api/kanban/relations/{story['id']}").json()["parent"]["id"] == mine["id"]
    assert _titles(daniel) == ["Daniel's epic"]


def test_a_mind_with_no_owner_is_refused_the_board_and_told_why(monkeypatch):
    monkeypatch.setenv("HIVE_SECRET_KEY", "test-secret")
    _a_mind_of("", "orphan-mind", "orphan-key")
    mind = TestClient(main_mod.app)

    refused = mind.get("/api/kanban/data", headers={"Authorization": "Bearer orphan-key"})

    assert refused.status_code == 403, refused.text
    assert "no owner" in refused.text
