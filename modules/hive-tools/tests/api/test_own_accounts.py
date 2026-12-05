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


async def test_a_renewal_whose_new_token_could_not_be_saved_stops_the_connection_in_words(
        db_conn: RawSQL) -> None:
    """LinkedIn hands back a new renewal token and spends the old one. If the
    hive cannot save the new one, the connection is marked stopped with that
    reason, so the person's page and the mind say so instead of "try again"."""
    import json


    ids = await connect_accounts("erin", ("linkedin",))
    pid = await _person_id("erin")

    async def renew(row):
        info = json.loads(row["token"])
        return json.dumps({**info, "refresh_token": "the-new-one"})

    async def cannot_save(*_a, **_k):
        raise OSError("database went away")

    with patch.object(tools, "refresh_connection", cannot_save):
        with pytest.raises(store.ConnectionStopped) as stopped:
            await store.renewed_connection(
                pid, "linkedin", lambda row: False, renew)

    row = await tools.connection(pid, "linkedin")
    assert "could not save the new sign-in" in str(stopped.value)
    assert row["broken_at"] is not None
    assert "could not save the new sign-in" in row["broken_reason"]
    assert ids["linkedin"] == row["id"]


async def test_a_renewal_that_finds_the_account_disconnected_does_not_let_the_call_run(
        db_conn: RawSQL) -> None:
    """erin disconnects while a renewal of her sign-in is under way. The renewal
    keeps nothing, and the call that waited on it is not given a sign-in."""
    await connect_accounts("erin", ("gmail",))
    pid = await _person_id("erin")

    async def renew_while_disconnecting(row):
        await tools.remove_connection(pid, "gmail")
        return row["token"]

    got = await store.renewed_connection(
        pid, "gmail", lambda row: False, renew_while_disconnecting)

    assert got is None
    assert await tools.connection(pid, "gmail") is None


async def _person_id(username: str) -> int:
    return int((await core.get_user(username))["id"])


def test_a_google_renewal_gives_up_on_google_after_the_time_allowed() -> None:
    """A Google that hangs must not hold the renewal's lock and database
    connection for google-auth's two minutes: the transport used for a renewal
    carries the tools' own limit."""
    import connections

    seen: dict = {}

    class Session:
        def close(self): ...

        def request(self, method, url, **kwargs):
            seen.update(kwargs)
            raise OSError("stopped here: nothing leaves this machine")

    transport = connections.timed_request(Session())
    with pytest.raises(Exception):
        transport("https://token.invalid/", method="POST", body=b"")

    assert seen["timeout"] == connections.RENEW_SECONDS


async def test_a_renewal_whose_commit_fails_after_the_token_rotated_stops_the_connection_in_words(
        db_conn: RawSQL) -> None:
    """The new renewal token was written but the commit failed: the old one is
    spent and the new one is gone, so the connection stops with that reason."""
    import json

    await connect_accounts("erin", ("linkedin",))
    pid = await _person_id("erin")

    async def renew(row):
        return json.dumps({**json.loads(row["token"]), "refresh_token": "the-new-one"})

    real = store.transaction

    class FailingCommit(real):
        async def __aexit__(self, et, ev, tb):
            await super().__aexit__(et, ev, tb)
            if et is None:
                raise OSError("commit failed")

    with patch.object(store, "transaction", FailingCommit):
        with pytest.raises(store.ConnectionStopped) as stopped:
            await store.renewed_connection(pid, "linkedin", lambda row: False, renew)

    assert "could not save the new sign-in" in str(stopped.value)
    assert (await tools.connection(pid, "linkedin"))["broken_at"] is not None


def _linkedin_answers(status: int, body):
    """LinkedIn's end of the wire: the one place the process stops being ours."""
    import httpx

    real = httpx.AsyncClient

    def handler(request):
        if isinstance(body, (dict, list)):
            return httpx.Response(status, json=body)
        return httpx.Response(status, content=body)

    def make(*a, **k):
        return real(*a, transport=httpx.MockTransport(handler), **k)

    return patch("httpx.AsyncClient", make)


async def _renew_linkedin_with(status: int, body) -> str:
    import json

    import connections

    row = {"token": json.dumps({
        "access_token": "old", "refresh_token": "R1", "client_id": "c",
        "client_secret": "s", "expires_at": 0})}
    with _linkedin_answers(status, body):
        return await connections.renew_linkedin(row)


