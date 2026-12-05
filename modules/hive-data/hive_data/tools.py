"""The named operations over the `tools` schema.

hive-tools is the hive's hands: gmail, calendar, the browser, docker. What it
keeps in a database is small and all of it is about permission — who may call
a tool, which calls need a person to say yes first, and which have been said
yes to already.

Two things here are not simply ported. The expiry of a pending approval was
computed in Python and then written back as a second statement, so a request
could be decided and expire between the read and the write; `decide_request`
puts the whole rule in one statement and reports whether it changed anything.
And `tools.users` is a different registry from `core.users` - hive-tools'
own logins, not the console's people - which is why every table here is
declared `schema.table` rather than by the bare name `core` already spoke
for.

Every operation takes an optional `unit` and behaves as the `core` ones do:
given one it runs inside that caller's transaction, given none it runs on its
own connection and commits by itself.
"""

from __future__ import annotations

from typing import Any

from . import _sql
from .core import _execute, _execute_returning, _fetch, _fetch_one
from .errors import Conflict, ValueRefused
from .schema import COLUMNS, qualified, select_list
from .unit import Unit

Row = dict[str, Any]

#: The newest requests the approvals page renders, and how many. Carried from
#: hive-tools' own listing rather than widened: the page has no paging, so a
#: larger number is a longer page and not more information.
QUEUE_LIMIT = 50

TOKENS = "tools.api_tokens"
REQUESTS = "tools.hitl_requests"
GRANTS = "tools.sudo_grants"
SETTINGS = "tools.tool_hitl_settings"
USERS = "tools.users"
CONNECTIONS = "tools.connections"

#: The accounts a person can connect (step 27). Connecting Google writes the
#: first two from one consent.
SERVICES = ("gmail", "calendar", "linkedin")

#: The one status a request can be decided from. Written here rather than at
#: each call site because it is the guard in `decide_request`'s statement as
#: well as the value `create_request` writes.
PENDING = "pending"


# ---------------------------------------------------------------- approvals

async def create_request(request_id: str, tool_name: str, caller_mind: str,
                         params_json: str, created_at: int, expires_at: int,
                         *, status: str = PENDING,
                         tool_method: str | None = None,
                         tool_path: str | None = None,
                         tool_body: str | None = None,
                         owner: str | None = None,
                         connection_id: int | None = None,
                         unit: Unit | None = None) -> Row:
    """Record a call waiting on a person.

    `owner` and `connection_id` are whose mind asked and which connected
    account the call would use, as they were when it asked: a yes is only for
    that person's account, never for one that replaced it."""
    sql, args = _sql.insert(REQUESTS, {
        "id": request_id, "tool_name": tool_name, "caller_mind": caller_mind,
        "params_json": params_json, "status": status,
        "created_at": created_at, "expires_at": expires_at,
        "tool_method": tool_method, "tool_path": tool_path,
        "tool_body": tool_body, "owner": owner,
        "connection_id": connection_id,
    })
    return await _execute(unit, sql, *args)


async def request(request_id: str, *, unit: Unit | None = None) -> Row | None:
    """One request by id, or None when there is no such request.

    None rather than an empty dict, for the reason the `core` reads give: an
    empty dict is a row with no columns, and a caller testing it for truth
    cannot tell the two apart.
    """
    return await _fetch_one(
        unit,
        f"SELECT {select_list(REQUESTS)} FROM {qualified(REQUESTS)} "
        "WHERE id = $1", request_id)


async def request_payload(request_id: str, *,
                          unit: Unit | None = None) -> Row | None:
    """A request with the call it captured, for replaying an approved one.

    The one read that names the private columns. Everything else about a
    request is on `request`; the body is here, so a listing cannot pick it
    up by accident.
    """
    columns = ("id", "tool_name", "caller_mind", "status", "params_json",
               "tool_method", "tool_path", "tool_body")
    return await _fetch_one(
        unit,
        f"SELECT {select_list(REQUESTS, columns)} "
        f"FROM {qualified(REQUESTS)} WHERE id = $1", request_id)


