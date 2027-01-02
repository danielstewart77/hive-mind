"""A mind's own bot collects the notices of that mind's changes to the
hive-wide rules, in the same collection as its approval notices (feature
1166, story 1169).

The memory store writes the notice on the change's row; the gateway hands it
once to the bot of the mind that made the change, for the chat that mind's
owner opened, and the bot's report settles it. These drive the real routes
on the scratch database with a mind's own key, the way the bot presents it.
"""
from __future__ import annotations

import asyncio
import importlib
import time

import pytest
from fastapi.testclient import TestClient

from comms_broker_pg import (  # noqa: F401 - fixtures
    admin_person_key, broker_db, execute, fetch, fetchval, mind_key, put_mind,
    scratch_dsn,
)

BO_KEY = "bo-own-key-0123456789"  # secret-guard: allow
ADA_KEY = "ada-own-key-0123456789"  # secret-guard: allow

_TABLES = ("memory.shared_rule_changes", "tools.hitl_requests")


def _run(coro):
    return asyncio.run(coro)


async def _change(mind: str, text: str, *, state: str | None = "queued",
                  at: float | None = None, taken_at: float | None = None) -> int:
    """One row of the record as the memory store leaves it."""
    return await fetchval(
        "INSERT INTO memory.shared_rule_changes (memory_id, mind_id, kind, "
        "after_content, at, announce_state, announce_text, announce_taken_at) "
        "VALUES (7, $1, 'added', 'wording', $2, $3, $4, $5) RETURNING id",
        mind, time.time() if at is None else at, state, text, taken_at)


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


async def _clear() -> None:
    for table in _TABLES:
        await execute(f"DELETE FROM {table}")


@pytest.fixture
def world(monkeypatch, broker_db):
    _run(_clear())
    admin_person_key("admin-bearer")
    mind_key(BO_KEY, holder="bo", username="erin")
    mind_key(ADA_KEY, holder="ada", username="daniel")

    from comms import server as server_module

    importlib.reload(server_module)

    def make(*, bo_claims_chat=True):
        _run(_setup(bo_claims_chat=bo_claims_chat))
        return TestClient(server_module.app)

    yield make
    _run(_clear())


def _as(key):
    return {"Authorization": f"Bearer {key}"}


def _row(change_id: int) -> dict:
    return _run(fetch(
        "SELECT announce_state, announce_error, announced_at "
        "FROM memory.shared_rule_changes WHERE id = $1", change_id))[0]


def test_a_minds_bot_collects_the_notice_of_its_own_change_for_its_owners_chat_with_no_approval_waiting(world):
    with world() as client:
        bos = _run(_change("m-bo", "Bo added shared standing rule 7."))
        adas = _run(_change("m-ada", "Ada added shared standing rule 7."))
        got = client.get("/minds/bo/announcements", headers=_as(BO_KEY))

    assert got.status_code == 200
    assert got.json() == [{"request_id": f"shared-rule-change-{bos}",
                           "chat_id": "222",
                           "text": "Bo added shared standing rule 7."}]
    assert _row(bos)["announce_state"] == "sending"
    assert _row(adas)["announce_state"] == "queued"


def test_a_rule_notice_and_an_approval_notice_come_in_the_same_collection(world):
    now = int(time.time())
    with world() as client:
        _run(execute(
            "INSERT INTO tools.hitl_requests (id, tool_name, caller_mind, "
            "created_at, expires_at, announce_state, announce_text) "
            "VALUES ('rq-bo', 'gmail_send_email', 'bo', $1, $2, 'queued', "
            "'notice for bo')", now, now + 300))
        change = _run(_change("m-bo", "Bo changed shared standing rule 7."))
        got = client.get("/minds/bo/announcements", headers=_as(BO_KEY)).json()

    assert got == [
        {"request_id": "rq-bo", "chat_id": "222", "text": "notice for bo"},
        {"request_id": f"shared-rule-change-{change}", "chat_id": "222",
         "text": "Bo changed shared standing rule 7."}]