async def test_a_linkedin_answer_that_spent_the_old_token_but_cannot_be_used_stops_the_connection() -> None:
    import connections

    with pytest.raises(store.ConnectionStopped) as stopped:
        await _renew_linkedin_with(200, {"access_token": None, "refresh_token": "R2"})
    assert "could not be read" in str(stopped.value)


async def test_a_linkedin_answer_that_cannot_be_used_and_kept_the_old_token_is_only_unreachable() -> None:
    import connections

    for body in ({"refresh_token": "R1"}, b"not json at all"):
        with pytest.raises(connections.Unreachable):
            await _renew_linkedin_with(200, body)


async def test_a_linkedin_answer_with_a_usable_sign_in_is_kept_with_its_new_renewal_token() -> None:
    import json

    kept = json.loads(await _renew_linkedin_with(
        200, {"access_token": "new", "refresh_token": "R2", "expires_in": 3600}))
    assert (kept["access_token"], kept["refresh_token"]) == ("new", "R2")


async def test_a_commit_that_fails_on_a_renewal_that_kept_the_same_token_is_not_a_stop(
        db_conn: RawSQL) -> None:
    """Nothing was lost, so the failure goes on as it was and the connection
    is not marked stopped."""
    await connect_accounts("erin", ("gmail",))
    pid = await _person_id("erin")

    async def renew(row):
        return row["token"]

    real = store.transaction

    class FailingCommit(real):
        async def __aexit__(self, et, ev, tb):
            await super().__aexit__(et, ev, tb)
            if et is None:
                raise OSError("commit failed")

    with patch.object(store, "transaction", FailingCommit):
        with pytest.raises(OSError):
            await store.renewed_connection(pid, "gmail", lambda row: False, renew)

    assert (await tools.connection(pid, "gmail"))["broken_at"] is None


async def test_a_linkedin_answer_with_an_unreadable_lifetime_is_kept_for_a_short_while_not_thrown_away() -> None:
    import json
    import time

    for odd in (None, "x", 1e999, True, 0):
        body = {"access_token": "new", "refresh_token": "R2", "expires_in": odd}
        kept = json.loads(await _renew_linkedin_with(200, json.dumps(body)
                                                      .replace("Infinity", "1e999")))
        left = kept["expires_at"] - time.time()
        assert kept["access_token"] == "new" and kept["refresh_token"] == "R2"
        assert 3500 < left <= 3700


async def test_a_renewal_cancelled_after_the_token_rotated_still_stops_the_connection(
        db_conn: RawSQL) -> None:
    import asyncio
    import json

    await connect_accounts("erin", ("linkedin",))
    pid = await _person_id("erin")

    async def renew(row):
        return json.dumps({**json.loads(row["token"]), "refresh_token": "the-new-one"})

    async def cancelled(*_a, **_k):
        raise asyncio.CancelledError()

    with patch.object(tools, "refresh_connection", cancelled):
        with pytest.raises(asyncio.CancelledError):
            await store.renewed_connection(pid, "linkedin", lambda row: False, renew)

    row = await tools.connection(pid, "linkedin")
    assert "could not save the new sign-in" in row["broken_reason"]


async def test_a_renewal_that_cannot_even_mark_the_connection_stopped_still_tells_the_mind_why(
        db_conn: RawSQL) -> None:
    import json

    await connect_accounts("erin", ("linkedin",))
    pid = await _person_id("erin")

    async def renew(row):
        return json.dumps({**json.loads(row["token"]), "refresh_token": "the-new-one"})

    async def cannot_save(*_a, **_k):
        raise OSError("down")

    async def cannot_mark(*_a, **_k):
        raise OSError("down too")

    with patch.object(tools, "refresh_connection", cannot_save), \
            patch.object(store, "break_connection", cannot_mark):
        with pytest.raises(store.ConnectionStopped) as stopped:
            await store.renewed_connection(pid, "linkedin", lambda row: False, renew)

    assert "could not save the new sign-in" in str(stopped.value)


async def test_a_linkedin_lifetime_is_kept_between_two_minutes_and_sixty_days() -> None:
    import json
    import time

    for given, low, high in ((30, 100, 130), (5184000 * 10, 5183900, 5184100)):
        body = {"access_token": "new", "refresh_token": "R2", "expires_in": given}
        kept = json.loads(await _renew_linkedin_with(200, body))
        assert low < kept["expires_at"] - time.time() < high
