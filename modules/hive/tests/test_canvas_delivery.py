"""A drawing sent to one person's canvas reaches that person's open canvas and
nobody else's (feature 980, story 1013).

Real connections, real mind keys, real pushes: nothing about who receives an
update is faked. Two people have their canvas open. A mind draws on one
person's canvas by its own key. Then each person's own mind pushes a marker to
that person's canvas; the next thing each open canvas receives must be the
marker. A drawing that reached the wrong canvas would arrive before it.
"""

import json
import os
import sys

import anyio
from starlette.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import main as main_mod
from hive_site.testing import run


def _signed_in(username: str):
    import auth

    user = run(auth.create_user(username, "secret-pass", is_admin=False, replace=True))
    client = TestClient(main_mod.app, base_url="https://testserver")
    client.cookies.set(auth.SESSION_COOKIE_NAME, run(auth.create_session_token(user)))
    return client


def _on_the_wire(client, path):
    cookie = "; ".join(f"{c.name}={c.value}" for c in client.cookies.jar)
    return client.websocket_connect(path, headers={"cookie": cookie})


def _draw(client, key, content):
    response = client.post(
        "/canvas/push",
        headers={"Authorization": f"Bearer {key}"},
        json={"type": "text", "x": 1, "y": 2, "content": content},
    )
    assert response.status_code == 200, response.text


_BOUND_SECONDS = 3


def _next(canvas, whose):
    """The next message on an open canvas. A canvas that gets nothing fails the
    test, by name, within the bound; it never waits forever."""

    async def read():
        with anyio.move_on_after(_BOUND_SECONDS):
            return await canvas._send_rx.receive()
        return None

    message = canvas.portal.call(read)
    assert message is not None, (
        f"{whose} canvas received nothing within {_BOUND_SECONDS} seconds"
    )
    canvas._raise_on_close(message)
    return json.loads(message["text"])


def _nothing_waiting(canvas, whose):
    """Nothing is queued on the canvas. Each push finishes its sends before it
    returns, so by now anything sent here is already queued: no waiting."""

    async def look():
        try:
            return canvas._send_rx.receive_nowait()
        except anyio.WouldBlock:
            return None

    left = canvas.portal.call(look)
    assert left is None, f"{whose} canvas also received after the last marker: {left}"


def test_a_drawing_sent_to_one_persons_canvas_reaches_that_persons_open_canvas_and_nobody_elses(
    tmp_path, monkeypatch
):
    from .mind_key_support import a_mind_with_a_key

    monkeypatch.setenv("CANVAS_STATE_PATH", str(tmp_path / "canvas_state.json"))
    monkeypatch.setattr(main_mod, "_canvas_by_owner", {})
    monkeypatch.setattr(main_mod, "_canvas_connections", {})
    a_mind_with_a_key("daniels-draw-key", "daniels-drawer", owner="daniel")
    a_mind_with_a_key("sloans-draw-key", "sloans-drawer", owner="sloan")
    daniel, sloan = _signed_in("daniel"), _signed_in("sloan")
    pusher = TestClient(main_mod.app)

    with _on_the_wire(daniel, "/ws/canvas") as daniels_canvas, \
            _on_the_wire(sloan, "/ws/canvas") as sloans_canvas:
        assert _next(daniels_canvas, "Daniel's")["type"] == "state"
        assert _next(sloans_canvas, "Sloan's")["type"] == "state"

        _draw(pusher, "daniels-draw-key", "for daniel")
        _draw(pusher, "daniels-draw-key", "daniels marker")
        _draw(pusher, "sloans-draw-key", "sloans marker")
        _draw(pusher, "daniels-draw-key", "daniels last")

        assert _next(daniels_canvas, "Daniel's")["content"] == "for daniel"
        assert _next(daniels_canvas, "Daniel's")["content"] == "daniels marker"
        # Sloan's marker was pushed after this one and before the next: had it
        # come here it would be read in between.
        assert _next(daniels_canvas, "Daniel's")["content"] == "daniels last"
        # Sloan's open canvas: the first thing it gets is Sloan's own marker,
        # so Daniel's drawing never came to it.
        assert _next(sloans_canvas, "Sloan's")["content"] == "sloans marker"
        # Nothing more came to either canvas after the last marker.
        _nothing_waiting(daniels_canvas, "Daniel's")
        _nothing_waiting(sloans_canvas, "Sloan's")
