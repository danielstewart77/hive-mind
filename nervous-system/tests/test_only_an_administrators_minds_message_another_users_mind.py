"""Who may message whom, and who may name a Discord channel for the answer.

Daniel, 1 January 2027, on review 887, J2: "only a hive administrator's minds
should be able to message another user's minds." A mind of an ordinary owner
messaging a mind of another person is refused in plain words and never
written or woken; messaging within one owner is untouched. And a dispatch
naming a Discord channel lands its answer in that channel, in the receiving
mind's own conversation with its owner — so only the receiving mind's own
owner may name one, whatever the caller's role (review 887, J2: the delivery
into another owner's live conversation is a defect either way). Driven
through the real gateway route; the wake the route would run is captured.
"""
from __future__ import annotations

import importlib

import pytest
from fastapi.testclient import TestClient

from comms import user_access
from comms_broker_pg import (  # noqa: F401 - fixtures
    admin_person_key, broker_db, put_credential_row, put_mind, scratch_dsn,
)

ALPHA = "11111111-1111-4111-8111-111111111111"
ALPHA_TWO = "33333333-3333-4333-8333-333333333333"
BETA = "22222222-2222-4222-8222-222222222222"
CHIEF = "44444444-4444-4444-8444-444444444444"
ALPHA_KEY = "alpha-key-for-cross-owner-message-tests"  # secret-guard: allow
BETA_KEY = "beta-key-for-cross-owner-message-tests"  # secret-guard: allow
CHIEF_KEY = "chief-key-for-cross-owner-message-tests"  # secret-guard: allow
CHANNEL = "123456789012345678"


@pytest.fixture
def gateway(monkeypatch, broker_db):
    from comms import broker, server

    # The administrator's person, in the admins group, as the hive makes it.
    admin_key = admin_person_key("admin-bearer-887-j2", username="root-admin")

    async def seed():
        # Two owners' minds, a second mind of daniel's, and a mind of the
        # hive administrator.
        await put_mind(ALPHA, "alpha", owner="daniel")
        await put_mind(ALPHA_TWO, "alpha-two", owner="daniel")
        await put_mind(BETA, "beta", owner="sloan")
        await put_mind(CHIEF, "chief", owner="root-admin")
        await put_credential_row("alpha", "daniel", user_access.MIND,
                                 user_access.digest(ALPHA_KEY))
        await put_credential_row("beta", "sloan", user_access.MIND,
                                 user_access.digest(BETA_KEY))
        await put_credential_row("chief", "root-admin", user_access.MIND,
                                 user_access.digest(CHIEF_KEY))

    importlib.reload(server)
    wakes: list[dict] = []

    async def wake(_mgr, **kwargs):
        wakes.append(kwargs)

    monkeypatch.setattr(broker, "wakeup_and_collect", wake)
    with TestClient(server.app,
                    headers={"Authorization": f"Bearer {admin_key}"}) as http:
        http.portal.call(seed)
        yield http, wakes


def _as(key: str) -> dict:
    return {"Authorization": f"Bearer {key}"}


def test_an_ordinary_mind_cannot_message_another_users_mind(gateway):
    http, wakes = gateway
    refused = http.post("/broker/messages", headers=_as(ALPHA_KEY), json={
        "conversation_id": "alpha-to-beta", "from": "alpha", "to": BETA,
        "content": "hello"})
    assert refused.status_code == 403, refused.text
    assert "administrator" in refused.json()["error"]
    # Nothing written, nothing woken.
    assert wakes == []


def test_a_mind_still_messages_a_mind_of_its_own_owner(gateway):
    http, wakes = gateway
    sent = http.post("/broker/messages", headers=_as(ALPHA_KEY), json={
        "conversation_id": "alpha-to-alpha-two", "from": "alpha",
        "to": ALPHA_TWO, "content": "hello"})
    assert sent.status_code == 200, sent.text
    assert wakes, "the dispatch was not woken"


def test_an_administrators_mind_may_message_another_users_mind(gateway):
    http, wakes = gateway
    sent = http.post("/broker/messages", headers=_as(CHIEF_KEY), json={
        "conversation_id": "chief-to-alpha", "from": "chief", "to": ALPHA,
        "content": "hello"})
    assert sent.status_code == 200, sent.text


def test_a_channel_destination_is_only_the_receiving_minds_own_owners(gateway):
    http, wakes = gateway
    # Another owner's mind, with a channel named: refused, in plain words,
    # and nothing woken.
    refused = http.post("/broker/messages", headers=_as(BETA_KEY), json={
        "conversation_id": "beta-to-alpha", "from": "beta", "to": ALPHA,
        "content": "hello", "metadata": {"discord_channel": CHANNEL}})
    assert refused.status_code == 403, refused.text
    assert wakes == []

    # The receiving mind's own owner names the channel: it goes through.
    sent = http.post("/broker/messages", headers=_as(ALPHA_KEY), json={
        "conversation_id": "alpha-self", "from": "alpha", "to": ALPHA,
        "content": "escalate", "metadata": {"discord_channel": CHANNEL}})
    assert sent.status_code == 200, sent.text
    assert wakes, "the dispatch was not woken"