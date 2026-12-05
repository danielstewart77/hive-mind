"""A person's minds use that person's own connected accounts, and only those
(feature 981, story 942).

The real app, the real gates and the real store on the scratch Postgres, with
sign-ins of our own making. Only Google's own client (where the process stops
being ours) is substituted, so what is asserted is whose sign-in the tools
handed to it, never what a stand-in was told to say.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest

import store
from hive_data import broker_ops, core, tools
from tests.held import LABEL, an_app, bearer, the_waiting_request
from tests.scratch import (RawSQL, a_google_signin, a_minds_key, a_person,
                           connect_accounts, generate_person_key)

DANIELS = "access-token-that-is-daniels"
ERINS = "access-token-that-is-erins"


@contextmanager
def google():
    """Google's client, recording whose sign-in each service was built with."""
    built: list[str] = []
    service = MagicMock()
    service.users().messages().list().execute.return_value = {
        "messages": [], "resultSizeEstimate": 0}
    service.users().messages().send().execute.return_value = {"id": "sent-1"}

    def build(name, version, credentials=None, **_kw):
        built.append(credentials.token)
        return service

    with patch("googleapiclient.discovery.build", build):
        yield built, service


@pytest.fixture()
def held(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HITL_WAIT_SECONDS", "110")


async def _two_people() -> tuple[str, str]:
    """daniel (an administrator) and erin (not), each with a mind and each
    with a Google connected under a different access."""
    await connect_accounts("daniel", ("gmail", "calendar"), admin=True,
                           google=a_google_signin(access=DANIELS))
    await connect_accounts("erin", ("gmail", "calendar"),
                           google=a_google_signin(access=ERINS))
    ada = await a_minds_key("ada", "daniel", connect=False, admin=True)
    bo = await a_minds_key("bo", "erin", connect=False)
    return ada, bo


async def test_a_mind_uses_the_google_account_its_owner_connected_and_nobody_elses(
        db_conn: RawSQL) -> None:
    """erin's mind reads mail and Google is handed erin's sign-in; daniel's
    mind, in the same hive, is handed daniel's. Reading either from a shared
    account, or from the wrong owner, fails one of the two."""
    ada, bo = await _two_people()
    _, client = await an_app()
    with google() as (built, _service):
        by_bo = await client.get("/gmail/messages?query=x", headers=bearer(bo))
        by_ada = await client.get("/gmail/messages?query=x", headers=bearer(ada))

    assert (by_bo.status_code, by_ada.status_code) == (200, 200)
    assert built == [ERINS, DANIELS]


async def test_a_mind_whose_owner_has_connected_nothing_is_refused_in_plain_words(
        db_conn: RawSQL) -> None:
    """sam has connected nothing; daniel has. sam's mind is refused and told
    what to do, Google is never reached, and daniel's account is not used as a
    fallback."""
    await connect_accounts("daniel", admin=True)
    sam = await a_minds_key("cy", "sam", connect=False)
    _, client = await an_app()
    with google() as (built, _service):
        refused = await client.get("/gmail/messages?query=x", headers=bearer(sam))
        linkedin = await client.post("/linkedin/post", json={"content": "hi"},
                                     headers=bearer(sam))

    assert refused.status_code == 403
    assert refused.json()["detail"] == (
        "cy belongs to sam, and sam has not connected a Google account. "
        "Nothing was used and nobody was asked. Tell sam to connect it on the "
        "Connections page of the hive site, then try again.")
    assert linkedin.status_code == 403
    assert "has not connected a LinkedIn account" in linkedin.json()["detail"]
    assert built == []


async def test_a_mind_of_a_person_who_is_not_an_administrator_is_refused_every_tool_that_is_not_their_own_account(
        db_conn: RawSQL) -> None:
    """erin has connected Google and LinkedIn and is no administrator. Her
    mind is refused the machine's containers, the browser, text messages, local
    models and training, whatever she has connected. Opening her own
    accounts must not open any of these. (daniel's mind is not called on
    them: for an administrator they would run, and the machine's containers
    are not ours to touch from a test.)"""
    _, bo = await _two_people()
    _, client = await an_app()
    closed = [
        ("GET", "/docker/containers"), ("GET", "/docker/status?path=/x"),
        ("POST", "/docker/restart"), ("GET", "/browser/content"),
        ("POST", "/browser/navigate"), ("POST", "/sms/send"),
        ("GET", "/ollama/models"), ("POST", "/ollama/chat"),
        ("GET", "/training/status"), ("POST", "/schema/request-new-type"),
        ("GET", "/sms/inbound/enabled"),
        ("POST", "/docker/mind-renames/reserve"),
        ("GET", "/docker/mind-renames/x"),
    ]
    with google():
        refused = {path: (await client.request(
            method, path, json={}, headers=bearer(bo))) for method, path in closed}

    assert {p: r.status_code for p, r in refused.items()} == {p: 403 for _, p in closed}
    assert all("is not an administrator, so this tool is closed to erin's minds"
               in r.json()["detail"] for r in refused.values())


async def test_the_second_persons_mind_asking_for_approval_is_announced_to_the_second_person_and_not_to_the_first(
        db_conn: RawSQL, held: None) -> None:
    """From end to end: erin's mind asks to send a mail on erin's Google.
    The notice is there for erin's mind's own bot, in erin's chat; daniel's
    mind's bot is handed nothing and daniel's chat is not where it goes. erin
    says yes on the site as herself, and the mail goes out on erin's account,
    never daniel's."""
    ada, bo = await _two_people()
    now = time.time()
    for mind, chat, person in (("ada", "111", "daniel"), ("bo", "222", "erin")):
        await core.upsert_claim(mind_id=f"{mind}-id", surface="telegram",
                                claimed_ref=chat, claimed_at=now)
        await broker_ops.link_surface_account(
            surface="telegram", account_ref=chat, username=person,
            linked_at=now)
    erin = await generate_person_key("erin")
    _, client = await an_app()
    send = {"to": "friend@example.test", "subject": "hi", "body": "hello"}
    with google() as (built, service):
        call = asyncio.create_task(
            client.post("/gmail/send", json=send, headers=bearer(bo)))
        request_id = await the_waiting_request(5.0)
        for _ in range(200):
            row = await store.request(request_id)
            if row and row.get("announce_state") is not None:
                break
            await asyncio.sleep(0.025)
        chat_of_bo = (await store.announcement_chat("bo"))["chat_ref"]
        at = int(time.time())
        for_ada = await tools.claim_announcements("ada", at)
        for_bo = await tools.claim_announcements("bo", at)
        decided = await client.post(f"/hitl/{request_id}/respond",
                                    json={"action": "approve"},
                                    headers=bearer(erin))
        sent = await asyncio.wait_for(call, 5)

    assert chat_of_bo == "222"
    assert for_ada == []
    assert [n["id"] for n in for_bo] == [request_id]
    assert "Requested by: bo" in for_bo[0]["announce_text"]
    assert decided.status_code == 200 and decided.json()["decided_by"] == "erin"
    assert sent.status_code == 200
    assert built == [ERINS]


async def test_a_mind_is_refused_when_its_owner_is_switched_off_or_the_connection_has_stopped(
        db_conn: RawSQL) -> None:
    """erin's mind is refused in words when erin's account is switched off, and
    when her Google connection is marked stopped; neither is answered from
    another account."""
    _, bo = await _two_people()
    _, client = await an_app()
    pid = await a_person("erin")
    with google() as (built, _service):
        await tools.break_connection(
            (await tools.connection(pid, "gmail"))["id"], 1, "Google refused to renew it")
        stopped = await client.get("/gmail/messages?query=x", headers=bearer(bo))
        await connect_accounts("erin", ("gmail",), google=a_google_signin(access=ERINS))
        user = next(u for u in await core.list_users() if u["username"] == "erin")
        await core.update_user(user["id"], disabled_at=int(time.time()))
        off = await client.get("/gmail/messages?query=x", headers=bearer(bo))

    assert stopped.status_code == 403
    assert "connection has stopped working: Google refused to renew it" in stopped.json()["detail"]
    assert off.status_code == 403
    assert "switched off or removed" in off.json()["detail"]
    assert built == []


async def test_a_yes_given_after_the_account_was_connected_again_runs_nothing_and_says_why(
        db_conn: RawSQL, held: None) -> None:
    """erin's mail waits for her yes; she disconnects and connects Google
    again; her yes is then for an account that is gone. Nothing is sent, and
    the mind is told the account changed, not that erin said no."""
    _, bo = await _two_people()
    erin = await generate_person_key("erin")
    _, client = await an_app()
    send = {"to": "a@example.test", "subject": "s", "body": "b"}
    with google() as (built, service):
        call = asyncio.create_task(client.post("/gmail/send", json=send, headers=bearer(bo)))
        request_id = await the_waiting_request(5.0)
        await connect_accounts("erin", ("gmail",), google=a_google_signin(access="again"))
        await client.post(f"/hitl/{request_id}/respond", json={"action": "approve"},
                          headers=bearer(erin))
        reply = await asyncio.wait_for(call, 5)

    assert reply.status_code == 403
    assert "connection changed while this request waited" in reply.json()["detail"]
    assert built == []
