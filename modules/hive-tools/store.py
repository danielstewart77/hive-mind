"""Where hive-tools' data lives: the `tools` schema of the hive's Postgres.

Nothing else in hive-tools opens a database or writes SQL. Every route calls
a named operation here, and every operation is answered by the hive's one
Postgres through `hive_data`, at `HIVE_DATABASE_URL`. There is no other
store: the SQLite file this service used before the cutover is retired, and
with `HIVE_DATABASE_URL` unset the service refuses to start rather than
opening one — before anything at startup can read an empty store and seed
it.

The composite rules - when an approval has expired, whether a decision
grants sudo, what a replay needs - are not here. They live in `hitl.py`,
once, on top of these operations.
"""

from __future__ import annotations

import asyncio
import contextvars
import os
from typing import Any

import hive_data
from hive_data import broker_ops, core, tools

#: The variable naming the database. Without it there is nothing to open.
DSN_VAR = "HIVE_DATABASE_URL"

#: The newest approvals the queue page shows. The page has no paging, so a
#: larger number is a longer page rather than more information.
QUEUE_LIMIT = 50

Row = dict[str, Any]

_open = False
#: Whether this store was opened and then closed, as against never opened.
#: The two are different sentences: the first is a straggling background task
#: reaching a store the lifespan has already shut down, which is ordinary at
#: shutdown, and the second is a route running outside the app.
_was_open = False

#: The unit of work the current task is inside, if any. A context variable
#: rather than a parameter on thirty operations, so a call site reads the same
#: whether or not it is in a transaction.
_unit: contextvars.ContextVar[Any] = contextvars.ContextVar("unit",
                                                            default=None)


async def open() -> None:
    """Open the hive's Postgres, or refuse when none is named.

    Called from the application's lifespan rather than at import, because
    opening a pool is async and because a module that connected on import
    would do it again in every test that imported it.
    """
    global _open, _was_open
    if not os.environ.get(DSN_VAR, "").strip():
        raise RuntimeError(
            f"{DSN_VAR} is unset. hive-tools' data lives in the hive's "
            "Postgres and nowhere else — the SQLite file it once fell back "
            f"to is retired — so name the database in {DSN_VAR} and start "
            "it again.")
    await hive_data.connect()
    _open = True
    _was_open = True


async def close() -> None:
    global _open
    was, _open = _open, False
    if was:
        await hive_data.close(drain_timeout=5.0)


def _unopened() -> RuntimeError:
    """Why there is no store, said as the thing that actually happened.

    A store that was opened and closed is a straggling background task - the
    fire-and-forget replay, the training watcher - reaching a database after
    the lifespan shut it down, which is ordinary at shutdown. A store that
    was never opened is a route running outside the app. Folding the two
    together sends somebody hunting the second when it was the first.
    """
    if _was_open:
        return RuntimeError(
            "hive-tools' store is closed. The lifespan shut it down, so this "
            "is work that outlived the application - a background replay or a "
            "watcher still running after shutdown - rather than a route "
            "reaching a database too early.")
    return RuntimeError(
        "hive-tools' store was never opened. The application's lifespan "
        "opens it; a caller reaching a database before that is a route "
        "running outside the app.")


def _live() -> Any:
    """The `hive_data` unit this task is inside, or None; refused when closed."""
    if not _open:
        raise _unopened()
    return _unit.get()


