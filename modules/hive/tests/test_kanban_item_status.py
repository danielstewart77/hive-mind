"""The item detail page shows and sets an item's status; every kind carries one."""
import re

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


def test_a_storys_item_page_carries_its_current_status(tmp_path, monkeypatch):
    client = _client(monkeypatch, tmp_path)
    epic = run(store.create_epic("Epic"))
    story = run(store.create_story("A story", epic_id=epic["id"], status="in_progress"))
    html = client.get(f"/kanban/item/{story['id']}").text
    assert 'data-item-status="in_progress"' in html


def test_setting_a_storys_status_through_the_item_page_api_call_saves_it(tmp_path, monkeypatch):
    client = _client(monkeypatch, tmp_path)
    epic = run(store.create_epic("Epic"))
    story = run(store.create_story("A story", epic_id=epic["id"], status="backlog"))
    response = client.patch(f"/api/kanban/stories/{story['id']}", json={"status": "done"})
    assert response.status_code == 200
    assert response.json()["status"] == "done"
    assert (run(store.find_item(story["id"])))["status"] == "done"


def test_an_epics_item_page_carries_its_status(tmp_path, monkeypatch):
    client = _client(monkeypatch, tmp_path)
    epic = run(store.create_epic("Epic"))
    html = client.get(f"/kanban/item/{epic['id']}").text
    assert 'data-item-status="backlog"' in html


import board_person  # noqa: E402

_the_board_is = board_person.fixture("board-test-person")