async def recent_requests(*, limit: int = QUEUE_LIMIT,
                          unit: Unit | None = None) -> list[Row]:
    """The approvals queue as the page shows it: newest first, capped.

    Every status, not only the pending ones. The page is a log of what has
    been asked as much as a list of what is waiting, and a queue that hid
    yesterday's denials would read as though nothing had ever been refused.

    A limit is required to be a cap. `LIMIT NULL` is no limit at all, and
    `None` is the natural spelling of "no cap" coming off an HTTP query
    parameter - which would quietly return every request in the table from
    a route that reads as paged.
    """
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise ValueRefused(
            f"a queue limit of {limit!r} is not a cap. LIMIT NULL is no "
            "limit, and this listing is the whole approvals table when it "
            "is not capped. Pass a positive count, or leave it out for "
            f"{QUEUE_LIMIT}.")
    return await _fetch(
        unit,
        f"SELECT {select_list(REQUESTS)} FROM {qualified(REQUESTS)} "
        "ORDER BY created_at DESC, id DESC LIMIT $1", limit)


async def waiting_requests(now: int, *, limit: int = QUEUE_LIMIT,
                           unit: Unit | None = None) -> list[Row]:
    """Requests still waiting on a person at `now`, newest first, without the
    captured call."""
    return await _fetch(
        unit,
        f"SELECT {select_list(REQUESTS)} FROM {qualified(REQUESTS)} "
        "WHERE status = $1 AND expires_at >= $2 "
        "ORDER BY created_at DESC, id DESC LIMIT $3", PENDING, now, limit)


async def pending_request(request_id: str, now: int, *,
                          unit: Unit | None = None) -> Row | None:
    """A request still waiting on a person at `now`, or None.

    `now` is passed in rather than read off the clock here, because the
    caller has already timestamped the decision it is about to make and two
    readings of the clock inside one decision is how a request expires
    halfway through being approved.
    """
    return await _fetch_one(
        unit,
        f"SELECT {select_list(REQUESTS)} FROM {qualified(REQUESTS)} "
        "WHERE id = $1 AND status = $2 AND expires_at >= $3",
        request_id, PENDING, now)


async def decide_request(request_id: str, status: str, decided_at: int,
                         now: int, *, decided_by: str | None = None,
                         unit: Unit | None = None) -> Row:
    """Approve or deny a request, if it is still there to be decided.

    The guard is in the statement. A request that has already been decided,
    or whose expiry has passed, reports zero rows changed rather than being
    overwritten - so two people clicking approve and deny at the same moment
    produce one decision and one caller told it lost.

    The winner is handed the call it just approved. The replay needs the
    method, the path and the body, and re-reading them afterwards is a
    second statement the loser also runs - so they come back with the
    decision rather than being fetched again.
    """
    if status == PENDING:
        raise ValueRefused(
            f"{PENDING!r} is not a decision. Deciding a request back to "
            "pending stamps `decided_at`, reports a row changed, and leaves "
            "the request decidable again, so a caller would be told it won "
            "an arbitration that is still open.")
    values = {"status": status, "decided_at": decided_at,
              "decided_by": decided_by}
    clause, extra_args = _sql.where(
        REQUESTS, {"status": PENDING}, start=len(values) + 2)
    sql, args = _sql.update(
        REQUESTS, values, {"id": request_id},
        extra_where=f'{clause} AND "expires_at" >= ${len(values) + 3}',
        returning=("id", "tool_name", "caller_mind", "params_json",
                   "tool_method", "tool_path", "tool_body", "owner",
                   "connection_id"))
    return await _execute_returning(unit, sql, *args, *extra_args, now)


async def run_out_request(request_id: str, now: int, *,
                          unit: Unit | None = None) -> Row:
    """Let one request still waiting on a person run out, now.

    For a call that stopped waiting (its caller went away, or the service
    that held it restarted): a yes given afterwards would run nothing, so the
    request must not stay decidable. The decision's own statement refuses a
    request past its expiry, so moving the deadline behind `now` is what
    closes it; a request already decided is left as it was.
    """
    return await _execute(
        unit,
        f'UPDATE {qualified(REQUESTS)} SET "expires_at" = $2 '
        'WHERE "id" = $1 AND "status" = $3 AND "expires_at" >= $4',
        request_id, now - 1, PENDING, now)


async def extend_request(request_id: str, expires_at: int, *,
                         unit: Unit | None = None) -> Row:
    """Give a request still waiting on a person longer to wait.

    Guarded on pending for the same reason the decision is: moving the
    expiry of a request that was already denied makes a closed decision
    look open again, and reports a row changed while doing it.
    """
    values = {"expires_at": expires_at}
    clause, extra_args = _sql.where(
        REQUESTS, {"status": PENDING}, start=len(values) + 2)
    sql, args = _sql.update(REQUESTS, values, {"id": request_id},
                            extra_where=clause)
    return await _execute(unit, sql, *args, *extra_args)


