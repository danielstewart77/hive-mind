"""A mind's key reaches another mind of the same owner only as a briefing.

Feature 834, requirement 2: a mind using its key cannot reach another mind's
conversations. Feature 818, Daniel on 22 November 2026: any mind may brief
another mind of the same user with its own credential, which is open, message,
read the answer, watch and delete. Everything else on a session of a sibling
(stop its turn, suspend it, move it, change its model, open its terminal) is
the sibling's own business. Driven through the real gateway routes on a
scratch database; only the session manager's own actions are replaced, where
the process stops being ours.
"""
from __future__ import annotations

import importlib
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from comms_broker_pg import admin_person_key, mind_key  # noqa: F401
from comms_pg_fixture import (  # noqa: F401 - fixtures
    comms_db, register_mind, scratch_dsn, seed_session,
)

ALPHA, BETA, OTHER = "alpha", "beta", "other"
ALPHA_KEY = "alpha-mind-key-for-sibling-tests"  # secret-guard: allow
BETA_KEY = "beta-mind-key-for-sibling-tests"  # secret-guard: allow


@pytest.fixture()
def gateway(monkeypatch, comms_db):  # noqa: F811
    admin_person_key("admin-key-for-sibling-tests")
    mind_key(ALPHA_KEY, holder=ALPHA, username="daniel")
    mind_key(BETA_KEY, holder=BETA, username="daniel")
    from comms import server

    importlib.reload(server)
    with TestClient(server.app) as http:
        async def seed() -> None:
            await register_mind(ALPHA, owner="daniel")
            await register_mind(BETA, owner="daniel")
            await seed_session("beta-session", surface="web", surface_id="u1",
                               mind_id=BETA, bind=("web", "bound-ref"))
        http.portal.call(seed)
        yield http, server


#: What a started remote control answers with: the route's own response shape.
_ANSWER = {"spawn_rc_process": {"url": "u", "session_id": "beta-session", "rc_pid": 1}}


def _as(key: str) -> dict:
    return {"Authorization": f"Bearer {key}"}


@pytest.mark.parametrize("method, path, body, action", [
    ("post", "/sessions/beta-session/interrupt", None, "interrupt_session"),
    ("post", "/sessions/beta-session/suspend", None, "suspend_session"),
    ("post", "/sessions/beta-session/resume",
     {"client_type": "web", "client_ref": "x"}, "resume_session"),
    ("post", "/sessions/beta-session/activate",
     {"client_type": "web", "client_ref": "x"}, "activate_session"),
    ("post", "/sessions/beta-session/model", {"model": "opus"}, "switch_model"),
    ("post", "/sessions/beta-session/remote-control", None, "spawn_rc_process"),
    ("delete", "/sessions/beta-session/remote-control", None, "kill_rc_process"),
])
def test_a_mind_key_cannot_act_on_a_siblings_session_beyond_briefing(
        gateway, method, path, body, action):
    http, server = gateway
    with patch.object(server.session_mgr, action, new=AsyncMock(return_value=_ANSWER.get(action, {}))) as acted:
        sibling = http.request(method.upper(), path, json=body, headers=_as(ALPHA_KEY))
        own = http.request(method.upper(), path, json=body, headers=_as(BETA_KEY))
    assert sibling.status_code == 404
    assert own.status_code == 200
    assert acted.await_count == 1  # the owner's mind only


def test_a_mind_key_cannot_open_a_siblings_terminal(gateway):
    http, _ = gateway
    with pytest.raises(WebSocketDisconnect):
        with http.websocket_connect(
                "/sessions/beta-session/attach", headers=_as(ALPHA_KEY)) as ws:
            ws.receive_bytes()


def test_a_mind_key_still_opens_its_own_minds_terminal(gateway):
    """The refusal above only says the connection drops. This is the other
    half (review 887, minor): the mind's own key reaches the route past the
    gate, and the drop it then sees is the route's own — the seeded mind is
    a dead address, so the bridge fails at the transport and answers with
    the route's unreachable code, not the gate's refusal code."""
    http, server = gateway

    async def adopt(_session_id):
        return {"client_ref": "bound-ref", "surface": "web", "surface_id": "u1"}

    with patch.object(server.session_mgr, "adopt_into_terminal", new=adopt):
        with pytest.raises(WebSocketDisconnect) as caught:
            with http.websocket_connect(
                    "/sessions/beta-session/attach", headers=_as(BETA_KEY)) as ws:
                ws.receive_bytes()
    assert caught.value.code == 1011  # the route's own: mind unreachable


def test_a_mind_key_still_reads_a_siblings_answer_to_a_briefing(gateway):
    http, server = gateway
    answer = {"state": "idle", "answer": "done"}
    with patch.object(server.session_mgr, "latest_answer",
                      new=AsyncMock(return_value=answer)):
        response = http.get("/sessions/beta-session/answer", headers=_as(ALPHA_KEY))
    assert response.status_code == 200
    assert response.json() == answer


@pytest.mark.parametrize("path, action", [
    ("/sessions/beta-session/interrupt", "interrupt_session"),
    ("/sessions/beta-session/suspend", "suspend_session"),
    ("/sessions/beta-session/resume", "resume_session"),
])
def test_an_operator_minds_key_may_stop_suspend_and_resume_a_siblings_session(
        gateway, path, action):
    """Skippy does this through the gateway today (stories 954 and 935)."""
    from hive_data import roles

    http, server = gateway

    async def make_alpha_operator() -> None:
        found = await roles.role_by_slug("operator")
        role = found or (await roles.create_role("Operator", slug="operator"))["row"]
        await roles.set_mind_roles(ALPHA, [role["id"]])

    http.portal.call(make_alpha_operator)
    try:
        with patch.object(server.session_mgr, action, new=AsyncMock(return_value={})):
            response = http.post(path, json={"client_type": "web", "client_ref": "x"},
                                 headers=_as(ALPHA_KEY))
        assert response.status_code == 200
    finally:
        http.portal.call(roles.set_mind_roles, ALPHA, [])


