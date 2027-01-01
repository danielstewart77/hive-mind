"""A mind's key appends to a broker conversation only when it is in it.

Review 887, C1, reproduced on a scratch database. An inbound text thread is
named `sms-<the sender's phone number>`, so its id can be guessed. Any mind's
key, of any owner, used to post itself into such a conversation — naming
itself as sender and recipient — and every message already in it became
readable to it, because one message now named the caller; the post also wrote
a message into someone else's thread. Driven through the real gateway routes:
the posting, the reading and the refusal are the routes' own answers, and the
thread is read on a plain driver connection, not through the code under test.
"""
from __future__ import annotations

import asyncio
import importlib

import pytest
from fastapi.testclient import TestClient

from comms import user_access
from comms_broker_pg import (  # noqa: F401 - fixtures
    broker_db, fetch, put_credential_row, put_mind, scratch_dsn,
)

ADA = "11111111-1111-4111-8111-111111111111"
NOSY = "22222222-2222-4222-8222-222222222222"
KIDDO = "33333333-3333-4333-8333-333333333333"
THREAD = "sms-+15550001"
ADA_KEY = "ada-key-for-conversation-party-tests"  # secret-guard: allow
NOSY_KEY = "nosy-key-for-conversation-party-tests"  # secret-guard: allow


@pytest.fixture
def gateway(monkeypatch, broker_db):
    from comms import broker, server

    async def seed():
        await put_mind(ADA, "ada", owner="daniel")
        await put_mind(NOSY, "nosy", owner="kid")
        await put_mind(KIDDO, "kiddo", owner="kid")
        await put_credential_row("ada", "daniel", user_access.MIND,
                                 user_access.digest(ADA_KEY))
        await put_credential_row("nosy", "kid", user_access.MIND,
                                 user_access.digest(NOSY_KEY))
        # The inbound text: the gateway's own insertion, as /sms/inbound makes
        # it — from the sms-gateway service to the receiving mind.
        await broker.insert_message(
            message_id="msg-secret", conversation_id=THREAD,
            from_mind="sms-gateway", to_mind=ADA,
            content="SECRET TEXT FROM A CONTACT", rolling_summary="",
            metadata=None, status="pending")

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


def test_a_mind_cannot_post_itself_into_a_conversation_it_is_not_in(gateway):
    http, _ = gateway
    # The thread exists and answers as none-of-the-caller's: nothing names
    # nosy, so the read gives nothing.
    assert http.get("/broker/messages", params={"conversation_id": THREAD},
                    headers=_as(NOSY_KEY)).json() == []

    posted = http.post("/broker/messages", headers=_as(NOSY_KEY), json={
        "conversation_id": THREAD, "from": "nosy", "to": NOSY,
        "content": "x"})
    assert posted.status_code == 404, posted.text

    # Neither the write nor a way round it through the read: the thread still
    # holds one message, the one the contact sent, and nosy still sees none.
    rows = asyncio.run(fetch("SELECT content FROM core.messages "
                             "WHERE conversation_id = $1", THREAD))
    assert [row["content"] for row in rows] == ["SECRET TEXT FROM A CONTACT"]
    assert http.get("/broker/messages", params={"conversation_id": THREAD},
                    headers=_as(NOSY_KEY)).json() == []


def test_a_mind_that_is_in_the_thread_still_continues_it(gateway):
    http, wakes = gateway
    posted = http.post("/broker/messages", headers=_as(ADA_KEY), json={
        "conversation_id": THREAD, "from": "ada", "to": ADA,
        "content": "thanks"})
    assert posted.status_code == 200, posted.text
    assert http.get("/broker/messages", params={"conversation_id": THREAD},
                    headers=_as(ADA_KEY)).json() != []


def test_a_mind_can_still_start_a_thread_of_its_own(gateway):
    """A new conversation id is how every inter-mind thread starts, so it is
    not a refusal. What closes is appending to a thread the caller is not in,
    and — Daniel, 1 January 2027 — one owner's mind messaging another
    owner's; this thread is within one owner, so it still opens."""
    http, wakes = gateway
    posted = http.post("/broker/messages", headers=_as(NOSY_KEY), json={
        "conversation_id": "nosy-to-kiddo", "from": "nosy", "to": KIDDO,
        "content": "hello"})
    assert posted.status_code == 200, posted.text
    assert http.get("/broker/messages",
                    params={"conversation_id": "nosy-to-kiddo"},
                    headers=_as(NOSY_KEY)).json() != []