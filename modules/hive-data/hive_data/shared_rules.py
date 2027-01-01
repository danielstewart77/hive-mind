"""A mind's changes to the hive-wide rules, each written with its record.

A memory filed under the `shared` sentinel is a hive-wide rule: every mind
reads it into its prompt on every turn. A mind that an administrator has
given the `change-shared-rules` access (`hive_data.access_grants`) may add
one, change its wording and delete one (feature 1166). Whether the mind
holds the access is the memory store's question, asked on every attempt;
this module is what runs once the answer is yes.

**A rule never changes without its record.** Every operation here writes
the change and its row in `memory.shared_rule_changes` in one unit of work:
both land or neither does. The row names the mind, the time, the kind of
change and the wording before and after, and carries the rule's own
attributes, so a deleted rule can be put back from the row alone.

**The row is locked before it is read.** Two minds changing one rule at the
same moment each record the wording the other left, in the order they
landed, and neither change is lost from the record.

**A rule is never moved.** Nothing here reassigns a memory into or out of
`shared`: a rule is added as one and deleted as one, so the record of what
every mind was told has no third kind of entry to misread.

Telling a person about a change is not done here. The caller sends the
message after the unit has committed and reports the outcome with
`mark_announced`; a message that could not be sent never undoes a change.
"""

from __future__ import annotations

import time
from typing import Any, Sequence

from . import _sql
from . import memory
from .core import _execute, _fetch, _fetch_one
from .errors import ValueRefused
from .rows import UNSET
from .schema import qualified, select_list
from .unit import Unit, transaction

Row = dict[str, Any]

#: The provenance of a hive-wide rule.
SHARED = "shared"

ADDED = "added"
CHANGED = "changed"
DELETED = "deleted"

CHANGES = "memory.shared_rule_changes"

_MEMORY_COLUMNS = ("id", "mind_id", "content", "tags", "source",
                   "data_class", "tier")