# ------------------------------------------------------------ announcements
#
# An approval request is announced on chat to the person who owns the mind that
# asked, by that mind's own bot. The tools write the notice here; the gateway
# hands it to the mind's bot, which sends it and says whether it went. These
# are the four states a notice moves through, kept on the request itself.

ANNOUNCE_QUEUED = "queued"
ANNOUNCE_SENDING = "sending"
ANNOUNCE_DELIVERED = "delivered"
ANNOUNCE_FAILED = "failed"
#: A notice the bot took and never reported on. Not known to have been sent
#: and not known to have been missed: a report that was lost looks the same.
#: A late report from the bot still settles it either way.
ANNOUNCE_UNCONFIRMED = "unconfirmed"

#: How long a notice may stay "sending" before it is recorded as unconfirmed.
#: The bot's own sending takes at most three tries a few seconds apart, and
#: its report one request of ten seconds, so a minute is well past honest
#: slowness and still inside the 110 seconds a call is held for.
ANNOUNCE_UNCONFIRMED_AFTER_SECONDS = 60

#: How many waiting notices one collection hands over. A bot polls every few
#: seconds, so a larger backlog drains over a few polls rather than in one
#: unbounded read.
ANNOUNCE_BATCH = 20


async def announce_request(request_id: str, text: str, *,
                           cannot: str | None = None,
                           unit: Unit | None = None) -> Row:
    """Put a request's notice up for sending, to whichever bot belongs to the
    mind that asked. With `cannot`, the notice has nowhere to go and that
    sentence is recorded as why, so the request says so from the start. A
    request already decided or run out is left alone: there is nothing left
    to announce."""
    state = ANNOUNCE_FAILED if cannot else ANNOUNCE_QUEUED
    return await _execute(
        unit,
        f'UPDATE {qualified(REQUESTS)} SET "announce_state" = $2, '
        '"announce_text" = $3, "announce_detail" = $4 '
        'WHERE "id" = $1 AND "status" = $5',
        request_id, state, text, cannot or None, PENDING)


async def claim_announcements(caller_mind: str, now: int, *,
                              limit: int = ANNOUNCE_BATCH,
                              unit: Unit | None = None) -> list[Row]:
    """Take the notices waiting for one mind's bot, once each.

    Only that mind's own requests, still waiting on a person at `now`. What is
    taken moves from queued to sending in the same statement, so two polls of
    the same bot never hand one notice to both, and a notice is not sent
    twice. Oldest first.
    """
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise ValueRefused(
            f"a collection limit of {limit!r} is not a cap. Pass a positive "
            f"count, or leave it out for {ANNOUNCE_BATCH}.")
    return await _fetch(
        unit,
        f'UPDATE {qualified(REQUESTS)} SET "announce_state" = $3, "announce_at" = $2 '
        'WHERE "id" IN (SELECT "id" FROM ' + qualified(REQUESTS) + ' '
        'WHERE lower("caller_mind") = lower($1) AND "announce_state" = $4 '
        'AND "status" = $5 AND "expires_at" >= $2 '
        'ORDER BY "created_at", "id" LIMIT $6 FOR UPDATE SKIP LOCKED) '
        'RETURNING "id", "tool_name", "caller_mind", "announce_text"',
        caller_mind, now, ANNOUNCE_SENDING, ANNOUNCE_QUEUED, PENDING, limit)


async def settle_announcement(request_id: str, delivered: bool,
                              detail: str | None = None, *,
                              caller_mind: str | None = None,
                              unit: Unit | None = None) -> Row:
    """Record how a notice went: delivered, or failed and why.

    Settled once: a notice already delivered or failed is not rewritten, so a
    late second report cannot turn a failure into a success or back. One only
    recorded as unconfirmed is still open to the bot's late word. With
    `caller_mind`, only that mind's own request is touched.
    """
    state = ANNOUNCE_DELIVERED if delivered else ANNOUNCE_FAILED
    sql = (f'UPDATE {qualified(REQUESTS)} SET "announce_state" = $2, '
           '"announce_detail" = $3 WHERE "id" = $1 '
           'AND "announce_state" IN ($4, $5, $6)')
    args: list[Any] = [request_id, state, None if delivered else detail,
                       ANNOUNCE_QUEUED, ANNOUNCE_SENDING,
                       ANNOUNCE_UNCONFIRMED]
    if caller_mind is not None:
        sql += ' AND lower("caller_mind") = lower($7)'
        args.append(caller_mind)
    return await _execute(unit, sql, *args)


