"""An approval request is announced to the person who owns the mind that asked,
and to nobody else (feature 981, story 973).

The real app, the real gate and the real store on the scratch Postgres. The
tools hold no bot and no chat; what is checked is what the gate wrote for the
mind's own bot to collect, whose chat it resolves to, and what the mind that
asked is told when there is nowhere to announce. Only the Gmail client (where
the process stops being ours) is substituted.
"""

from __future__ import annotations

import asyncio
import time
from unittest.mock import patch

import pytest

import store
from hive_data import broker_ops, core, tools
from tests.held import LABEL, an_app, bearer, the_waiting_request
from tests.scratch import (RawSQL, connect_accounts, generate_person_key,
                           generate_token)

WAIT = 110


async def _a_mind(name: str, owner: str, *, chat: str | None) -> str:
    """A mind owned by `owner`, whose Telegram bot `chat` has opened (and
    `chat` is linked to that owner), or whose bot nobody has opened."""
    now = time.time()
    await core.upsert_mind(mind_id=f"m-{name}", name=name,
                           gateway_url="http://x", model="m", harness="h",
                           registered_at=now, last_seen=now, owner=owner)
    if chat is not None:
        await core.upsert_claim(mind_id=f"m-{name}", surface="telegram",
                                claimed_ref=chat, claimed_at=now)
        await broker_ops.link_surface_account(
            surface="telegram", account_ref=chat, username=owner,
            linked_at=now)
    await connect_accounts(owner, admin=True)
    return await generate_token(name)


def _ask(client, key):
    return asyncio.create_task(
        client.post("/gmail/labels", json=LABEL, headers=bearer(key)))


@pytest.fixture()
def held(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HITL_WAIT_SECONDS", str(WAIT))


async def _hold_then_deny(client, key, who):
    """Ask, return the id of the request now waiting, and let it be closed by
    a denial so the held call ends."""
    call = _ask(client, key)
    request_id = await the_waiting_request(5.0)
    # The request is on record a moment before its announcement is written
    # onto it; wait for that, or a read in between sees neither.
    for _ in range(200):
        row = await store.request(request_id)
        if row and row.get("announce_state") is not None:
            break
        await asyncio.sleep(0.025)
    return call, request_id


async def test_a_request_is_announced_to_the_owner_of_the_mind_that_asked_and_to_nobody_else(
        db_conn: RawSQL, held: None) -> None:
    """erin's mind asks. The notice is there for erin's mind's bot to collect,
    and the chat it resolves to is erin's, not daniel's. daniel's mind's bot
    is handed nothing."""
    ada = await _a_mind("ada", "daniel", chat="111")
    bo = await _a_mind("bo", "erin", chat="222")
    erin = await generate_person_key("erin", admin=True)
    await generate_person_key("daniel", admin=True)
    _, client = await an_app()
    with patch("tools.gmail._get_gmail_service"):
        call, request_id = await _hold_then_deny(client, bo, "erin")
        try:
            row = await store.request(request_id)
            chat_of_bo = (await store.announcement_chat("bo"))["chat_ref"]
            now = int(time.time())
            for_ada = await tools.claim_announcements("ada", now)
            for_bo = await tools.claim_announcements("bo", now)
        finally:
            await client.post(f"/hitl/{request_id}/respond",
                              json={"action": "deny"}, headers=bearer(erin))
            await asyncio.wait_for(call, 5)

    assert row["announce_state"] == "queued"
    assert chat_of_bo == "222"
    assert for_ada == []
    assert [n["id"] for n in for_bo] == [request_id]
    assert "Requested by: bo" in for_bo[0]["announce_text"]
    assert request_id in for_bo[0]["announce_text"]


async def test_a_mind_of_the_administrator_is_still_announced_to_the_administrator(
        db_conn: RawSQL, held: None) -> None:
    """The existing case is unchanged: daniel's mind asks, daniel's bot says
    it, in daniel's chat."""
    ada = await _a_mind("ada", "daniel", chat="111")
    daniel = await generate_person_key("daniel", admin=True)
    _, client = await an_app()
    with patch("tools.gmail._get_gmail_service"):
        call, request_id = await _hold_then_deny(client, ada, "daniel")
        try:
            chat = (await store.announcement_chat("ada"))["chat_ref"]
            notices = await tools.claim_announcements("ada", int(time.time()))
        finally:
            await client.post(f"/hitl/{request_id}/respond",
                              json={"action": "deny"}, headers=bearer(daniel))
            await asyncio.wait_for(call, 5)

    assert chat == "111"
    assert [n["id"] for n in notices] == [request_id]


async def test_an_owner_with_no_chat_is_not_announced_to_anyone_else_and_the_mind_is_told(
        db_conn: RawSQL, monkeypatch: pytest.MonkeyPatch) -> None:
    """erin has never opened her mind's bot. Nothing falls back to daniel's
    chat; the request records why it was not announced, and the mind that
    asked is told so in the refusal when nobody answers."""
    await _a_mind("ada", "daniel", chat="111")
    bo = await _a_mind("bo", "erin", chat=None)
    await generate_person_key("erin", admin=True)
    monkeypatch.setenv("HITL_WAIT_SECONDS", "0")
    _, client = await an_app()
    with patch("tools.gmail._get_gmail_service"):
        reply = await asyncio.wait_for(
            client.post("/gmail/labels", json=LABEL, headers=bearer(bo)), 5)

    rows = RawSQL().execute(
        "SELECT announce_state, announce_detail FROM hitl_requests "
        "WHERE caller_mind = ?", ("bo",)).fetchall()
    now = int(time.time())
    assert reply.status_code == 408
    assert "could not be announced on chat" in reply.json()["error"]
    assert "bo's telegram bot has not been opened by erin" in reply.json()["error"]
    assert [(r[0], "erin" in r[1]) for r in rows] == [("failed", True)]
    assert await tools.claim_announcements("ada", now) == []


async def test_a_mind_with_no_owner_is_refused_with_a_plain_reason_and_nothing_is_recorded(
        db_conn: RawSQL, held: None) -> None:
    orphan = await _a_mind("orphan", "", chat=None)
    _, client = await an_app()
    with patch("tools.gmail._get_gmail_service"):
        reply = await asyncio.wait_for(
            client.post("/gmail/labels", json=LABEL, headers=bearer(orphan)), 5)

    count = RawSQL().execute("SELECT count(*) FROM hitl_requests").fetchall()
    assert reply.status_code == 403
    assert "orphan has no owner" in reply.json()["detail"]
    assert "did not run" in reply.json()["detail"]
    assert count[0][0] == 0


async def test_an_owner_who_denies_before_the_bot_has_said_it_does_not_make_the_mind_report_a_fault(
        db_conn: RawSQL, held: None) -> None:
    """The notice is still waiting for the bot's next poll when erin denies on
    the hive site. She plainly knew, so the refusal is her denial and nothing
    more."""
    bo = await _a_mind("bo", "erin", chat="222")
    erin = await generate_person_key("erin", admin=True)
    _, client = await an_app()
    with patch("tools.gmail._get_gmail_service"):
        call = _ask(client, bo)
        request_id = await the_waiting_request(5.0)
        await client.post(f"/hitl/{request_id}/respond",
                          json={"action": "deny"}, headers=bearer(erin))
        reply = await asyncio.wait_for(call, 5)

    assert reply.status_code == 403
    assert reply.json()["error"].startswith("Refused: erin denied")
    assert "could not be announced" not in reply.json()["error"]
