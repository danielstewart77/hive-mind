"""A mind's own bot collects the approval notices for that mind, and only that
mind (feature 981, story 973).

The gateway sends nothing to Telegram and holds no bot's token, so it hands
the notice to the bot that does. These drive the real routes on the scratch
database with a mind's own key, the way the bot presents it.
"""
from __future__ import annotations

import asyncio
import importlib
import time

import pytest
from fastapi.testclient import TestClient

from comms_broker_pg import (  # noqa: F401 - fixtures
    admin_person_key, broker_db, execute, fetch, mind_key, put_mind,
    scratch_dsn,
)

BO_KEY = "bo-own-key-0123456789"  # secret-guard: allow
ADA_KEY = "ada-own-key-0123456789"  # secret-guard: allow


def _run(coro):
    return asyncio.run(coro)


async def _setup(*, bo_claims_chat: bool) -> None:
    await put_mind("m-ada", "ada", owner="daniel")
    await put_mind("m-bo", "bo", owner="erin")
    for mind, chat, person in (("m-ada", "111", "daniel"), ("m-bo", "222", "erin")):
        if mind == "m-bo" and not bo_claims_chat:
            continue
        await execute(
            "INSERT INTO core.surface_claims (mind_id, surface, claimed_ref, "
            "claimed_at) VALUES ($1, 'telegram', $2, 0)", mind, chat)
        await execute(
            "INSERT INTO core.surface_accounts (surface, account_ref, "
            "username, linked_at) VALUES ('telegram', $1, $2, 0)", chat, person)
    now = int(time.time())
    for rid, mind in (("rq-ada", "ada"), ("rq-bo", "bo")):
        await execute(
            "INSERT INTO tools.hitl_requests (id, tool_name, caller_mind, "
            "created_at, expires_at, announce_state, announce_text) "
            "VALUES ($1, 'gmail_send_email', $2, $3, $4, 'queued', $5)",
            rid, mind, now, now + 300, f"notice for {mind}")


@pytest.fixture
def world(monkeypatch, broker_db):
    _run(execute("DELETE FROM tools.hitl_requests WHERE id IN ('rq-ada','rq-bo')"))
    admin_person_key("admin-bearer")
    mind_key(BO_KEY, holder="bo", username="erin")
    mind_key(ADA_KEY, holder="ada", username="daniel")

    from comms import server as server_module

    importlib.reload(server_module)

    def make(*, bo_claims_chat=True):
        _run(_setup(bo_claims_chat=bo_claims_chat))
        return TestClient(server_module.app)

    yield make
    _run(execute("DELETE FROM tools.hitl_requests WHERE id IN ('rq-ada','rq-bo')"))


def _as(key):
    return {"Authorization": f"Bearer {key}"}


def test_a_mind_collects_the_notice_of_its_own_request_for_its_owners_chat_and_no_one_elses(world):
    with world() as client:
        bo = client.get("/minds/bo/announcements", headers=_as(BO_KEY))
        ada = client.get("/minds/ada/announcements", headers=_as(ADA_KEY))

    assert bo.status_code == 200
    assert bo.json() == [{"request_id": "rq-bo", "chat_id": "222",
                          "text": "notice for bo"}]
    assert ada.json() == [{"request_id": "rq-ada", "chat_id": "111",
                           "text": "notice for ada"}]


def test_a_mind_is_refused_another_minds_notices(world):
    with world() as client:
        stolen = client.get("/minds/ada/announcements", headers=_as(BO_KEY))
        waiting = _run(fetch(
            "SELECT announce_state FROM tools.hitl_requests WHERE id = 'rq-ada'"))

    assert stolen.status_code == 404
    assert waiting == [{"announce_state": "queued"}]