async def unconfirm_stuck_announcements(now: int, *,
                                        after: int = ANNOUNCE_UNCONFIRMED_AFTER_SECONDS,
                                        unit: Unit | None = None) -> list[Row]:
    """Record every notice the bot took more than `after` seconds before
    `now` and never reported on, with the reason, so none stays "sending"
    forever. Returns the `id` and `caller_mind` of each one changed."""
    reason = (f"the mind's chat bot took the notice but did not say within "
              f"{after} seconds whether Telegram sent it, so it is not known "
              "whether the owner was told.")
    return await _fetch(
        unit,
        f'UPDATE {qualified(REQUESTS)} SET "announce_state" = $1, '
        '"announce_detail" = $2 WHERE "announce_state" = $3 '
        'AND "announce_at" <= $4 RETURNING "id", "caller_mind"',
        ANNOUNCE_UNCONFIRMED, reason, ANNOUNCE_SENDING, now - after)


# ------------------------------------------------------------------- grants

async def grant_sudo(tool_name: str, caller_mind: str, granted_at: int,
                     expires_at: int, *, owner: str | None = None,
                     connection_id: int | None = None,
                     unit: Unit | None = None) -> Row:
    """Record that a mind may call a tool without asking, until a time, for
    the person who owned it and the account it would use at that moment."""
    sql, args = _sql.insert(GRANTS, {
        "tool_name": tool_name, "caller_mind": caller_mind,
        "granted_at": granted_at, "expires_at": expires_at,
        "owner": owner, "connection_id": connection_id,
    }, returning=("id",))
    return await _execute_returning(unit, sql, *args)


async def active_grant(tool_name: str, caller_mind: str, now: int, *,
                       owner: str | None = None,
                       connection_id: int | None = None,
                       unit: Unit | None = None) -> Row | None:
    """A grant still live at `now` for this owner and this account, or None.

    Strictly after `now`, which is what hive-tools asks today: a grant whose
    expiry is this instant has run out. A grant made for another owner, for
    an account since replaced or disconnected, or before grants recorded
    either, is not this one: it does not match and the call asks again.
    """
    return await _fetch_one(
        unit,
        f"SELECT {select_list(GRANTS)} FROM {qualified(GRANTS)} "
        "WHERE tool_name = $1 AND caller_mind = $2 AND expires_at > $3 "
        'AND "owner" IS NOT DISTINCT FROM $4 '
        'AND "connection_id" IS NOT DISTINCT FROM $5',
        tool_name, caller_mind, now, owner, connection_id)


# ----------------------------------------------------------------- settings

async def hitl_settings(*, unit: Unit | None = None) -> list[Row]:
    """Every tool's approval mode, in the order the settings page lists."""
    return await _fetch(
        unit,
        f"SELECT {select_list(SETTINGS)} FROM {qualified(SETTINGS)} "
        "ORDER BY tool_name")


async def hitl_setting(tool_name: str, *,
                       unit: Unit | None = None) -> Row | None:
    """One tool's approval mode, or None when it has never been set."""
    return await _fetch_one(
        unit,
        f"SELECT {select_list(SETTINGS)} FROM {qualified(SETTINGS)} "
        "WHERE tool_name = $1", tool_name)


async def seed_hitl_setting(tool_name: str, mode: str,
                            sudo_timeout_minutes: int, *,
                            unit: Unit | None = None) -> Row:
    """Give a tool an approval mode only if it has none.

    hive-tools registers its tools on every boot and seeds the ones it has
    never seen. That write is deliberately insert-if-absent: an operator who
    turned a tool's gate off expects it to stay off across a restart, and a
    replacing write re-arms every gate in the table on the next deploy. The
    row count is how the caller knows which tools were new.
    """
    sql, args = _sql.insert(SETTINGS, {
        "tool_name": tool_name, "mode": mode,
        "sudo_timeout_minutes": sudo_timeout_minutes,
    }, on_conflict='ON CONFLICT ("tool_name") DO NOTHING')
    return await _execute(unit, sql, *args)


