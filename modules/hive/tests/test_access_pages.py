"""The access pages' DOM checks, run for real (feature 2.52, story 1128).

The pages are rendered by the console itself against the suite's scratch
database, and `tests/browser/access-section.cjs` runs the real rendered
HTML and the real console helper at the fetch boundary: what the console
answers is stood in for there, and what the pages do with the answers is
asserted — the mind's Access section listing each access with where it
comes from, its controls sending the decision the buttons name, the groups
page listing members, accesses and roles, and the first-role warning naming
each mind before the save.

Node and jsdom are the browser boundary here. Without them the check is
skipped, said, and never passed off as passed.
"""

import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from starlette.testclient import TestClient

import accounts
import auth
import main as main_mod
import route_access

BROWSER_DIR = Path(__file__).resolve().parent / "browser"
HELPER = Path(__file__).resolve().parents[1] / "src" / "static" / "console.js"
CHECK = BROWSER_DIR / "access-section.cjs"


def _node() -> str:
    import shutil

    node = shutil.which("node")
    if not node:
        pytest.skip("node is not on this machine: the access pages' DOM check "
                    "cannot run here")
    if not (BROWSER_DIR / "node_modules" / "jsdom").is_dir():
        pytest.skip("jsdom is not installed for the access pages' DOM check: "
                    "run npm install in tests/browser")
    return node


def test_the_access_pages_render_and_their_controls_do_what_they_say(
        monkeypatch, tmp_path):
    node = _node()
    monkeypatch.setenv("HIVE_SECRET_KEY", "test-secret")
    sloan = accounts.make_user("sloan", "secret-pass", is_admin=False,
                               replace=True)
    daniel = accounts.make_user("daniel", "secret-pass", is_admin=True,
                                replace=True)
    # The registry the owner rule reads: the mind belongs to sloan.
    monkeypatch.setattr(route_access, "registered_minds", AsyncMock(
        return_value=[{"name": "reader", "id": "id-reader",
                       "mind_id": "id-reader", "owner": "sloan"}]))

    sloan_client = TestClient(main_mod.app)
    sloan_client.cookies.set(auth.SESSION_COOKIE_NAME,
                             accounts.session_token(sloan))
    mind_page = sloan_client.get("/minds/id-reader")
    assert mind_page.status_code == 200, mind_page.text

    daniel_client = TestClient(main_mod.app)
    daniel_client.cookies.set(auth.SESSION_COOKIE_NAME,
                              accounts.session_token(daniel))
    groups_page = daniel_client.get("/access")
    assert groups_page.status_code == 200, groups_page.text

    mind_file = tmp_path / "mind-detail.html"
    groups_file = tmp_path / "access.html"
    mind_file.write_text(mind_page.text)
    groups_file.write_text(groups_page.text)

    result = subprocess.run(
        [node, str(CHECK), str(mind_file), str(groups_file), str(HELPER)],
        capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr