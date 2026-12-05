"""Behaviour 1: a mind uses the Google account its owner connected. That holds
only if a connection made on the site is saved under the person who made it.

Google itself is the part of the process that is not ours, so its two answers
(the token exchange and the account's name) are the only things stood in. The
site's routes, its signed flow, its sign-in and the stored rows are the real
ones, read back from the scratch database."""
from __future__ import annotations

import urllib.parse

import pytest

from hive_site import testing

import connected_accounts

from .multiuser_support import SEED_PASSWORD, SEED_USERNAME  # noqa: F401


@pytest.fixture
def google_answers(monkeypatch):
    for name, value in (("CLIENT_ID", "c"), ("CLIENT_SECRET", "s"),
                        ("REDIRECT_URL", "https://site.test/connections/google/callback")):
        monkeypatch.setenv(f"HIVE_GOOGLE_{name}", value)

    async def token(url, data, who):
        return {"access_token": "granted", "refresh_token": "kept",
                "scope": " ".join(connected_accounts.GOOGLE_SCOPES),
                "expires_in": 3600}

    async def account(url, token):
        return {"email": "someone@example.test"}

    monkeypatch.setattr(connected_accounts, "_post", token)
    monkeypatch.setattr(connected_accounts, "_get", account)


def _connected_services(person: str) -> list[str]:
    from hive_data import core, tools

    async def read():
        row = await core.get_user(person)
        return [r["service"] for r in await tools.connections_of(int(row["id"]))]

    return testing.run(read())


def _press_connect(client) -> str:
    """Press Connect and return the state Google would send back."""
    started = client.post("/connections/google/connect", follow_redirects=False)
    assert started.status_code == 303
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(started.headers["location"]).query)
    return query["state"][0]


def test_a_google_connection_made_by_one_person_is_saved_under_that_person_and_no_one_else(
        builtin_console, google_answers):
    admin = builtin_console.admin()
    erin = builtin_console.settled_user(admin, "erin", "erin-password")

    state = _press_connect(erin)
    back = erin.get(f"/connections/google/callback?code=granted&state={state}",
                    follow_redirects=False)

    assert back.status_code == 303
    assert _connected_services("erin") == ["calendar", "gmail"]
    assert _connected_services(SEED_USERNAME) == []


def test_a_google_sign_in_started_by_one_person_connects_nothing_when_another_person_returns_with_it(
        builtin_console, google_answers):
    admin = builtin_console.admin()
    erin = builtin_console.settled_user(admin, "erin", "erin-password")
    state = _press_connect(erin)
    # The same browser, now signed in as someone else, comes back with erin's
    # flow still in its cookie.
    carried = erin.cookies.get(connected_accounts.FLOW_COOKIE)
    admin.cookies.set(connected_accounts.FLOW_COOKIE, carried,
                      path=connected_accounts.FLOW_PATH)

    back = admin.get(f"/connections/google/callback?code=granted&state={state}",
                     follow_redirects=False)

    assert back.status_code == 400
    assert _connected_services("erin") == []
    assert _connected_services(SEED_USERNAME) == []
