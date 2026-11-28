"""A mind whose identity is switched off is sent three lines, never its soul.

Feature 929. The switch is on the mind's page and kept with its
registration; the gateway reads it each time it composes the opening of a
conversation. Against a real database, because the switch, the mind's name
and its roles are all rows the composer reads for itself.
"""
from __future__ import annotations

import time

import pytest

from comms import bootstrap_loader as bl
from hive_data import core, roles
from lucent_api.tests.conftest import scratch_dsn, store, unique  # noqa: F401

SOUL_LINE = "I am one of the ancient Elder AIs."


@pytest.fixture
def a_soul_in_the_graph(monkeypatch):
    """The memory service answers with a soul for any mind asked about."""
    def post(path, body):
        assert path == "/graph/query"
        return {"results": [{"found": True, "matches": [
            {"properties": {"soul_values": [SOUL_LINE]}}]}]}
    monkeypatch.setenv("HIVE_PROMPT_BLOCKS_OFF_FILE", "/nonexistent")
    monkeypatch.delenv("HIVE_PROMPT_BLOCKS_OFF", raising=False)
    monkeypatch.setattr(bl, "_post", post)
    monkeypatch.setattr(bl, "_get", lambda *_: None)


async def _mind(name: str) -> str:
    mind_id = unique("mind")
    now = time.time()
    await core.upsert_mind(
        mind_id=mind_id, name=name, gateway_url=f"http://{name}:8420",
        model="m", harness="dsh", registered_at=now, last_seen=now,
        owner="daniel")
    return mind_id


@pytest.mark.asyncio
async def test_a_mind_with_identity_off_is_sent_three_lines_and_never_its_soul(
        store, a_soul_in_the_graph):
    name = unique("sprocket")
    mind_id = await _mind(name)
    role = (await roles.create_role(unique("Developer")))["row"]["id"]
    await roles.set_mind_roles(mind_id, [role])
    held = (await roles.get_role(role))["name"]

    composed = await bl.compose_prompt_blocks(
        mind_id=mind_id, mind_name=name, client_ref=None)

    assert composed == "\n".join([
        "<identity>",
        f"You are {name.capitalize()}.",
        f"Your role: {held}.",
        "You take work from Daniel and from the chief of staff.",
        "</identity>"])


@pytest.mark.asyncio
async def test_a_mind_with_identity_on_is_sent_its_soul(
        store, a_soul_in_the_graph):
    name = unique("stash")
    mind_id = await _mind(name)
    await core.set_mind_receives(mind_id, identity=True)

    composed = await bl.compose_prompt_blocks(
        mind_id=mind_id, mind_name=name, client_ref=None)

    assert composed == f"<soul>\n{SOUL_LINE}\n</soul>"


@pytest.mark.asyncio
async def test_a_mind_holding_no_role_is_told_so(store, a_soul_in_the_graph):
    name = unique("worker")
    mind_id = await _mind(name)

    composed = await bl.compose_prompt_blocks(
        mind_id=mind_id, mind_name=name, client_ref=None)

    assert "You hold no role." in composed
    assert SOUL_LINE not in composed