class transaction:
    """Several operations, all of them or none.

    It exists because deciding an approval is not one write. The decision,
    the mode it reads and the sudo grant it may insert are three statements
    under one commit, and committed separately they leave an end state
    nobody can recover from: the request says approved, the call it
    authorised was never replayed, and because the decision is guarded on
    `pending` it can never be approved again.

    A class rather than an `@asynccontextmanager`, and the reason is the
    access layer refusing the generator version outright. `hive_data`
    refuses to open a unit of work inside an async generator, because a
    generator yields to its caller while holding one pooled connection
    inside an open transaction and a caller that abandons it - a closed
    browser tab on a streaming reply - leaves the transaction to unwind
    whenever the event loop's asyncgen finalizer reaches it. `__aenter__`
    and `__aexit__` are ordinary coroutines and there is no generator to
    finalize.

    The unit travels in a context variable, so the operations inside need no
    extra argument and every call site reads the same in or out of one. A
    task created inside a unit inherits it - `hive_data.Unit` refuses to be
    used from another task, which is the protection wanted rather than a
    limitation.
    """

    def __init__(self) -> None:
        self._scope: Any = None
        self._token: Any = None

    async def __aenter__(self) -> None:
        if _unit.get() is not None:
            raise RuntimeError(
                "hive-tools' store does not nest transactions. The inner "
                "block would end the outer one's work on its way out, so a "
                "failure after it would roll back nothing. Open one unit at "
                "the top of the operation.")
        if not _open:
            raise _unopened()
        self._scope = hive_data.transaction()
        self._token = _unit.set(await self._scope.__aenter__())
        return None

    async def __aexit__(self, kind: Any, value: Any, trace: Any) -> bool:
        # The context variable is reset before the commit or the rollback, so
        # the statement that ends the unit is not itself run as part of one.
        _unit.reset(self._token)
        return bool(await self._scope.__aexit__(kind, value, trace))


# -------------------------------------------------------------------- users

async def count_users() -> int:
    return await tools.count_users(unit=_live())


async def user_by_username(username: str) -> Row | None:
    return await tools.user(username, unit=_live())


async def user_by_id(user_id: int) -> Row | None:
    return await tools.user_by_id(user_id, unit=_live())


async def create_user(username: str, password_hash: str, is_admin: int,
                      created_at: int) -> Row | None:
    await tools.create_user(username, password_hash, is_admin, created_at,
                            unit=_live())
    return await user_by_username(username)


async def admin_usernames() -> set[str]:
    """Who is an administrator: the people in the `admins` group whose account
    is not disabled, read from the hive's one record of people now. The
    person whose integrations - the Google account, the LinkedIn token, the
    phone - this hive-tools holds. (It once read this service's own login
    table, which has no rows since the tools lost their own sign-in; every
    mind of a named owner was then refused.)"""
    out: set[str] = set()
    for row in await core.list_users(unit=_live()):
        if row["disabled_at"] is not None:
            continue
        if "admins" in await core.groups_of(row["id"], unit=_live()):
            out.add(str(row["username"]).strip().lower())
    return out


async def mind_owner(name: str) -> str | None:
    """The owner of the mind registered under `name`, "" for a mind with no
    owner, or None when `name` is no mind's."""
    # Matched as comms matches a mind's own credential to its row - case and
    # surrounding space aside - so a mind registered as "Arnold" or " arnold"
    # is still the mind its token was minted for.
    wanted = name.strip().lower()
    for row in await core.list_minds(unit=_live()):
        if str(row["name"] or "").strip().lower() == wanted:
            return str(row["owner"] or "").strip().lower()
    return None


async def person(username: str) -> Row | None:
    """The account of the person `username`, or None; disabled ones included,
    so the caller can say a person is switched off rather than missing."""
    wanted = username.strip().lower()
    for row in await core.list_users(unit=_live()):
        if str(row["username"]).strip().lower() == wanted:
            return row
    return None


# -------------------------------------------------------------- connections
#
# A person's own Google and LinkedIn (step 27). The sign-in is read here, for
# the tools to act as that person, and nowhere else.

class ConnectionStopped(Exception):
    """A connection that cannot be renewed because the account has expired it
    or the person withdrew it. Carries the plain reason."""


async def connection(person_id: int, service: str) -> Row | None:
    return await tools.connection(person_id, service, unit=_live())


async def break_connection(connection_id: int, reason: str) -> int:
    import time
    return int((await tools.break_connection(
        connection_id, int(time.time()), reason, unit=_live()))["rows"])