def test_an_approval_notice_is_still_handed_out_when_the_rule_notices_cannot_be_read(world, monkeypatch):
    from hive_data import shared_rules
    from hive_data.errors import Unreachable

    async def _down(*_a, **_k):
        raise Unreachable("the record cannot be read")

    now = int(time.time())
    with world() as client:
        _run(execute(
            "INSERT INTO tools.hitl_requests (id, tool_name, caller_mind, "
            "created_at, expires_at, announce_state, announce_text) "
            "VALUES ('rq-bo', 'gmail_send_email', 'bo', $1, $2, 'queued', "
            "'notice for bo')", now, now + 300))
        change = _run(_change("m-bo", "Bo changed shared standing rule 7."))
        monkeypatch.setattr(shared_rules, "claim_notices", _down)
        got = client.get("/minds/bo/announcements", headers=_as(BO_KEY))

    assert got.status_code == 200
    assert got.json() == [
        {"request_id": "rq-bo", "chat_id": "222", "text": "notice for bo"}]
    assert _row(change)["announce_state"] == "queued"


def test_a_rule_notice_is_handed_out_once_and_a_row_nobody_put_up_never(world):
    with world() as client:
        _run(_change("m-bo", "Bo added shared standing rule 7."))
        old = _run(_change("m-bo", "from before the notice moved", state=None))
        first = client.get("/minds/bo/announcements", headers=_as(BO_KEY)).json()
        again = client.get("/minds/bo/announcements", headers=_as(BO_KEY)).json()

    assert len(first) == 1 and again == []
    assert _row(old)["announce_state"] is None


def test_a_mind_is_refused_another_minds_rule_notices(world):
    with world() as client:
        adas = _run(_change("m-ada", "Ada added shared standing rule 7."))
        stolen = client.get("/minds/ada/announcements", headers=_as(BO_KEY))
        own = client.get("/minds/bo/announcements", headers=_as(BO_KEY))

    assert stolen.status_code == 404
    assert own.json() == []
    assert _row(adas)["announce_state"] == "queued"


def test_a_rule_notice_with_no_chat_to_go_to_is_settled_as_not_delivered_with_the_reason_and_not_handed_out(world):
    with world(bo_claims_chat=False) as client:
        change = _run(_change("m-bo", "Bo added shared standing rule 7."))
        got = client.get("/minds/bo/announcements", headers=_as(BO_KEY)).json()

    assert got == []
    row = _row(change)
    assert row["announce_state"] == "failed"
    assert "bo's telegram bot has not been opened by erin" in row["announce_error"]


def test_the_bots_report_settles_a_rule_notice_delivered_or_refused_with_its_reason(world):
    with world() as client:
        sent = _run(_change("m-bo", "Bo added shared standing rule 7."))
        refused = _run(_change("m-bo", "Bo deleted shared standing rule 7."))
        client.get("/minds/bo/announcements", headers=_as(BO_KEY))
        before = time.time()
        delivered = client.post(
            f"/minds/bo/announcements/shared-rule-change-{sent}/result",
            headers=_as(BO_KEY), json={"delivered": True})
        failed = client.post(
            f"/minds/bo/announcements/shared-rule-change-{refused}/result",
            headers=_as(BO_KEY),
            json={"delivered": False,
                  "detail": "Telegram refused it: Forbidden: bot was blocked "
                            "by the user in chat 222"})

    assert delivered.json() == {"settled": True}
    assert failed.json() == {"settled": True}
    ok, bad = _row(sent), _row(refused)
    assert ok["announce_state"] == "delivered" and ok["announce_error"] is None
    assert ok["announced_at"] >= before
    assert bad["announce_state"] == "failed" and bad["announced_at"] is None
    assert "blocked by the user" in bad["announce_error"]
    assert "222" not in bad["announce_error"]