async def set_hitl_setting(tool_name: str, mode: str,
                           sudo_timeout_minutes: int, *,
                           unit: Unit | None = None) -> Row:
    """Set a tool's approval mode, replacing whatever it was."""
    sql, args = _sql.insert(SETTINGS, {
        "tool_name": tool_name, "mode": mode,
        "sudo_timeout_minutes": sudo_timeout_minutes,
    }, on_conflict=(
        'ON CONFLICT ("tool_name") DO UPDATE SET '
        '"mode" = excluded."mode", '
        '"sudo_timeout_minutes" = excluded."sudo_timeout_minutes"'))
    return await _execute(unit, sql, *args)


# ------------------------------------------------------------------- tokens

async def create_token(name: str, token_hash: str, created_at: int, *,
                       unit: Unit | None = None) -> Row:
    """Store a new API token by its digest."""
    sql, args = _sql.insert(TOKENS, {
        "name": name, "token_hash": token_hash, "created_at": created_at,
    }, returning=("id",))
    return await _execute_returning(unit, sql, *args)


async def tokens(*, unit: Unit | None = None) -> list[Row]:
    """Every token, newest first, without the digests.

    The digest is declared private: reading one is how a caller
    authenticates as somebody else, and no listing has ever needed it.
    """
    return await _fetch(
        unit,
        f"SELECT {select_list(TOKENS)} FROM {qualified(TOKENS)} "
        "ORDER BY created_at DESC, id DESC")


async def live_token(token_hash: str, *,
                     unit: Unit | None = None) -> Row | None:
    """The token a digest belongs to, while it is still valid."""
    return await _fetch_one(
        unit,
        f'SELECT "id", "name" FROM {qualified(TOKENS)} '
        "WHERE token_hash = $1 AND revoked_at IS NULL", token_hash)


async def record_token_use(token_id: int, at: int, *,
                           unit: Unit | None = None) -> Row:
    """Note when a token was last used."""
    sql, args = _sql.update(TOKENS, {"last_used_at": at}, {"id": token_id})
    return await _execute(unit, sql, *args)


async def revoke_token(token_id: int, at: int, *,
                       unit: Unit | None = None) -> Row:
    """Revoke a token, if it is not revoked already.

    The guard goes through `_sql.where`, which is the only thing that turns
    `None` into `IS NULL`. Spelled as an ordinary condition it becomes
    `revoked_at = NULL`, which is never true - so the statement matches
    nothing, reports zero rows, and the operator who clicked revoke watches
    the page reload while the bearer keeps authenticating.
    """
    values = {"revoked_at": at}
    clause, extra_args = _sql.where(
        TOKENS, {"revoked_at": None}, start=len(values) + 2)
    sql, args = _sql.update(TOKENS, values, {"id": token_id},
                            extra_where=clause)
    return await _execute(unit, sql, *args, *extra_args)


def _held_by(holder: str) -> str:
    return (f"that value is already held by {holder!r}; "
            "a credential belongs to one holder")


def _same(a: Any, b: Any) -> bool:
    return str(a or "").strip().lower() == str(b or "").strip().lower()


async def register_token(name: str, token_hash: str, created_at: int, *,
                         unit: Unit | None = None) -> Row:
    """Make this digest the one live credential of holder `name`.

    The person supplied the value, so nothing is generated here. One holder
    has one working value: the holder's other live rows are revoked in the
    same unit, so an old and a new key are never both accepted.

    The digest is unique across every row, revoked ones included, so a
    digest already on a row is one of three things and each is told apart:
    this holder's own (revived if it was revoked: the console's restore
    hands a holder its previous value back), or another holder's, live or
    revoked, which is refused by name with `Conflict` and changes nothing.
    """
    if unit is None:
        from .unit import transaction
        async with transaction() as own:
            return await register_token(name, token_hash, created_at, unit=own)
    await unit.hold(f"tools:token:{name.strip().lower()}")
    held = await unit.fetch_one(
        f'SELECT "id", "name", "revoked_at" FROM {qualified(TOKENS)} '
        'WHERE "token_hash" = $1', token_hash)
    if held is not None and not _same(held["name"], name):
        raise Conflict(_held_by(str(held["name"])))
    await unit.execute(
        f'UPDATE {qualified(TOKENS)} SET "revoked_at" = $3 '
        'WHERE lower("name") = $1 AND "revoked_at" IS NULL '
        'AND "token_hash" <> $2', name.strip().lower(), token_hash, created_at)
    if held is not None:
        await unit.execute(
            f'UPDATE {qualified(TOKENS)} SET "revoked_at" = NULL '
            'WHERE "id" = $1', held["id"])
        return {"id": held["id"], "rows": 1}
    sql, args = _sql.insert(TOKENS, {
        "name": name, "token_hash": token_hash, "created_at": created_at,
    }, returning=("id",))
    try:
        return await unit.execute_returning(sql, *args)
    except Conflict as exc:
        # The same value registered for another holder between the read and
        # the write. Still a sentence, not a constraint name.
        raise Conflict(_held_by("another holder")) from exc


