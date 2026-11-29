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
    # The pool closed, so the real read fails the way a database that is down
    # does (an earlier test in the run may have left one open).
    import hive_data
    asyncio.run(hive_data.close(drain_timeout=1.0))
    prompt = _compose()

    assert "<memory-read-failure>" in prompt
    assert "the notes handed on from the previous session: the hive's database could not be read" in prompt
    assert "first reply" in prompt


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

    assert "the notes handed on from the previous session" in prompt and "damaged" in prompt
    # What is left of it still reaches the mind, after the notice.
    assert "half a rec" in prompt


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


def test_older_plain_text_notes_that_start_with_a_bracket_still_load(comms_db):
    async def scenario() -> str:
        mgr = await make_manager()
        try:
            await _seed("[Summary] older text")
            return await bl.compose_prompt_blocks(
                mind_id="ada", mind_name="Ada", client_ref="cr")
        finally:
            await close_manager(mgr)

    assert asyncio.run(scenario()) == "<session-memory>\n[Summary] older text\n</session-memory>"


def test_a_failed_lookup_of_the_chat_is_told_to_the_mind_not_carried_on_quietly(comms_db):
    """The real routing lookup, on a database that cannot answer."""
    from comms.sessions import SessionManager

    import hive_data
    asyncio.run(hive_data.close(drain_timeout=1.0))
    routing = asyncio.run(SessionManager()._routing_for({"id": "s", "surface": "x", "surface_id": "1"}))
    prompt = asyncio.run(bl.compose_prompt_blocks(
        mind_id="ada", mind_name="Ada", client_ref=routing["client_ref"]))

    assert routing["client_ref"] == ""
    assert "the notes handed on from the previous session" in prompt
    assert "could not look up which chat" in prompt


def test_damage_is_caught_whichever_key_the_stored_summary_opens_with(comms_db):
    async def scenario() -> str:
        mgr = await make_manager()
        try:
            await _seed('{"summary": "half a sum')
            return await bl.compose_prompt_blocks(
                mind_id="ada", mind_name="Ada", client_ref="cr")
        finally:
            await close_manager(mgr)

    prompt = asyncio.run(scenario())

    assert "the notes handed on from the previous session" in prompt and "damaged" in prompt


def test_when_the_history_is_withheld_the_notice_does_not_claim_the_rest_follows(
        comms_db, monkeypatch):
    monkeypatch.setenv("HIVE_PROMPT_BLOCKS_OFF", "ada=session-memory")

    async def scenario() -> str:
        mgr = await make_manager()
        try:
            await _seed('{"carry_forward": "## Summary\\nhalf a rec')
            return await bl.compose_prompt_blocks(
                mind_id="ada", mind_name="Ada", client_ref="cr")
        finally:
            await close_manager(mgr)

    prompt = asyncio.run(scenario())

    assert "damaged" in prompt
    assert "follows" not in prompt and "half a rec" not in prompt


def test_the_notice_says_it_does_not_concern_the_per_message_search_and_names_no_rules(
        comms_db):
    import hive_data
    asyncio.run(hive_data.close(drain_timeout=1.0))
    prompt = _compose()

    assert "this notice does not concern" in prompt
    assert "not affected" not in prompt
    assert "behaviour rule" not in prompt and "behavior rule" not in prompt


def test_a_mind_whose_own_record_cannot_be_read_is_named_in_the_opening_prompt(comms_db):
    """The real gateway path: composing for a mind the registry does not hold."""
    from comms.sessions import SessionManager

    async def scenario() -> str:
        mgr = await make_manager()
        try:
            return await mgr._compose_soul("no-such-mind-id", None)
        finally:
            await close_manager(mgr)

    prompt = asyncio.run(scenario())

    assert "no record in the hive" in prompt and "not looked for" in prompt


def _compose_with_record(record):
    """The real gateway path, with the mind's own record answering as given."""
    async def scenario() -> str:
        mgr = await make_manager()
        try:
            async def row(_mind_id):
                if isinstance(record, Exception):
                    raise record
                return record
            mgr._get_mind_row = row
            return await mgr._compose_soul("some-mind-id", None)
        finally:
            await close_manager(mgr)
    return asyncio.run(scenario())


def test_a_mind_record_that_fails_to_read_is_named_with_the_kind_of_error(comms_db):
    prompt = _compose_with_record(OSError("disk gone"))

    assert "own record could not be read (OSError)" in prompt and "not looked for" in prompt


def test_a_mind_record_that_names_no_mind_is_named_in_the_opening_prompt(comms_db):
    prompt = _compose_with_record({"id": "some-mind-id", "name": ""})

    assert "own record names no mind" in prompt and "not looked for" in prompt


def test_a_soul_switched_off_by_name_stays_off_when_the_record_later_cannot_be_read(
        comms_db, monkeypatch):
    monkeypatch.setenv("HIVE_PROMPT_BLOCKS_OFF", "bob=soul")

    async def scenario() -> str:
        mgr = await make_manager()
        try:
            async def good(_id):
                return {"id": "some-mind-id", "name": "bob"}

            async def bad(_id):
                raise OSError("disk gone")
            mgr._get_mind_row = good
            await mgr._compose_soul("some-mind-id", None)
            mgr._get_mind_row = bad
            return await mgr._compose_soul("some-mind-id", None)
        finally:
            await close_manager(mgr)
    prompt = asyncio.run(scenario())

    assert "your soul" not in prompt


