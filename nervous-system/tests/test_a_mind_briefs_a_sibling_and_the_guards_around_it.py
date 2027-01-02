"""The gateway's sibling-brief rule and the guards around it, re-review 887.

Five behaviours this review left untested, driven through the real gateway
routes on a scratch database; the session manager's own actions are replaced
where the process stops being ours.

J9 — the *allowed* half of the sibling rule (feature 818, Daniel on
22 November 2026: any mind may brief another mind of the same user with its
own credential): a mind's key messages and watches a sibling's conversation.
Every refusal in the sibling file is the other half; this is the half that
had no test that would catch it breaking.

Minor 8 — the sibling-open 422 (a brief carries no prompt, directories or
model), the `/prune` narrowing (a mind's key ends its own mind's
conversations only), and the message stream's cut on a revoked key. Minor 9
rides the last: the cut is said, not swallowed.
"""
from __future__ import annotations

import asyncio
import importlib
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from comms_broker_pg import admin_person_key, mind_key  # noqa: F401
from comms_pg_fixture import (  # noqa: F401 - fixtures
    comms_db, register_mind, scratch_dsn, seed_session,
)

ALPHA, BETA, OTHER = "alpha", "beta", "other"
ALPHA_KEY = "alpha-mind-key-for-887-gateway-guards"  # secret-guard: allow
BETA_KEY = "beta-mind-key-for-887-gateway-guards"  # secret-guard: allow
OTHER_KEY = "other-mind-key-for-887-gateway-guards"  # secret-guard: allow


@pytest.fixture()
def gateway(monkeypatch, comms_db):  # noqa: F811
    admin_person_key("admin-key-for-887-gateway-guards")
    mind_key(ALPHA_KEY, holder=ALPHA, username="daniel")
    mind_key(BETA_KEY, holder=BETA, username="daniel")
    mind_key(OTHER_KEY, holder=OTHER, username="sloan")
    from comms import server

    importlib.reload(server)
    with TestClient(server.app) as http:
        async def seed() -> None:
            await register_mind(ALPHA, owner="daniel")
            await register_mind(BETA, owner="daniel")
            await register_mind(OTHER, owner="sloan")
            # Two conversations of one owner, on one surface, unbound: the
            # prune and brief tests read them straight off the manager.
            await seed_session("alpha-session", surface="web", surface_id="u1",
                               mind_id=ALPHA)
            await seed_session("beta-session", surface="web", surface_id="u1",
                               mind_id=BETA)
        http.portal.call(seed)
        yield http, server


def _as(key: str) -> dict:
    return {"Authorization": f"Bearer {key}"}


#: A sign-in that never ends, so a stream runs its turn to the end and is cut
#: by nothing — the sibling brief is the thing under test, not the cut.
async def _never_ends(_caller) -> None:
    await asyncio.Event().wait()


# ---- J9: the allowed half of the sibling rule -----------------------------


def test_a_mind_can_brief_a_sibling_by_message(gateway):
    http, server = gateway

    async def events(_session_id, _content, images=None, goal_rounds=None):
        yield {"type": "token", "content": "BRIEF-OK"}

    with patch.object(server.user_access, "watch_sign_in", _never_ends), \
            patch.object(server.session_mgr, "send_message", events):
        made = http.post("/sessions/beta-session/message",
                         headers=_as(ALPHA_KEY), json={"content": "a brief"})
    assert made.status_code == 200, made.text
    assert "BRIEF-OK" in made.text

    # The rule stops at the same owner: another person's mind is not a
    # sibling, and the brief is refused as an absent conversation.
    with patch.object(server.user_access, "watch_sign_in", _never_ends), \
            patch.object(server.session_mgr, "send_message", events):
        foreign = http.post("/sessions/beta-session/message",
                            headers=_as(OTHER_KEY), json={"content": "a brief"})
    assert foreign.status_code == 404, foreign.text


def test_a_mind_can_watch_a_sibling_session(gateway):
    http, server = gateway
    watch = {"watch_id": "w-1", "session_id": "beta-session"}

    with patch.object(server.session_mgr, "ask_watch",
                      new=AsyncMock(return_value=watch)):
        made = http.post("/sessions/beta-session/watch",
                         headers=_as(ALPHA_KEY),
                         json={"sender_session_id": "alpha-session",
                               "task": "wait"})
    assert made.status_code == 200, made.text
    assert made.json() == watch

    # Another owner's mind is not a sibling: refused as an absent
    # conversation, before the sender is even read.
    with patch.object(server.session_mgr, "ask_watch",
                      new=AsyncMock(return_value=watch)):
        foreign = http.post("/sessions/beta-session/watch",
                            headers=_as(OTHER_KEY),
                            json={"sender_session_id": "alpha-session",
                                  "task": "wait"})
    assert foreign.status_code == 404, foreign.text


# ---- Minor 8: the sibling-open 422 ----------------------------------------


