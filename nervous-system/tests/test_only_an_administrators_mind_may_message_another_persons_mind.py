"""Feature 834, story 1170: only an administrator's mind may message or wake a
mind that belongs to another person.

Daniel, 1 January 2027, word for word: "only a hive administrator's minds
should be able to message another user's minds." These tests protect the two
approved behaviours the story carries:

- B26. A message from a mind to a mind of another person is delivered when the
  sending mind belongs to an administrator, and is refused without waking the
  other mind when it does not.
- B27. A message between two minds of the same person is delivered.

They drive the real gateway route over a scratch Postgres and capture the wake
the route would run; the message store is read back on a plain driver
connection, never through the code under test.
"""
from __future__ import annotations

import asyncio
import importlib
import time

import pytest
from fastapi.testclient import TestClient

from comms import user_access
from comms_broker_pg import (  # noqa: F401 - fixtures
    aadmin_person_key, broker_db, execute, fetch, put_credential_row, put_mind,
    scratch_dsn,
)

ALPHA = "11111111-1111-4111-8111-111111111111"  # a hive administrator's mind
BETA = "22222222-2222-4222-8222-222222222222"   # a regular user's mind
GAMMA = "33333333-3333-4333-8333-333333333333"  # the administrator's other mind
OWNERLESS = "44444444-4444-4444-8444-444444444444"

ALPHA_KEY = "alpha-key-for-story-1170-tests"  # secret-guard: allow
BETA_KEY = "beta-key-for-story-1170-tests"  # secret-guard: allow
GAMMA_KEY = "gamma-key-for-story-1170-tests"  # secret-guard: allow
OWNERLESS_KEY = "ownerless-key-for-story-1170-tests"  # secret-guard: allow


def _wait_for_wakes(wakes: list, limit: float = 2.0) -> None:
    deadline = time.time() + limit
    while not wakes and time.time() < deadline:
        time.sleep(0.02)


@pytest.fixture
def gateway(monkeypatch, broker_db):
    """A gateway over the scratch database: one administrator (daniel), one
    regular user (sloan), and minds of each. The wake the route would run is
    captured; the database is read back on a plain driver connection."""
    from comms import broker, server

    async def seed():
        await aadmin_person_key("daniel-admin-token-unused", "daniel")
        await put_mind(ALPHA, "alpha", owner="daniel")
        await put_mind(BETA, "beta", owner="sloan")
        await put_mind(GAMMA, "gamma", owner="daniel")
        await put_credential_row("alpha", "daniel", user_access.MIND,
                                 user_access.digest(ALPHA_KEY))
        await put_credential_row("beta", "sloan", user_access.MIND,
                                 user_access.digest(BETA_KEY))
        await put_credential_row("gamma", "daniel", user_access.MIND,
                                 user_access.digest(GAMMA_KEY))

    importlib.reload(server)
    wakes: list[dict] = []

    async def wake(_mgr, **kwargs):
        wakes.append(kwargs)

    monkeypatch.setattr(broker, "wakeup_and_collect", wake)
    with TestClient(server.app) as http:
        http.portal.call(seed)
        yield http, wakes


def _as(key: str) -> dict:
    return {"Authorization": f"Bearer {key}"}


def test_two_minds_of_one_person_message_each_other(gateway):
    """B27. A message between two minds of the same person is delivered, and
    the receiving mind is woken, whether or not that person is an
    administrator."""
    http, wakes = gateway
    sent = http.post("/broker/messages", headers=_as(ALPHA_KEY), json={
        "conversation_id": "alpha-to-gamma", "from": "alpha", "to": GAMMA,
        "content": "hello"})
    assert sent.status_code == 200, sent.text
    _wait_for_wakes(wakes)
    assert len(wakes) == 1
    assert wakes[0]["to_mind"] == GAMMA


