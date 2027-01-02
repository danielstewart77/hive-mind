"""A mind's change to a hive-wide rule lands with its record (feature 1166).

Requirement 5 at the level of the record: every addition, change of wording
and deletion of a memory filed under `shared` leaves one row saying which
mind made it, what kind it was, and the wording before and after, and a
deleted rule's row alone is enough to put the rule back.

The scratch database is shared by the whole run, so every rule here carries
wording of its own and the record is read per rule.
"""

from __future__ import annotations

import uuid

import pytest

from hive_data import memory, shared_rules
from hive_data.errors import ValueRefused


def _tag() -> str:
    return uuid.uuid4().hex[:8]


def _rule(wording: str) -> dict:
    return {"content": wording, "tier": "standing",
            "data_class": "feedback", "tags": "planning",
            "source": "always-remember", "created_at": 100}


async def test_adding_changing_and_deleting_a_rule_each_leave_its_record(connected):
    mind = f"mind-{_tag()}"
    first, second = f"always plan first {_tag()}", f"plan, then build {_tag()}"

    added = await shared_rules.add(by=mind, values=_rule(first), at=10.0)
    rule_id = added["row"]["id"]
    stored = await memory.get(rule_id)
    assert stored["mind_id"] == "shared"
    assert stored["content"] == first

    changed = await shared_rules.change(rule_id, by=mind, content=second, at=20.0)
    assert (await memory.get(rule_id))["content"] == second
    assert changed["row"]["tier"] == "standing"
    assert changed["row"]["data_class"] == "feedback"

    removed = await shared_rules.remove(rule_id, by=mind, at=30.0)
    assert await memory.get(rule_id) is None
    assert removed["row"]["content"] == second

    record = await shared_rules.changes(memory_id=rule_id)
    assert [(r["kind"], r["mind_id"], r["before_content"], r["after_content"], r["at"])
            for r in reversed(record)] == [
        ("added", mind, None, first, 10.0),
        ("changed", mind, first, second, 20.0),
        ("deleted", mind, second, None, 30.0),
    ]


async def test_a_deleted_rule_is_put_back_from_its_record_alone(connected):
    mind = f"mind-{_tag()}"
    wording = f"never merge unreviewed work {_tag()}"
    rule_id = (await shared_rules.add(by=mind, values=_rule(wording)))["row"]["id"]
    await shared_rules.remove(rule_id, by=mind)

    kept = (await shared_rules.changes(memory_id=rule_id))[0]
    assert kept["kind"] == "deleted"
    back = await shared_rules.add(by=mind, values={
        "content": kept["before_content"], "tier": kept["tier"],
        "data_class": kept["data_class"], "tags": kept["tags"],
        "source": kept["source"], "created_at": 200})

    restored = await memory.get(back["row"]["id"])
    assert (restored["content"], restored["tier"], restored["data_class"],
            restored["tags"], restored["source"], restored["mind_id"]) == (
        wording, "standing", "feedback", "planning", "always-remember", "shared")


async def test_a_memory_that_is_not_a_hive_wide_rule_is_refused_and_left_alone(connected):
    owner = f"mind-{_tag()}"
    wording = f"my own note {_tag()}"
    written = await memory.store(mind_id=owner, content=wording,
                                 tier="contextual", data_class="feedback",
                                 created_at=100)
    own = written["row"]["id"]

    with pytest.raises(ValueRefused):
        await shared_rules.change(own, by=owner, content="rewritten")
    with pytest.raises(ValueRefused):
        await shared_rules.remove(own, by=owner)

    assert (await memory.get(own))["content"] == wording
    assert await shared_rules.changes(memory_id=own) == []


def _said(cannot: str | None = None) -> dict:
    return shared_rules.notice("skippy", cannot)


async def _notice(rule_id: int) -> dict:
    row = (await shared_rules.changes(memory_id=rule_id))[0]
    return {k: row[k] for k in ("announce_state", "announce_error",
                                "announced_at")}