async def holder_tokens(*, unit: Unit | None = None) -> list[Row]:
    """One row per holder: whether it has a live credential, never a digest."""
    return await _fetch(
        unit,
        'SELECT lower("name") AS holder, bool_or("revoked_at" IS NULL) AS live, '
        'max("created_at") AS created_at, max("last_used_at") AS last_used_at, '
        'max("revoked_at") AS revoked_at '
        f'FROM {qualified(TOKENS)} GROUP BY lower("name") ORDER BY 1')


async def revoke_holder_tokens(name: str, at: int, *,
                               unit: Unit | None = None) -> Row:
    """Revoke every live credential of one holder, reporting how many."""
    return await _execute(
        unit,
        f'UPDATE {qualified(TOKENS)} SET "revoked_at" = $2 '
        'WHERE lower("name") = $1 AND "revoked_at" IS NULL',
        name.strip().lower(), at)


async def clear_sudo_grants(caller_mind: str, *,
                            unit: Unit | None = None) -> Row:
    """Delete every sudo grant a caller holds, so none outlives its key."""
    return await _execute(
        unit, f'DELETE FROM {qualified(GRANTS)} WHERE lower("caller_mind") = $1',
        caller_mind.strip().lower())


async def remove_holder_tokens(name: str, *, unit: Unit | None = None) -> Row:
    """Delete one holder's rows outright, so its digest is free again."""
    return await _execute(
        unit, f'DELETE FROM {qualified(TOKENS)} WHERE lower("name") = $1',
        name.strip().lower())


async def expire_pending_requests(caller_mind: str, now: int, *,
                                  unit: Unit | None = None) -> Row:
    """Let every request this caller still has waiting run out, now.

    The expiry is a rule applied at read, and the decision's own statement
    refuses a request past it, so moving the deadline behind `now` is what
    makes a cut-off holder's request undecidable: approving it later would
    replay a call as a mind that no longer has a key.
    """
    return await _execute(
        unit,
        f'UPDATE {qualified(REQUESTS)} SET "expires_at" = $2 '
        'WHERE lower("caller_mind") = $1 AND "status" = $3 '
        'AND "expires_at" >= $4',
        caller_mind.strip().lower(), now - 1, PENDING, now)


# -------------------------------------------------------------------- users

async def create_user(username: str, password_hash: str, is_admin: int,
                      created_at: int, *, unit: Unit | None = None) -> Row:
    """Add one of hive-tools' own logins."""
    sql, args = _sql.insert(USERS, {
        "username": username, "password_hash": password_hash,
        "is_admin": is_admin, "created_at": created_at,
    }, returning=("id",))
    return await _execute_returning(unit, sql, *args)


#: The login read names the private hash on purpose - checking a password is
#: the one caller that needs it - and takes the rest from the declaration
#: rather than restating it, so a column added to `tools.users` arrives here
#: instead of being silently absent from the one read that bypassed both
#: `COLUMNS` and `PRIVATE`.
def _login_columns() -> tuple[str, ...]:
    return COLUMNS[USERS]


async def user(username: str, *, unit: Unit | None = None) -> Row | None:
    """One login by name, with its hash, for checking a password."""
    return await _fetch_one(
        unit,
        f"SELECT {select_list(USERS, _login_columns())} "
        f"FROM {qualified(USERS)} WHERE username = $1", username)


async def user_by_id(user_id: int, *,
                     unit: Unit | None = None) -> Row | None:
    """One login by id, which is what a session cookie carries.

    Every authenticated page load resolves its cookie to a user id and reads
    the login back, so this is the hottest read in the schema.
    """
    return await _fetch_one(
        unit,
        f"SELECT {select_list(USERS, _login_columns())} "
        f"FROM {qualified(USERS)} WHERE id = $1", user_id)