def test_a_regular_users_mind_messaging_another_persons_mind_is_refused(
        gateway):
    """B26. A mind of a regular user that messages a mind of another person —
    an administrator's included — is refused in plain words naming the reason;
    the other mind receives nothing and starts no turn."""
    http, wakes = gateway
    refused = http.post("/broker/messages", headers=_as(BETA_KEY), json={
        "conversation_id": "beta-to-alpha", "from": "beta", "to": ALPHA,
        "content": "hello"})
    assert refused.status_code == 403, refused.text
    assert "administrator" in refused.json()["error"]
    assert wakes == []
    rows = asyncio.run(fetch(
        "SELECT id FROM core.messages WHERE conversation_id = 'beta-to-alpha'"))
    assert rows == []


def test_an_administrators_mind_messaging_another_persons_mind_is_delivered(
        gateway):
    """B26. A mind of an administrator that messages a mind of another person
    is delivered, and the other mind is woken as today."""
    http, wakes = gateway
    sent = http.post("/broker/messages", headers=_as(ALPHA_KEY), json={
        "conversation_id": "alpha-to-beta", "from": "alpha", "to": BETA,
        "content": "hello"})
    assert sent.status_code == 200, sent.text
    _wait_for_wakes(wakes)
    assert len(wakes) == 1
    assert wakes[0]["to_mind"] == BETA


def test_a_mind_with_no_owner_is_refused_to_message_another_persons_mind(
        gateway):
    """Requirement 51. A mind with no owner recorded can neither send to nor
    be reached by another person's mind; the refusal says so."""
    from comms import server

    http, wakes = gateway
    async def seed_ownerless():
        await put_mind(OWNERLESS, "ownerless")  # no owner
        await put_credential_row("ownerless", "", user_access.MIND,
                                 user_access.digest(OWNERLESS_KEY))
    http.portal.call(seed_ownerless)

    sender_ownerless = http.post("/broker/messages", headers=_as(OWNERLESS_KEY),
                                 json={"conversation_id": "own-to-alpha",
                                       "from": "ownerless", "to": ALPHA,
                                       "content": "hello"})
    assert sender_ownerless.status_code == 403, sender_ownerless.text
    assert "owner" in sender_ownerless.json()["error"]
    assert wakes == []

    # And a mind of another person may not reach an ownerless mind either.
    reached_ownerless = http.post("/broker/messages", headers=_as(BETA_KEY),
                                  json={"conversation_id": "beta-to-ownless",
                                        "from": "beta", "to": OWNERLESS,
                                        "content": "hello"})
    assert reached_ownerless.status_code == 403, reached_ownerless.text
    assert wakes == []


def test_a_waiting_message_is_refused_when_it_no_longer_passes_the_rule(
        broker_db, monkeypatch):
    """Requirement 51. The rule is applied again at the moment a waiting
    message is delivered, messages sent again after a gateway restart included.
    One that no longer passes is marked refused, wakes nobody, and its sender
    can read why off the message row."""
    from comms import broker, server

    # A pending cross-owner message from a regular user's mind to another
    # person's mind, stranded before a restart.
    async def seed():
        await aadmin_person_key("daniel-admin-token-unused", "daniel")
        await put_mind(ALPHA, "alpha", owner="daniel")
        await put_mind(BETA, "beta", owner="sloan")
        await execute(
            "INSERT INTO core.conversations (id, created_at) VALUES ($1, 0)",
            "conv-stranded")
        await execute(
            "INSERT INTO core.messages (id, conversation_id, from_mind, "
            "to_mind, message_number, content, status, timestamp) "
            "VALUES ($1, $2, $3, $4, 1, 'hello', 'pending', 0)",
            "msg-stranded", "conv-stranded", "beta", ALPHA)

    asyncio.run(seed())
    wakes: list[dict] = []

    async def wake(_mgr, **kwargs):
        wakes.append(kwargs)

    monkeypatch.setattr(broker, "wakeup_and_collect", wake)
    importlib.reload(server)
    with TestClient(server.app):
        pass  # the lifespan ran the recovery on startup

    rows = asyncio.run(fetch(
        "SELECT status, response_error FROM core.messages "
        "WHERE id = 'msg-stranded'"))
    assert rows and rows[0]["status"] == "refused"
    assert "administrator" in (rows[0]["response_error"] or "")
    assert wakes == []