def test_a_mind_cannot_report_on_another_minds_rule_notice(world):
    with world() as client:
        adas = _run(_change("m-ada", "Ada added shared standing rule 7."))
        client.get("/minds/ada/announcements", headers=_as(ADA_KEY))
        as_ada = client.post(
            f"/minds/ada/announcements/shared-rule-change-{adas}/result",
            headers=_as(BO_KEY), json={"delivered": True})
        as_itself = client.post(
            f"/minds/bo/announcements/shared-rule-change-{adas}/result",
            headers=_as(BO_KEY), json={"delivered": True})

        as_itself_refused = client.post(
            f"/minds/bo/announcements/shared-rule-change-{adas}/result",
            headers=_as(BO_KEY),
            json={"delivered": False, "detail": "made up"})

    assert as_ada.status_code == 404
    assert as_itself.json() == {"settled": False}
    assert as_itself_refused.json() == {"settled": False}
    row = _row(adas)
    assert (row["announce_state"], row["announce_error"]) == ("sending", None)


def test_a_mind_cannot_call_its_own_notice_delivered_before_its_bot_has_taken_it(world):
    with world() as client:
        change = _run(_change("m-bo", "Bo added shared standing rule 7."))
        claimed = client.post(
            f"/minds/bo/announcements/shared-rule-change-{change}/result",
            headers=_as(BO_KEY), json={"delivered": True})
        got = client.get("/minds/bo/announcements", headers=_as(BO_KEY)).json()

    assert claimed.json() == {"settled": False}
    assert [item["request_id"] for item in got] == [f"shared-rule-change-{change}"]


def test_any_minds_collection_records_a_notice_a_bot_took_and_never_reported_on(world):
    with world() as client:
        stuck = _run(_change("m-ada", "Ada added shared standing rule 7.",
                             state="sending", taken_at=time.time() - 61))
        fresh = _run(_change("m-ada", "Ada changed shared standing rule 7.",
                             state="sending", taken_at=time.time() - 5))
        client.get("/minds/bo/announcements", headers=_as(BO_KEY))

    row = _row(stuck)
    assert row["announce_state"] == "unconfirmed"
    assert "did not say within 60 seconds" in row["announce_error"]
    assert _row(fresh)["announce_state"] == "sending"


def test_a_report_shaped_like_a_rule_notice_and_naming_none_settles_nothing(world):
    now = int(time.time())
    with world() as client:
        # An approval request whose id a careless match would take for it.
        _run(execute(
            "INSERT INTO tools.hitl_requests (id, tool_name, caller_mind, "
            "created_at, expires_at, announce_state, announce_text) "
            "VALUES ('shared-rule-change-abc', 'gmail_send_email', 'bo', $1, "
            "$2, 'sending', 'notice for bo')", now, now + 300))
        answers = [client.post(
            f"/minds/bo/announcements/{bad}/result", headers=_as(BO_KEY),
            json={"delivered": True})
            for bad in ("shared-rule-change-abc", "shared-rule-change--5",
                        "shared-rule-change-99999999999999999999")]
        approval = _run(fetch(
            "SELECT announce_state FROM tools.hitl_requests "
            "WHERE id = 'shared-rule-change-abc'"))

    assert [(a.status_code, a.json()) for a in answers] == [
        (200, {"settled": False})] * 3
    assert approval == [{"announce_state": "sending"}]


def test_a_rule_notice_taken_when_the_chat_lookup_fails_is_settled_as_not_delivered_and_not_left_taken(world, monkeypatch):
    from hive_data import broker_ops

    async def _database_down(*_a, **_k):
        raise ConnectionError("lookup down")

    with world() as client:
        change = _run(_change("m-bo", "Bo added shared standing rule 7."))
        monkeypatch.setattr(broker_ops, "announcement_chat", _database_down)
        got = client.get("/minds/bo/announcements", headers=_as(BO_KEY))

    assert got.status_code == 200 and got.json() == []
    row = _row(change)
    assert row["announce_state"] == "failed"
    assert "ConnectionError" in row["announce_error"]
