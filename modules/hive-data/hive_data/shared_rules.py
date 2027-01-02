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

**The notice is written with the change.** The person who owns the mind
that made a change is told by that mind's own bot, the way an approval
request is announced: nothing here, and nothing in the memory store, sends
to Telegram. The caller passes `notice(...)`, and the change's row is
written already saying the notice is queued, or failed and why when there
is no chat to say it in, so a change that landed is never a row whose
notice nobody knows about. The gateway hands a queued notice to the mind's
bot once (`claim_notices`), the bot's report settles it (`settle_notice`),
and `sweep_notices` records the ones that were taken and never reported on
or waited too long to still be news. None of that ever undoes a change.

A row whose `announce_state` is null was never put up: every row from
before the notice moved here, and every row the previous release writes.
Nothing below hands one of those out or settles it.
"""

from __future__ import annotations

import re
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

# The states a notice moves through, the same five an approval notice has.
NOTICE_QUEUED = "queued"
NOTICE_SENDING = "sending"
NOTICE_DELIVERED = "delivered"
NOTICE_FAILED = "failed"
#: Taken by the bot and never reported on: not known sent, not known missed.
#: It is never put up again, and a late report still settles it.
NOTICE_UNCONFIRMED = "unconfirmed"

#: How long a notice may stay "sending" before it is recorded as unconfirmed.
NOTICE_UNCONFIRMED_AFTER_SECONDS = 60

#: How long a notice may wait for its bot. Past this it is no longer news:
#: the rule may have changed again, and a bot that comes back after days
#: must not say a stale wording as though it were current.
NOTICE_EXPIRES_AFTER_SECONDS = 24 * 60 * 60

#: How many notices one collection hands a bot. The bot says them one after
#: another, each with up to three tries a few seconds apart, and all of them
#: are timed from the moment they were taken: two fit well inside the
#: unconfirmed window even when Telegram is slow, and a backlog drains over
#: the next polls.
NOTICE_BATCH = 2

#: What a notice is called on the gateway's announcement routes, which also
#: carry approval requests (whose ids are UUIDs and never start like this).
NOTICE_ID_PREFIX = "shared-rule-change-"
_NOTICE_ID = re.compile(re.escape(NOTICE_ID_PREFIX) + r"([0-9]{1,18})", re.ASCII)

_WORDING_SHOWN = 600


def notice(who: str, cannot: str | None = None) -> Row:
    """What a write is told about its notice: who to name as having made the
    change, and, when there is no chat to say it in, the sentence saying why
    (`broker_ops.announcement_chat`'s reason)."""
    return {"who": str(who or "").strip() or "A mind",
            "cannot": str(cannot).strip()[:500] if cannot else None}


def notice_text(kind: str, memory_id: int, before: str | None,
                after: str | None, who: str) -> str:
    """The one message a person gets about one change to a hive-wide rule."""
    verb = {ADDED: "added", CHANGED: "changed", DELETED: "deleted"}[kind]
    wording = after or before or ""
    label = "It read" if kind == DELETED else "It now reads"
    if kind == CHANGED and before == after:
        verb, label = "changed the tags of", "Its wording is unchanged"
    if len(wording) > _WORDING_SHOWN:
        wording = wording[:_WORDING_SHOWN].rstrip() + " […]"
    name = who[:1].upper() + who[1:]
    return f"{name} {verb} shared standing rule {memory_id}. {label}:\n\n{wording}"


def notice_id(change_id: int) -> str:
    """The id a notice travels under on the gateway's announcement routes."""
    return f"{NOTICE_ID_PREFIX}{int(change_id)}"


def is_notice_id(request_id: str) -> bool:
    """Whether an id on the announcement routes claims to be one of these,
    well formed or not. One that does is never treated as an approval's."""
    return str(request_id or "").startswith(NOTICE_ID_PREFIX)


def change_id_of(request_id: str) -> int | None:
    """The change a notice id names, or None when it names none."""
    found = _NOTICE_ID.fullmatch(str(request_id or ""))
    return int(found.group(1)) if found else None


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
                  at: float, said: Row | None = None) -> Row:
    values = {
        "memory_id": int(memory_id), "mind_id": by, "kind": kind,
        "before_content": before, "after_content": after,
        "tier": rule.get("tier"), "data_class": rule.get("data_class"),
        "tags": rule.get("tags"), "source": rule.get("source"), "at": at,
    }
    state = error = None
    if said is not None:
        error = said.get("cannot") or None
        state = NOTICE_FAILED if error else NOTICE_QUEUED
        values.update({
            "announce_state": state, "announce_error": error,
            "announce_text": notice_text(kind, int(memory_id), before, after,
                                         str(said.get("who") or "A mind")),
        })
    sql, args = _sql.insert(CHANGES, values, returning=("id",))
    written = await unit.execute_returning(sql, *args)
    return {"id": written["row"]["id"], "memory_id": int(memory_id),
            "mind_id": by, "kind": kind, "before_content": before,
            "after_content": after, "at": at,
            "announce_state": state, "announce_error": error}