async def test_a_queued_notice_is_handed_to_its_own_minds_bot_once_and_a_row_nobody_put_up_never(connected):
    mind, other = f"mind-{_tag()}", f"mind-{_tag()}"
    wording = f"said once {_tag()}"
    put_up = await shared_rules.add(by=mind, values=_rule(wording), at=1000.0,
                                    notice=_said())
    never = await shared_rules.add(by=mind, values=_rule(f"old {_tag()}"),
                                   at=1000.0)

    assert await shared_rules.claim_notices(other, 1010.0) == []
    first = await shared_rules.claim_notices(mind, 1010.0)
    again = await shared_rules.claim_notices(mind, 1011.0)

    assert [(n["id"], n["announce_text"]) for n in first] == [(
        put_up["change"]["id"],
        f"Skippy added shared standing rule {put_up['row']['id']}. "
        f"It now reads:\n\n{wording}")]
    assert again == []
    assert (await _notice(never["row"]["id"]))["announce_state"] is None


async def test_notices_are_handed_out_oldest_first_and_only_a_few_at_a_time(connected):
    mind = f"mind-{_tag()}"
    made = [(await shared_rules.add(by=mind, values=_rule(f"n{i} {_tag()}"),
                                    at=1000.0 + i, notice=_said()))["change"]["id"]
            for i in range(shared_rules.NOTICE_BATCH + 1)]

    first = [n["id"] for n in await shared_rules.claim_notices(mind, 1010.0)]
    rest = [n["id"] for n in await shared_rules.claim_notices(mind, 1011.0)]

    assert first == made[:2]
    assert rest == made[2:]


async def test_a_long_rule_is_cut_short_in_its_notice(connected):
    mind = f"mind-{_tag()}"
    long = f"{_tag()} " + "word " * 200
    added = await shared_rules.add(by=mind, values=_rule(long), at=1000.0,
                                   notice=_said())

    text = (await shared_rules.claim_notices(mind, 1010.0))[0]["announce_text"]

    head = f"Skippy added shared standing rule {added['row']['id']}. It now reads:\n\n"
    assert text == head + long[:600].rstrip() + " […]"


async def test_a_change_with_no_chat_to_say_it_in_is_recorded_as_not_told_from_the_start(connected):
    mind = f"mind-{_tag()}"
    added = await shared_rules.add(
        by=mind, values=_rule(f"nobody to tell {_tag()}"), at=1000.0,
        notice=_said("skippy has no owner, so there is nobody to announce to"))

    assert added["change"]["announce_state"] == "failed"
    assert await _notice(added["row"]["id"]) == {
        "announce_state": "failed", "announced_at": None,
        "announce_error": "skippy has no owner, so there is nobody to announce to"}
    assert await shared_rules.claim_notices(mind, 1010.0) == []


async def test_the_bots_report_settles_a_notice_once_and_only_for_the_mind_that_made_the_change(connected):
    mind, other = f"mind-{_tag()}", f"mind-{_tag()}"
    sent = await shared_rules.add(by=mind, values=_rule(f"sent {_tag()}"),
                                  at=1000.0, notice=_said())
    refused = await shared_rules.add(by=mind, values=_rule(f"refused {_tag()}"),
                                     at=1000.0, notice=_said())
    await shared_rules.claim_notices(mind, 1010.0)

    stolen = await shared_rules.settle_notice(
        sent["change"]["id"], True, mind_id=other, at=1020.0)
    assert stolen is False
    assert (await _notice(sent["row"]["id"]))["announce_state"] == "sending"

    # A notice no bot has taken cannot be reported on: the mind holds the
    # same key as its bot, and could otherwise call its own notice sent.
    waiting = await shared_rules.add(by=mind, values=_rule(f"waiting {_tag()}"),
                                     at=1015.0, notice=_said())
    never = await shared_rules.add(by=mind, values=_rule(f"never {_tag()}"),
                                   at=1015.0)
    for unsent in (waiting, never):
        for delivered in (True, False):
            assert await shared_rules.settle_notice(
                unsent["change"]["id"], delivered, "made up", mind_id=mind,
                at=1020.0) is False
    assert (await _notice(waiting["row"]["id"]))["announce_state"] == "queued"
    assert (await _notice(never["row"]["id"]))["announce_state"] is None

    assert await shared_rules.settle_notice(
        sent["change"]["id"], True, mind_id=mind, at=1020.0) is True
    assert await shared_rules.settle_notice(
        refused["change"]["id"], False, "Telegram refused it: Forbidden",
        mind_id=mind, at=1020.0) is True
    # A second report changes nothing, either way round.
    assert await shared_rules.settle_notice(
        sent["change"]["id"], False, "late", mind_id=mind, at=1030.0) is False
    assert await shared_rules.settle_notice(
        refused["change"]["id"], True, mind_id=mind, at=1030.0) is False

    assert await _notice(sent["row"]["id"]) == {
        "announce_state": "delivered", "announced_at": 1020.0,
        "announce_error": None}
    assert await _notice(refused["row"]["id"]) == {
        "announce_state": "failed", "announced_at": None,
        "announce_error": "Telegram refused it: Forbidden"}


