"""A mind whose standing rules are switched off is sent none of them.

Feature 929. Every copy of the per-turn hook fetches its standing rules from
this listing with the mind's own credential, so the listing is where the
switch on the mind's page is obeyed. The rows are seeded on a plain driver
connection, and the route's own function is what is called.
"""
from __future__ import annotations

import time

import pytest
import pytest_asyncio

from hive_data import core
from lucent_api.holder_access import MIND, SERVICE, Caller
from lucent_api.routers import memory as routes
from lucent_api.tests.conftest import unique


@pytest_asyncio.fixture
async def a_mind_with_a_rule(store, inspector):
    name = unique("worker")
    mind_id = unique("mind")
    now = time.time()
    await core.upsert_mind(
        mind_id=mind_id, name=name, gateway_url=f"http://{name}:8420",
        model="m", harness="dsh", registered_at=now, last_seen=now)
    await inspector.execute(
        'INSERT INTO memory.memories ("mind_id", "content", "source", '
        '"data_class", "tier", "created_at") VALUES ($1, $2, $3, $4, $5, $6)',
        mind_id, "Be terse.", "always-remember", "feedback", "standing",
        1_700_000_000)
    return name, mind_id


async def _standing(caller: Caller, mind_id: str | None = None) -> list[str]:
    answer = await routes.memory_list(
        caller=caller, mind_id=mind_id, offset=0, limit=100,
        tier="standing", data_class=None)
    return [e["content"] for e in answer["entries"]
            if e["mind_id"] == (mind_id or caller.mind_id)]


@pytest.mark.asyncio
async def test_a_mind_with_standing_rules_off_is_sent_none(a_mind_with_a_rule):
    name, mind_id = a_mind_with_a_rule
    itself = Caller(holder=name, role=MIND, mind_id=mind_id)

    assert await _standing(itself) == []


@pytest.mark.asyncio
async def test_a_mind_with_standing_rules_on_is_sent_them(a_mind_with_a_rule):
    name, mind_id = a_mind_with_a_rule
    await core.set_mind_receives(mind_id, standing_rules=True)
    itself = Caller(holder=name, role=MIND, mind_id=mind_id)

    assert await _standing(itself) == ["Be terse."]


@pytest.mark.asyncio
async def test_the_rules_of_a_switched_off_mind_are_still_there_for_the_hive(
        a_mind_with_a_rule):
    """The switch is what the mind is sent. The console and the gateway
    still read and manage the rules themselves."""
    _, mind_id = a_mind_with_a_rule
    service = Caller(holder="comms", role=SERVICE)

    assert await _standing(service, mind_id) == ["Be terse."]
