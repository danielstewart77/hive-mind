"""Tests for the bearer-guarded /canvas/push endpoint that lets Skippy draw."""

import os
import sys

from starlette.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import main as main_mod
import accounts
from hive_site.testing import run


def _client(tmp_path, monkeypatch, token="draw-token"):
    # A mind draws with its own key, recognised from the one record of keys.
    from .mind_key_support import a_mind_with_a_key

    a_mind_with_a_key(token)
    # Keep canvas state writes off the real repo data dir.
    monkeypatch.setenv("CANVAS_STATE_PATH", str(tmp_path / "canvas_state.json"))
    monkeypatch.setattr(main_mod, "_canvas_by_owner", {})
    monkeypatch.setattr(main_mod, "_canvas_connections", {})
    return TestClient(main_mod.app)


def _put_on_daniels_canvas(elements: list) -> None:
    run(main_mod._canvas_of("daniel"))[:] = elements


def _daniels() -> list:
    """What is on the canvas of daniel, the person the test mind belongs to."""
    return run(main_mod._canvas_of("daniel"))


def test_canvas_push_rejects_missing_bearer(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)

    response = client.post("/canvas/push", json={"type": "text", "x": 10, "y": 10, "content": "hi"})

    assert response.status_code == 401
    assert _daniels() == []


def test_canvas_push_rejects_wrong_bearer(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)

    response = client.post(
        "/canvas/push",
        json={"type": "text", "x": 10, "y": 10, "content": "hi"},
        headers={"Authorization": "Bearer nope"},
    )

    assert response.status_code == 401
    assert _daniels() == []