async def test_a_notice_taken_and_never_reported_on_becomes_unconfirmed_and_a_late_report_still_settles_it(connected):
    mind = f"mind-{_tag()}"
    added = await shared_rules.add(by=mind, values=_rule(f"taken {_tag()}"),
                                   at=1000.0, notice=_said())
    rule = added["row"]["id"]
    await shared_rules.claim_notices(mind, 1010.0)
    window = shared_rules.NOTICE_UNCONFIRMED_AFTER_SECONDS

    await shared_rules.sweep_notices(1010.0 + window - 1)
    assert (await _notice(rule))["announce_state"] == "sending"

    swept = await shared_rules.sweep_notices(1010.0 + window)
    assert added["change"]["id"] in [row["id"] for row in swept]
    now = await _notice(rule)
    assert now["announce_state"] == "unconfirmed"
    assert "did not say within 60 seconds" in now["announce_error"]
    # Never put up again: nobody knows it was not sent.
    assert await shared_rules.claim_notices(mind, 1010.0 + window + 1) == []

    assert await shared_rules.settle_notice(
        added["change"]["id"], True, mind_id=mind, at=1200.0) is True
    assert await _notice(rule) == {"announce_state": "delivered",
                                   "announced_at": 1200.0,
                                   "announce_error": None}


async def test_a_notice_no_bot_collected_for_a_day_is_recorded_as_not_sent_and_is_not_sent_late(connected):
    mind, late = f"mind-{_tag()}", f"mind-{_tag()}"
    added = await shared_rules.add(by=mind, values=_rule(f"stale {_tag()}"),
                                   at=1000.0, notice=_said())
    in_time = await shared_rules.add(by=late, values=_rule(f"just {_tag()}"),
                                     at=1000.0, notice=_said())
    old = await shared_rules.add(by=mind, values=_rule(f"before {_tag()}"),
                                 at=1000.0)
    rule = added["row"]["id"]
    day = 24 * 60 * 60

    # One second short of a day it is still news: not swept, and collected.
    await shared_rules.sweep_notices(1000.0 + day - 1)
    assert (await _notice(rule))["announce_state"] == "queued"
    assert [n["id"] for n in await shared_rules.claim_notices(
        late, 1000.0 + day - 1)] == [in_time["change"]["id"]]

    # A bot that comes back after a day is not handed yesterday's wording,
    # whether or not anything swept the row first.
    assert await shared_rules.claim_notices(mind, 1000.0 + day) == []
    assert (await _notice(rule))["announce_state"] == "queued"

    swept = await shared_rules.sweep_notices(1000.0 + day)
    assert added["change"]["id"] in [row["id"] for row in swept]
    # A row nobody put up is as old and is left exactly as it was.
    assert old["change"]["id"] not in [row["id"] for row in swept]
    assert await _notice(old["row"]["id"]) == {
        "announce_state": None, "announce_error": None, "announced_at": None}
    now = await _notice(rule)
    assert now["announce_state"] == "failed"
    assert "within 24 hours" in now["announce_error"]


@pytest.mark.parametrize("request_id, names", [
    ("shared-rule-change-12", 12),
    ("shared-rule-change-12abc", None),
    ("shared-rule-change--5", None),
    ("shared-rule-change-+5", None),
    ("shared-rule-change-1234567890123456789", None),
    ("shared-rule-change-", None),
    ("x-shared-rule-change-12", None),
])
def test_a_notice_id_names_a_change_only_when_it_is_exactly_one(request_id, names):
    assert shared_rules.change_id_of(request_id) == names