def test_only_the_minds_own_key_takes_its_waiting_notices_and_reports_on_them(world):
    """Another mind's key, the owner's own key, an administrator's key and a
    service's key are each refused, and the notice stays waiting."""
    from comms_broker_pg import service_key, mind_key as _mind_key
    from comms import user_access

    service_key("svc-bearer-0123456789")  # secret-guard: allow
    erin = "erin-person-key-0123456789"  # secret-guard: allow
    _run(execute("INSERT INTO core.users (username, password_hash, created_at) "
                 "VALUES ('erin', 'x', 0) ON CONFLICT DO NOTHING"))
    _run(execute("INSERT INTO core.credentials (holder, username, role, token_sha, "
                 "created_at) VALUES ('erin', 'erin', $1, $2, 0) ON CONFLICT DO NOTHING",
                 user_access.USER_KEY, user_access.digest(erin)))
    refused = {}
    with world() as client:
        for who, key in (("another mind", ADA_KEY), ("its owner", erin),
                         ("an administrator", "admin-bearer"),
                         ("a service", "svc-bearer-0123456789"),  # secret-guard: allow
                         ("no key", "")):
            got = client.get("/minds/bo/announcements", headers=_as(key))
            sent = client.post("/minds/bo/announcements/rq-bo/result",
                               headers=_as(key), json={"delivered": True})
            refused[who] = (got.status_code, sent.status_code)
        waiting = _run(fetch(
            "SELECT announce_state FROM tools.hitl_requests WHERE id = 'rq-bo'"))
        own = client.get("/minds/bo/announcements", headers=_as(BO_KEY))

    assert all(a in (401, 404) and b in (401, 404) for a, b in refused.values()), refused
    assert waiting == [{"announce_state": "queued"}]
    assert own.status_code == 200 and len(own.json()) == 1


def test_a_notice_is_handed_out_once(world):
    with world() as client:
        first = client.get("/minds/bo/announcements", headers=_as(BO_KEY)).json()
        again = client.get("/minds/bo/announcements", headers=_as(BO_KEY)).json()

    assert len(first) == 1 and again == []


def test_a_notice_with_no_chat_to_go_to_is_settled_as_not_delivered_with_the_reason_and_not_handed_out(world):
    with world(bo_claims_chat=False) as client:
        got = client.get("/minds/bo/announcements", headers=_as(BO_KEY)).json()
        row = _run(fetch(
            "SELECT announce_state, announce_detail FROM tools.hitl_requests "
            "WHERE id = 'rq-bo'"))[0]

    assert got == []
    assert row["announce_state"] == "failed"
    assert "bo's telegram bot has not been opened by erin" in row["announce_detail"]


def test_the_bots_report_of_a_refused_send_is_recorded_with_its_reason(world):
    with world() as client:
        client.get("/minds/bo/announcements", headers=_as(BO_KEY))
        reported = client.post(
            "/minds/bo/announcements/rq-bo/result", headers=_as(BO_KEY),
            json={"delivered": False,
                  "detail": "Telegram refused it: Forbidden: bot was blocked by the user"})
        row = _run(fetch(
            "SELECT announce_state, announce_detail FROM tools.hitl_requests "
            "WHERE id = 'rq-bo'"))[0]

    assert reported.json() == {"settled": True}
    assert row["announce_state"] == "failed"
    assert "blocked by the user" in row["announce_detail"]


def test_a_mind_cannot_report_on_another_minds_notice(world):
    with world() as client:
        client.get("/minds/ada/announcements", headers=_as(ADA_KEY))
        refused = client.post(
            "/minds/ada/announcements/rq-ada/result", headers=_as(BO_KEY),
            json={"delivered": True})
        row = _run(fetch(
            "SELECT announce_state FROM tools.hitl_requests WHERE id = 'rq-ada'"))[0]

    assert refused.status_code == 404
    assert row["announce_state"] == "sending"


def test_a_notice_taken_when_the_chat_lookup_fails_is_settled_as_not_delivered_and_not_left_taken(world, monkeypatch):
    from hive_data import broker_ops

    async def _database_down(*_a, **_k):
        raise ConnectionError("lookup down")

    with world() as client:
        monkeypatch.setattr(broker_ops, "announcement_chat", _database_down)
        got = client.get("/minds/bo/announcements", headers=_as(BO_KEY))
        row = _run(fetch(
            "SELECT announce_state, announce_detail FROM tools.hitl_requests "
            "WHERE id = 'rq-bo'"))[0]

    assert got.status_code == 200 and got.json() == []
    assert row["announce_state"] == "failed"
    assert "ConnectionError" in row["announce_detail"]