async def renewed_connection(person_id: int, service: str, fresh, renew
                             ) -> Row | None:
    """The person's connection, renewed if `fresh` says it is not.

    One renewal at a time for one person's one account, under a lock the
    database holds: LinkedIn hands back a new renewal token each time and the
    old one stops working, so two minds of one person renewing at the same
    moment would leave the connection holding a token already spent. The
    second waits, reads what the first wrote, finds it fresh and uses it.

    `renew` is given the row and answers the new sign-in as text, or raises
    `ConnectionStopped` with the plain reason; the connection is then marked
    stopped (in a write of its own, so the rollback does not take it back)
    and the exception goes on to the caller.
    """
    import time
    stopped: ConnectionStopped | None = None
    row: Row | None = None
    rotated = False
    try:
        async with transaction():
            await _live().hold(f"tools:connection:{person_id}:{service}")
            row = await tools.connection(person_id, service, unit=_live())
            if row is None or row["broken_at"] is not None or fresh(row):
                return row
            new = await renew(row)
            rotated = _renewal_token(new) != _renewal_token(row["token"])
            try:
                kept = await tools.refresh_connection(
                    row["id"], new, int(time.time()), unit=_live())
            except Exception as exc:  # noqa: BLE001 - said in words below
                if rotated:
                    # The account handed back a new renewal token and the old
                    # one no longer works; the new one was not kept. Trying
                    # again would only be refused, so the connection is
                    # stopped now, with the reason, and the person and the
                    # mind are told it rather than "try again".
                    raise ConnectionStopped(
                        "the account renewed it but the hive could not save "
                        "the new sign-in, so the old one no longer works") from exc
                raise
            if int(kept["rows"]) != 1:
                # Disconnected (or made again) while this renewal ran: the
                # call that waited on it does not go on.
                return None
            return {**row, "token": new}
    except ConnectionStopped as exc:
        stopped = exc
    except (Exception, asyncio.CancelledError) as exc:  # noqa: BLE001
        # The commit itself failed, or the call was cancelled mid-renewal.
        if not rotated:
            raise
        if isinstance(exc, asyncio.CancelledError):
            await asyncio.shield(_break_in_words(row))
            raise
        # The account renewed and handed back a new renewal token, and the
        # write did not commit: the old one is spent and the new one is gone.
        stopped = ConnectionStopped(
            "the account renewed it but the hive could not save the new "
            "sign-in, so the old one no longer works")
        stopped.__cause__ = exc
    assert row is not None
    try:
        await break_connection(int(row["id"]), str(stopped))
    except Exception:  # noqa: BLE001 - said in the log; the mind is told below
        import logging
        logging.getLogger(__name__).error(
            "could not mark connection %s stopped (%s)", row["id"], stopped,
            exc_info=True)
    raise stopped


async def _break_in_words(row: Row) -> None:
    try:
        await break_connection(int(row["id"]), (
            "the account renewed it but the hive could not save the new "
            "sign-in, so the old one no longer works"))
    except Exception:  # noqa: BLE001
        import logging
        logging.getLogger(__name__).error(
            "could not mark connection %s stopped", row["id"], exc_info=True)


def _renewal_token(sign_in: Any) -> Any:
    """The renewal token inside a stored sign-in, or None when unreadable."""
    import json
    try:
        return json.loads(str(sign_in)).get("refresh_token")
    except Exception:  # noqa: BLE001
        return None


# ------------------------------------------------------------------- tokens

async def create_token(name: str, token_hash: str, created_at: int) -> None:
    await tools.create_token(name, token_hash, created_at, unit=_live())


async def live_token(token_hash: str) -> Row | None:
    """The token a digest belongs to, while it is still valid."""
    return await tools.live_token(token_hash, unit=_live())


async def record_token_use(token_id: int, at: int) -> None:
    await tools.record_token_use(token_id, at, unit=_live())


async def expire_pending_requests(caller_mind: str, now: int) -> int:
    return int((await tools.expire_pending_requests(caller_mind, now,
                                                    unit=_live()))["rows"])


async def clear_sudo_grants(caller_mind: str) -> int:
    return int((await tools.clear_sudo_grants(caller_mind, unit=_live()))["rows"])


async def mind_names() -> set[str]:
    """Every registered mind's name, lowercased."""
    return {str(row["name"] or "").strip().lower()
            for row in await core.list_minds(unit=_live())}


# ----------------------------------------------------------------- settings

async def settings() -> list[Row]:
    return await tools.hitl_settings(unit=_live())


async def setting(tool_name: str) -> Row | None:
    return await tools.hitl_setting(tool_name, unit=_live())


async def set_setting(tool_name: str, mode: str,
                      sudo_timeout_minutes: int) -> None:
    """The operator's own edit: replace whatever is there."""
    await tools.set_hitl_setting(tool_name, mode, sudo_timeout_minutes,
                                 unit=_live())