@pytest.mark.parametrize("content, action", [
    ("/model opus", "switch_model"),
    ("/effort high", "set_effort"),
    ("/harness codex_cli gpt-5", "switch_harness"),
    ("/new", "kill_session"),
    ("/clear", "kill_session"),
])
def test_a_mind_key_cannot_change_or_end_a_siblings_conversation_by_chat_command(
        gateway, content, action):
    """The chat command route reaches the conversation bound to a reference;
    a mind that knows a sibling's reference must not change or end it."""
    http, server = gateway

    def send(key: str, mind: str):
        return http.post("/command", headers=_as(key), json={
            "content": content, "surface": "web", "surface_id": "u1",
            "client_ref": "bound-ref", "mind_id": mind})

    with patch.object(server.session_mgr, action, new=AsyncMock(return_value={})) as acted, \
            patch.object(server.session_mgr, "create_session", new=AsyncMock(return_value={})):
        sibling = send(ALPHA_KEY, ALPHA)
        assert sibling.json() == {"error": "Session not found"}
        assert acted.await_count == 0
        own = send(BETA_KEY, BETA)
        assert own.status_code == 200
        assert "error" not in own.json() or own.json()["error"] != "Session not found"
        assert acted.await_count == 1


@pytest.mark.parametrize("path", ["/sessions/beta-session/events"])
def test_a_mind_key_cannot_watch_a_siblings_tool_calls_live(gateway, path):
    http, server = gateway

    async def nothing(_id):
        return
        yield  # an empty stream

    with patch.object(server.session_mgr, "stream_session_events", new=nothing):
        sibling = http.get(path, headers=_as(ALPHA_KEY))
        own = http.get(path, headers=_as(BETA_KEY))
    assert sibling.status_code == 404
    assert own.status_code == 200


def test_a_mind_key_cannot_open_a_siblings_message_stream(gateway):
    http, _ = gateway
    with pytest.raises(WebSocketDisconnect):
        with http.websocket_connect(
                "/sessions/beta-session/stream", headers=_as(ALPHA_KEY)) as ws:
            ws.receive_json()


def test_a_mind_key_still_opens_its_own_minds_message_stream(gateway):
    """The refusal above only says the connection drops. This is the other
    half (review 887, minor): the mind's own key's stream carries the turn
    the mind answers, as a frame on the socket the route itself sent."""
    http, server = gateway

    async def events(_session_id, _content, images=None):
        yield {"type": "token", "content": "hello back"}

    with patch.object(server.session_mgr, "send_message", new=events):
        with http.websocket_connect(
                "/sessions/beta-session/stream", headers=_as(BETA_KEY)) as ws:
            ws.send_json({"content": "hi"})
            assert ws.receive_json() == {"type": "token", "content": "hello back"}


@pytest.mark.parametrize("path, body", [
    ("/sessions/beta-session/activate", {"client_type": "web", "client_ref": "x"}),
    ("/sessions/beta-session/model", {"model": "opus"}),
    ("/sessions/beta-session/remote-control", None),
])
def test_an_operator_minds_key_still_cannot_activate_retarget_or_remote_control_a_sibling(
        gateway, path, body):
    """Daniel, 26 November: an operator keeps stop, suspend and resume only."""
    from hive_data import roles

    http, server = gateway

    async def make_alpha_operator() -> None:
        found = await roles.role_by_slug("operator")
        role = found or (await roles.create_role("Operator", slug="operator"))["row"]
        await roles.set_mind_roles(ALPHA, [role["id"]])

    http.portal.call(make_alpha_operator)
    try:
        with patch.object(server.session_mgr, "activate_session", new=AsyncMock(return_value={})) as a, \
                patch.object(server.session_mgr, "switch_model", new=AsyncMock(return_value={})) as m, \
                patch.object(server.session_mgr, "spawn_rc_process", new=AsyncMock(return_value=_ANSWER["spawn_rc_process"])) as r:
            response = http.post(path, json=body, headers=_as(ALPHA_KEY))
        assert response.status_code == 404
        assert a.await_count == m.await_count == r.await_count == 0
    finally:
        http.portal.call(roles.set_mind_roles, ALPHA, [])


def test_an_operator_minds_key_cannot_use_the_chat_command_on_a_siblings_conversation(gateway):
    from hive_data import roles

    http, server = gateway

    async def make_alpha_operator() -> None:
        found = await roles.role_by_slug("operator")
        role = found or (await roles.create_role("Operator", slug="operator"))["row"]
        await roles.set_mind_roles(ALPHA, [role["id"]])

    http.portal.call(make_alpha_operator)
    try:
        with patch.object(server.session_mgr, "switch_model", new=AsyncMock(return_value={})) as m:
            response = http.post("/command", headers=_as(ALPHA_KEY), json={
                "content": "/model opus", "surface": "web", "surface_id": "u1",
                "client_ref": "bound-ref", "mind_id": ALPHA})
        assert response.json() == {"error": "Session not found"}
        assert m.await_count == 0
    finally:
        http.portal.call(roles.set_mind_roles, ALPHA, [])
