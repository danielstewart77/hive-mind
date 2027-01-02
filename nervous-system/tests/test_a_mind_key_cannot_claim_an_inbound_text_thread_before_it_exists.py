"""A mind's key cannot claim an inbound text thread before it exists.

Review 887, C1, the half that stayed open: the post guard refused a thread
that already held messages, but a thread with none was let through — how
every inter-mind thread starts — and an inbound text thread is named after
its sender's phone number, predictable before the first text arrives. A mind
could post itself into `sms-<the number>` before anyone texted it, and when
the gateway's own inbound insertion appended the contact's text to that id,
the claimer read all of it, because one message named the caller. Driven
through the real gateway routes: the refusal, the gateway's own insertion
and the reading are the routes' and the broker's own answers, and the thread
is read on a plain driver connection, not through the code under test.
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
THREAD = "sms-+15559999"
ADA_KEY = "ada-key-for-text-thread-claim-tests"  # secret-guard: allow
NOSY_KEY = "nosy-key-for-text-thread-claim-tests"  # secret-guard: allow


@pytest.fixture
def gateway(monkeypatch, broker_db):
    from comms import broker, server

    async def seed():
        await put_mind(ADA, "ada", owner="daniel")
        await put_mind(NOSY, "nosy", owner="kid")
        await put_credential_row("ada", "daniel", user_access.MIND,
                                 user_access.digest(ADA_KEY))
        await put_credential_row("nosy", "kid", user_access.MIND,
                                 user_access.digest(NOSY_KEY))

    importlib.reload(server)
    wakes: list[dict] = []

    async def wake(_mgr, **kwargs):
        wakes.append(kwargs)

    monkeypatch.setattr(broker, "wakeup_and_collect", wake)
    with TestClient(server.app) as http:
        http.portal.call(seed)
        yield http, wakes, broker


def _as(key: str) -> dict:
    return {"Authorization": f"Bearer {key}"}


def test_a_mind_cannot_post_itself_into_a_text_thread_before_a_text(gateway):
    http, _, broker = gateway
    # The thread has never held a message: its id is a number no one has
    # texted yet. The post is refused the same way an existing thread the
    # caller is not in is refused, so the two cannot be told apart.
    posted = http.post("/broker/messages", headers=_as(NOSY_KEY), json={
        "conversation_id": THREAD, "from": "nosy", "to": NOSY,
        "content": "seed"})
    assert posted.status_code == 404, posted.text

    # Nothing landed: the thread is still empty, claim and all.
    rows = asyncio.run(fetch("SELECT content FROM core.messages "
                             "WHERE conversation_id = $1", THREAD))
    assert rows == []


def test_a_claimed_thread_holds_only_the_texts_it_should(gateway):
    http, _, broker = gateway
    # The claim first, as the reproduction made it: refused, and nothing
    # seeded.
    posted = http.post("/broker/messages", headers=_as(NOSY_KEY), json={
        "conversation_id": THREAD, "from": "nosy", "to": NOSY,
        "content": "seed"})
    assert posted.status_code == 404, posted.text

    async def inbound():
        # The gateway's own insertion, as /sms/inbound makes it: the contact's
        # text to the receiving mind, appended to the thread's id whatever is
        # already there.
        await broker.insert_message(
            message_id="msg-later-secret", conversation_id=THREAD,
            from_mind="sms-gateway", to_mind=ADA,
            content="LATER SECRET FROM A NEW CONTACT", rolling_summary="",
            metadata=None, status="pending")

    http.portal.call(inbound)

    # The claim was refused before the text arrived, so the thread holds the
    # text and nothing else — and nosy, who named no message in it, reads
    # none of it.
    rows = asyncio.run(fetch("SELECT content FROM core.messages "
                             "WHERE conversation_id = $1", THREAD))
    assert [row["content"] for row in rows] == [
        "LATER SECRET FROM A NEW CONTACT"]
    assert http.get("/broker/messages", params={"conversation_id": THREAD},
                    headers=_as(NOSY_KEY)).json() == []

    # The receiving mind still has its thread, and answers it.
    posted = http.post("/broker/messages", headers=_as(ADA_KEY), json={
        "conversation_id": THREAD, "from": "ada", "to": ADA,
        "content": "thanks"})
    assert posted.status_code == 200, posted.text