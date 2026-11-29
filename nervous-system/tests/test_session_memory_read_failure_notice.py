"""A rotated session whose carry-forward summary cannot be read still starts,
with the failure named in plain words in its context; a readable one adds no
error text. The soul and recent-memory reads are set to answer nothing so only
the summary is under test; the summary read is the real one, on the scratch
database."""
# ruff: noqa: F811 - pytest fixtures are imported, then named as parameters
from __future__ import annotations

import asyncio
import json

import pytest

from comms_pg_fixture import (  # noqa: F401 - fixtures
    close_manager,
    comms_db,
    execute,
    make_manager,
    register_mind,
    scratch_dsn,
)
from comms import bootstrap_loader as bl


@pytest.fixture(autouse=True)
def _other_reads_answer_nothing(monkeypatch):
    monkeypatch.setenv("HIVE_PROMPT_BLOCKS_OFF_FILE", "/nonexistent")
    monkeypatch.delenv("HIVE_PROMPT_BLOCKS_OFF", raising=False)
    monkeypatch.setattr(bl, "_fetch_soul", lambda *_: "")
    monkeypatch.setattr(bl, "_fetch_recent_memory", lambda *_: "")


async def _seed(body: str) -> None:
    await register_mind("ada", name="Ada")
    await execute(
        "INSERT INTO core.session_memory (mind_id, mind_name, client_ref, "
        "conversation_id, body, created_at) VALUES ('ada', 'Ada', 'cr', 'sid', $1, $2)",
        body, 1_800_000_000.0)


def _compose() -> str:
    return asyncio.run(bl.compose_prompt_blocks(
        mind_id="ada", mind_name="Ada", client_ref="cr"))


def test_a_database_that_cannot_be_read_still_starts_the_session_and_names_the_lost_summary(
        comms_db):
    # No pool is open, so the real read fails the way a database that is
    # down does.
    prompt = _compose()

    assert "<memory-read-failure>" in prompt
    assert "summary of the conversation before this one" in prompt
    assert "could not be read" in prompt and "first reply" in prompt


def test_a_damaged_stored_summary_is_named_not_passed_on_as_if_it_were_one(comms_db):
    async def scenario() -> str:
        mgr = await make_manager()
        try:
            await _seed('{"carry_forward": "## Summary\\nhalf a rec')
            return await bl.compose_prompt_blocks(
                mind_id="ada", mind_name="Ada", client_ref="cr")
        finally:
            await close_manager(mgr)

    prompt = asyncio.run(scenario())

    assert "summary of the conversation before this one" in prompt
    assert "damaged" in prompt
    assert "<session-memory>" not in prompt


def test_a_readable_summary_arrives_with_no_error_text(comms_db):
    async def scenario() -> str:
        mgr = await make_manager()
        try:
            await _seed(json.dumps({"carry_forward": "## Summary\nDid stuff."}))
            return await bl.compose_prompt_blocks(
                mind_id="ada", mind_name="Ada", client_ref="cr")
        finally:
            await close_manager(mgr)

    assert asyncio.run(scenario()) == "<session-memory>\n## Summary\nDid stuff.\n</session-memory>"