def test_a_name_switch_survives_a_gateway_restart_and_follows_a_rename(
        comms_db, monkeypatch, tmp_path):
    monkeypatch.setenv("HIVE_MIND_NAMES_FILE", str(tmp_path / "names.json"))
    monkeypatch.setenv("HIVE_PROMPT_BLOCKS_OFF", "bob=soul,robert=recent-memory")

    async def compose(record, first_read=None):
        mgr = await make_manager()
        try:
            async def row(_id):
                if isinstance(record, Exception):
                    raise record
                return record
            mgr._get_mind_row = row
            return await mgr._compose_soul("some-mind-id", None)
        finally:
            await close_manager(mgr)

    asyncio.run(compose({"id": "some-mind-id", "name": "bob"}))
    # A new gateway process, whose first read of the record fails.
    after_restart = asyncio.run(compose(OSError("disk gone")))
    assert "your soul" not in after_restart

    # The mind is renamed; the next good read refreshes what is remembered.
    asyncio.run(compose({"id": "some-mind-id", "name": "robert"}))
    renamed = asyncio.run(compose(OSError("disk gone")))
    assert json.loads((tmp_path / "names.json").read_text()) == {"some-mind-id": "robert"}


@pytest.fixture(autouse=True)
def _names_file_in_a_scratch_place(tmp_path, monkeypatch):
    """No test writes the live remembered-names file."""
    monkeypatch.setenv("HIVE_MIND_NAMES_FILE", str(tmp_path / "default_names.json"))


def test_a_mind_is_told_when_its_remembered_name_cannot_be_saved(comms_db, monkeypatch, tmp_path):
    blocker = tmp_path / "a_file"
    blocker.write_text("x")
    monkeypatch.setenv("HIVE_MIND_NAMES_FILE", str(blocker / "names.json"))

    prompt = _compose_with_record({"id": "some-mind-id", "name": "bob"})

    assert "could not be saved" in prompt and "cannot be relied on" in prompt
    assert "could not keep something it needs for this mind in working order" in prompt


def test_the_notice_about_the_remembered_name_goes_once_saving_works_again(
        comms_db, monkeypatch, tmp_path):
    names = tmp_path / "names.json"
    monkeypatch.setenv("HIVE_MIND_NAMES_FILE", str(names))

    async def scenario():
        mgr = await make_manager()
        try:
            async def row(_id):
                return {"id": "some-mind-id", "name": "bob"}
            mgr._get_mind_row = row
            names.mkdir()                      # saving fails: it is a folder
            bad = await mgr._compose_soul("some-mind-id", None)
            names.rmdir()
            good = await mgr._compose_soul("some-mind-id", None)
            return bad, good
        finally:
            await close_manager(mgr)
    bad, good = asyncio.run(scenario())

    assert "could not be saved" in bad
    assert "remembered name" not in good


def test_a_names_file_that_cannot_be_read_at_start_is_told_to_the_mind(
        comms_db, monkeypatch, tmp_path):
    names = tmp_path / "names.json"
    names.write_text("{ not json")
    monkeypatch.setenv("HIVE_MIND_NAMES_FILE", str(names))

    prompt = _compose_with_record(OSError("disk gone"))

    assert "could not be read (JSONDecodeError)" in prompt


def _new_conversation(monkeypatch, names_file):
    """A brand new conversation through the real create path; the opening text
    the real composer produced is returned (the composer is wrapped, not faked)."""
    from unittest.mock import patch
    from comms import bootstrap_loader
    real = bootstrap_loader.compose_prompt_blocks
    seen: list[str] = []

    async def spy(**kw):
        out = await real(**kw)
        seen.append(out)
        return out

    async def scenario() -> str:
        mgr = await make_manager()
        try:
            async def fake_spawn(session_id, model, **kw):
                mgr._procs[session_id] = {"_mind_url": "http://mind.test:8420"}
            mgr._spawn = fake_spawn
            await register_mind("ada", model="opus", harness="",
                                gateway_url="http://mind.test:8420")
            with patch("comms.bootstrap_loader.compose_prompt_blocks", spy):
                await mgr.create_session(surface="telegram", surface_id="1",
                                         client_ref="1", model="opus", mind_id="ada")
            return seen[-1]
        finally:
            await close_manager(mgr)
    return asyncio.run(scenario())


def test_a_brand_new_conversation_remembers_the_mind_name(comms_db, monkeypatch, tmp_path):
    names = tmp_path / "names.json"
    monkeypatch.setenv("HIVE_MIND_NAMES_FILE", str(names))

    _new_conversation(monkeypatch, names)

    assert "ada" in [v.lower() for v in json.loads(names.read_text()).values()]


def test_a_brand_new_conversation_carries_the_notice_when_the_name_cannot_be_kept(
        comms_db, monkeypatch, tmp_path):
    blocker = tmp_path / "a_file"
    blocker.write_text("x")
    monkeypatch.setenv("HIVE_MIND_NAMES_FILE", str(blocker / "names.json"))

    opening = _new_conversation(monkeypatch, blocker)

    assert "could not be saved" in opening
    assert "could not keep something it needs for this mind in working order" in opening
    assert "could not read it when this session opened:\n- the remembered" not in opening
