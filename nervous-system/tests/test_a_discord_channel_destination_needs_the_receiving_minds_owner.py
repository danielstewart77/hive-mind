"""A Discord channel destination may be named only by the receiving mind's
own owner.

Review 887, J2: a dispatch naming a Discord channel lands its answer in that
channel, in the receiving mind's own conversation with its owner, so a
channel picked by anyone else is another person's live conversation and the
answer posted into it is a mind of this hive speaking in someone else's home.
That delivery is a defect whatever Daniel answers on the open recipient, and
it stays closed. Driven through the real gateway route; the wake the route
would run is captured. The cross-owner messaging rule itself is not built
here: Daniel, 1 January 2027, sent it to the planner.
"""
from __future__ import annotations

import importlib

import pytest
from fastapi.testclient import TestClient

from comms import user_access
from comms_broker_pg import (  # noqa: F401 - fixtures
    broker_db, put_credential_row, put_mind, scratch_dsn,
)

ALPHA = "11111111-1111-4111-8111-111111111111"
BETA = "22222222-2222-4222-8222-222222222222"
ALPHA_KEY = "alpha-key-for-channel-destination-tests"  # secret-guard: allow
BETA_KEY = "beta-key-for-channel-destination-tests"  # secret-guard: allow
CHANNEL = "123456789012345678"


@pytest.fixture
def gateway(monkeypatch, broker_db):
    from comms import broker, server

    async def seed():
        # Two owners' minds: alpha of daniel, beta of sloan.
        await put_mind(ALPHA, "alpha", owner="daniel")
        await put_mind(BETA, "beta", owner="sloan")
        await put_credential_row("alpha", "daniel", user_access.MIND,
                                 user_access.digest(ALPHA_KEY))
        await put_credential_row("beta", "sloan", user_access.MIND,
                                 user_access.digest(BETA_KEY))

    importlib.reload(server)
    wakes: list[dict] = []

    async def wake(_mgr, **kwargs):
        wakes.append(kwargs)

    monkeypatch.setattr(broker, "wakeup_and_collect", wake)
    with TestClient(server.app) as http:
        http.portal.call(seed)
        yield http, wakes


def _as(key: str) -> dict:
    return {"Authorization": f"Bearer {key}"}


def test_a_channel_destination_is_only_the_receiving_minds_own_owners(gateway):
    http, wakes = gateway
    # Another owner's mind, with a channel named: refused, in plain words,
    # and nothing written or woken.
    refused = http.post("/broker/messages", headers=_as(BETA_KEY), json={
        "conversation_id": "beta-to-alpha", "from": "beta", "to": ALPHA,
        "content": "hello", "metadata": {"discord_channel": CHANNEL}})
    assert refused.status_code == 403, refused.text
    assert wakes == []

    # The receiving mind's own owner names the channel: it goes through.
    sent = http.post("/broker/messages", headers=_as(ALPHA_KEY), json={
        "conversation_id": "alpha-self", "from": "alpha", "to": ALPHA,
        "content": "escalate", "metadata": {"discord_channel": CHANNEL}})
    assert sent.status_code == 200, sent.text
    assert wakes, "the dispatch was not woken"