async def seed_setting(tool_name: str, mode: str,
                       sudo_timeout_minutes: int) -> int:
    """Give a tool a mode only if it has none, reporting whether it was new.

    Insert-if-absent, deliberately. This runs on every boot for every gated
    tool, and an operator who turned a gate off expects it to stay off
    across a restart.
    """
    return int((await tools.seed_hitl_setting(
        tool_name, mode, sudo_timeout_minutes, unit=_live()))["rows"])


# ---------------------------------------------------------------- approvals

async def create_request(request_id: str, tool_name: str, caller_mind: str,
                         params_json: str, created_at: int, expires_at: int,
                         tool_method: str | None, tool_path: str | None,
                         tool_body: str | None, owner: str | None = None,
                         connection_id: int | None = None) -> None:
    await tools.create_request(
        request_id, tool_name, caller_mind, params_json, created_at,
        expires_at, tool_method=tool_method, tool_path=tool_path,
        tool_body=tool_body, owner=owner, connection_id=connection_id,
        unit=_live())


async def request(request_id: str) -> Row | None:
    """One request, without the call it captured."""
    return await tools.request(request_id, unit=_live())


async def recent_requests(limit: int = QUEUE_LIMIT) -> list[Row]:
    """The queue the approvals page renders: newest first, capped.

    Without the captured bodies. On the live data the newest fifty rows
    carry megabytes of them, some holding credentials, and the page shows
    none of it.
    """
    return await tools.recent_requests(limit=limit, unit=_live())


async def decide_request(request_id: str, status: str, decided_at: int,
                         now: int, decided_by: str | None = None) -> Row | None:
    """Decide a request still waiting at `now`, and hand back the call.

    The guard is in the statement. A request already decided, or past its
    expiry, changes nothing and answers None - so two people reaching the
    queue at the same moment produce one decision and the loser is told it
    lost.
    """
    written = await tools.decide_request(request_id, status, decided_at, now,
                                         decided_by=decided_by, unit=_live())
    return written["row"] if written["rows"] else None


async def waiting_requests(now: int) -> list[Row]:
    """Requests still waiting on a person at `now`, without their captured call."""
    return await tools.waiting_requests(now, unit=_live())


async def request_payload(request_id: str) -> Row | None:
    """A request with the call it captured: what an approval page shows."""
    return await tools.request_payload(request_id, unit=_live())


async def run_out(request_id: str, now: int) -> int:
    """Let one request still waiting run out, now; report how many changed."""
    return int((await tools.run_out_request(request_id, now,
                                            unit=_live()))["rows"])


# ------------------------------------------------------------ announcements

async def announcement_chat(mind: str) -> Row:
    """Where a notice for the person who owns `mind` can go, on that mind's
    own bot: `{"owner", "chat_ref", "reason"}`. The chat is the gateway's
    record, read through the shared data package; the tools hold none."""
    return await broker_ops.announcement_chat(mind, unit=_live())


async def announce_request(request_id: str, text: str,
                           cannot: str | None = None) -> None:
    await tools.announce_request(request_id, text, cannot=cannot,
                                 unit=_live())


async def settle_announcement(request_id: str, delivered: bool,
                              detail: str | None = None) -> int:
    """Close a notice that was never confirmed; report how many changed."""
    return int((await tools.settle_announcement(
        request_id, delivered, detail, unit=_live()))["rows"])


async def unconfirm_stuck_announcements(now: int) -> list[Row]:
    """Record notices the bot took and never reported on as unconfirmed."""
    return await tools.unconfirm_stuck_announcements(now, unit=_live())


# ------------------------------------------------------------------- grants

async def active_grant(tool_name: str, caller_mind: str, now: int,
                       owner: str | None = None,
                       connection_id: int | None = None) -> Row | None:
    """A sudo grant still live at `now`, for this mind and this tool, made for
    this owner and this connected account."""
    return await tools.active_grant(tool_name, caller_mind, now, owner=owner,
                                    connection_id=connection_id, unit=_live())


async def grant_sudo(tool_name: str, caller_mind: str, granted_at: int,
                     expires_at: int, owner: str | None = None,
                     connection_id: int | None = None) -> None:
    await tools.grant_sudo(tool_name, caller_mind, granted_at, expires_at,
                           owner=owner, connection_id=connection_id,
                           unit=_live())
