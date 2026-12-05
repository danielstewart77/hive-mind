"""Dropping an item onto any item makes it that item's child; its own children stay where they are."""
from starlette.testclient import TestClient

import auth
import main as main_mod
import kanban_data as store
import accounts
from hive_site.testing import run


def _client(monkeypatch, tmp_path):
    monkeypatch.setenv("HIVE_SECRET_KEY", "test-secret")
    user = run(auth.create_user("board-test-person", "secret-pass", is_admin=True, replace=True))
    client = TestClient(main_mod.app)
    client.cookies.set(auth.SESSION_COOKIE_NAME, run(auth.create_session_token(user)))
    return client


def test_a_feature_dropped_onto_a_feature_keeps_its_own_children(tmp_path, monkeypatch):
    client = _client(monkeypatch, tmp_path)
    epic = run(store.create_epic("Desktop"))
    moved = run(store.create_feature(epic["id"], "Moved"))
    target = run(store.create_feature(epic["id"], "Target"))
    child = run(store.create_story("Child", feature_id=moved["id"]))
    response = client.patch(f"/api/kanban/features/{moved['id']}", json={"parent_id": target["id"]})
    assert response.status_code == 200
    assert (run(store.item_relations(moved["id"])))["parent"]["id"] == target["id"]
    assert (run(store.item_relations(child["id"])))["parent"]["id"] == moved["id"]


def test_a_story_dropped_onto_a_story_is_accepted(tmp_path, monkeypatch):
    client = _client(monkeypatch, tmp_path)
    epic = run(store.create_epic("Desktop"))
    first = run(store.create_story("First", epic_id=epic["id"]))
    second = run(store.create_story("Second", epic_id=epic["id"]))
    response = client.patch(f"/api/kanban/stories/{second['id']}", json={"parent_id": first["id"]})
    assert response.status_code == 200
    assert (run(store.item_relations(second["id"])))["parent"]["id"] == first["id"]


import board_person  # noqa: E402

_the_board_is = board_person.fixture("board-test-person")
