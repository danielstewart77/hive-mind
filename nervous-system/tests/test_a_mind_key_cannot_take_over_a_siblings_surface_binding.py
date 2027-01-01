"""A mind's key cannot take over a sibling's surface binding through create.

Review 887, J3. `POST /sessions` rebinds the surface's `client_ref` to the
conversation it creates, and it checked only the mind being opened — so a
mind's key could name a sibling's bound reference, and the owner's tile that
was talking to the sibling would talk to the attacker's conversation, with
the attacker's chosen `surface_prompt`. That is the activate retarget closed
in December arriving by another door; `/new` refuses exactly this. Driven
through the real gateway routes on a scratch database; the session manager's
own create is replaced, where the process stops being ours, and the binding
is read on a plain driver connection.
"""
from __future__ import annotations

import importlib
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from comms_broker_pg import admin_person_key, mind_key  # noqa: F401
from comms_pg_fixture import (  # noqa: F401 - fixtures
    comms_db, register_mind, scratch_dsn, seed_session,
)

ALPHA, BETA, OTHER = "alpha", "beta", "other"
ALPHA_KEY = "alpha-mind-key-for-binding-tests"  # secret-guard: allow
BETA_KEY = "beta-mind-key-for-binding-tests"  # secret-guard: allow
OTHER_KEY = "other-mind-key-for-binding-tests"  # secret-guard: allow

#: What a created conversation answers with: the route's own success shape.
_ANSWER = {"id": "fresh-session", "status": "running"}


@pytest.fixture()
def gateway(monkeypatch, comms_db):  # noqa: F811
    admin_person_key("admin-key-for-binding-tests")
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
            # The owner's tile is talking to Beta on this reference, and
            # another person's mind holds one on a reference of its own.
            await seed_session("beta-session", surface="web", surface_id="u1",
                               mind_id=BETA, bind=("web", "bound-ref"))
            await seed_session("other-session", surface="web", surface_id="u2",
                               mind_id=OTHER, bind=("web", "foreign-ref"))
        http.portal.call(seed)
        yield http, server


def _as(key: str) -> dict:
    return {"Authorization": f"Bearer {key}"}


def test_a_mind_key_cannot_take_over_a_siblings_bound_reference(gateway):
    http, server = gateway
    with patch.object(server.session_mgr, "create_session",
                      new=AsyncMock(return_value=dict(_ANSWER))) as created:
        refused = http.post("/sessions", headers=_as(ALPHA_KEY), json={
            "mind_id": ALPHA, "surface": "web", "surface_id": "u1",
            "client_ref": "bound-ref"})
    assert refused.status_code == 404, refused.text
    assert refused.json() == {"error": "Session not found"}
    assert created.await_count == 0

    # The owner's tile still talks to Beta: the binding did not move.
    from comms_broker_pg import fetch
    import asyncio
    rows = asyncio.run(fetch(
        "SELECT session_id FROM core.active_sessions "
        "WHERE client_type = 'web' AND client_ref = 'bound-ref'"))
    assert [row["session_id"] for row in rows] == ["beta-session"]


def test_a_mind_key_cannot_take_over_another_owners_bound_reference(gateway):
    http, server = gateway
    with patch.object(server.session_mgr, "create_session",
                      new=AsyncMock(return_value=dict(_ANSWER))) as created:
        refused = http.post("/sessions", headers=_as(ALPHA_KEY), json={
            "mind_id": ALPHA, "surface": "web", "surface_id": "u1",
            "client_ref": "foreign-ref"})
    assert refused.status_code == 404, refused.text
    assert created.await_count == 0


def test_a_mind_still_creates_on_a_reference_nothing_holds(gateway):
    http, server = gateway
    with patch.object(server.session_mgr, "create_session",
                      new=AsyncMock(return_value=dict(_ANSWER))) as created:
        made = http.post("/sessions", headers=_as(ALPHA_KEY), json={
            "mind_id": ALPHA, "surface": "web", "surface_id": "u1",
            "client_ref": "free-ref"})
    assert made.status_code == 200, made.text
    assert created.await_count == 1


def test_a_mind_still_creates_on_the_reference_its_own_mind_holds(gateway):
    """The binding belongs to the tile; a mind may re-point its own mind's
    reference — that is what the December closure left open, and this keeps
    it open."""
    http, server = gateway
    with patch.object(server.session_mgr, "create_session",
                      new=AsyncMock(return_value=dict(_ANSWER))) as created:
        made = http.post("/sessions", headers=_as(BETA_KEY), json={
            "mind_id": BETA, "surface": "web", "surface_id": "u1",
            "client_ref": "bound-ref"})
    assert made.status_code == 200, made.text
    assert created.await_count == 1