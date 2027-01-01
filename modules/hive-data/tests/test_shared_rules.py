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


async def test_telling_is_marked_on_the_record_told_or_not(connected):
    mind = f"mind-{_tag()}"
    told = await shared_rules.add(by=mind, values=_rule(f"told {_tag()}"))
    untold = await shared_rules.add(by=mind, values=_rule(f"untold {_tag()}"))

    await shared_rules.mark_announced(told["change"]["id"], at=55.0)
    await shared_rules.mark_announced(untold["change"]["id"],
                                      error="Telegram API returned 502")

    a = (await shared_rules.changes(memory_id=told["row"]["id"]))[0]
    b = (await shared_rules.changes(memory_id=untold["row"]["id"]))[0]
    assert (a["announced_at"], a["announce_error"]) == (55.0, None)
    assert (b["announced_at"], b["announce_error"]) == (None, "Telegram API returned 502")