def test_a_mind_cannot_brief_a_sibling_carrying_its_own_settings(gateway):
    http, server = gateway
    made_answer = {"id": "fresh", "status": "running"}

    # A brief is the conversation and nothing else: a mind opening a
    # sibling's conversation may not carry a prompt, directories or a model.
    with patch.object(server.session_mgr, "create_session",
                      new=AsyncMock(return_value=dict(made_answer))) as created:
        refused = http.post("/sessions", headers=_as(ALPHA_KEY), json={
            "mind_id": BETA, "surface": "web", "surface_id": "u1",
            "client_ref": "free-ref", "surface_prompt": "my own prompt"})
    assert refused.status_code == 422, refused.text
    assert "the sibling's own settings stand" in refused.json()["error"]
    assert created.await_count == 0

    # The same brief with no settings of its own still opens the sibling.
    with patch.object(server.session_mgr, "create_session",
                      new=AsyncMock(return_value=dict(made_answer))) as created:
        made = http.post("/sessions", headers=_as(ALPHA_KEY), json={
            "mind_id": BETA, "surface": "web", "surface_id": "u1",
            "client_ref": "free-ref-2"})
    assert made.status_code == 200, made.text
    assert created.await_count == 1

    # And a mind's own conversation is its own settings to choose.
    with patch.object(server.session_mgr, "create_session",
                      new=AsyncMock(return_value=dict(made_answer))) as created:
        own = http.post("/sessions", headers=_as(ALPHA_KEY), json={
            "mind_id": ALPHA, "surface": "web", "surface_id": "u1",
            "client_ref": "free-ref-3", "surface_prompt": "mine"})
    assert own.status_code == 200, own.text
    assert created.await_count == 1


# ---- Minor 8: the /prune narrowing ----------------------------------------


def test_a_minds_prune_ends_only_its_own_minds_conversations(gateway):
    http, server = gateway
    killed: list[str] = []

    async def kill(session_id):
        killed.append(session_id)
        return {"killed": session_id}

    with patch.object(server.session_mgr, "kill_session", kill):
        answer = http.post("/command", headers=_as(ALPHA_KEY), json={
            "content": "/prune", "surface": "web", "surface_id": "u1",
            "client_ref": "prune-ref", "mind_id": ALPHA})
    assert answer.status_code == 200, answer.text
    # Alpha's own conversation ends; Beta's — the same owner's other mind —
    # is not Alpha's to end, and survives. Without the narrowing the owner's
    # every mind's conversations end from one compromised box.
    assert answer.json()["killed"] == ["alpha-session"]
    assert killed == ["alpha-session"]


# ---- Minor 8 + Minor 9: the message stream's cut on a revoked key ---------


def test_a_message_stream_cut_by_a_revoked_key_says_so(gateway):
    http, server = gateway

    def _ended_key(_caller):
        # A sign-in that has already ended: the stream's race against it cuts
        # before the turn's first event is delivered.
        future = asyncio.get_running_loop().create_future()
        future.set_result(None)
        return future

    async def events(_session_id, _content, images=None, goal_rounds=None):
        yield {"type": "token", "content": "MARKER"}

    with patch.object(server.user_access, "watch_sign_in", _ended_key), \
            patch.object(server.session_mgr, "send_message", events):
        response = http.post("/sessions/beta-session/message",
                             headers=_as(BETA_KEY), json={"content": "hi"})
    body = response.text
    # The turn's event is not delivered — the key ended — and the cut is
    # said, in the shape the stream's other errors carry, not swallowed into
    # a reply that stops mid-sentence (minor 9).
    assert "MARKER" not in body, body
    assert "is_error" in body, body
    assert "was cut off" in body, body

# ---- N6: a cut blames no revoked key when the watch itself failed ----------


def _failed_watch(_caller):
    """A sign-in watch that ends in an error: the gateway could not read
    the key's state, which says nothing about whether the key stands. The
    stream's race against it must not pass that off as a cut key."""
    future = asyncio.get_running_loop().create_future()
    future.set_exception(RuntimeError("the record could not be read"))
    return future


def test_a_message_stream_whose_watch_fails_does_not_blame_a_revoked_key(
        gateway, caplog):
    """Review 887, N6: both cuts read any end of the sign-in watch as a
    revoked key. When the watch ends in an error instead, the turn is still
    cut — the gateway cannot vouch for the key — but the frame says the
    truth, the real error is retrieved and logged where it will be seen,
    and never left to asyncio at garbage collection."""
    import logging

    http, server = gateway

    async def events(_session_id, _content, images=None, goal_rounds=None):
        yield {"type": "token", "content": "MARKER"}

    with caplog.at_level(logging.ERROR), \
            patch.object(server.user_access, "watch_sign_in", _failed_watch), \
            patch.object(server.session_mgr, "send_message", events):
        response = http.post("/sessions/beta-session/message",
                             headers=_as(BETA_KEY), json={"content": "hi"})
    body = response.text
    # The turn's event is not delivered, the cut is said — and it blames no
    # revoked key, because the key's state is what the gateway could not
    # read.
    assert "MARKER" not in body, body
    assert "is_error" in body, body
    assert "was cut off" not in body, body
    assert "could no longer follow" in body, body
    said = [r.getMessage() for r in caplog.records
            if "sign-in watch failed" in r.getMessage()]
    assert len(said) == 1, caplog.text
    assert "the record could not be read" in said[0], said
    assert "RuntimeError" in said[0], said


def test_an_events_stream_whose_watch_fails_does_not_blame_a_revoked_key(
        gateway, caplog):
    """Review 887, N6 on the observer stream: the same truth in the same
    shape, where minor 9's frame now speaks (N5)."""
    import logging

    http, server = gateway

    with caplog.at_level(logging.ERROR), \
            patch.object(server.user_access, "watch_sign_in", _failed_watch):
        response = http.get("/sessions/alpha-session/events",
                            headers=_as(ALPHA_KEY))
    body = response.text
    assert "was cut off" not in body, body
    assert "is_error" in body, body
    assert "could no longer follow" in body, body
    said = [r.getMessage() for r in caplog.records
            if "sign-in watch failed" in r.getMessage()]
    assert len(said) == 1, caplog.text
    assert "the record could not be read" in said[0], said