async def add(*, by: str, values: dict[str, Any], at: float | None = None,
              notice: Row | None = None, unit: Unit | None = None) -> Row:
    """Add a hive-wide rule and record it.

    `values` are `memory.store`'s own keyword arguments; the provenance is
    `shared` whatever they say. Returns `{"row": {"id"}, "change": {...}}`.
    With `notice` (see `notice()`), the row is written with its notice
    queued for the mind's bot, or failed and why; the same for `change` and
    `remove`.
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
                               at=now, said=notice)
        return {"row": {"id": rule_id}, "change": change}

    if unit is not None:
        return await _write(unit)
    async with transaction() as u:
        return await _write(u)


async def change(memory_id: int, *, by: str, content: Any = UNSET,
                 embedding: Sequence[float] | None = None,
                 tags: Any = UNSET, at: float | None = None,
                 notice: Row | None = None,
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
            rule=after, at=now, said=notice)
        return {"row": after, "change": recorded}

    if unit is not None:
        return await _write(unit)
    async with transaction() as u:
        return await _write(u)


async def remove(memory_id: int, *, by: str, at: float | None = None,
                 notice: Row | None = None,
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
            before=str(before["content"]), after=None, rule=before, at=now,
            said=notice)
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


# -------------------------------------------------------------------- notices

async def claim_notices(mind_id: str, now: float, *,
                        limit: int = NOTICE_BATCH,
                        unit: Unit | None = None) -> list[Row]:
    """Take the notices waiting for one mind's bot, once each.

    Only changes that mind made, only ones still queued, and only ones young
    enough to still be news. What is taken moves from queued to sending in
    the same statement, so two polls of one bot never hand a notice to both.
    Oldest first.
    """
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise ValueRefused(
            f"a collection limit of {limit!r} is not a cap. Pass a positive "
            f"count, or leave it out for {NOTICE_BATCH}.")
    table = qualified(CHANGES)
    taken = await _fetch(
        unit,
        f'UPDATE {table} SET "announce_state" = $3, "announce_taken_at" = $2 '
        f'WHERE "id" IN (SELECT "id" FROM {table} '
        'WHERE "mind_id" = $1 AND "announce_state" = $4 AND "at" > $5 '
        'ORDER BY "id" LIMIT $6 FOR UPDATE SKIP LOCKED) '
        'RETURNING "id", "memory_id", "kind", "mind_id", "announce_text"',
        str(mind_id), float(now), NOTICE_SENDING, NOTICE_QUEUED,
        float(now) - NOTICE_EXPIRES_AFTER_SECONDS, limit)
    # The inner query picks the oldest; an UPDATE returns them in no order.
    return sorted(taken, key=lambda row: row["id"])


async def settle_notice(change_id: int, delivered: bool,
                        detail: str | None = None, *,
                        mind_id: str | None = None, at: float | None = None,
                        unit: Unit | None = None) -> bool:
    """Record how a notice went: delivered, or failed and why. Returns
    whether this call settled it.

    Settled once: a notice already delivered or failed is not rewritten, so
    a late second report cannot turn a failure into a success or back. One
    only recorded as unconfirmed is still open to the bot's late word. Only
    a notice a bot has taken can be reported on: one still queued was never
    handed to anybody, so a report on it is not the bot's and settles
    nothing (the bot and its mind hold the same key). A row nobody put up is
    never touched. With `mind_id`, only that mind's own change is.
    """
    now = time.time() if at is None else at
    sql = (f'UPDATE {qualified(CHANGES)} SET "announce_state" = $2, '
           '"announced_at" = $3, "announce_error" = $4 WHERE "id" = $1 '
           'AND "announce_state" IN ($5, $6)')
    args: list[Any] = [
        int(change_id),
        NOTICE_DELIVERED if delivered else NOTICE_FAILED,
        now if delivered else None,
        None if delivered else (str(detail or "").strip()[:500]
                                or "No reason was given by the chat bot."),
        NOTICE_SENDING, NOTICE_UNCONFIRMED]
    if mind_id is not None:
        sql += ' AND "mind_id" = $7'
        args.append(str(mind_id))
    changed = await _execute(unit, sql, *args)
    return int(changed["rows"]) == 1


async def sweep_notices(now: float, *,
                        unit: Unit | None = None) -> list[Row]:
    """Record every notice, of any mind, that can no longer simply be sent:
    one a bot took more than a minute before `now` and never reported on
    becomes unconfirmed, and one still queued after a day becomes failed.
    Each says why. Returns what was changed, as it now stands."""
    table = qualified(CHANGES)
    returning = ('RETURNING "id", "memory_id", "mind_id", "kind", '
                 '"announce_state", "announce_error"')
    stuck = await _fetch(
        unit,
        f'UPDATE {table} SET "announce_state" = $1, "announce_error" = $2 '
        f'WHERE "announce_state" = $3 AND "announce_taken_at" <= $4 {returning}',
        NOTICE_UNCONFIRMED,
        ("the mind's chat bot took the notice but did not say within "
         f"{NOTICE_UNCONFIRMED_AFTER_SECONDS} seconds whether Telegram sent "
         "it, so it is not known whether the owner was told."),
        NOTICE_SENDING, float(now) - NOTICE_UNCONFIRMED_AFTER_SECONDS)
    hours = NOTICE_EXPIRES_AFTER_SECONDS // 3600
    stale = await _fetch(
        unit,
        f'UPDATE {table} SET "announce_state" = $1, "announce_error" = $2 '
        f'WHERE "announce_state" = $3 AND "at" <= $4 {returning}',
        NOTICE_FAILED,
        (f"the mind's chat bot did not collect the notice within {hours} "
         "hours, so it was not sent: the owner was not told."),
        NOTICE_QUEUED, float(now) - NOTICE_EXPIRES_AFTER_SECONDS)
    return [*stuck, *stale]