async def count_users(*, unit: Unit | None = None) -> int:
    """How many logins there are.

    A count rather than the rows. The one caller asks at every boot to decide
    whether to seed the bootstrap admin, and answering it by reading the
    whole table back is a full scan and every password hash over the wire to
    answer a question about a number.
    """
    row = await _fetch_one(
        unit, f'SELECT count(*) AS "count" FROM {qualified(USERS)}')
    return 0 if row is None else int(row["count"])


async def users(*, unit: Unit | None = None) -> list[Row]:
    """Every login, without the hashes."""
    return await _fetch(
        unit,
        f"SELECT {select_list(USERS)} FROM {qualified(USERS)} "
        "ORDER BY username")


async def disable_user(username: str, at: int, *,
                       unit: Unit | None = None) -> Row:
    """Disable a login."""
    sql, args = _sql.update(USERS, {"disabled_at": at},
                            {"username": username})
    return await _execute(unit, sql, *args)


# -------------------------------------------------------------- connections
#
# A person's own Google and LinkedIn (step 27). One row for each person and
# each account; a row goes with its person.

def _checked_service(service: str) -> str:
    if service not in SERVICES:
        raise ValueRefused(
            f"{service!r} is not an account a person can connect. The "
            f"accounts are {', '.join(SERVICES)}.")
    return service


async def connection(person_id: int, service: str, *,
                     unit: Unit | None = None) -> Row | None:
    """One person's connection to one account, sign-in included, or None.

    The one read that names the private column: the tools use it to act as
    the person at Google or LinkedIn, and nothing that lists connections
    does.
    """
    _checked_service(service)
    columns = ("id", "person_id", "service", "token", "account",
               "connected_at", "refreshed_at", "broken_at", "broken_reason")
    return await _fetch_one(
        unit,
        f"SELECT {select_list(CONNECTIONS, columns)} "
        f"FROM {qualified(CONNECTIONS)} "
        'WHERE "person_id" = $1 AND "service" = $2', person_id, service)


async def connections_of(person_id: int, *,
                         unit: Unit | None = None) -> list[Row]:
    """What a person has connected, without any sign-in: the page's listing."""
    return await _fetch(
        unit,
        f"SELECT {select_list(CONNECTIONS)} FROM {qualified(CONNECTIONS)} "
        'WHERE "person_id" = $1 ORDER BY "service"', person_id)


async def save_connection(person_id: int, service: str, token: str,
                          account: str | None, now: int, *,
                          unit: Unit | None = None) -> Row:
    """Connect an account, or connect it again: the person's one row for it
    takes the new sign-in and is no longer marked as stopped. A new id is
    issued when the account is replaced, so anything made under the old
    connection (a yes, a standing permission) no longer matches it."""
    _checked_service(service)
    if unit is None:
        from .unit import transaction
        async with transaction() as own:
            return await save_connection(person_id, service, token, account,
                                         now, unit=own)
    await unit.execute(
        f'DELETE FROM {qualified(CONNECTIONS)} '
        'WHERE "person_id" = $1 AND "service" = $2', person_id, service)
    sql, args = _sql.insert(CONNECTIONS, {
        "person_id": person_id, "service": service, "token": token,
        "account": account, "connected_at": now,
    }, returning=("id",))
    return await unit.execute_returning(sql, *args)


async def refresh_connection(connection_id: int, token: str, now: int, *,
                             unit: Unit | None = None) -> Row:
    """Keep the sign-in the account handed back when it was renewed."""
    return await _execute(
        unit,
        f'UPDATE {qualified(CONNECTIONS)} SET "token" = $2, '
        '"refreshed_at" = $3 WHERE "id" = $1', connection_id, token, now)


async def break_connection(connection_id: int, now: int, reason: str, *,
                           unit: Unit | None = None) -> Row:
    """Record that a connection stopped working, and why, so the person's
    minds are told and the page says so until they connect again."""
    return await _execute(
        unit,
        f'UPDATE {qualified(CONNECTIONS)} SET "broken_at" = $2, '
        '"broken_reason" = $3 WHERE "id" = $1 AND "broken_at" IS NULL',
        connection_id, now, reason)


async def remove_connection(person_id: int, service: str, *,
                            unit: Unit | None = None) -> Row:
    """Disconnect one account; reports how many rows went."""
    _checked_service(service)
    return await _execute(
        unit,
        f'DELETE FROM {qualified(CONNECTIONS)} '
        'WHERE "person_id" = $1 AND "service" = $2', person_id, service)