def _by(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueRefused(
            "a change to a hive-wide rule names the mind that made it")
    return text


async def _locked(unit: Unit, memory_id: int) -> Row | None:
    columns = ", ".join(f'"{c}"' for c in _MEMORY_COLUMNS)
    return await unit.fetch_one(
        f'SELECT {columns} FROM {qualified("memories")} '
        'WHERE "id" = $1 FOR UPDATE', int(memory_id))


async def _record(unit: Unit, *, memory_id: int, by: str, kind: str,
                  before: str | None, after: str | None, rule: Row,
                  at: float) -> Row:
    sql, args = _sql.insert(CHANGES, {
        "memory_id": int(memory_id), "mind_id": by, "kind": kind,
        "before_content": before, "after_content": after,
        "tier": rule.get("tier"), "data_class": rule.get("data_class"),
        "tags": rule.get("tags"), "source": rule.get("source"), "at": at,
    }, returning=("id",))
    written = await unit.execute_returning(sql, *args)
    return {"id": written["row"]["id"], "memory_id": int(memory_id),
            "mind_id": by, "kind": kind, "before_content": before,
            "after_content": after, "at": at}


async def add(*, by: str, values: dict[str, Any], at: float | None = None,
              unit: Unit | None = None) -> Row:
    """Add a hive-wide rule and record it.

    `values` are `memory.store`'s own keyword arguments; the provenance is
    `shared` whatever they say. Returns `{"row": {"id"}, "change": {...}}`.
    """
    who = _by(by)
    now = time.time() if at is None else at
    content = values.get("content")
    if not str(content or "").strip():
        raise ValueRefused("a hive-wide rule has wording")

    async def _write(u: Unit) -> Row:
        written = await memory.store(**{**values, "mind_id": SHARED}, unit=u)
        rule_id = int(written["row"]["id"])
        rule = {k: (None if values.get(k, UNSET) is UNSET else values.get(k))
                for k in ("tier", "data_class", "tags", "source")}
        change = await _record(u, memory_id=rule_id, by=who, kind=ADDED,
                               before=None, after=str(content), rule=rule,
                               at=now)
        return {"row": {"id": rule_id}, "change": change}

    if unit is not None:
        return await _write(unit)
    async with transaction() as u:
        return await _write(u)


async def change(memory_id: int, *, by: str, content: Any = UNSET,
                 embedding: Sequence[float] | None = None,
                 tags: Any = UNSET, at: float | None = None,
                 unit: Unit | None = None) -> Row | None:
    """Change a hive-wide rule's wording (with its embedding) or its tags,
    and record it.

    Nothing else about the rule moves: its kind, its tier and where it is
    filed stay as they were. None when there is no such memory; refused when
    it is not shared. Returns `{"row": {...the rule as it now stands},
    "change": {...}}`.

    A call that would leave the rule exactly as it is writes nothing and
    records nothing: `change` is None in the answer. The record is of what
    every mind was told, and nothing they were told moved.
    """
    who = _by(by)
    now = time.time() if at is None else at
    sets: dict[str, Any] = {}
    if content is not UNSET:
        if not str(content or "").strip():
            raise ValueRefused("a hive-wide rule has wording")
        sets["content"] = str(content)
        sets["embedding"] = (None if embedding is None
                             else [float(v) for v in embedding])
    if tags is not UNSET:
        sets["tags"] = tags
    if not sets:
        raise ValueRefused("no fields provided to update")

    async def _write(u: Unit) -> Row | None:
        before = await _locked(u, memory_id)
        if before is None:
            return None
        if str(before["mind_id"] or "") != SHARED:
            raise ValueRefused("this memory is not a hive-wide rule")
        same_wording = ("content" not in sets
                        or sets["content"] == str(before["content"]))
        same_tags = ("tags" not in sets
                     or str(sets["tags"] or "") == str(before["tags"] or ""))
        if same_wording and same_tags:
            return {"row": before, "change": None}
        names = list(sets)
        assignments = ", ".join(f'"{n}" = ${i + 1}' for i, n in enumerate(names))
        returning = ", ".join(f'"{c}"' for c in _MEMORY_COLUMNS)
        after = await u.fetch_one(
            f'UPDATE {qualified("memories")} SET {assignments} '
            f'WHERE "id" = ${len(names) + 1} RETURNING {returning}',
            *[sets[n] for n in names], int(memory_id))
        recorded = await _record(
            u, memory_id=int(memory_id), by=who, kind=CHANGED,
            before=str(before["content"]), after=str(after["content"]),
            rule=after, at=now)
        return {"row": after, "change": recorded}

    if unit is not None:
        return await _write(unit)
    async with transaction() as u:
        return await _write(u)


async def remove(memory_id: int, *, by: str, at: float | None = None,
                 unit: Unit | None = None) -> Row | None:
    """Delete a hive-wide rule and record it, wording and attributes kept.

    None when there is no such memory; refused when it is not shared.
    Returns `{"row": {...the rule as it was}, "change": {...}}`.
    """
    who = _by(by)
    now = time.time() if at is None else at

    async def _write(u: Unit) -> Row | None:
        before = await _locked(u, memory_id)
        if before is None:
            return None
        if str(before["mind_id"] or "") != SHARED:
            raise ValueRefused("this memory is not a hive-wide rule")
        await memory.delete(int(memory_id), unit=u)
        recorded = await _record(
            u, memory_id=int(memory_id), by=who, kind=DELETED,
            before=str(before["content"]), after=None, rule=before, at=now)
        return {"row": before, "change": recorded}

    if unit is not None:
        return await _write(unit)
    async with transaction() as u:
        return await _write(u)


async def changes(*, limit: int = 50, memory_id: int | None = None,
                  unit: Unit | None = None) -> list[Row]:
    """The record, newest first: all of it, or one rule's."""
    size = max(1, min(int(limit), 500))
    columns = select_list(CHANGES)
    if memory_id is None:
        return await _fetch(
            unit, f'SELECT {columns} FROM {qualified(CHANGES)} '
            'ORDER BY "id" DESC LIMIT $1', size)
    return await _fetch(
        unit, f'SELECT {columns} FROM {qualified(CHANGES)} '
        'WHERE "memory_id" = $1 ORDER BY "id" DESC LIMIT $2',
        int(memory_id), size)


async def mark_announced(change_id: int, *, error: str | None = None,
                         at: float | None = None,
                         unit: Unit | None = None) -> None:
    """Say whether the person was told about one change.

    No error: told, at this time. An error: not told, and why — the change
    stands either way, and the row is how anybody finds out it went unsaid.
    """
    now = time.time() if at is None else at
    if error is None:
        await _execute(
            unit, f'UPDATE {qualified(CHANGES)} SET "announced_at" = $1, '
            '"announce_error" = NULL WHERE "id" = $2', now, int(change_id))
        return
    await _execute(
        unit, f'UPDATE {qualified(CHANGES)} SET "announce_error" = $1 '
        'WHERE "id" = $2', str(error)[:500], int(change_id))