def test_canvas_push_appends_element_with_valid_bearer(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)

    response = client.post(
        "/canvas/push",
        json={"type": "text", "x": 42, "y": 99, "content": "HVAC", "color": "#2dd4bf"},
        headers={"Authorization": "Bearer draw-token"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["type"] == "text"
    assert body["id"]  # server assigned an id

    assert len(_daniels()) == 1
    stored = _daniels()[0]
    assert stored["content"] == "HVAC"
    assert stored["x"] == 42 and stored["y"] == 99
    assert stored["id"] == body["id"]


def test_canvas_push_rejects_unknown_type(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)

    response = client.post(
        "/canvas/push",
        json={"type": "explode", "x": 1, "y": 1},
        headers={"Authorization": "Bearer draw-token"},
    )

    assert response.status_code == 400
    assert _daniels() == []


def test_canvas_push_refuses_the_house_gateway_value_and_a_persons_key(tmp_path, monkeypatch):
    """No value this site holds stands for a mind: the old gateway value in
    the environment draws nothing, and neither does a person's own key."""
    from .mind_key_support import a_person_with_a_key

    client = _client(tmp_path, monkeypatch)
    monkeypatch.setenv("COMMS_BEARER_TOKEN", "house-token")
    monkeypatch.setenv("CANVAS_PUSH_TOKEN", "house-token")
    a_person_with_a_key("a-persons-own-key", "sloan")
    body = {"type": "path", "d": "M0,0 L10,10", "color": "#c9a84c", "sw": 2}

    for bearer in ("house-token", "a-persons-own-key"):
        refused = client.post("/canvas/push", json=body,
                              headers={"Authorization": f"Bearer {bearer}"})
        assert refused.status_code == 401, bearer
    assert _daniels() == []


# ── Render snapshot ──────────────────────────────────────────────────────────


_DRAWER = {"Authorization": "Bearer draw-token"}


def test_canvas_render_svg_refuses_anyone_without_an_admin_session_or_the_bearer(
    tmp_path, monkeypatch
):
    client = _client(tmp_path, monkeypatch)

    assert client.get("/canvas/render.svg").status_code == 401
    wrong = client.get("/canvas/render.svg", headers={"Authorization": "Bearer nope"})
    assert wrong.status_code == 401


def test_canvas_render_svg_empty_board(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)

    response = client.get("/canvas/render.svg", headers=_DRAWER)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("image/svg+xml")
    assert "<svg" in response.text
    assert "#090912" in response.text  # dark background rect


def test_canvas_render_svg_includes_elements(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    _put_on_daniels_canvas([
            {"type": "path", "id": "p1", "d": "M10,10 L120,80", "color": "#c9a84c", "sw": 2},
            {"type": "text", "id": "t1", "x": 30, "y": 200, "content": "Capture", "color": "#2dd4bf"},
        ])

    response = client.get("/canvas/render.svg", headers=_DRAWER)

    assert response.status_code == 200
    assert "M10,10 L120,80" in response.text
    assert "Capture" in response.text
    assert "#2dd4bf" in response.text


def test_canvas_render_svg_escapes_text(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    _put_on_daniels_canvas([{"type": "text", "id": "t1", "x": 0, "y": 0, "content": "a < b & c"}])

    response = client.get("/canvas/render.svg", headers=_DRAWER)

    assert "a &lt; b &amp; c" in response.text


# ── Submit poke ──────────────────────────────────────────────────────────────


SKIPPY_ID = "14cb820b-4a42-4f04-a593-54f532fd1d2f"
ARNOLD_ID = "9f3c1a77-0000-4000-8000-0000000000aa"


class _FakeResp:
    status_code = 200

    def __init__(self, payload=None):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


class _FakeClient:
    last = None

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, url, headers=None):
        return _FakeResp([
            {"name": "skippy", "id": SKIPPY_ID, "owner": "daniel"},
            {"name": "bob", "id": "other", "owner": "daniel"},
            {"name": "arnold", "id": ARNOLD_ID, "owner": "sloan"},
        ])

    async def post(self, url, json=None, headers=None):
        _FakeClient.last = {"url": url, "json": json, "headers": headers}
        return _FakeResp()


def _authed_submit_client(tmp_path, monkeypatch):
    import auth

    monkeypatch.setenv("HIVE_SECRET_KEY", "test-secret")
    monkeypatch.setenv("COMMS_BEARER_TOKEN", "house-token")
    monkeypatch.setenv("MIND_NAME", "skippy")
    monkeypatch.setenv("CANVAS_STATE_PATH", str(tmp_path / "canvas_state.json"))
    monkeypatch.setattr(main_mod, "_canvas_by_owner", {})
    _put_on_daniels_canvas([{"type": "path", "id": "p1", "d": "M0,0 L5,5"}])
    monkeypatch.setattr(main_mod.httpx, "AsyncClient", _FakeClient)
    _FakeClient.last = None
    user = run(auth.create_user("daniel", "secret-pass", is_admin=True, replace=True))
    client = TestClient(main_mod.app)
    client.cookies.set(auth.SESSION_COOKIE_NAME, run(auth.create_session_token(user)))
    return client


def test_canvas_submit_requires_auth(tmp_path, monkeypatch):
    monkeypatch.setenv("HIVE_SECRET_KEY", "test-secret")
    client = TestClient(main_mod.app)

    response = client.post("/canvas/submit", json={})

    assert response.status_code == 401


def test_canvas_submit_dispatches_broker_message(tmp_path, monkeypatch):
    client = _authed_submit_client(tmp_path, monkeypatch)

    response = client.post("/canvas/submit", json={"note": "look at the capture flow"})

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["dispatched_to"] == "skippy"

    sent = _FakeClient.last
    assert sent is not None
    assert sent["url"].endswith("/broker/messages")
    # Dispatch must use the resolved UUID, not the display name.
    assert sent["json"]["to_mind"] == SKIPPY_ID
    assert sent["json"]["metadata"]["request_type"] == "canvas_review"
    assert "render.svg" in sent["json"]["content"]
    assert "look at the capture flow" in sent["json"]["content"]
    # The signed-in person's own key, never the house token (story 905).
    assert sent["headers"]["Authorization"].startswith("Bearer ")
    assert sent["headers"]["Authorization"] != "Bearer house-token"


def test_a_second_users_canvas_submit_reaches_their_own_mind_and_names_them(tmp_path, monkeypatch):
    """Story 2.1.19: the drawer is whoever is signed in, and the drawing goes
    to a mind of theirs - not to Skippy because the console was set up by
    Daniel."""
    import auth
    import route_access

    client = _authed_submit_client(tmp_path, monkeypatch)
    monkeypatch.setattr(route_access.httpx, "AsyncClient", _FakeClient)
    # A second admin: the canvas is an admin page until story 2.1.18.
    sloan = run(auth.create_user("sloan", "secret-pass", is_admin=True, replace=True))
    client.cookies.set(auth.SESSION_COOKIE_NAME, run(auth.create_session_token(sloan)))

    response = client.post("/canvas/submit", json={"note": "my castle"})

    assert response.status_code == 200, response.text
    assert response.json()["dispatched_to"] == "arnold"
    sent = _FakeClient.last["json"]
    assert sent["to_mind"] == ARNOLD_ID
    assert "Sloan finished a drawing pass" in sent["content"]
    assert "Daniel" not in sent["content"]


def test_a_second_user_naming_a_mind_that_is_not_theirs_is_refused(tmp_path, monkeypatch):
    import auth

    client = _authed_submit_client(tmp_path, monkeypatch)
    # The page is admin-only until story 2.1.18, so the gate is passed with an
    # admin cookie and the handler is shown a non-admin: what decides is the
    # canvas's own rule that a named mind must be the drawer's.
    sloan = run(auth.create_user("sloan", "secret-pass", is_admin=True, replace=True))
    client.cookies.set(auth.SESSION_COOKIE_NAME, run(auth.create_session_token(sloan)))
    monkeypatch.setattr(main_mod, "get_current_user_from_request",
                        lambda request: _as_coroutine({"username": "sloan", "is_admin": False}))
    _FakeClient.last = None

    response = client.post("/canvas/submit", json={"mind": "skippy"})

    assert response.status_code == 404
    assert _FakeClient.last is None


async def _resolved(value):
    return value


def _as_coroutine(value):
    return _resolved(value)


# ── Each person's canvas is their own (feature 980, story 971) ───────────────


def _signed_in(username: str, *, admin: bool = False):
    import auth

    user = run(auth.create_user(username, "secret-pass", is_admin=admin, replace=True))
    client = TestClient(main_mod.app, base_url="https://testserver")
    client.cookies.set(auth.SESSION_COOKIE_NAME, run(auth.create_session_token(user)))
    return client


def _on_the_wire(client, path):
    cookie = "; ".join(f"{c.name}={c.value}" for c in client.cookies.jar)
    return client.websocket_connect(path, headers={"cookie": cookie})


def test_a_person_asking_for_anothers_canvas_by_its_address_is_refused(tmp_path, monkeypatch):
    import pytest
    from starlette.websockets import WebSocketDisconnect

    from .mind_key_support import a_mind_with_a_key

    client = _client(tmp_path, monkeypatch)
    a_mind_with_a_key("sloans-draw-key", "sloans-drawer", owner="sloan")
    client.post("/canvas/push", headers={"Authorization": "Bearer draw-token"},
                json={"type": "text", "x": 1, "y": 2, "content": "daniels secret"})
    sloan = _signed_in("sloan")

    assert sloan.get("/canvas", params={"person": "daniel"}).status_code == 404
    refused = sloan.get("/canvas/render.svg", params={"person": "daniel"})
    assert refused.status_code == 404 and "daniels secret" not in refused.text
    # A mind holding its own key is on its owner's canvas and no other.
    by_key = client.get("/canvas/render.svg", params={"person": "sloan"},
                        headers={"Authorization": "Bearer draw-token"})
    assert by_key.status_code == 404
    # And the other way: Sloan's mind, asking for Daniel's canvas by its address.
    other_way = client.get("/canvas/render.svg", params={"person": "daniel"},
                           headers={"Authorization": "Bearer sloans-draw-key"})
    assert other_way.status_code == 404 and "daniels secret" not in other_way.text
    with _on_the_wire(sloan, "/ws/canvas?person=daniel") as ws:
        first = ws.receive_json()
        assert first["type"] == "error" and "daniels secret" not in str(first)
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
    # What Daniel drew is untouched, and Sloan's own canvas is empty.
    assert [e["content"] for e in _daniels()] == ["daniels secret"]
    assert "daniels secret" not in sloan.get("/canvas/render.svg").text
