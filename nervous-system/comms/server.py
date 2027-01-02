"""
Hive Mind — FastAPI gateway server.

Thin HTTP/WebSocket layer over the session manager.
All Claude CLI interaction flows through here.
"""

import asyncio
import contextlib
import json
import os
import re
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlencode

import aiohttp
import hive_data
from hive_data import broker_ops, core, shared_rules, staff
from hive_data import tools as tools_ops
from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from comms.config import config
import comms.broker as broker


def refuse_sign_in_key(request: Request) -> None:
    """A sign-in's key ends, so it may not make a key that does not (feature
    834, requirement 41). The credential-writing routes take an
    administrator's long-lived key or the admin token, never a sign-in."""
    caller = request.scope.get("hive_caller")
    if caller is not None and caller.sign_in_digest:
        raise HTTPException(
            403, "A sign-in key cannot make or cut off keys; use an "
                 "administrator's long-lived key")


def require_admin_or_person(request: Request) -> None:
    """The route's class at the gate already decided who may reach it: the admin
    credential, an administrator's own key, or (on a route that names a mind)
    that mind's owner's key. This refuses anything else that got this far."""
    caller = request.scope.get("hive_caller")
    if caller is not None and (caller.is_admin or caller.person_admin
                               or caller.role == "user"):
        return
    raise HTTPException(401, "Invalid token")
from comms.broker import check_secret_scope, get_secret_scopes, grant_secret_scope, revoke_secret_scope
from comms import surface_claims
from comms.network_identity import resolve_container_name
from comms.secrets import get_credential
import comms.session_access as session_access
import comms.user_access as user_access
import comms.sessions as sessions
from comms.sessions import SessionManager, normalise_harness
import hive_logging
from hive_logging import configure_logging, install_fastapi_logging, log_event

log = configure_logging("hive-mind.server")

# ---------------------------------------------------------------------------
# Keyring → env bridge: expose keyring secrets as env vars so non-Python
# consumers (e.g. Claude Code reading .mcp.container.json) can resolve them.
# ---------------------------------------------------------------------------
_KEYRING_ENV_KEYS = ["MCP_AUTH_TOKEN", "GITHUB_TOKEN"]

try:
    import keyring as _kr
    for _k in _KEYRING_ENV_KEYS:
        if _k not in os.environ:
            _v = _kr.get_password("hive-mind", _k)
            if _v:
                os.environ[_k] = _v
except Exception:
    pass  # keyring unavailable — fall through to env_file / .env

# The gateway keeps no model table and no map of model to provider. A mind
# reports what its own proxy credential may address, and the proxy routes on
# the model name — anything cached here would be a second opinion about
# someone else's permissions.
session_mgr = SessionManager()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # The hive's one database, opened before anything serves. broker.minds
    # IS the mind registry — there is no in-memory cache, every lookup asks
    # the database. Opened before the session manager starts, whose
    # migrations read each mind's registration, and before the gate can
    # resolve a caller: until the pool is open the gate answers 503.
    #
    # `connect` checks the applied schema against the columns `hive_data`
    # names, so a database that is not the one these operations were written
    # against is a gateway that refuses to start rather than one answering
    # every request with a missing column.
    await hive_data.connect()
    try:
        # Claims an older gateway made after step 11's backfill ran and
        # before this restart carry no link, and since story 2.1.15 an
        # unlinked sender is refused everywhere. The backfill is repeatable,
        # so it runs here on every start and those bots keep answering.
        linked = await broker_ops.link_claimed_accounts(linked_at=time.time())
        if linked.get("rows"):
            log.info("surface accounts: linked %s claimed accounts at startup",
                     linked["rows"])
        await session_mgr.start()

        pending = await broker.recover_stranded_messages()
    except BaseException:
        await hive_data.close(drain_timeout=5.0)
        raise
    for msg in pending:
        asyncio.create_task(broker.wakeup_and_collect(
            session_mgr,
            message_id=msg["id"],
            conversation_id=msg["conversation_id"],
            from_mind=msg["from_mind"],
            to_mind=msg["to_mind"],
            content=msg["content"],
            rolling_summary=msg["rolling_summary"] or "",
            message_number=msg["message_number"],
            metadata=json.loads(msg["metadata"]) if msg.get("metadata") else None,
        ))

    # A message owed a re-send after an overflow, interrupted by a restart
    # before it went out. Background, like the stranded broker messages:
    # each is a whole turn.
    asyncio.create_task(session_mgr.resume_pending_resends())

    log_event(log, "service.started", component="hive-comms", port=config.server_port)
    try:
        yield
    finally:
        # Reverse of startup. The session manager's shutdown kills every
        # live session, and each kill reads that mind's session token off
        # the broker row to authenticate the call — so the database has to
        # outlive it. Closing it first makes every kill fail, leaving
        # harness processes running on the minds while the gateway reports a
        # clean stop.
        try:
            await session_mgr.shutdown()
        finally:
            await hive_data.close(drain_timeout=5.0)
        log_event(log, "service.stopped", component="hive-comms")


app = FastAPI(
    title="Hive Mind Gateway",
    version="1.0.0",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


async def _session_mind(session_id: str) -> str | None:
    """The mind a conversation runs on, or None when there is no such row.

    Short ids resolve by prefix through `_get_row`, so the gate scopes the row
    the handler will actually act on rather than the string the caller typed —
    probing by prefix is refused exactly as probing by full id is.
    """
    if not session_id:
        return None
    # A read that failed is not an absent row. Folding the two together tells
    # the user their conversation does not exist because a lock timed out,
    # which is the one case where the anti-probing shape is actively harmful —
    # so the exception travels and the gate answers 503.
    row = await session_mgr._get_row(session_id)
    if not row:
        return None
    return row.get("mind_id")


# Every route, and who may reach it. Pure ASGI rather than
# `@app.middleware("http")`: the HTTP decorator does not wrap websocket
# connections, and `/sessions/{id}/stream` and `/sessions/{id}/attach` are
# websockets carrying a whole conversation each.
from comms import mind_maintenance
app.add_middleware(mind_maintenance.MaintenanceMiddleware, session_mind=_session_mind)
app.add_middleware(
    user_access.UserAccess,
    table=session_access.TABLE,
    session_mind=_session_mind,
)


@app.post('/broker/minds/{mind_id}/rename/prepare', dependencies=[Depends(require_admin_or_person)])
async def prepare_mind_rename(mind_id: str, request: Request):
    body = await request.json()
    operation_id = str(body.get('operation_id') or '')
    if not re.fullmatch(r'[a-zA-Z0-9-]{1,100}', operation_id):
        raise HTTPException(400, 'Invalid rename operation')
    try:
        return await mind_maintenance.prepare(mind_id, operation_id, session_mgr._locks)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.get('/broker/minds/rename/capabilities', dependencies=[Depends(require_admin_or_person)])
async def mind_rename_capabilities():
    return {'version': 1}


@app.post('/broker/minds/{mind_id}/rename/release', dependencies=[Depends(require_admin_or_person)])
async def release_mind_rename(mind_id: str, request: Request):
    body = await request.json()
    try:
        current = await mind_maintenance.state(mind_id)
        if current and current.get('operation_id') != str(body.get('operation_id') or ''):
            raise ValueError('This rename does not own the maintenance gate')
        row = await core.get_mind(mind_id)
        if row:
            for session_id, process in session_mgr._procs.items():
                session = await session_mgr._get_row(session_id)
                if session and session.get('mind_id') == mind_id and isinstance(process, dict):
                    process['_mind_url'] = row['gateway_url'].rstrip('/')
        return await mind_maintenance.release(mind_id, str(body.get('operation_id') or ''))
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


def _caller(conn: Request | WebSocket) -> user_access.Caller:
    """The caller the gate resolved for this connection.

    A `SCOPED` route filters its own answer, so it reads the decision the gate
    already made rather than re-deriving it — two readers of one credential
    are two chances to disagree about who is asking. Takes a websocket as
    readily as a request: both carry the one ASGI scope the gate wrote into.
    """
    found = conn.scope.get(user_access.CALLER_SCOPE_KEY)
    return found if isinstance(found, user_access.Caller) else user_access.Caller()


async def _refuse_foreign_session(request: Request | WebSocket, session_id: str) -> None:
    """Refuse a session that runs on another mind.

    For the machinery routes that *do* name a session id. The gate's `OWNER`
    class would scope these by person, which on a hive where ten minds share
    one owner is no scoping at all between them.
    """
    caller = _caller(request)
    keys = await user_access.holder_keys(caller)
    if keys is None:
        return
    mind_id = await _session_mind(session_id)
    if not user_access.mind_is_named_in(keys, mind_id):
        raise HTTPException(404, "Session not found")


async def _refuse_foreign_session_unless_operator(request: Request, session_id: str) -> None:
    """As `_refuse_foreign_session`, but an operator mind's key also reaches a
    session of another mind of the same owner. For stopping a turn and for
    suspending and resuming a conversation, which the operator does through the
    gateway. The role is read on this request, so a mind that loses it is an
    ordinary mind on its next one."""
    try:
        await _refuse_foreign_session(request, session_id)
        return
    except HTTPException:
        caller = _caller(request)
        mind_id = await _session_mind(session_id)
        if (caller.role == user_access.MIND and mind_id
                and await user_access.operator_may_change(caller.holder, str(mind_id))):
            return
        raise


async def _caller_reaches_mind(caller: user_access.Caller, mind_id: object) -> bool:
    """Whether this caller may brief or read a session of that mind.

    A mind's own credential reaches its own mind, and the mind of a different
    registered mind with the *same owner* (Daniel, 2026-11-22: any mind may
    brief another mind of the same user with its own credential). An owner
    has to exist: an ownerless or unregistered mind is never reached this way,
    so the ownerless-conversation fallback cannot become a way in. Everyone
    else keeps the rule they had.
    """
    keys = await user_access.holder_keys(caller)
    if keys is None or user_access.mind_is_named_in(keys, mind_id):
        return True
    if caller.role != user_access.MIND or not caller.username:
        return False
    owner = await user_access.owner_of_mind(str(mind_id or ""))
    return owner is not None and owner == user_access.normalize_username(caller.username)


async def _refuse_unreachable_session(request: Request, session_id: str) -> dict:
    """The session row, or the 404 every refusal shares. For the routes a mind
    may use on another mind of the same owner: briefing, reading its answer,
    watching it."""
    row = await session_mgr._get_row(session_id)
    if not row or not await _caller_reaches_mind(_caller(request), row.get("mind_id")):
        raise HTTPException(404, "Session not found")
    return row


async def _reachable(surface: object, sender: object, session: dict | None) -> dict | None:
    """The conversation a bot's chat is bound to, if this sender may reach it.

    A bound conversation is reused with no sender on the turn that follows,
    so whoever reuses it has to be checked against the mind it runs on — not
    the bot's own mind, which a `/switch` may have moved it away from
    (story 2.1.15). None reads exactly as "no active session".
    """
    if not session:
        return session
    mind = session.get("mind_id") or await _session_mind(str(session.get("id") or ""))
    if await surface_claims.sender_reaches(surface, sender, mind):
        return session
    return None


async def _active_for(body) -> dict | None:
    """The command's bound conversation, as `_reachable` lets this sender see it."""
    active = await session_mgr.get_active_session(body.surface, body.client_ref)
    return await _reachable(body.surface, body.surface_id, active)


def _bot_surface(*values: object) -> str | None:
    """The first of these naming a bot surface, kept whole for the check."""
    for value in values:
        if surface_claims.surface_of(value):
            return str(value)
    return None


async def _require_own_session_mind(request: Request, session_id: str) -> None:
    """Refuse anyone but the mind this conversation runs on.

    Stricter than `_refuse_foreign_session`, which lets a `service` holder
    through on the grounds that comms acts for every mind. These three routes
    cannot afford that: a carry-forward is a conversation's soul, its memory
    and its last exchange in one string, and every surface bot on the hive
    holds a service value. So the admin credential passes — the console and
    the operator keep their way into a wedged pane — and otherwise the caller
    must be the mind whose conversation this is.
    """
    caller = _caller(request)
    if caller.sees_everything():
        return
    if caller.role != user_access.MIND:
        raise HTTPException(404, "Session not found")
    keys = await user_access.holder_keys(caller)
    mind_id = await _session_mind(session_id)
    if not user_access.mind_is_named_in(keys, mind_id):
        raise HTTPException(404, "Session not found")


async def _own_mind_keys_or_refuse(request: Request) -> set[str] | None:
    """For a route only the admin credential and a mind itself may call.

    None for the admin credential (no restriction); the keys naming the one
    mind otherwise. Anyone else - a person, a surface bot's service value, an
    unknown caller - is refused 401, like any admin route.
    """
    caller = _caller(request)
    if caller.sees_everything():
        return None
    if caller.role == user_access.USER_KEY:
        # A person who is not an administrator: the minds they own.
        return await user_access.visible_minds(caller)
    if caller.role != user_access.MIND:
        raise HTTPException(401, "Invalid token")
    return await user_access.holder_keys(caller)


async def _minds_own_keys_or_refuse(request: Request) -> set[str]:
    """For the two routes only a mind's own bot may call: the keys naming the
    one mind that presented its own credential. Everyone else is refused 401,
    whatever the gate let through: an administrator's key, a person's key, the
    key of the person who owns the mind, a service's key and an unknown caller.
    """
    caller = _caller(request)
    if caller.role != user_access.MIND or caller.sees_everything():
        raise HTTPException(401, "Invalid token")
    keys = await user_access.holder_keys(caller)
    if not keys:
        raise HTTPException(401, "Invalid token")
    return keys


async def _names_own_mind(caller: user_access.Caller, mind_id: object) -> bool:
    """Whether this caller may act *as* the mind it named.

    `owns_mind` answers a question about a person, and nine of this hive's
    minds answer to one — so between them it is no scoping at all. Every route
    that takes a mind from the caller needs this beside it: opening a
    conversation, dispatching into one, and naming a sender the broker will
    wake another mind with are all the same harm, which is a turn written to
    another mind's transcript and memory.

    True for a person, a service and the admin credential, as everywhere else:
    a surface bot serves every mind its owner has, and comms itself acts on
    every mind's behalf.
    """
    keys = await user_access.holder_keys(caller)
    return keys is None or user_access.mind_is_named_in(keys, mind_id)


async def _refuse_foreign_mind_in_body(request: Request, mind_id: str) -> None:
    """Refuse a write filed under a mind other than the caller's own.

    The sibling guards resolve a conversation and compare its mind. This one
    cannot: the rotation hook addresses its write by the *conversation* id it
    holds, which is a `conversation_id` and not a `sessions.id`, and no lookup here
    resolves one to the other — which is why the mind it is filing under
    travels in the body. So the body is what is checked, against the holder
    that presented the credential.

    That is the key the read side uses too: `bootstrap_loader`
    `_fetch_session_memory` looks a summary up by `(mind_id, client_ref)` and
    never reads `session_id` at all. A mind held to its own `mind_id`
    therefore cannot put a summary in front of any other mind.

    An admin and a `service` holder are unrestricted, as everywhere else:
    comms composes and reports on every mind's behalf.
    """
    caller = _caller(request)
    keys = await user_access.holder_keys(caller)
    if keys is None:
        return
    if not user_access.mind_is_named_in(keys, mind_id):
        raise HTTPException(404, "Session not found")


async def _refuse_foreign_client_ref(
    request: Request, client_type: str, client_ref: str
) -> None:
    """Refuse a client reference whose conversation runs on another mind.

    The machinery routes carry no conversation for the gate to scope, which is
    why they are classified `MACHINE`. That class admits a mind's own
    credential — it has to, or no rotation hook on any mind could report a
    turn — and `MACHINE` alone would therefore let any of the twelve minds
    write to any other's ledger: a `role: "user"` turn appended to somebody
    else's reference is folded into their next conversation by
    `get_late_turns` as something they typed.

    An admin and a `service` holder are unrestricted: comms composes and
    reports on every mind's behalf. A `mind` holder is held to its own mind.
    """
    caller = _caller(request)
    keys = await user_access.holder_keys(caller)
    if keys is None:
        return
    active = await session_mgr.get_active_session(client_type, client_ref)
    if not active:
        # Nothing to reach yet. Refusing here would stop a mind reporting the
        # first turn of a conversation that is still being written.
        return
    # `get_active_session` answers with a session dict keyed `id`, whose
    # column allowlist may or may not carry `mind_id` — so the mind is
    # resolved from the row rather than read off the answer, which is also
    # what the path routes do.
    mind_id = await _session_mind(str(active.get("id") or ""))
    if not user_access.mind_is_named_in(keys, mind_id):
        raise HTTPException(
            404, "No active session for that client reference"
        )


async def _owned_mind_keys(
    conn: Request | WebSocket,
) -> tuple[user_access.Caller, set[str], set[str]]:
    """The caller, the minds they own, and every mind there is.

    The third set is what lets a listing tell an *ownerless* conversation from
    somebody else's: ownerless rows answer to the primary user, exactly as
    `owns_mind` decides, so no listing hides a row whose own routes serve it.
    """
    caller = _caller(conn)
    keys = await user_access.visible_minds(caller)
    known = await user_access.all_mind_keys()
    return caller, keys, known



install_fastapi_logging(app, log, "hive-comms")


# hive_logging.py is copied into this service's image while this file is
# mounted from the checkout. A pull therefore brings this route before a
# rebuild brings the feed, and the service must still start: the feed is
# looked up when asked for, and an image without it answers 404, which the
# console shows as a component to update.
@app.get("/diagnostics/errors", dependencies=[Depends(require_admin_or_person)])
async def diagnostic_errors():
    feed = getattr(hive_logging, "recent_errors", None)
    if feed is None:
        raise HTTPException(404, "This image was built before the error feed; rebuild it")
    return feed()


@app.get("/health")
async def health() -> dict[str, str]:
    """Liveness probe. Gated by the regular bearer (set the token on the
    Docker healthcheck command line). Returns 200 once the app has booted.
    """
    return {"status": "ok", "service": "hive-comms"}


# ---------------------------------------------------------------------------
# Request / response models
# ---------------------------------------------------------------------------
# The wire speaks the schema's names (`core.sql`): `surface`, `surface_id`,
# `conversation_id`. The routes that once took the old names refuse them,
# naming the field that replaced each: a model ignores a key it does not
# declare, so a consumer still on old code would otherwise have its value
# dropped without a word - a spawn with no surface, an arm for no
# conversation - and carry on as if heard.
_RENAMED = {
    "owner_type": "surface",
    "owner_ref": "surface_id",
    "claude_sid": "conversation_id",
}


class RenamedField(Exception):
    """A request named a field by the name it had before the rename."""

    def __init__(self, renamed: dict[str, str]) -> None:
        super().__init__(renamed)
        self.renamed = renamed


@app.exception_handler(RenamedField)
async def _refuse_renamed_field(request: Request, exc: RenamedField) -> JSONResponse:
    return JSONResponse(
        {
            "error": "; ".join(
                f"{old} was renamed to {new}" for old, new in exc.renamed.items()
            ),
            "renamed": exc.renamed,
        },
        status_code=422,
    )


def refuse_renamed(*old_names: str):
    """A route dependency refusing a request that carries any of ``old_names``.

    Read from the query string on a GET and from the JSON body's top-level
    keys on anything else - the one place each of those routes ever took
    them. Every other key is left alone: a body carrying something a route
    does not use is not this check's business.
    """
    async def _refuse(request: Request) -> None:
        if request.method == "GET":
            carried = set(request.query_params)
        else:
            try:
                body = await request.json()
            except ValueError:
                return
            carried = set(body) if isinstance(body, dict) else set()
        renamed = {name: _RENAMED[name] for name in old_names if name in carried}
        if renamed:
            raise RenamedField(renamed)

    return Depends(_refuse)


class CreateSessionRequest(BaseModel):
    surface: str
    surface_id: str
    client_ref: str
    model: str | None = None
    surface_prompt: str | None = None
    allowed_directories: list[str] | None = None
    mind_id: str
    # A label for the conversation, set as it is created rather than by a
    # second call that can be skipped or lost. Both are guarded by the rename
    # credential — see the route.
    name: str | None = None
    color: str | None = None


class ImageAttachment(BaseModel):
    data: str        # base64-encoded image bytes
    media_type: str  # e.g. "image/jpeg", "image/png"


class WakeRequest(BaseModel):
    """Ask to be woken about a brief. ``sender_session_id`` is the
    conversation sending it, by any id it knows itself by."""
    sender_session_id: str
    task: str


class WatchRequest(BaseModel):
    sender_session_id: str
    task: str = ""
    #: Presented on a repeat ask to change the task of a watch already held.
    capability: str | None = None
    #: A task briefed before it was watched: count its stops from now.
    already_briefed: bool = False


class FinishWatchRequest(BaseModel):
    sender_session_id: str
    capability: str


class MessageRequest(BaseModel):
    content: str
    wake: WakeRequest | None = None
    images: list[ImageAttachment] = []
    # Set only by a dispatch that asks for a goal: how many rounds the
    # harness may drive it for. Absent is one turn, which is every chat.
    goal_rounds: int | None = None


class ModelSwitchRequest(BaseModel):
    model: str


class ActivateRequest(BaseModel):
    client_type: str
    client_ref: str
    # Passing an owner makes this an *adoption*: the surface that currently
    # holds the conversation is released before this one takes it, which is
    # the whole of "one live harness process per conversation". Without
    # these forwarded, a surface reaching a conversation that lives in a
    # tmux pane spawns a second `--resume` process beside it, both
    # appending to one transcript.
    surface: str | None = None
    surface_id: str | None = None


class RemoteControlResponse(BaseModel):
    url: str
    session_id: str
    rc_pid: int


class SubagentEventRequest(BaseModel):
    """One report about one sub-agent, from whichever harness spawned it.

    Sent by a harness's own start and stop hooks. All three harnesses can
    report that a child began and that it is over; only one can observe that
    a child is still producing work, so `working` is a state a reporter sends
    when it genuinely knows and never on a timer.

    `conversation` is whatever id the reporting harness actually holds, and
    the three hold three different kinds: claude's hook carries the
    conversation id every spawn is handed, codex's carries the thread id
    codex minted for itself, and a codex or dsh spawn is additionally given
    this gateway's own session id. Which kind it is is resolved here rather
    than asked of three hooks, because this is the only place that can read
    the session table at all.

    `kind` and `label` are optional because dsh's start event carries a
    parent session and a child session and nothing else. An absent label is
    stored absent; a placeholder would be an invented record.

    `conversation` is required on every event, including the ones whose
    harness payload does not repeat it, because it is part of the child's
    identity: a harness agent id is unique inside the conversation that
    spawned it and nowhere else. A reporter always knows which conversation
    it is in - that is its own environment rather than anything it reads out
    of an event - so there is nothing it cannot send. It may name a
    conversation this hive does not know; what it may not do is leave the
    field out, which would key one mind's reused id onto another of its own
    children.
    """

    agent_id: str
    state: str
    mind_id: str
    conversation: str
    kind: str = ""
    label: str = ""
    parent_agent_id: str | None = None
    outcome: str | None = None
    #: What the child has in flight, on a `doing` report: the words naming
    #: the tool call (empty for none), how many seconds the child's own log
    #: says it has run, whether it is thinking, and whether this reporter
    #: can see thinking at all. Ignored on every other state.
    tool: str = ""
    tool_running_for: float | None = None
    thinking: bool = False
    reports_thinking: bool = False
    #: Whether this reporter also sees what the child produces between its
    #: tool calls. One that does not is never read as stalled on silence.
    reports_output: bool = False


class RotationMemoryRequest(BaseModel):
    """Written by the per-mind rotation_check hook on Stop events.

    The hook summarizes the just-completed session transcript and POSTs
    the body here. comms persists it in session_memory, keyed by
    (mind_id, client_ref). The next session-create for that
    (mind_id, client_ref) loads it as the <session-memory> carry-forward
    block via bootstrap_loader.
    """
    mind_id: str
    client_ref: str
    body: str


class BrokerMessageRequest(BaseModel):
    message_id: str | None = None
    # A plain id. It is printed into the receiving mind's prompt outside the
    # hive's envelope, so a sender who could put a line break in it could
    # write a paragraph the receiver reads as the hive's.
    conversation_id: str = Field(pattern=r"^[A-Za-z0-9._:+-]{1,128}$")
    from_mind: str = Field(alias="from")
    to_mind: str = Field(alias="to")
    content: str
    rolling_summary: str = ""
    metadata: dict | None = None

    model_config = ConfigDict(populate_by_name=True)


class BrokerMessageResponse(BaseModel):
    status: str
    conversation_id: str
    message_id: str


class RegisterMindRequest(BaseModel):
    mind_id: str  # UUID — durable routing key
    name: str     # display label
    gateway_url: str
    model: str
    harness: str
    # What the gateway shows this mind. A mind on its one key sends none and
    # the gateway works it out from the key the mind registers with
    # (`user_access.gateway_credential`). Only a build that predates the one key
    # still sends the value from its old file, and that is kept until it moves
    # (items 841 and 842); an administrator registering a mind may carry the
    # calculated value, never the key.
    session_token: str | None = None
    # The voice this mind is spoken in, and the engine that speaks it.
    # Optional for the same reason, and an omission leaves the stored value
    # alone rather than clearing it.
    voice: str | None = None
    voice_engine: str | None = None
    # The user this mind belongs to (lowercase username). Optional on the
    # wire: a known mind that omits it keeps the stored owner. A mind the
    # gateway has never seen must name one, and naming a different owner than
    # the stored one is refused — only the admin owner route moves a mind.
    owner: str | None = None


class SurfaceClaimAttempt(BaseModel):
    """One message a bot received while it had no person yet."""
    surface: str = "telegram"
    sender_ref: str
    text: str = ""


class SurfaceClaimBot(BaseModel):
    """The bot account a mind's stored token authenticates as."""
    bot_ref: str


class SurfaceClaimAdopt(BaseModel):
    """The one allow-list entry an install is carrying across."""
    surface: str = "telegram"
    sender_ref: str


class SetMindOwnerRequest(BaseModel):
    owner: str


class ClientContextReportRequest(BaseModel):
    """The Stop hook's form of a context report, keyed like `record-turn`."""

    client_type: str
    client_ref: str
    tokens: int | None = None
    threshold: int | None = None
    window: int | None = None
    # "usage" (the provider's own count), "estimated" (the harness's) or
    # "none"; whether the transcript holds images; the model the measured
    # turn ran on; and the conversation measured, so a report for one the
    # row has since replaced is dropped rather than written over the new one.
    kind: str | None = None
    has_images: bool | None = None
    model: str | None = None
    conversation_id: str | None = None
    # The surface the reporting harness serves (its HIVE_SURFACE).
    surface: str | None = None


class ContextReportRequest(BaseModel):
    """How full a conversation's context is, as its own mind measured it.

    Every field is optional and only what arrives is written. A reporter
    that knows the token count but not the window must not blank a window
    another reporter established, and a mind running an older hook that
    sends only the count must not be refused.
    """

    tokens: int | None = None
    threshold: int | None = None
    window: int | None = None
    kind: str | None = None
    has_images: bool | None = None
    model: str | None = None
    conversation_id: str | None = None
    # The surface the reporting harness serves (its HIVE_SURFACE):
    # "terminal" for a pane, a chat surface's name for a process.
    surface: str | None = None


class SetSessionNameRequest(BaseModel):
    """A partial write: absent means unchanged, empty means cleared.

    Both fields optional so a caller that only ever sets names — the health
    app is one — cannot blank a colour it has never heard of.
    """

    name: str | None = None
    color: str | None = None


class UpdateMindRequest(BaseModel):
    gateway_url: str | None = None
    model: str | None = None
    harness: str | None = None
    voice: str | None = None
    voice_engine: str | None = None


# ---------------------------------------------------------------------------
# Session endpoints
# ---------------------------------------------------------------------------
@app.post("/sessions", dependencies=[refuse_renamed("owner_type", "owner_ref")])
async def create_session(body: CreateSessionRequest, request: Request):
    # Naming a mind is not the same as being allowed to use it. Without this,
    # any recognised credential could open a conversation on anybody's mind,
    # dispatch into it and have the turn written to that mind's memory — and
    # the owner-scoped routes below would never see it, because they guard
    # conversations that already exist.
    caller = _caller(request)
    if not await user_access.owns_mind(
        caller, body.mind_id
    ):
        return JSONResponse(
            {"error": "Mind not found"}, status_code=404
        )
    # `owns_mind` answers a question about a person, and nine of this hive's
    # minds answer to one. So it is no scoping between them: skippy's own
    # credential could open a conversation on mordecai, dispatch into it, and
    # have the turn written to mordecai's memory. A `mind` holder is held to
    # its own mind here exactly as it is on the machinery routes; a person, a
    # service and the admin credential are unrestricted, since a surface bot
    # serves every mind its owner has.
    #
    # The refusal is this route's own, not the sibling guards' "Session not
    # found": on a route that creates conversations, that sentence sends the
    # operator looking for one. It is also what `owns_mind` already answers
    # for a mind belonging to someone else, and — because a mind holder never
    # reaches the primary-user fallback below it — for a mind that is not
    # registered at all.
    #
    # Briefing is the exception (Daniel, 2026-11-22): a mind's own credential
    # may open a conversation on another registered mind with the same owner.
    # `_caller_reaches_mind` demands that owner exist, so a mind that is not
    # registered, or has none, is refused as before.
    if not await _caller_reaches_mind(caller, body.mind_id):
        return JSONResponse(
            {"error": "Mind not found"}, status_code=404
        )
    # The bot's credential says which box is calling, not who is talking.
    # On a Telegram or Discord surface the person is the sender's account,
    # and they reach only a mind they own (story 2.1.15). Refused in the same
    # words as a mind that is not theirs, which is what it is.
    if not await surface_claims.sender_reaches(
        body.surface, body.surface_id, body.mind_id
    ):
        return JSONResponse(
            {"error": "Mind not found"}, status_code=404
        )
    # A surface reference belongs to the tile holding it, and a mind's key may
    # not take one over: this route rebinds the reference to whatever
    # conversation it creates, which is the activate that was closed in
    # December arriving by another door (review 887, J3). `/new` refuses a
    # reference bound to a conversation on another mind, and this refuses the
    # same: a mind's own key acts on its own mind's conversations only, so a
    # reference bound to any other mind — a sibling's included — is refused in
    # the words an absent one gets, which cannot be used to find out which
    # references are live.
    keys = await user_access.holder_keys(caller)
    if keys is not None:
        bound = await session_mgr.get_active_session(
            body.surface, body.client_ref)
        if bound is not None and not user_access.mind_is_named_in(
                keys, bound.get("mind_id")):
            return JSONResponse(
                {"error": "Session not found"}, status_code=404
            )
        # A brief is the conversation and nothing else. A mind's key opening
        # a sibling's conversation may not carry a prompt, a set of allowed
        # directories or a model of its own: those would shape a conversation
        # on a mind that is not the caller's, which is more than a brief
        # (review 887, minor). Refused in plain words rather than dropped,
        # and only for a mind that is not the caller's own — a mind's own
        # conversation is its own settings to choose.
        if (not user_access.mind_is_named_in(keys, body.mind_id)
                and (body.surface_prompt or body.allowed_directories
                     or body.model)):
            return JSONResponse(
                {"error": "a brief carries no prompt, directories or model; "
                          "the sibling's own settings stand"},
                status_code=422,
            )
    # A name or colour on a create is asked with the key of whoever is asking
    # (a person's or a mind's): the gate and the checks above have already
    # held them to a mind they may reach, and no second credential exists.
    # The colour is checked here, where this route can answer 400 for that
    # case alone. A blanket `except ValueError` below would also turn the
    # refusals already raised in `create_session` — no model, a harness that
    # is not available, a mind deregistered mid-create — into 400s, which is
    # a different route answering differently for everything but the value
    # the caller actually got wrong.
    try:
        sessions.validated_color(body.color)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    try:
        session = await session_mgr.create_session(
            surface=body.surface,
            surface_id=body.surface_id,
            client_ref=body.client_ref,
            model=body.model,
            surface_prompt=body.surface_prompt,
            allowed_directories=body.allowed_directories,
            mind_id=body.mind_id,
            name=body.name,
            color=body.color,
        )
        return session
    except sessions.MindCallFailed as exc:
        # Typed transport/refusal failures only. Validation, programming errors
        # and cancellation must keep their own meaning rather than become 503.
        messages = {
            "mind_unreachable": "The mind could not be reached.",
            "gateway_credential_refused": "The mind refused the gateway credential.",
            "spawn_refused": "The mind did not start the session.",
            "spawn_outcome_unknown": (
                "The mind did not answer while the session was being started, so nobody "
                "knows yet whether it started. It is settled by what the mind says it is "
                "running, within two minutes if the mind can be reached, and can be "
                "deleted meanwhile."),
        }
        reason = getattr(exc, "reason", "mind_call_failed")
        if reason not in messages:
            reason = "mind_call_failed"
        payload = {"mind_id": body.mind_id, "error": reason,
                   "detail": messages.get(reason, "The mind call did not complete.")}
        said = getattr(exc, "said", None)
        if said:
            # The mind's own reason: what the person can act on.
            payload["detail"] = f"{payload['detail']} The mind said: {said}"
        if isinstance(exc, sessions.MindCreationPending):
            payload["session_id"] = exc.session_id
            payload["reconcile"] = f"/sessions/{exc.session_id}/reconcile-creation"
        return JSONResponse(payload, status_code=503)
    except ConnectionError:
        return JSONResponse(
            {"mind_id": body.mind_id, "error": "mind_unreachable"},
            status_code=503,
        )


@app.post("/sessions/{session_id}/reconcile-creation")
async def reconcile_session_creation(session_id: str):
    # SessionAccess/UserAccess hold this action to the session's owner/mind.
    # It asks the mind what it is running and never spawns or changes a binding.
    try:
        return await session_mgr.reconcile_creation(session_id)
    except sessions.SessionNotFound:
        return JSONResponse({"error": "session_not_found"}, status_code=404)


@app.get("/sessions", dependencies=[refuse_renamed("owner_ref")])
async def list_sessions(
    request: Request,
    surface_id: str | None = None,
    status: str | None = None,
    client_type: str | None = None,
    client_ref: str | None = None,
):
    rows = await session_mgr.list_sessions(
        surface_id=surface_id,
        status=status,
        client_type=client_type,
        client_ref=client_ref,
    )
    caller, keys, known = await _owned_mind_keys(request)
    rows = user_access.filter_sessions(rows, caller, keys, known)
    if client_ref is not None and surface_claims.surface_of(client_type):
        # This is how a bot finds the conversation a chat is already bound to
        # before it sends a turn, and a turn carries no sender. So a binding
        # made by somebody who may no longer reach that mind - an account
        # linked to another person, or a binding from before accounts were
        # linked at all - answers as no conversation, and the bot falls
        # through to opening one, which checks the sender (story 2.1.15).
        #
        # Only the row marked active is checked: it is the only one a bot
        # reuses, and a chat's whole history checked row by row is two reads
        # per conversation it ever had, on every message it sends.
        kept = []
        for row in rows:
            if row.get("is_active") and not await _reachable(
                row.get("surface") or client_type, row.get("surface_id"), row
            ):
                continue
            kept.append(row)
        rows = kept
    return rows


@app.get("/sessions/names")
async def session_names(request: Request):
    """Every conversation's name and colour, in one read.

    Declared before `/sessions/{session_id}` so the literal path wins.

    A name is a label on a conversation, not its contents — the capability
    worth guarding is changing one, which `PUT .../name` does. But the whole
    table in one read is still a list of somebody else's conversations, and a
    picker drawing names the routes beneath it refuse is worse than one
    drawing fewer, so this is filtered to the caller's own minds like every
    other listing.
    """
    names = await session_mgr.session_names()
    caller, keys, known = await _owned_mind_keys(request)
    if caller.sees_everything():
        return names
    rows = await session_mgr.list_sessions()
    mine = {
        r["id"]
        for r in user_access.filter_sessions(rows, caller, keys, known)
    }
    return {sid: value for sid, value in names.items() if sid in mine}


@app.put("/sessions/{session_id}/name")
async def set_session_name(session_id: str, body: SetSessionNameRequest):
    """Name a conversation, recolour it, or clear either.

    A field omitted from the body is left alone; a field sent empty clears.
    Whole-record writes are how a caller that only knew about names blanked
    the colour picked at the tile on every rename.
    """
    try:
        return await session_mgr.set_session_name(
            session_id, name=body.name, color=body.color
        )
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except PermissionError as exc:
        # The row is still writable, so this would otherwise commit and report
        # success on a conversation nothing reads. 409: the name is fine, the
        # conversation it was addressed to has moved on.
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/sessions/live")
async def live_sessions(request: Request):
    """Every conversation producing output right now, with its context figures.

    What a dashboard reads instead of `status`, which is written to
    'running' at creation and never written back — anything keyed on that
    column reports every session that has ever taken a turn as busy.

    Declared before `/sessions/{session_id}` so the literal path wins.

    The admin credential reads every conversation. A mind's own credential
    reads only its own mind's rows (the chief of staff finds the conversation
    to report into this way); any other caller is refused, so a mind never
    sees another mind's work.
    """
    keys = await _own_mind_keys_or_refuse(request)
    board = await session_mgr.live_dashboard()
    if keys is None:
        return board
    return {
        **board,
        "sessions": [row for row in board.get("sessions", [])
                     if user_access.mind_is_named_in(keys, row.get("mind_id"))],
        "idle": [row for row in board.get("idle", [])
                 if user_access.mind_is_named_in(keys, row.get("mind_id"))],
    }


@app.get("/sessions/turns", dependencies=[Depends(require_admin_or_person)])
async def session_turns():
    """Each mind's own turn: open or not, and what it has in flight.

    What the Chief of Staff page reads to tell a mind running one long
    command from a mind whose turn has hung. `open` is None for a
    conversation nobody can speak for, and only an open turn carries a
    `reading`. Declared before `/sessions/{session_id}` so the literal path
    wins. Administrator only, by the route table (an administrator's own key).
    """
    return {"turns": session_mgr.dashboard.turns()}


@app.get("/sessions/live/text", dependencies=[Depends(require_admin_or_person)])
async def live_session_text(session_id: str, since: int = 0):
    """Everything one live conversation has done after `since`.

    Prose, thinking, the tool call with its input and the result with its
    body, each block carrying its `kind` so a reader can tell them apart,
    and its `agent` where a sub-mind did the work. Admin-guarded, because
    what crosses here is command output and file contents.

    Blocks are sequenced, and `first_available_seq` says where the buffer
    now starts, so a reader that fell behind can render the gap rather than
    joining two halves of different sentences into prose that reads
    perfectly.
    """
    return {
        "session_id": session_id,
        "blocks": session_mgr.dashboard.since(session_id, since),
        **session_mgr.dashboard.state(session_id),
    }


@app.post("/sessions/context")
async def report_context_for_client(
    body: ClientContextReportRequest, request: Request
):
    """A mind's Stop hook reporting how full the conversation it just ran is.

    Addressed by surface and conversation rather than by session id, the way
    ``/sessions/record-turn`` already is: the hook runs on the mind's machine
    and knows which conversation it is bound to, not which row the gateway
    filed it under. Declared before ``/sessions/{session_id}`` so the literal
    path wins the match.
    """
    await _refuse_foreign_client_ref(request, body.client_type, body.client_ref)
    return await session_mgr.report_context_for_client(
        body.client_type,
        body.client_ref,
        **body.model_dump(exclude={"client_type", "client_ref"}),
    )


@app.post("/sessions/{session_id}/context")
async def report_session_context(
    session_id: str, body: ContextReportRequest, request: Request
):
    """A mind reporting how full one of its conversations is.

    The mind is the only party that can measure it, and the only one that
    knows its own rotation threshold — that figure is read off the spawn
    arguments, not derived from the model name.
    """
    await _refuse_foreign_session(request, session_id)
    return await session_mgr.report_context(session_id, **body.model_dump())


@app.get("/sessions/late-turns")
async def late_turns(
    client_type: str, client_ref: str, since: float, request: Request
):
    """Return the active session's turns committed after a watermark.

    The rotation Stop hook calls this just before ``/clear`` to merge any
    turn that landed during its Ollama window — the durable late-turn
    handoff source of truth, independent of transcript timing. Declared
    before ``/sessions/{session_id}`` so the literal path wins the match.
    """
    await _refuse_foreign_client_ref(request, client_type, client_ref)
    return await session_mgr.get_late_turns(client_type, client_ref, since)


class ArmRotationRequest(BaseModel):
    client_type: str
    client_ref: str
    # The conversation the hook measured. An arm for one a harness switch
    # has since replaced is ignored; absent means a hook predating it.
    conversation_id: str = ""
    # When the hook began, as epoch seconds. Lets an arm that names no
    # conversation be checked against a conversation replaced since.
    started_at: float | None = None


class FireRotationRequest(BaseModel):
    client_type: str
    client_ref: str
    conversation_id: str = ""
    prompt: str = ""


class RecordTurnRequest(BaseModel):
    client_type: str
    client_ref: str
    role: str
    content: str = ""
    # The conversation the turn was typed into. Optional because an older
    # hook won't send it; when it is present the stored carry-forward is
    # only cleared if it was composed for this same conversation, so a turn
    # still in flight from before a rotation cannot clear the seed the
    # rotation just wrote.
    conversation_id: str | None = None
    # A terminal turn that died: nothing to ledger, but the sender watching
    # this session is owed a wake that says so. No answer is stored.
    died: bool = False


class HarnessStateRequest(BaseModel):
    harness_sid: str
    # With an empty harness_sid, the thread this report drops: the clear
    # lands only while the row still holds that one, so a drop reported
    # late cannot wipe a thread a retry has already minted (story 1072).
    expected_thread: str | None = None


@app.post("/sessions/arm-rotation", dependencies=[refuse_renamed("claude_sid")])
async def arm_rotation(body: ArmRotationRequest, request: Request):
    """Arm the active session's conversation for replacement on its next turn.

    Called by the ``rotation_check`` Stop hook after it writes the
    carry-forward, in place of an inline ``/clear``. One flag for every
    surface: a chat turn replaces the conversation in ``send_message``, a
    pane's typed turn through ``/sessions/fire-rotation`` below, and both
    keep the row. This call only prepares, and composes nothing — it runs
    inside a hook on a timeout. Declared before ``/sessions/{session_id}`` so
    the literal path wins the match.
    """
    await _refuse_foreign_client_ref(request, body.client_type, body.client_ref)
    return await session_mgr.arm_rotation(
        body.client_type, body.client_ref,
        conversation_id=body.conversation_id, started_at=body.started_at,
    )


@app.post("/sessions/fire-rotation", dependencies=[refuse_renamed("claude_sid")])
async def fire_rotation(body: FireRotationRequest, request: Request):
    """Replace a pane's conversation, carrying the typed message.

    Called by the pane's UserPromptSubmit hook. The terminal's raw byte
    bridge never reaches ``send_message``, so this is where a typed turn
    becomes visible — with the difference that the respawn is what submits
    the message, so it rides in on the opening turn rather than being
    re-sent. Declared before ``/sessions/{session_id}`` so the literal path
    wins the match.
    """
    await _refuse_foreign_client_ref(request, body.client_type, body.client_ref)
    return await session_mgr.fire_rotation(
        body.client_type, body.client_ref,
        conversation_id=body.conversation_id, prompt=body.prompt,
    )


@app.post("/sessions/record-turn", dependencies=[refuse_renamed("claude_sid")])
async def record_turn(body: RecordTurnRequest, request: Request):
    """Append one turn to the active session's late-turn ledger.

    Only the chat/SSE path writes ``session_turns`` on its own
    (``send_message``); the browser terminal's keystrokes are a raw pty byte
    bridge that never calls it, so its ``rotation_check`` Stop hook posts
    here once per turn instead — the source ``get_late_turns``/
    ``<pending-continuation>`` needs to see terminal activity during a
    rotation's background window. Declared before ``/sessions/{session_id}``
    so the literal path wins the match.
    """
    # Addressed by client reference rather than by session id, so the gate has
    # no conversation to scope and the route is classified MACHINE. That class
    # admits a mind's own credential, so the narrower check belongs here: a
    # mind writes to its own conversations only, or any of the twelve could
    # append a `user` turn to somebody else's ledger, where `get_late_turns`
    # folds it into their next conversation as something they typed.
    await _refuse_foreign_client_ref(request, body.client_type, body.client_ref)
    return await session_mgr.record_turn(
        body.client_type, body.client_ref, body.role, body.content,
        conversation_id=body.conversation_id, died=body.died,
    )


class CredentialRequest(BaseModel):
    #: The user this holder answers for. Ownership is decided by user; the
    #: holder is only which box presented the value.
    username: str
    token: str
    #: `mind`, `service` or `person`. Omitted, a holder naming a registered
    #: mind is a mind and anything else is a person — a service has to say so,
    #: because being wrong in that direction hands the machinery routes to
    #: something that only needed to read.
    role: str | None = None


@app.put(
    "/credentials/{holder}",
    dependencies=[Depends(require_admin_or_person), Depends(refuse_sign_in_key)],
)
async def put_holder_credential(holder: str, body: CredentialRequest):
    """Mint or replace one holder's credential.

    One holder, never a person's machines collectively: two minds owned by the
    same person are two rows with two values, so revoking the one on a box in
    somebody's bedroom leaves the one running here alone.

    Admin-guarded for the obvious reason — a route that issues credentials
    must not answer to one it issued. The value is written as a digest and no
    route ever returns one: an operator does not need the value, they need to
    know whether the holder has one that works, which `GET /credentials`
    answers.
    """
    try:
        return await user_access.put_credential(
            holder,
            body.username,
            body.token,
            role=body.role,
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)


@app.delete(
    "/credentials/{holder}",
    dependencies=[Depends(require_admin_or_person), Depends(refuse_sign_in_key)],
)
async def delete_holder_credential(holder: str, remove: bool = False):
    """Revoke one holder's credential, and only that holder's.

    Lands on its next request: the gate reads the table per call, so there is
    nothing to restart and no cache to clear. The row is kept rather than
    deleted, so the screen can say "revoked" where it would otherwise have to
    say "never had one" — different facts with different remedies.

    `remove=true` deletes a mind's row instead: the undo of a creation, and a
    mind deleted. A revoked row keeps the digest, which then stays refused
    for every other holder; a key whose only holder is gone must be pasteable
    again. A cut-off uses the plain revoke above and keeps its row.
    """
    if remove:
        removed = await user_access.remove_mind_credential(holder)
        return {"holder": holder.strip().lower(), "removed": removed}
    revoked = await user_access.revoke_credential(holder)
    return {"holder": holder.strip().lower(), "revoked": revoked}


@app.get("/credentials", dependencies=[Depends(require_admin_or_person)])
async def list_credentials():
    """Which holders have a credential, whose they answer for, and whether it
    is live. Never the value."""
    return [
        {
            "holder": row["holder"],
            "username": row["username"],
            "role": row["role"],
            "created_at": row["created_at"],
            "revoked_at": row["revoked_at"],
            "live": row["revoked_at"] is None,
        }
        for row in await broker_ops.list_credentials()
    ]


class PtyTextRequest(BaseModel):
    text: str


class PtyActivityRequest(BaseModel):
    blocks: list[dict]


@app.post(
    "/sessions/{session_id}/pty-activity",
)
async def publish_pty_activity(
    session_id: str, body: PtyActivityRequest, request: Request
):
    """Everything a terminal turn is doing, for the dashboard alone.

    Deliberately not `pty-text`. That route puts blocks on the session's
    event stream, which is what the tile's speaker reads — a tool call
    posted there would be read aloud, and the mind would spend a minute
    reciting a diff. This one reaches the live feed and stops.
    """
    await _require_own_session_mind(request, session_id)
    return await session_mgr.publish_pty_activity(session_id, body.blocks)


@app.post(
    "/sessions/{session_id}/pty-text",
)
async def publish_pty_text(
    session_id: str, body: PtyTextRequest, request: Request
):
    """One block of a terminal's prose, for the tile speaker to read aloud.

    Posted by the mind as it tails the harness's transcript, so a pty-hosted
    conversation reaches the session event stream that only ``send_message``
    feeds today. Admin-gated because the body is assistant output on a port
    that answers across the LAN.
    """
    await _require_own_session_mind(request, session_id)
    return await session_mgr.publish_pty_text(session_id, body.text)


@app.get(
    "/sessions/{session_id}/carry-forward",
    dependencies=[refuse_renamed("claude_sid")],
)
async def get_carry_forward(
    session_id: str, request: Request, conversation_id: str = "",
):
    """The rotation carry-forward a mind still owes this conversation.

    A mind calls this as it starts a terminal, handing the conversation id it
    is about to resume; a non-null answer means that conversation was seeded
    by a rotation whose first turn never landed, and the seed has to be
    re-applied or the context is gone. Declared before
    ``/sessions/{session_id}`` so the literal suffix wins the match.

    Answered to this conversation's own mind, and to the admin credential,
    and to nothing else — not even to the `service` holder every surface bot
    carries. The body is a fully composed prompt: the mind's soul, its
    decay-weighted recent memory and the conversation's last exchange, on a
    port that answers across the LAN.
    """
    await _require_own_session_mind(request, session_id)
    return {
        "session_id": session_id,
        "carry_forward": await session_mgr.get_carry_forward(
            session_id, conversation_id
        ),
    }


@app.get("/sessions/{session_id}")
async def get_session(session_id: str):
    session = await session_mgr.get_session(session_id)
    if not session:
        # A tuple is not a status code. Returned as one, FastAPI serialized it
        # into a 200 carrying a two-element array, so every client reading
        # this route had to guess at an absent session from the shape of a
        # success.
        return JSONResponse({"error": "Session not found"}, status_code=404)
    return session


@app.post("/sessions/{session_id}/harness-state")
async def set_session_harness_state(
    session_id: str, body: HarnessStateRequest, request: Request
):
    """Record the provider-native thread id discovered by a mind terminal."""
    await _refuse_foreign_session(request, session_id)
    try:
        return await session_mgr.set_harness_sid(
            session_id, body.harness_sid, expected_thread=body.expected_thread)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=409)


@app.delete("/sessions/{session_id}")
async def delete_session(session_id: str):
    # `kill_session` raises a bare ValueError for an id with no row, which
    # reached the client as a 500 and sent whoever saw it looking at the
    # gateway. A conversation that is not there is a 404, and it has to be,
    # because a refused cross-user delete answers in this same shape.
    try:
        return await session_mgr.kill_session(session_id)
    except ValueError:
        return JSONResponse({"error": "Session not found"}, status_code=404)


@app.post("/sessions/{session_id}/suspend")
async def suspend_session(session_id: str, request: Request):
    await _refuse_foreign_session_unless_operator(request, session_id)
    try:
        return await session_mgr.suspend_session(session_id)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=409)
    except sessions.MindCallFailed as exc:
        return JSONResponse({"error": str(exc)}, status_code=502)


@app.post("/sessions/{session_id}/resume")
async def resume_session(session_id: str, body: ActivateRequest, request: Request):
    await _refuse_foreign_session_unless_operator(request, session_id)
    # Resuming rebinds the client pair, so a bot's chat reaching a suspended
    # conversation is checked exactly as an activation is (story 2.1.15).
    bot = _bot_surface(body.surface, body.client_type)
    if bot is not None and not await surface_claims.sender_reaches(
        bot, body.surface_id, await _session_mind(session_id),
    ):
        return JSONResponse({"error": "Session not found"}, status_code=404)
    try:
        return await session_mgr.resume_session(
            session_id, body.client_type, body.client_ref
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=409)


# ---------------------------------------------------------------------------
# Message endpoint (SSE streaming)
# ---------------------------------------------------------------------------
async def _sender_for(request: Request, reported: str) -> dict:
    """The conversation asking to be woken, resolved to its lasting id.

    Any id the sender knows itself by - the gateway's, the conversation id a
    rotation replaces, a harness thread - resolves to the session row, whose
    id survives rotation. It has to be a conversation of the caller's own
    mind: a wake goes back to the conversation that sent the brief, so
    naming somebody else's is refused as a missing session.
    """
    sender = await _resolve_reported_conversation((reported or "").strip())
    if not sender or not await _names_own_mind(_caller(request), sender.get("mind_id")):
        raise HTTPException(404, "Session not found")
    return sender


@app.post("/sessions/{session_id}/message")
async def send_message(session_id: str, body: MessageRequest, request: Request):
    target = await _refuse_unreachable_session(request, session_id)
    images = [{"media_type": img.media_type, "data": img.data} for img in body.images] if body.images else None
    if body.wake is not None:
        # A brief that asks to be woken is send-and-return: the gateway runs
        # the turn to its end with nobody reading, and wakes the sender from
        # its stop. It answers once the watch is held and the brief accepted.
        sender = await _sender_for(request, body.wake.sender_session_id)
        task = body.wake.task.strip()
        if sender["id"] == target["id"] or not task:
            raise HTTPException(422, "A wake needs a task and another session")
        if target.get("status") in sessions._RETIRED:
            raise HTTPException(409, f"Session {target['id']} is {target['status']}")
        watch = await session_mgr.ask_watch(target, sender, task)
        session_mgr.run_detached(_run_brief(
            target["id"], body.content, images, body.goal_rounds, sender["id"]))
        return JSONResponse(
            {"accepted": True, "session_id": target["id"], "watch": watch},
            status_code=202)
    log.info("message: session=%s chars=%d", session_id, len(body.content))
    t0 = time.monotonic()
    caller = _caller(request)

    async def event_stream():
        # The turn ends when the sign-in this stream was opened with ends
        # (feature 834, requirement 41): a message streaming on a key that
        # has been cut off stops with the key, as the events stream and both
        # sockets already do (review 887, minor). A key that never ends —
        # the admin credential, a service — never cuts, as before.
        turn = session_mgr.send_message(
            session_id, body.content, images=images,
            goal_rounds=body.goal_rounds).__aiter__()
        ended = asyncio.ensure_future(user_access.watch_sign_in(caller))
        try:
            while True:
                step = asyncio.ensure_future(turn.__anext__())
                await asyncio.wait({step, ended},
                                   return_when=asyncio.FIRST_COMPLETED)
                if ended.done():
                    step.cancel()
                    with contextlib.suppress(BaseException):
                        await step
                    # The cut is said, not swallowed: a stream that only ends
                    # leaves the surface holding a reply that stops
                    # mid-sentence with no word of why, against the standing
                    # rule that errors are never silent (review 887, minor).
                    # The frame is the shape the rest of this stream's errors
                    # already carry.
                    # A cut blames no revoked key when the watch itself
                    # failed: the watch can end in an error — the gateway
                    # could not read the key's state, which says nothing
                    # about whether the key stands — and then the real error
                    # is retrieved and logged where it will be seen, never
                    # left to asyncio at garbage collection, and the frame
                    # says the truth (review 887, N6).
                    watch_failed = (not ended.cancelled()
                                    and ended.exception() is not None)
                    if watch_failed:
                        exc = ended.exception()
                        log.error(
                            "message: sign-in watch failed, stream stopped "
                            "session=%s (%s: %s)", session_id,
                            type(exc).__name__, exc)
                        result = ("the gateway could no longer follow whether "
                                  "the key this conversation streams on still "
                                  "stands, so the turn stopped; the reason is "
                                  "in the gateway's log")
                    else:
                        log.info("message: sign-in ended, stream cut "
                                 "session=%s", session_id)
                        result = ("the key this conversation streams on was "
                                  "cut off, so the turn stopped with it")
                    yield (
                        "data: " + json.dumps({
                            "type": "result", "subtype": "error",
                            "is_error": True,
                            "result": result,
                        }) + "\n\n"
                    )
                    return
                try:
                    event = step.result()
                except StopAsyncIteration:
                    log.info("message: done session=%s elapsed=%.1fs",
                             session_id, time.monotonic() - t0)
                    return
                yield f"data: {json.dumps(event)}\n\n"
        finally:
            ended.cancel()
            with contextlib.suppress(BaseException):
                await turn.aclose()

    return StreamingResponse(event_stream(), media_type="text/event-stream")


async def _run_brief(session_id: str, content: str, images, goal_rounds, sender_id: str) -> None:
    """Run a watched brief to its end with no reader. Its ending - whatever it
    is, including a brief that fails before it starts - wakes the sender."""
    try:
        async for _ in session_mgr.send_message(
            session_id, content, images=images, goal_rounds=goal_rounds,
            brief_from=sender_id,
        ):
            pass
    except Exception:
        log.exception("watched brief to %s failed", session_id)


@app.get("/minds/{mind_id}/wake-state")
async def get_mind_wake_state(request: Request, mind_id: str, since: float | None = None):
    """Whether a mind is mid-turn or owed a wake, for whatever must not lose
    either - the recreate of the chief of staff's container. The admin
    credential asks about any mind; a mind's own credential only about itself."""
    keys = await _own_mind_keys_or_refuse(request)
    if keys is not None:
        row = await core.get_mind_by_id_or_name(mind_id)
        if not row or not user_access.mind_is_named_in(keys, row["mind_id"]):
            raise HTTPException(404, "No such mind")
        # Asked by name, answered by the id its sessions are stored under.
        mind_id = row["mind_id"]
    return await session_mgr.mind_idle_state(mind_id, since=since)


_BOT_KEY = re.compile(r"(?i)(bot)?\d{6,}:[A-Za-z0-9_-]{20,}")
_CHAT_NUMBER = re.compile(r"-?\d{6,}")


def _announcement_words(detail: str | None, chat_ref: str | None = None) -> str:
    """Telegram's own words for a failed notice, with anything that is a bot
    key or a chat number taken out, and cut to a length a page can show. The
    owner's own chat number is taken out whatever its length."""
    text = _BOT_KEY.sub("[removed]", str(detail or ""))
    if chat_ref and len(str(chat_ref)) >= 3:
        # Only the number on its own: never digits inside a longer number.
        text = re.sub(r"(?<!\d)" + re.escape(str(chat_ref)) + r"(?!\d)",
                      "[removed]", text)
    text = _CHAT_NUMBER.sub("[removed]", text)
    return " ".join(text.split())[:500]


async def _settle_failed_announcement(request_id: str, mind_name: str,
                                      detail: str,
                                      chat_ref: str | None = None) -> bool:
    """Record a failed notice and, only if this settled it, put one error on
    the Hive Errors page. A notice settles once, so a repeat report, or a
    request that asks again, adds nothing. Returns whether it settled."""
    words = _announcement_words(detail, chat_ref)
    changed = await tools_ops.settle_announcement(
        request_id, False, words or None, caller_mind=mind_name)
    settled = int(changed["rows"]) == 1
    if settled:
        log.error("%s asked for approval (request %s), and its owner was not "
                  "told on chat. %s", mind_name, request_id,
                  words or "No reason was given by the chat bot.")
    return settled


async def _settle_failed_rule_notice(change_id: int, mind_name: str,
                                     mind_id: str, detail: str,
                                     chat_ref: str | None = None) -> bool:
    """Record that the notice of a change to a hive-wide rule was not
    delivered and, only if this settled it, put one error on the Hive Errors
    page. Returns whether it settled."""
    words = _announcement_words(detail, chat_ref)
    try:
        settled = await shared_rules.settle_notice(
            change_id, False, words or None, mind_id=mind_id)
    except Exception as exc:  # noqa: BLE001 - said here, and the rest go on
        log.error("%s changed a shared standing rule (change %s), its owner "
                  "was not told on chat, and that could not be recorded "
                  "(%s). %s", mind_name, change_id, type(exc).__name__, words)
        return False
    if settled:
        log.error("%s changed a shared standing rule (change %s), and its "
                  "owner was not told on chat. %s", mind_name, change_id,
                  words or "No reason was given by the chat bot.")
    return settled


async def _waiting_rule_notices(mind_id: str, mind_name: str) -> list[dict]:
    """The notices of this mind's changes to hive-wide rules, taken for its
    bot. Kept apart from the approval notices in the same collection: a
    failure here is logged and costs these notices one poll, and never an
    approval request its announcement."""
    try:
        for row in await shared_rules.sweep_notices(time.time()):
            log.error("the notice of shared rule change %s (rule %s) is %s: "
                      "%s", row["id"], row["memory_id"],
                      row["announce_state"], row["announce_error"])
        return await shared_rules.claim_notices(mind_id, time.time())
    except Exception as exc:  # noqa: BLE001 - the approval notices still go
        log.error("could not collect the notices of %s's changes to shared "
                  "standing rules (%s); they stay waiting", mind_name,
                  type(exc).__name__)
        return []


@app.get("/minds/{mind_id}/announcements")
async def get_mind_announcements(request: Request, mind_id: str):
    """The notices waiting to be said on this mind's own bot: its approval
    requests, and its changes to hive-wide rules (feature 1166).

    Asked by the mind's own bot with the mind's own key, and answered only for
    that mind. Every other key is refused 401, twice over: the gate refuses a
    person's key (an administrator's too), and this handler refuses anything
    that is not a mind's own key (a service's included). Another mind's key
    is refused 404. The gateway sends
    nothing to Telegram and holds no bot's token: this hands the notice to the
    program that does, the bot, with the chat to say it in. The chat is the
    one the person who owns the mind opened on this mind's bot, read now; if
    there is none (the owner changed, the bot was released), the notice is
    settled as not delivered with that reason instead of being sent anywhere
    else. Each notice is handed out once.
    """
    keys = await _minds_own_keys_or_refuse(request)
    row = await core.get_mind_by_id_or_name(mind_id)
    if not row or not user_access.mind_is_named_in(keys, row["mind_id"]):
        raise HTTPException(404, "No such mind")
    for stuck in await tools_ops.unconfirm_stuck_announcements(int(time.time())):
        log.warning("approval notice %s for %s was taken by a bot and never "
                    "reported on", stuck["id"], stuck["caller_mind"])
    waiting = await tools_ops.claim_announcements(str(row["name"]), int(time.time()))
    rules = await _waiting_rule_notices(str(row["mind_id"]), str(row["name"]))
    if not waiting and not rules:
        return []
    try:
        where = await broker_ops.announcement_chat(row["mind_id"])
    except Exception as exc:  # noqa: BLE001 - settled and said, never stuck
        # The notices are already taken; leaving them taken would lose them
        # without a word. Each is settled as not delivered, with the reason.
        reason = (f"the gateway could not look up the chat to announce to "
                  f"({type(exc).__name__}).")
        for item in waiting:
            await _settle_failed_announcement(
                item["id"], str(row["name"]), reason)
        for item in rules:
            await _settle_failed_rule_notice(
                item["id"], str(row["name"]), str(row["mind_id"]), reason)
        # Answered with nothing to send, not a 500: the middleware would log
        # one more error on top of the one each notice already has.
        return []
    out = []
    for item in waiting:
        if not where["chat_ref"]:
            await _settle_failed_announcement(
                item["id"], str(row["name"]), where["reason"])
            continue
        out.append({"request_id": item["id"], "chat_id": where["chat_ref"],
                    "text": item["announce_text"]})
    for item in rules:
        # The chat is the one read now, not when the rule was changed: a bot
        # released or an owner changed since then is not announced to.
        if not where["chat_ref"]:
            await _settle_failed_rule_notice(
                item["id"], str(row["name"]), str(row["mind_id"]),
                where["reason"])
            continue
        out.append({"request_id": shared_rules.notice_id(item["id"]),
                    "chat_id": where["chat_ref"],
                    "text": item["announce_text"]})
    return out


class AnnouncementResult(BaseModel):
    delivered: bool
    detail: str | None = None


@app.post("/minds/{mind_id}/announcements/{request_id}/result")
async def post_mind_announcement_result(
    request: Request, mind_id: str, request_id: str, body: AnnouncementResult,
):
    """The mind's bot says whether Telegram took a notice. A failure is
    recorded with its reason on the request, where the mind that asked reads
    it, and put once on the Hive Errors page."""
    keys = await _minds_own_keys_or_refuse(request)
    row = await core.get_mind_by_id_or_name(mind_id)
    if not row or not user_access.mind_is_named_in(keys, row["mind_id"]):
        raise HTTPException(404, "No such mind")
    rule_notice = shared_rules.is_notice_id(request_id)
    change_id = shared_rules.change_id_of(request_id)
    if rule_notice and change_id is None:
        # Shaped like a rule notice and naming none: never an approval's.
        return {"settled": False}
    if rule_notice and body.delivered:
        return {"settled": await shared_rules.settle_notice(
            change_id, True, mind_id=str(row["mind_id"]))}
    if body.delivered:
        changed = await tools_ops.settle_announcement(
            request_id, True, None, caller_mind=str(row["name"]))
        return {"settled": int(changed["rows"]) == 1}
    try:
        chat_ref = (await broker_ops.announcement_chat(row["mind_id"]))["chat_ref"]
    except Exception as exc:  # noqa: BLE001 - the six-digit scrub still applies
        log.warning("could not look up the chat to scrub from a failed notice "
                    "(%s)", type(exc).__name__)
        chat_ref = None
    if rule_notice:
        return {"settled": await _settle_failed_rule_notice(
            change_id, str(row["name"]), str(row["mind_id"]),
            body.detail or "", chat_ref)}
    settled = await _settle_failed_announcement(
        request_id, str(row["name"]), body.detail or "", chat_ref)
    return {"settled": settled}


@app.get("/sessions/{session_id}/answer")
async def get_session_answer(session_id: str, request: Request):
    """The latest answer of a session: what its mind said at the end of its
    newest turn, and whether that turn finished or died. From the stored
    record, so it holds across a gateway restart and a sender's rotation."""
    await _refuse_unreachable_session(request, session_id)
    answer = await session_mgr.latest_answer(session_id)
    if answer is None:
        return JSONResponse({"error": "Session not found"}, status_code=404)
    return answer


@app.post("/sessions/{session_id}/watch")
async def ask_watch(session_id: str, body: WatchRequest, request: Request):
    """Ask to be woken at every stop of a session without sending a brief:
    for a task that was briefed before it was watched. Answers with the
    capability on the call that created the watch, and never again."""
    target = await _refuse_unreachable_session(request, session_id)
    sender = await _sender_for(request, body.sender_session_id)
    if sender["id"] == target["id"]:
        raise HTTPException(422, "A wake needs another session")
    task = body.task.strip() or f"session {target['id']}"
    armed_after = (await session_mgr.armed_after_now(target["id"])
                   if body.already_briefed else None)
    return await session_mgr.ask_watch(
        target, sender, task, capability=body.capability, armed_after=armed_after)


@app.post("/sessions/{session_id}/watch/finish")
async def finish_watch(session_id: str, body: FinishWatchRequest, request: Request):
    """The one explicit act that ends a watch: its owner says it is finished.
    Needs the capability the owner was given, so no other conversation of the
    same mind can end it. Finishing twice is harmless."""
    target = await _refuse_unreachable_session(request, session_id)
    sender = await _sender_for(request, body.sender_session_id)
    result = await session_mgr.finish_watch(target["id"], sender["id"], body.capability)
    if result == "refused":
        raise HTTPException(403, "That watch is held by another conversation")
    return {"result": result, "session_id": target["id"]}


@app.get("/sessions/{session_id}/watches")
async def list_watches(session_id: str, request: Request):
    """The watches a conversation holds, so it can tell what it will be woken
    about. Never carries a capability."""
    sender = await _sender_for(request, session_id)
    return {"session_id": sender["id"],
            "watches": await session_mgr.watches_held_by(sender["id"])}


@app.get("/sessions/{session_id}/events")
async def stream_session_events(session_id: str, request: Request):
    """Read-only SSE stream for passive session observers."""
    # A mind's key watches its own mind's conversations only: the stream
    # carries tool calls and their results live (feature 834, requirement 2).
    await _refuse_foreign_session(request, session_id)
    session = await session_mgr.get_session(session_id)
    if not session:
        return JSONResponse({"error": "Session not found"}, status_code=404)

    caller = _caller(request)

    async def event_stream():
        # Ends when the sign-in this stream was opened with ends (feature 834,
        # requirement 41); a stream on a key that never ends is never cut.
        events = session_mgr.stream_session_events(session_id).__aiter__()
        ended = asyncio.ensure_future(user_access.watch_sign_in(caller))
        try:
            while True:
                step = asyncio.ensure_future(events.__anext__())
                await asyncio.wait({step, ended}, return_when=asyncio.FIRST_COMPLETED)
                if ended.done():
                    step.cancel()
                    with contextlib.suppress(BaseException):
                        await step
                    # The cut is said here too, not swallowed (review 887,
                    # N5 — minor 9 said it for the message stream only, and
                    # this stream ended in the same silence otherwise): the
                    # frame is the error shape the gateway's streams already
                    # carry, so an observer reading this stream is told the
                    # stream stopped and why, as every other surface is.
                    # As in the message stream, a cut blames no revoked key
                    # when the watch itself failed (review 887, N6): the
                    # real error is retrieved and logged where it will be
                    # seen, and the frame says the truth.
                    watch_failed = (not ended.cancelled()
                                    and ended.exception() is not None)
                    if watch_failed:
                        exc = ended.exception()
                        log.error(
                            "events: sign-in watch failed, stream stopped "
                            "session=%s (%s: %s)", session_id,
                            type(exc).__name__, exc)
                        result = ("the gateway could no longer follow whether "
                                  "the key this stream was opened with still "
                                  "stands, so the stream stopped; the reason "
                                  "is in the gateway's log")
                    else:
                        log.info("events: sign-in ended, stream cut "
                                 "session=%s", session_id)
                        result = ("the key this stream was opened with was "
                                  "cut off, so the stream stopped with it")
                    yield ("data: " + json.dumps({
                        "type": "result", "subtype": "error",
                        "is_error": True,
                        "result": result,
                    }) + "\n\n")
                    return
                try:
                    event = step.result()
                except StopAsyncIteration:
                    return
                yield f"data: {json.dumps(event)}\n\n"
        finally:
            ended.cancel()
            with contextlib.suppress(BaseException):
                await events.aclose()

    return StreamingResponse(event_stream(), media_type="text/event-stream")


@app.get("/sessions/{session_id}/history")
async def get_session_history(session_id: str):
    """Return the human/assistant turn history for a session from the session_turns table."""
    messages = await session_mgr.get_session_turns(session_id)
    return {"session_id": session_id, "messages": messages}


# ---------------------------------------------------------------------------
# Session management endpoints
# ---------------------------------------------------------------------------
@app.post("/sessions/{session_id}/activate", dependencies=[refuse_renamed("owner_type", "owner_ref")])
async def activate_session(session_id: str, body: ActivateRequest, request: Request):
    """A conversation with nowhere to go says which kind of nowhere.

    404 for an id with no row. Left as the bare 500 a `ValueError` produces
    it read as a broken gateway, and a client retried a dead id rather than
    opening a fresh conversation.

    A refused release stays a 502: the mind was asked to let go of the
    conversation and did not, which is a refusal about a machine, not a
    statement about this row.
    """
    await _refuse_foreign_session(request, session_id)
    bot = _bot_surface(body.surface, body.client_type)
    if bot is not None and not await surface_claims.sender_reaches(
        bot, body.surface_id, await _session_mind(session_id),
    ):
        # Moving a conversation onto a bot is reaching its mind from that
        # bot's sender, so the sender is checked against the owner of the
        # conversation being moved, never the bot's own mind (story 2.1.15).
        return JSONResponse({"error": "Session not found"}, status_code=404)
    try:
        return await session_mgr.activate_session(
            session_id, body.client_type, body.client_ref,
            surface=body.surface, surface_id=body.surface_id,
        )
    except sessions.SessionNotFound as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    except sessions.SessionClosed as exc:
        return JSONResponse({"error": str(exc)}, status_code=410)
    except sessions.MindCallFailed as exc:
        return JSONResponse({"error": str(exc)}, status_code=502)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=409)


@app.post("/sessions/{session_id}/model")
async def switch_model(session_id: str, body: ModelSwitchRequest, request: Request):
    """A model this mind may not run is a bad request, not a server fault."""
    await _refuse_foreign_session(request, session_id)
    try:
        return await session_mgr.switch_model(session_id, body.model)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/sessions/{session_id}/rotation-memory")
async def write_rotation_memory(
    session_id: str, body: RotationMemoryRequest, request: Request
):
    """Persist a rotation summary for (mind_id, client_ref).

    Written by the per-mind ``rotation_check`` Stop hook when the transcript
    crosses the rotation threshold. The next ``create_session`` for the same
    (mind_id, client_ref) reads this row via
    ``bootstrap_loader._fetch_session_memory`` and injects it as the
    ``<session-memory>`` carry-forward block.

    ``session_id`` is the id the hook holds, which is the *harness*
    conversation id rather than this gateway's ``sessions.id``. It is stored
    for the record and nothing reads it back — which is why the mind this is
    filed under is checked rather than the path, and why an empty one is
    refused instead of stored: a summary filed under no mind can never be
    matched by the read above, so it is a write that silently loses a
    conversation's carry-forward.
    """
    await _refuse_foreign_mind_in_body(request, body.mind_id)
    if not body.mind_id.strip():
        return JSONResponse({"error": "mind_id required"}, status_code=400)
    if not body.body.strip():
        return JSONResponse({"error": "body required"}, status_code=400)
    # Resolve mind_name from broker.minds for symmetry with create_session.
    row = await broker.get_mind_by_id(body.mind_id)
    mind_name = (row or {}).get("name") or body.mind_id
    # `conversation_id` is the column the old `session_id` became: a
    # provenance stamp holding the harness's id, which nothing reads back.
    # Whole epoch seconds, as `strftime('%s','now')` wrote them.
    written = await core.add_session_memory(
        mind_id=body.mind_id, mind_name=mind_name, client_ref=body.client_ref,
        conversation_id=session_id, body=body.body,
        created_at=float(int(time.time())),
    )
    return {"ok": True, "id": written["row"]["id"]}


# ---------------------------------------------------------------------------
# Sub-agent telemetry
# ---------------------------------------------------------------------------
async def _resolve_reported_conversation(reported: str) -> dict | None:
    """The conversation row for whatever id a harness reported.

    Three harnesses hold three kinds of id and none of them can tell which
    kind it has, so all three send what they have and this decides. Tried in
    order of how directly each names a session: the gateway's own id, which a
    codex or dsh spawn is given outright; the conversation id every spawn is
    handed; and the harness's own thread id, which is all a codex hook knows.
    The order is not cosmetic - `harness_sid` carries no unique constraint,
    so it is the weakest claim on a conversation and is asked last.

    None when it resolves to no conversation at all. That is an ordinary
    answer rather than a refusal: a harness spawning children outside any
    hive conversation - an operator's own session at a terminal, which shares
    this host's hooks and this mind's environment - is still a child that ran,
    and the record of it is worth keeping even though no page will draw it.

    Returns the row rather than the id, because the caller has to check whose
    conversation it is before it stores it.
    """
    if not reported:
        return None
    row = await core.get_session(reported)
    if row is None:
        row = await core.get_session_by_conversation(reported)
    if row is None:
        row = await core.get_session_by_harness_sid(reported)
    return row


def _printable(text: str) -> str:
    """A label or a kind with the characters a surface cannot draw removed.

    Nothing reads this route's answer, so refusing a record over a stray
    control character in a label - which a harness can put there by quoting
    a file name badly - would drop the whole child silently. The text is
    worth less than the record.
    """
    return "".join(c for c in (text or "") if c.isprintable()).strip()


def _reportable_outcome(outcome: str | None) -> str | None:
    """The outcome as a reporter is allowed to state it.

    The reserved word the sweep writes for an ending nobody reported is the
    one ending a later report may replace, so a reporter must not be able to
    send it. Rewritten to the ordinary undescribed ending rather than
    refused: the harness did say its child was over, and that is the part
    worth keeping.
    """
    if outcome is None:
        return None
    cleaned = _printable(outcome)
    if not cleaned or cleaned in staff.RESERVED_OUTCOMES:
        return staff.OUTCOME_UNKNOWN
    return cleaned


@app.post("/staff/agents/events")
async def record_subagent_event(body: SubagentEventRequest, request: Request):
    """Record one report about one sub-agent.

    Held to the mind in the body exactly as the rotation write is, and for the
    same reason: this is addressed by a mind and a harness's own agent id
    rather than by a conversation the caller could own, so there is nothing
    here for an owner check to scope. The class admits every mind's own
    credential and every surface bot's service value, so an unchecked
    `mind_id` is one any holder could file a child under any mind.

    Answers 200 with the record as stored. A reporter does not read the
    answer and must not wait on it - a hook that blocks a spawn until this
    returns has made a recording problem into a conversation problem - so
    this is deliberately cheap: one resolve and one statement.

    And because nothing reads the answer, a refusal here is a record that
    vanishes with nothing anywhere saying so. So this normalises what can be
    normalised rather than refusing it: a reserved outcome becomes the
    ordinary undescribed one, and control characters come out of the label.
    Dropping a whole ending because its outcome used a word the machinery
    reserves loses far more than rewriting that one word does. What is still
    refused is what cannot be stored at all - no identity, no conversation,
    or a state nobody defined - because there is nothing to normalise it to.
    """
    await _refuse_foreign_mind_in_body(request, body.mind_id)
    if not body.mind_id.strip():
        return JSONResponse({"error": "mind_id required"}, status_code=400)
    if not body.agent_id.strip():
        return JSONResponse({"error": "agent_id required"}, status_code=400)
    reported = body.conversation.strip()
    if not reported:
        return JSONResponse(
            {"error": "conversation required: it is part of the child's "
                      "identity, since a harness agent id is unique only "
                      "inside the conversation that spawned it"},
            status_code=400)
    found = await _resolve_reported_conversation(reported)
    # Two things travel in this body and both have to be held to the caller:
    # the mind it files the child under, and the conversation it files it
    # into. Checking only the first left the second open - a mind could name
    # itself honestly and still drop its child into somebody else's
    # conversation, which is the key the page narrows on, so the child would
    # be drawn under another mind's work. Resolving to a conversation that is
    # not the caller's is treated as resolving to none: the child still ran
    # and the record still says so, it is simply not attached to a
    # conversation this caller may claim.
    session_id = None
    if found is not None and await _names_own_mind(
            _caller(request), found.get("mind_id") or ""):
        session_id = found["id"]
    try:
        row = await staff.record_agent_event(
            body.agent_id.strip(), body.state,
            mind_id=body.mind_id.strip(),
            agent_type=_printable(body.kind), label=_printable(body.label),
            conversation_ref=reported,
            session_id=session_id,
            parent_agent_id=(body.parent_agent_id or "").strip() or None,
            outcome=_reportable_outcome(body.outcome),
            tool=_printable(body.tool),
            tool_running_for=body.tool_running_for,
            thinking=body.thinking,
            reports_thinking=body.reports_thinking,
            reports_output=body.reports_output,
        )
    except hive_data.errors.ValueRefused as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return {"ok": True, "agent": row}


# ---------------------------------------------------------------------------
# Interrupt endpoint
# ---------------------------------------------------------------------------
@app.post("/sessions/{session_id}/interrupt")
async def interrupt_session(session_id: str, request: Request):
    """Send SIGINT to the running subprocess without killing the session."""
    await _refuse_foreign_session_unless_operator(request, session_id)
    try:
        result = await session_mgr.interrupt_session(session_id)
        return result
    except LookupError as e:
        return JSONResponse({"error": str(e)}, status_code=404)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    except RuntimeError as e:
        return JSONResponse({"error": str(e)}, status_code=502)


# ---------------------------------------------------------------------------
# Remote Control endpoints
# ---------------------------------------------------------------------------
@app.post("/sessions/{session_id}/remote-control", response_model=RemoteControlResponse)
async def start_remote_control(session_id: str, request: Request):
    """Spawn a Remote Control subprocess and return the session URL."""
    await _refuse_foreign_session(request, session_id)
    try:
        result = await session_mgr.spawn_rc_process(session_id)
        return result
    except LookupError as e:
        return JSONResponse({"error": str(e)}, status_code=404)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    except (TimeoutError, RuntimeError) as e:
        return JSONResponse({"error": str(e)}, status_code=504)


@app.delete("/sessions/{session_id}/remote-control")
async def stop_remote_control(session_id: str, request: Request):
    """Stop the Remote Control subprocess for a session."""
    await _refuse_foreign_session(request, session_id)
    row = await session_mgr.get_session(session_id)
    if row:
        sessions._refuse_pending_creation(row)
    await session_mgr.kill_rc_process(session_id)
    return {"ok": True, "session_id": session_id}


# ---------------------------------------------------------------------------
# Model listing
# ---------------------------------------------------------------------------
@app.get("/models")
async def list_models(mind_id: str):
    """What one mind may run, asked of that mind.

    A mind is required: two minds hold different proxy keys, so there is no
    such thing as the hive's model list.
    """
    try:
        return {"models": await session_mgr.mind_models(mind_id)}
    except sessions.MindCallFailed as exc:
        # 502, not `{"models": []}`. The picker distinguishes a stale client
        # from an empty catalog, and an empty list here would mean "this mind
        # offers nothing" when the mind in fact said no.
        return JSONResponse({"error": str(exc)}, status_code=502)


# ---------------------------------------------------------------------------
# WebSocket endpoint
# ---------------------------------------------------------------------------
@app.websocket("/sessions/{session_id}/stream")
async def ws_stream(ws: WebSocket, session_id: str):
    # FastAPI dependencies don't apply to WebSocket routes — gate manually.
    # The gate in front of this route has already resolved the caller and
    # checked they own this conversation. Re-checking the shared token here
    # would refuse the per-user credential the gate just accepted — closing
    # 4401 on the two routes the whole scoping change exists to protect, and
    # reading at the tile as a bad service token.
    if not _caller(ws).recognised:
        await ws.close(code=4401)
        return
    try:
        await _refuse_foreign_session(ws, session_id)
    except HTTPException:
        await ws.close(code=4404)
        return
    await ws.accept()

    async def converse() -> None:
        while True:
            data = await ws.receive_json()
            images = data.get("images")
            async for event in session_mgr.send_message(session_id, data["content"], images=images):
                await ws.send_json(event)

    # A socket opened with a sign-in's key is closed when that key ends
    # (feature 834, requirement 41), as the terminal is.
    work = asyncio.ensure_future(converse())
    key_ended = asyncio.ensure_future(user_access.watch_sign_in(_caller(ws)))
    try:
        await asyncio.wait({work, key_ended}, return_when=asyncio.FIRST_COMPLETED)
        if key_ended.done() and not work.done():
            work.cancel()
            await ws.close(code=user_access.WS_DENY_CODE, reason="sign-in ended")
        elif work.done() and not work.cancelled():
            work.result()
    except WebSocketDisconnect:
        pass
    finally:
        work.cancel()
        key_ended.cancel()


async def _pump_attach_ws(browser_ws: WebSocket, mind_ws) -> int | None:
    """Bridge the browser's WS and the mind's pty-attach WS.

    Frame types are load-bearing on the browser→mind leg: BINARY frames
    are raw terminal bytes, TEXT frames are JSON control messages
    (resize) the mind applies to the pty — so TEXT must be forwarded as
    TEXT, never re-encoded into the byte stream. Whichever side closes
    first ends the bridge — a live pty and a browser tab have no
    independent life of their own once either end is gone.

    Returns the mind's close code when the mind is the end that closed, so
    the caller can pass it through to the browser. That code is
    the browser's only way to tell a socket it should stand down from one
    it should reconnect: a mind evicting a stale attach closes 1012, which
    tells that tile another window has the keyboard. Swallowed, it reads as
    a dropped connection, both tiles reconnect, and each eviction starts
    the next one — a tug-of-war that repaints both terminals about once a
    second until a tab is closed.
    """
    upstream_close: int | None = None

    async def browser_to_mind() -> None:
        while True:
            msg = await browser_ws.receive()
            if msg.get("type") == "websocket.disconnect":
                return
            if msg.get("bytes"):
                await mind_ws.send_bytes(msg["bytes"])
            elif msg.get("text"):
                await mind_ws.send_str(msg["text"])

    async def mind_to_browser() -> None:
        nonlocal upstream_close
        async for msg in mind_ws:
            if msg.type == aiohttp.WSMsgType.BINARY:
                await browser_ws.send_bytes(msg.data)
            elif msg.type == aiohttp.WSMsgType.TEXT:
                await browser_ws.send_bytes(msg.data.encode())
            else:  # ERROR, and anything else the iterator does surface
                break
        # aiohttp's async iterator does not hand CLOSE frames to the loop —
        # it stops on them — so the code is read off the socket afterwards,
        # not out of a message. Iterating for it instead silently loses
        # every close code the mind sends.
        code = mind_ws.close_code
        if isinstance(code, int):
            upstream_close = code

    tasks = [asyncio.ensure_future(browser_to_mind()), asyncio.ensure_future(mind_to_browser())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    except WebSocketDisconnect:
        pass
    finally:
        for task in tasks:
            task.cancel()
    return upstream_close


@app.websocket("/sessions/{session_id}/attach")
async def ws_attach(ws: WebSocket, session_id: str):
    """Reverse-proxy a browser terminal WS into the owning mind's pty attach.

    Resolves the session's mind via the DB (not the in-memory `_procs` cache,
    which is empty after a restart even though the session and its container
    are both still alive) so a fresh hive-comms process can still route an
    attach. Session-lifecycle knowledge (conversation_id, model) stays here;
    the mind's attach-pty route stays stateless per-request.
    """
    # The gate in front of this route has already resolved the caller and
    # checked they own this conversation. Re-checking the shared token here
    # would refuse the per-user credential the gate just accepted — closing
    # 4401 on the two routes the whole scoping change exists to protect, and
    # reading at the tile as a bad service token.
    if not _caller(ws).recognised:
        await ws.close(code=4401)
        return
    # A mind's key reaches the terminal of its own mind and no other, whoever
    # owns the other: the briefing a mind may give a sibling is a message, not
    # a keyboard in its terminal (feature 834, requirement 2).
    try:
        await _refuse_foreign_session(ws, session_id)
    except HTTPException:
        await ws.close(code=user_access.WS_DENY_CODE)
        return

    session = await session_mgr.get_session(session_id)
    if not session or session.get("status") == "closed":
        # One answer for a conversation that has ended, whether its row is
        # gone — the ordinary shape now — or merely marked. 4410 is the only
        # code the tile treats as permanent: it drops the saved draft, says
        # the session ended and refreshes the listings. 4404 is in neither
        # its `permanentClose` ladder nor its `onclose` branches, so an ended
        # conversation's tile reattached forever and kept its draft.
        await ws.close(code=4410, reason="session ended")
        return
    if session.get("status") in sessions._CREATION_PENDING:
        # Its own code. 4416 is a refused credential, whose remedy is to
        # re-register the mind, and that is not what is wrong here.
        await ws.close(code=4417, reason="session start was never confirmed")
        return
    if session.get("status") == "suspended":
        await ws.close(code=4411, reason="session suspended; resume first")
        return
    try:
        mind_row = await session_mgr._get_mind_row(session["mind_id"])
    except ValueError as exc:
        await ws.close(code=4404, reason=str(exc))
        return

    # A session without a conversation id cannot be attached to. Say so
    # instead of proxying through and letting the terminal open on nothing —
    # a blank tile beside a live chat is worse than a visible failure.
    conversation_id = (session.get("conversation_id") or "").strip()
    if not conversation_id:
        log.error("session %s has no conversation id — refusing attach", session_id)
        await ws.close(code=4409, reason="session has no conversation to attach to")
        return

    # Nor can it be attached to without a model. Every row gets one at
    # creation, resolved from the mind's own configuration; substituting a
    # default here would open the terminal on a model the session never
    # agreed to and hide the fact that the row is broken.
    session_model = (session.get("model") or "").strip()
    if not session_model:
        log.error("session %s has no model — refusing attach", session_id)
        await ws.close(code=4409, reason="session has no model")
        return

    # The tile takes the conversation. Nothing else binds a pane-hosted
    # conversation to a surface, so without this the pane carries no
    # CLIENT_REF and the Stop hook's liveness pre-flight answers no on every
    # fire — the session never rotates and grows until the model refuses the
    # next message. An adoption rather than a second binding because one
    # conversation cannot have two live harness processes, and a refused
    # release means the chat-side process is still running: fail the attach
    # instead of opening a pane beside it.
    try:
        routing = await session_mgr.adopt_into_terminal(session_id)
    except sessions.MindRefusedCredential as exc:
        log.error("session %s: mind refused the release, not attaching: %s", session_id, exc)
        await ws.close(code=4416, reason="mind refused the gateway credential")
        return
    except sessions.MindCallFailed as exc:
        log.error("session %s: could not release the chat-side harness: %s", session_id, exc)
        await ws.close(code=4409, reason="could not hand the conversation to the terminal")
        return

    mind_ws_url = mind_row["gateway_url"].replace("http://", "ws://").replace("https://", "wss://")
    params = urlencode({
        "resume_sid": conversation_id,
        "harness_sid": session.get("harness_sid") or "",
        "model": session_model,
        # The conversation's effort, so a pane runs at what `/effort` set
        # rather than the harness's configured level.
        "effort": session.get("effort") or "",
        # The conversation's harness: a pane opens the CLI the conversation
        # is on, which a switch may have moved off the mind's default.
        "harness": await session_mgr.conversation_harness(session) or "",
        # Initial pty geometry from the browser tile, so the TUI's first
        # paint matches; live changes arrive as resize control frames.
        "cols": ws.query_params.get("cols") or "80",
        "rows": ws.query_params.get("rows") or "24",
        "client_ref": routing["client_ref"],
        "surface": routing["surface"],
        "surface_id": routing["surface_id"],
    })
    attach_url = f"{mind_ws_url}/sessions/{session_id}/attach-pty?{params}"

    await ws.accept()

    async def _watch_for_close(watched_id: str) -> dict:
        # The attach pty is a separate process from the session's tracked
        # subprocess — kill_session never reaches it. Watching the session
        # event stream lets a kill (end-session, /kill, rotation) tear the
        # bridge down, which cascades: mind_ws closes → mind_server's
        # attach loop exits → the pty process is terminated.
        async for event in session_mgr.stream_session_events(watched_id):
            if event.get("type") in ("session_closed", "session_suspended"):
                return event
            if event.get("type") == "session_rotated":
                # An in-place rotation respawned the pane, taking its screen
                # and scrollback with it. Nothing the tile tracks changed —
                # same session, same socket — so this is not a close; it is
                # the one account of the conversation that just vanished off
                # the screen. TEXT, because BINARY on this socket is terminal
                # output and printing a control frame corrupts the pane.
                #
                # Best-effort: a tab closing as the rotation lands leaves this
                # sending into a socket that is already going away, and the
                # recap is decoration. It does not get to raise out of the
                # watcher and take the bridge down with it.
                try:
                    await ws.send_text(json.dumps(event))
                except Exception:
                    log.debug("rotation recap not delivered for %s", watched_id)
        return {"type": "session_closed"}

    try:
        async with (
            aiohttp.ClientSession() as http,
            http.ws_connect(
                attach_url,
                # The thing knocking on the mind's door is this gateway, not
                # the browser — the tile never talks to the mind — so the
                # credential on this handshake is the mind's session token.
                headers=await session_mgr.mind_auth_headers(mind_row["id"]),
            ) as mind_ws,
        ):
            pump = asyncio.ensure_future(_pump_attach_ws(ws, mind_ws))
            # A rotation does not end this bridge — the session, the socket
            # and the tile all survive it — so the same watcher that ends the
            # bridge on a close forwards the rotation and keeps going.
            closed = asyncio.ensure_future(_watch_for_close(session_id))
            # A terminal opened with a sign-in's key is closed when that key
            # ends (feature 834, requirement 41), not left open on a key every
            # service now refuses.
            key_ended = asyncio.ensure_future(
                user_access.watch_sign_in(_caller(ws)))
            done, _ = await asyncio.wait(
                {pump, closed, key_ended}, return_when=asyncio.FIRST_COMPLETED
            )
            if closed not in done:
                closed.cancel()
            if key_ended not in done:
                key_ended.cancel()
            if key_ended in done and closed not in done and pump not in done:
                await ws.close(code=user_access.WS_DENY_CODE,
                               reason="sign-in ended")
            elif closed in done:
                close_event = closed.result()
                if close_event.get("type") == "session_suspended":
                    await ws.close(code=4411, reason="session suspended")
                else:
                    await ws.close(code=4410, reason="session ended")
            elif pump in done:
                upstream = pump.result()
                if upstream is not None:
                    await ws.close(code=upstream)
            pump.cancel()
    except aiohttp.WSServerHandshakeError as exc:
        # The mind answered, and said no. Starlette replies 403 to a
        # websocket path it has no route for, so this is how a mind whose
        # image predates the pty work presents: reachable, no terminal.
        # That is permanent until the mind is rebuilt, and a client that
        # cannot tell it apart from a dropped connection will reconnect
        # forever — so it gets its own close code and no retry.
        if exc.status in (401, 503):
            # Reachable, has the route, and would not serve it. 401 is the
            # wrong credential; 503 is a mind that cannot read its own and is
            # refusing everything rather than falling open. Both are a
            # credential problem, and telling the tile "no terminal attach
            # route" for either would send the operator rebuilding an image.
            # Every HTTP call site tests the same pair; this one is the same
            # question asked over a handshake.
            log.warning(
                "attach-pty proxy to %s refused the gateway's credential (HTTP %s)",
                attach_url, exc.status,
            )
            await ws.close(code=4416, reason="mind refused the gateway's credential")
            return
        log.warning("attach-pty proxy to %s refused: %s", attach_url, exc)
        await ws.close(code=4415, reason="mind has no terminal attach route")
    except aiohttp.ClientError as exc:
        log.warning("attach-pty proxy to %s failed: %s", attach_url, exc)
        await ws.close(code=1011, reason="mind unreachable")
    except sessions.MindCallFailed as exc:
        # A mind whose key was cut off is not called, and one whose credential
        # cannot be read is told so; neither is an unhandled error on the tile.
        log.warning("attach-pty to %s not made: %s", attach_url, exc)
        await ws.close(code=1011, reason="mind is not called: its key is cut off or unreadable")


# ---------------------------------------------------------------------------
# Slash command routing (used by clients)
# ---------------------------------------------------------------------------
SERVER_COMMANDS = {"/clear", "/model", "/effort", "/harness", "/kill", "/prune", "/status", "/sessions", "/switch", "/new", "/remember"}


class CommandRequest(BaseModel):
    content: str
    surface: str = "terminal"
    surface_id: str = ""
    client_ref: str = ""
    mind_id: str


@app.post("/command", dependencies=[refuse_renamed("owner_type", "owner_ref")])
async def route_command(body: CommandRequest, request: Request):
    """Route slash commands — server-handled or passthrough to CLI."""
    content = body.content.strip()
    parts = content.split()
    cmd = parts[0] if parts and parts[0].startswith("/") else None

    if cmd not in SERVER_COMMANDS:
        return {"error": "Not a server command. Send as a regular message."}

    try:
        return await _handle_command(cmd, parts, body, _caller(request))
    except ValueError as e:
        return {"error": str(e)}
    except sessions.MindCallFailed as exc:
        # Deliberately raised, and deliberately specific. Telegram is the
        # primary conversational surface, and "Internal server error" is the
        # least useful sentence available for the one failure this whole path
        # exists to make legible.
        log.error("Command %s could not reach the mind: %s", cmd, exc)
        return {"error": str(exc)}
    except sessions.SwitchWontFit as exc:
        # A refused switch is an answer, not a fault: the surface shows why.
        return {"error": exc.detail}
    except Exception:
        log.exception("Error handling command %s", cmd)
        return {"error": "Internal server error"}


async def _selectable(
    body: CommandRequest, caller: user_access.Caller
) -> list[dict]:
    """The one list every command numbers against.

    /sessions, /switch and /kill all take positions in it, so they have to
    be reading the same list — numbering them separately is how "/switch 3"
    lands on someone else's 3. Filtering here is what makes that true across
    users as well: a position can only ever address the caller's own.
    """
    rows = await session_mgr.list_selectable_sessions(
        surface_id=body.surface_id,
        client_type=body.surface,
        client_ref=body.client_ref,
        mind_id=body.mind_id,
    )
    keys = await user_access.visible_minds(caller)
    known = await user_access.all_mind_keys()
    rows = user_access.filter_sessions(rows, caller, keys, known)
    # A position addresses only a conversation this sender may reach, so a
    # bot's list is cut to the minds its sender owns (story 2.1.15).
    return await surface_claims.reachable_rows(body.surface, body.surface_id, rows)


async def _resolve_target(
    target: str, body: CommandRequest, caller: user_access.Caller
) -> tuple[str, dict | None]:
    """A session id, or a position in the list the user was just shown.

    A bare id arrives from the caller rather than from a list this gateway
    drew, so it is checked rather than trusted: a conversation on a mind the
    caller does not own answers as one that is not there, the same sentence
    the path-addressed routes give, so /kill cannot be used to find out which
    ids exist.
    """
    if not target.isdigit():
        mind_id = await _session_mind(target)
        if mind_id is None or not await user_access.owns_mind(
            caller, mind_id
        ):
            return target, {"error": "Session not found"}
        return target, None
    rows = await _selectable(body, caller)
    idx = int(target) - 1
    if 0 <= idx < len(rows):
        return rows[idx]["id"], None
    return target, {"error": f"Invalid session number: {target}"}


#: Commands that act on, create, or report a conversation bound to the
#: body-supplied surface reference, or on the mind the body names. Every one
#: of them resolved its target from the request body with nothing checking
#: whose it was: `/new` killed the live conversation on that reference and
#: opened a fresh one on that mind, `/model`, `/effort` and `/harness` mutated
#: it, and the bare forms reported another mind's
#: catalog back. The ownership check belongs here rather than on each branch,
#: because a branch added later would not have one.
_MIND_BOUND_COMMANDS = frozenset(
    {"/new", "/clear", "/model", "/effort", "/harness", "/remember"}
)


async def _handle_command(
    cmd: str, parts: list[str], body: CommandRequest,
    caller: user_access.Caller,
):
    if not await surface_claims.sender_reaches(
        body.surface, body.surface_id, body.mind_id
    ):
        # Every command a bot relays is the sender acting on this mind, the
        # read-only ones included: `/sessions` lists its conversations. The
        # admin credential is not exempt, because no bot holds it and the
        # sender is the person either way (story 2.1.15).
        return {"error": "Session not found"}
    if cmd in _MIND_BOUND_COMMANDS and not caller.sees_everything():
        if not await user_access.owns_mind(
            caller, body.mind_id
        ):
            return {"error": "Session not found"}
        if not await _names_own_mind(caller, body.mind_id):
            return {"error": "Session not found"}
        active = await _active_for(body)
        # A surface reference bound to a conversation on someone else's mind
        # is refused in the same words an absent one gets, so the command
        # cannot be used to find out which references are live.
        # Same person is not enough: a mind's key acts on its own mind's
        # conversations only, so a sibling's bound reference is refused too.
        if active and not (
            await user_access.owns_mind(caller, active.get("mind_id"))
            and await _names_own_mind(caller, active.get("mind_id"))
        ):
            return {"error": "Session not found"}

    if cmd == "/status":
        rows = await session_mgr.list_sessions()
        keys = await user_access.visible_minds(caller)
        known = await user_access.all_mind_keys()
        sessions = user_access.filter_sessions(rows, caller, keys, known)
        running = sum(1 for s in sessions if s["status"] == "running")
        return {
            "server_port": config.server_port,
            "total_sessions": len(sessions),
            "running_sessions": running,
        }

    if cmd == "/sessions":
        return await _selectable(body, caller)

    if cmd in ("/new", "/clear"):
        # Kill active session (if any), run memory pipeline on it, then create a new one.
        # _run_memory_for_owner blocks inside create_session until the pipeline finishes.
        active = await _active_for(body)
        if active:
            await session_mgr.kill_session(active["id"])
        allowed_directories = parts[1:] if len(parts) > 1 else None
        return await session_mgr.create_session(
            surface=body.surface,
            surface_id=body.surface_id,
            client_ref=body.client_ref,
            allowed_directories=allowed_directories,
            mind_id=body.mind_id,
        )

    if cmd == "/model":
        active = await _active_for(body)
        if len(parts) < 2:
            if not active:
                return {"error": "No active session. Use /new first."}
            # The conversation's own model travels with the listing. A surface
            # drawing a picker has no other way to mark where it already is,
            # and the mind's configured default is a different fact — on an
            # edge install it is a pre-proxy alias that matches no deployment
            # name in the catalog at all, so marking that marked nothing.
            # The conversation's own harness's listing: a model offered to
            # one harness can be withheld from another.
            return {
                "models": await session_mgr.mind_models(
                    active["mind_id"],
                    harness=await session_mgr.conversation_harness(active),
                ),
                "current": active.get("model"),
            }
        model_name = parts[1]
        if not active:
            return {"error": "No active session. Use /new first."}
        try:
            return await session_mgr.switch_model(active["id"], model_name)
        except ValueError as exc:
            return {"error": str(exc)}

    if cmd == "/effort":
        active = await _active_for(body)
        if not active:
            return {"error": "No active session. Use /new first."}
        try:
            if len(parts) < 2:
                # The levels this conversation's model takes, and where it is.
                return await session_mgr.effort_options(active["id"])
            return await session_mgr.set_effort(active["id"], parts[1])
        except ValueError as exc:
            return {"error": str(exc)}

    if cmd == "/harness":
        # Bare: what the mind offers, unavailable ones with their reason, and
        # where this conversation is. With a harness: that harness's models,
        # since the switch lands only once one is picked. With both: switch.
        active = await _active_for(body)
        if not active:
            return {"error": "No active session. Use /new first."}
        if len(parts) < 2:
            listing = await session_mgr.mind_harnesses(active["mind_id"])
            if listing is None:
                return {"error": "Couldn't read which harnesses this mind offers right now."}
            return {
                "harnesses": listing["harnesses"],
                "current": await session_mgr.conversation_harness(active),
            }
        harness = normalise_harness(parts[1])
        if len(parts) < 3:
            return {
                "models": await session_mgr.mind_models(active["mind_id"], harness=harness),
                "harness": harness,
            }
        return await session_mgr.switch_harness(active["id"], harness, parts[2])

    if cmd == "/switch":
        if len(parts) < 2:
            return {"error": "Usage: /switch <session_id or number>"}
        target, error = await _resolve_target(parts[1], body, caller)
        if error:
            return error
        if not await surface_claims.sender_reaches(
            body.surface, body.surface_id, await _session_mind(target)
        ):
            return {"error": "Session not found"}
        # Moving a conversation onto this caller is acting on it, as the
        # activate route is: a mind's key does so for its own mind only.
        if not await _names_own_mind(caller, await _session_mind(target)):
            return {"error": "Session not found"}
        return await session_mgr.activate_session(
            target, body.surface, body.client_ref,
            surface=body.surface, surface_id=body.surface_id,
        )

    if cmd == "/kill":
        if len(parts) < 2:
            return {"error": "Usage: /kill <session_id or number>"}
        target, error = await _resolve_target(parts[1], body, caller)
        if error:
            return error
        if not await surface_claims.sender_reaches(
            body.surface, body.surface_id, await _session_mind(target)
        ):
            return {"error": "Session not found"}
        return await session_mgr.kill_session(target)

    if cmd == "/prune":
        active = await _active_for(body)
        active_id = active["id"] if active else None
        rows = await session_mgr.list_sessions(surface_id=body.surface_id)
        own = await user_access.holder_keys(caller)
        if own is not None:
            # A mind's key ends its own mind's conversations only. The owner
            # may hold nine minds, and one call from a compromised box must
            # not end every conversation of every one of them (review 887,
            # minor); an ownerless row is nobody's to end from a mind's key.
            rows = [s for s in rows
                    if user_access.mind_is_named_in(own, s.get("mind_id"))]
            keys = own
        else:
            keys = await user_access.visible_minds(caller)
        known = await user_access.all_mind_keys()
        sessions = user_access.filter_sessions(rows, caller, keys, known)
        killed: list[str] = []
        for s in sessions:
            if s["id"] == active_id:
                continue
            try:
                await session_mgr.kill_session(s["id"])
                killed.append(s["id"])
            except Exception:
                pass
        return {"killed": killed, "kept": active_id}

    if cmd == "/remember":
        return {
            "response": (
                "The memory pipeline runs automatically when you start a new session with /new. "
                "To save something specific right now, say 'remember this' in the conversation."
            )
        }

    return {"error": f"Unknown command: {cmd}"}


# ---------------------------------------------------------------------------
# Broker endpoints (inter-mind messaging)
# ---------------------------------------------------------------------------
async def _mind_exists(mind_id: str) -> bool:
    """Check if a mind is registered in the broker."""
    return await broker.get_mind_by_id(mind_id) is not None


@app.get("/minds/{mind_id}/grants")
async def mind_grants(mind_id: str, request: Request):
    """What this mind's roles let it use, read now (feature 10.18).

    `managed` False means roles decide nothing about the mind. No model is
    in the answer: a role decides none (feature 893). For a managed
    mind every list is the union of the roles it holds at this moment, so a
    role changed on the console is a changed answer on the next call. The
    path takes the mind's id or its name; a mind's own credential reaches
    only its own row, and a mind that does not exist is a 404 rather than
    an unmanaged answer somebody might act on.
    """
    from hive_data import roles

    mind = await core.get_mind_by_id_or_name(mind_id)
    if not mind:
        raise HTTPException(404, "No such mind")
    keys = await user_access.holder_keys(_caller(request))
    if not user_access.mind_is_named_in(keys, mind["mind_id"]):
        raise HTTPException(404, "No such mind")
    return await roles.grants_for(mind["mind_id"])


@app.get("/roles/{slug}/holders")
async def role_holders(slug: str, request: Request):
    """The minds that hold a role right now, as far as the asker may know.

    Read from the roles tables at the moment of the call, so a role given or
    taken on the console is a changed answer on the next ask. Only a mind's
    id and name come back. A mind's credential, like any person's, is told
    the minds of its own owner and no other owner's; the admin sees every
    holder; a caller with no owner and no admin right is told nobody. A role
    that nobody holds and a role that does not exist both answer an empty
    list (the second with `exists` false), never an error.
    """
    from hive_data import roles

    caller = _caller(request)
    role = await roles.role_by_slug(slug)
    if role is None:
        return {"role": slug, "exists": False, "minds": []}
    everything = caller.sees_everything()
    asker = user_access.normalize_username(caller.username)
    minds: list[dict] = []
    if everything or asker:
        for held in await roles.holders(role["id"]):
            mind = await core.get_mind_by_id_or_name(held)
            if not mind:
                continue
            if not everything and user_access.normalize_username(mind["owner"]) != asker:
                continue
            minds.append({"mind_id": mind["mind_id"], "name": mind["name"]})
    return {"role": slug, "exists": True, "minds": minds}


@app.get("/broker/minds")
async def broker_get_minds(request: Request):
    """Return all registered minds from the broker database.

    A person's key who is not an administrator sees the minds they own and
    no others, decided here and not only by the hive site's own filtering
    (feature 834, story 905)."""
    minds = await broker.get_registered_minds()
    caller = _caller(request)
    if (caller.role in (user_access.USER_KEY, user_access.MIND)
            and not caller.sees_everything()):
        # A mind's key lists its owner's minds, as a person's key does, and
        # not every owner's (the 22 November decision lets a mind reach its
        # owner's other minds, not another person's).
        mine = await user_access.visible_minds(caller)
        primary = bool(caller.username) and caller.username == user_access.primary_user()
        known = await user_access.all_mind_keys()
        out = []
        for m in minds:
            keys = {str(m.get("id") or ""), user_access.normalize_username(m.get("name"))}
            if keys & mine or (primary and not (user_access.normalize_username(m.get("owner")))):
                out.append(m)
        del known
        return out
    return minds


async def _refuse_foreign_registration(caller, body) -> None:
    """A mind registers its own row, judged on both fields rather than either.

    Matching the holder against `mind_id` *or* `name` is not a check. The
    upsert keys on `mind_id` alone, so a holder keyed on its own uuid could
    post another mind's `mind_id` with its own name in the other slot, satisfy
    the check through the name, and rewrite that mind's `gateway_url` and
    `session_token`. Every dispatch for the victim then goes to a machine the
    attacker chose, carrying the composed prompt — soul and memory included.
    That was reachable from a mind whose owner is not even the victim's.

    So: whichever field is already registered decides, and both fields have to
    agree with it. A first registration, with no row to consult, has to name
    itself in both slots and may not claim a `mind_id` some other row holds —
    nor a `mind_id` that is another row's name, nor a `name` that is another
    row's `mind_id`: either would leave two rows answering one lookup, and a
    fresh key could take a victim's name as its `mind_id` and speak as it
    (review 887, C2).
    """
    asked_id = str(body.mind_id or "").strip()
    asked_name = user_access.normalize_username(body.name)
    # Every row either field names — there may be two, one per field — so
    # read the registry rather than one lookup that would stop at the first.
    # The two crosses are in the scan too, because `get_mind_by_id_or_name`
    # resolves a lookup against either field of every row: an asked `mind_id`
    # that is another row's name, or an asked `name` that is another row's
    # `mind_id`, would leave two rows answering one lookup, and which one it
    # meant would be the database's answer (review 887, C2). The last cross
    # weighs cases alike, as the lookup's name side does: a row whose
    # `mind_id` carries capitals — the registration route stores it as given
    # — would otherwise not meet a fresh key asking that id in lower case as
    # its name, and the second row would answer the mixed-case lookup the
    # victim's id makes (review 887, N8).
    existing = [
        (row["mind_id"], row["name"])
        for row in await core.list_minds()
        if str(row["mind_id"] or "").lower() == asked_id.lower()
        or (row["name"] or "").lower() == asked_name
        or (row["name"] or "").lower() == asked_id.lower()
        or str(row["mind_id"] or "").lower() == asked_name
    ]
    for mind_id, name in existing:
        if str(mind_id or "").lower() == asked_id.lower():
            # A row keyed on the identity being asked for: whose it is, and
            # whether this is a rename, is decided here.
            keys = {str(mind_id or ""), user_access.normalize_username(name)}
            if caller.holder not in keys:
                # An operator mind may re-register a mind of its own owner
                # (requirement 20); never another person's.
                if await user_access.operator_may_change(caller.holder, mind_id):
                    if user_access.normalize_username(name) != asked_name:
                        raise HTTPException(
                            403, f"{caller.holder!r} may not rename {name!r}; the admin does")
                    continue
                raise HTTPException(
                    403,
                    f"{caller.holder!r} may only register itself, not "
                    f"{name or mind_id!r}",
                )
            # Its own row, under its own name. A mind that renamed itself would
            # step out from under every credential and grant keyed on its name -
            # hive-tools knows a mind's token by it - so only the admin renames.
            if user_access.normalize_username(name) != asked_name:
                raise HTTPException(
                    403, f"{caller.holder!r} may not rename {name!r}; the admin does")
            continue
        # Another row holds what this request asks for under another identity.
        # core.minds keys its name case-sensitively and upserts on `mind_id`,
        # so a mind posting its own name (or its name in another case) with a
        # fresh `mind_id` and its own gateway_url would be given a second row
        # for the name. Whoever holds a field is the only identity that may
        # register it; the admin renames or removes.
        if str(name or "").lower() == asked_name:
            raise HTTPException(
                403,
                f"the name {name!r} is already held by another mind identity",
            )
        if asked_id and str(name or "").lower() == asked_id.lower():
            raise HTTPException(
                403,
                f"the mind id {asked_id!r} is already held as another mind's name",
            )
        raise HTTPException(
            403,
            f"the name {asked_name!r} is already held as another mind's id",
        )
    if existing:
        return
    if caller.holder not in {asked_id.lower(), asked_name}:
        raise HTTPException(
            403,
            f"{caller.holder!r} may only register itself, not "
            f"{body.name or body.mind_id!r}",
        )


def _canonical_address(url: object) -> str:
    """An address compared as the same place: scheme and host lowered, the
    scheme's default port and a trailing slash dropped."""
    from urllib.parse import urlsplit

    text = str(url or "").strip()
    try:
        parts = urlsplit(text)
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        return text.rstrip("/")
    if not parts.scheme or not host or "\\" in text:
        return text.rstrip("/")
    scheme = parts.scheme.lower()
    if ":" in host:
        host = f"[{host}]"
    if port is not None and port != {"http": 80, "https": 443}.get(scheme):
        host = f"{host}:{port}"
    # Userinfo, query and fragment are part of the address: changing any of
    # them is a move, so they stay in the compared form.
    userinfo = parts.netloc.rpartition("@")[0]
    prefix = f"{userinfo}@" if "@" in parts.netloc else ""
    query = f"?{parts.query}" if parts.query else ""
    fragment = f"#{parts.fragment}" if parts.fragment else ""
    return f"{scheme}://{prefix}{host}{parts.path.rstrip('/')}{query}{fragment}"


async def _refuse_address_change(caller, body) -> None:
    """An ordinary mind's own key may not move its own address (requirement 20).

    The gateway shows a mind a value made from the mind's key at the address
    the mind registered, and the hive site sends a person's request there, so a
    mind that could re-register a different `gateway_url` could capture what
    is sent. A first registration, a refresh of the same address and a
    credential refresh keep working. An administrator or the mind's owner
    (each with their own person key, by the route that changes a mind - this
    function is never asked about them) and an operator mind - read from the
    roles tables now - may change it.
    """
    row = await core.get_mind(str(body.mind_id or "").strip())
    if not row:
        return
    old = _canonical_address(row["gateway_url"])
    new = _canonical_address(body.gateway_url)
    if old == new or not old:
        return
    if await user_access.operator_may_change(caller.holder, row["mind_id"]):
        return
    raise HTTPException(
        403,
        f"{caller.holder!r} may not change its own address from {old!r}; "
        "an operator changes it",
    )


@app.post("/broker/minds")
async def broker_register_mind(request: Request, body: RegisterMindRequest):
    """Register (or update) a mind in the broker database.

    Admin, or a mind registering **itself**. The second case is why every
    mind on the hive had to hold the admin token: registration is the only
    channel by which the gateway learns a mind's session credential, so a
    mind that could not register was a mind nothing could reach — and the
    admin token is a skeleton key, so requiring it here meant handing one to
    every box in the house, the kids' included.

    A mind's own credential registers its own row and nothing else. The
    holder has to match the `mind_id` or the `name` being written, so a
    compromised mind can refresh its own gateway URL and session token but
    cannot repoint another mind's at a machine it controls. `owner` is not
    settable this way either — `broker.register_mind` refuses a change of
    owner, and moving a mind between people stays admin-only on its own
    route.
    """
    caller = _caller(request)
    if not caller.sees_everything():
        if caller.role != user_access.MIND:
            raise HTTPException(
                401, "Registration needs an admin or a mind's own credential"
            )
        await _refuse_foreign_registration(caller, body)
        # A mind's own credential registers a mind of its credential's
        # person and nobody else's. Without this a kid's box could register a
        # fresh row naming Daniel as owner, at a server of its own, and the
        # gateway would send that address what it sends for Daniel's mind.
        mine = user_access.normalize_username(caller.username)
        named = user_access.normalize_username(body.owner)
        if named and named != mine:
            raise HTTPException(
                403, f"{caller.holder!r} may only register a mind of {mine!r}"
            )
        body.owner = mine or None
        await _refuse_address_change(caller, body)
        # What the gateway shows this mind is made from the key it registers
        # with. A build that predates the one key still sends the value it
        # keeps in its old file, and that stays its own affair until it moves
        # (items 841 and 842); a mind on its one key sends nothing.
        # The mind itself is named by its id or its name, either of which a
        # rename changes; the registry row for the holder says which it is.
        own_keys = await user_access.holder_keys(caller) or set()
        if not (caller.holder in {str(body.mind_id or "").strip().lower(),
                                  user_access.normalize_username(body.name)}
                or user_access.mind_is_named_in(own_keys, body.mind_id)):
            # An operator moving a sibling's address. What the gateway shows
            # that mind is made from the mind's own key, so a value chosen by
            # the operator is ignored: the stored one stays.
            body.session_token = None
        elif not body.session_token:
            body.session_token = user_access.gateway_credential(
                user_access.bearer_of(request.scope))
    try:
        await broker.register_mind(
            mind_id=body.mind_id,
            name=body.name,
            gateway_url=body.gateway_url,
            model=body.model,
            harness=body.harness,
            session_token=body.session_token,
            voice=body.voice,
            voice_engine=body.voice_engine,
            owner=body.owner,
        )
    except broker.OwnerRequired as exc:
        return JSONResponse({"error": str(exc)}, status_code=422)
    except hive_data.Conflict:
        # The name is the registry's primary key, and another mind holds it.
        return JSONResponse(
            {"error": f"another mind is already registered as {body.name!r}"},
            status_code=409,
        )
    return await broker.get_mind_by_id(body.mind_id)


#: What a person or a mind may ask of another mind through the gateway: the
#: console's reads and changes of a mind's settings, files, skills, symbols,
#: chat and GitHub tokens, model list and errors. A fixed list of method and
#: path shapes. Never a conversation, a session or a terminal route: the
#: credential forwarded with also opens those (requirement 24).
_FORWARDED = (
    ("GET", r"runtime"), ("PATCH", r"runtime"),
    ("GET", r"runtime/settings"), ("PATCH", r"runtime/settings"),
    ("GET", r"models"),
    ("GET", r"health"), ("GET", r"host"), ("GET", r"diagnostics/errors"),
    ("GET", r"surface-token"), ("PUT", r"surface-token"),
    ("GET", r"github-token"), ("PUT", r"github-token"),
    ("GET", r"files/[A-Za-z0-9_.-]+"),
    ("GET", r"files/[A-Za-z0-9_.-]+/content"), ("PUT", r"files/[A-Za-z0-9_.-]+/content"),
    ("GET", r"skills"),
    ("GET", r"skills/[A-Za-z0-9_.-]+/diff"),
    ("POST", r"skills/[A-Za-z0-9_.-]+/install"),
    ("POST", r"skills/[A-Za-z0-9_.-]+/write-back"),
    ("POST", r"skills/[A-Za-z0-9_.-]+/resolve"),
    ("DELETE", r"skills/[A-Za-z0-9_.-]+"),
    ("GET", r"symbols"), ("GET", r"symbols/roots"),
)
_FORWARD_METHODS = ("GET", "PUT", "PATCH", "POST", "DELETE")
#: The longest a mind is waited for: its own slowest save (a token save checks
#: Telegram or GitHub first, the console waits its base timeout plus twelve
#: seconds) with room to spare.
_FORWARD_TIMEOUT_SECONDS = 45


def _forwardable(method: str, tail: str) -> str | None:
    """The normalised path for a forwardable route, or None. No dot segment,
    no empty segment, no escape character survives: what is matched is what is
    sent."""
    parts = tail.split("/")
    if any(p in ("", ".", "..") or "\\" in p or "%" in p or "\x00" in p for p in parts):
        return None
    clean = "/".join(parts)
    for allowed_method, shape in _FORWARDED:
        if allowed_method == method and re.fullmatch(shape, clean):
            return clean
    return None


def _forward_base(registered: object) -> str | None:
    """The scheme, host and port of a mind's registered address, rebuilt from
    its parts. A registered address carrying a path, query, fragment or
    credentials is refused, so the fixed list of routes is the only thing that
    decides the path (nothing in the address can swallow it)."""
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(str(registered or "").strip())
        host = parts.hostname
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not host:
        return None
    if parts.path not in ("", "/") or parts.query or parts.fragment or parts.username or parts.password:
        return None
    shown = f"[{host}]" if ":" in host else host
    return f"{parts.scheme}://{shown}" + (f":{port}" if port is not None else "")


@app.api_route("/broker/minds/{mind_id}/forward/{tail:path}", methods=list(_FORWARD_METHODS))
async def broker_forward_to_mind(request: Request, mind_id: str, tail: str):
    """A change to one mind, or a reading of it, made through the gateway.

    Asked with a person's key or a mind's key and nothing else (the gate
    refuses every other value). The gateway works out whose key it is and
    whether they may change this mind: a person who is an administrator any
    mind (read from the hive database on this request), any other person the
    mind they own, an operator mind a mind of its own owner, an ordinary mind
    itself. Only then is the request delivered to the mind's registered
    address with the mind's own gateway credential; the asker's key is never
    forwarded. Nothing of the request or the answer is logged or kept.
    """
    caller = _caller(request)
    try:
        row = await core.get_mind_by_id_or_name(mind_id)
        allowed = row is not None and await user_access.caller_may_change(caller, dict(row))
        unknown_to_admin = (
            row is None and caller.role == user_access.USER_KEY
            and await user_access.person_is_administrator(caller.username))
    except user_access._STORE_DOWN:
        return JSONResponse({"detail": "the hive database is not answering"}, status_code=503)
    if not allowed:
        if unknown_to_admin:
            raise HTTPException(404, "No such mind")
        raise HTTPException(403, "this key may not change that mind")
    path = _forwardable(request.method, tail)
    if path is None:
        raise HTTPException(404, "that is not something a mind can be asked through the gateway")
    base = _forward_base(row["gateway_url"])
    if base is None:
        raise HTTPException(502, "that mind has no usable registered address, it could not be reached")
    try:
        auth = await session_mgr.mind_auth_headers(row["mind_id"])
    except sessions.MindCallFailed as exc:
        raise HTTPException(502, str(exc)) from exc
    if not auth:
        raise HTTPException(
            409, "this gateway holds no credential for that mind; it has to register again")
    from urllib.parse import quote
    url = base + "/" + "/".join(quote(p, safe="") for p in path.split("/"))
    headers = dict(auth)
    content_type = request.headers.get("content-type")
    if content_type:
        headers["Content-Type"] = content_type
    body = await request.body()
    try:
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=_FORWARD_TIMEOUT_SECONDS)
        ) as http:
            async with http.request(
                request.method, url, params=list(request.query_params.multi_items()),
                data=body or None, headers=headers, allow_redirects=False,
            ) as answer:
                payload = await answer.read()
                status = answer.status
                answer_type = answer.headers.get("Content-Type", "application/json")
    except asyncio.TimeoutError:
        raise HTTPException(
            504, "the mind did not answer in time; it is not known whether the change was applied, reload to see",
        ) from None
    except aiohttp.ClientError:
        raise HTTPException(502, "that mind could not be reached") from None
    if status == 401:
        raise HTTPException(
            502, "the credential this gateway holds for that mind is out of date; it refreshes when the mind next registers")
    if 300 <= status < 400:
        raise HTTPException(502, "that mind answered with a redirect, which is not followed")
    from fastapi import Response
    # Marked as the mind's own answer, so a caller can tell it from the
    # gateway's own refusals (a mind's 404 and the gateway's 404 mean different
    # things to a person reading the page).
    return Response(content=payload, status_code=status, media_type=answer_type.split(";")[0],
                    headers={"X-Hive-Forwarded": "1"})


async def _refuse_foreign_claim(request: Request, mind_id: str) -> None:
    """Refuse a mind asking about another mind's bot.

    The phrase is never readable, which holds — but the id of the person who
    claimed a bot was. `MACHINE` admits every mind on the hive, so a kid's
    box could read whose Telegram account answers any other mind here. A
    service holder and the admin credential pass, as everywhere else: comms
    acts for every mind, and the console is how a wedged claim gets fixed.
    """
    caller = _caller(request)
    if caller.role == user_access.USER_KEY and not caller.sees_everything():
        # A person who is not an administrator reads the claim of a mind they own.
        row = await core.get_mind_by_id_or_name(mind_id)
        if row is None or not await user_access.caller_may_change(caller, dict(row)):
            raise HTTPException(404, "No such claim")
        return
    if not await _names_own_mind(caller, mind_id):
        raise HTTPException(404, "No such claim")


@app.get("/broker/minds/{mind_id}/surface-claim")
async def broker_get_surface_claim(
    request: Request, mind_id: str, surface: str = "telegram"
):
    """Who this bot answers, and whether a claim is on offer.

    Never the phrase, nor its digest. A phrase that could be read back is one
    a listing route hands to anybody who can reach this gateway, and the
    claim that follows is indistinguishable from the real person's.
    """
    await _refuse_foreign_claim(request, mind_id)
    try:
        state = await surface_claims.claim_state(mind_id, surface)
    except surface_claims.UnknownSurface as exc:
        return JSONResponse({"error": str(exc)}, status_code=422)
    return {
        "mind_id": state.mind_id,
        "surface": state.surface,
        "claimed": state.claimed,
        "claimed_ref": state.claimed_ref,
        "claimed_at": state.claimed_at,
        "phrase_pending": state.phrase_pending,
        "phrase_expires_at": state.phrase_expires_at,
    }


@app.post(
    "/broker/minds/{mind_id}/surface-claim/phrase",
    dependencies=[Depends(require_admin_or_person)],
)
async def broker_mint_surface_claim_phrase(mind_id: str, surface: str = "telegram"):
    """Put a fresh pass phrase on offer and hand it back exactly once.

    The only call that ever sees the phrase in the clear. Minting again
    retires the previous one, so an operator who mints twice has not left two
    live doors open.
    """
    try:
        phrase = await surface_claims.mint_phrase(mind_id, surface)
    except surface_claims.UnknownSurface as exc:
        return JSONResponse({"error": str(exc)}, status_code=422)
    except hive_data.MissingReference:
        # A claim row names a registered mind; the key is real now.
        return JSONResponse({"error": f"Mind '{mind_id}' not registered"}, status_code=404)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=409)
    state = await surface_claims.claim_state(mind_id, surface)
    return {
        "phrase": phrase,
        "surface": state.surface,
        "expires_at": state.phrase_expires_at,
    }


@app.post(
    "/broker/minds/{mind_id}/surface-claim/bot",
    dependencies=[Depends(require_admin_or_person)],
)
async def broker_record_surface_claim_bot(
    mind_id: str, body: SurfaceClaimBot, surface: str = "telegram"
):
    """Note which bot account this mind's token belongs to.

    A claim is a claim on a bot. Replacing the token with a different bot's
    releases it, so a brand-new bot does not answer whoever claimed the old
    one having never been claimed itself. The same token pasted again changes
    nothing — that is how a typo gets fixed, not how a bot is handed on.
    """
    try:
        state = await surface_claims.record_bot(
            mind_id, surface, body.bot_ref
        )
    except surface_claims.UnknownSurface as exc:
        return JSONResponse({"error": str(exc)}, status_code=422)
    except hive_data.MissingReference:
        # A claim row names a registered mind; the key is real now.
        return JSONResponse({"error": f"Mind '{mind_id}' not registered"}, status_code=404)
    return {
        "ok": True, "surface": state.surface,
        "claimed": state.claimed, "claimed_ref": state.claimed_ref,
    }


@app.delete(
    "/broker/minds/{mind_id}/surface-claim",
    dependencies=[Depends(require_admin_or_person)],
)
async def broker_clear_surface_claim(mind_id: str, surface: str = "telegram"):
    """Release a bot so somebody else can claim it.

    The pending phrase goes with the claim: a bot handed on must not be
    claimable with a phrase its previous person was shown.
    """
    try:
        state = await surface_claims.clear_claim(mind_id, surface)
    except surface_claims.UnknownSurface as exc:
        return JSONResponse({"error": str(exc)}, status_code=422)
    return {"ok": True, "mind_id": state.mind_id, "surface": state.surface,
            "claimed": state.claimed}


@app.post("/broker/minds/{mind_id}/surface-claim/attempt")
async def broker_attempt_surface_claim(
    request: Request, mind_id: str, body: SurfaceClaimAttempt
):
    """One inbound message on an unclaimed bot, judged here.

    The comparison happens on this gateway rather than in the bot because the
    deadline is this clock's: a Windows box that has been powered off for a
    fortnight must not be able to void a live phrase, nor honour a dead one.
    """
    await _refuse_foreign_claim(request, mind_id)
    try:
        outcome = await surface_claims.attempt_claim(
            mind_id, body.surface, body.sender_ref, body.text
        )
    except surface_claims.UnknownSurface as exc:
        return JSONResponse({"error": str(exc)}, status_code=422)
    return {"claimed": outcome.claimed, "reason": outcome.reason,
            "claimed_ref": outcome.claimed_ref}


@app.post("/broker/minds/{mind_id}/surface-claim/adopt")
async def broker_adopt_surface_claim(
    request: Request, mind_id: str, body: SurfaceClaimAdopt
):
    """Carry an install's existing single allow-list entry across as its claim.

    Every bot in the hive already answers somebody, recorded in that
    install's own `config.yaml`. Without this the deploy that stops reading
    that file leaves every bot refusing its own owner — including the one the
    operator fixes things through — and re-claiming needs a console phrase
    typed into a surface that is down.

    Only an unclaimed bot adopts, and only a list naming exactly one person:
    guessing which of several owns the bot is how somebody else's bot changes
    hands in silence.
    """
    await _refuse_foreign_claim(request, mind_id)
    try:
        outcome = await surface_claims.adopt_claim(
            mind_id, body.surface, body.sender_ref
        )
    except surface_claims.UnknownSurface as exc:
        return JSONResponse({"error": str(exc)}, status_code=422)
    except hive_data.MissingReference:
        # A claim row names a registered mind; the key is real now.
        return JSONResponse({"error": f"Mind '{mind_id}' not registered"}, status_code=404)
    return {"claimed": outcome.claimed, "reason": outcome.reason,
            "claimed_ref": outcome.claimed_ref}


@app.put("/broker/minds/{mind_id}/owner", dependencies=[Depends(require_admin_or_person)])
async def broker_set_mind_owner(mind_id: str, body: SetMindOwnerRequest):
    """Move a mind to another user. Admin-only; the only way an owner changes."""
    try:
        result = await broker.set_mind_owner(mind_id, body.owner)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=422)
    if result is None:
        return JSONResponse({"error": f"Mind '{mind_id}' not found"}, status_code=404)
    # A bot claimed by the old owner's account would go on answering them
    # while every conversation it opened was refused, and the scheduler and
    # the broker would keep delivering the mind's messages to them. So the
    # claims whose account is not the new owner's are released with the move
    # (story 2.1.15); the new owner claims the bot with a fresh phrase.
    await surface_claims.release_claims_not_owned(str(result.get("mind_id") or mind_id))
    return result


@app.put("/broker/minds/{name}", dependencies=[Depends(require_admin_or_person)])
async def broker_update_mind(name: str, body: UpdateMindRequest):
    """Partially update a mind's fields. Admin-only."""
    fields = {k: v for k, v in body.model_dump().items() if v is not None}
    result = await broker.update_mind(name, **fields)
    if result is None:
        return JSONResponse({"error": f"Mind '{name}' not found"}, status_code=404)
    return result


@app.delete("/broker/minds/{name}", dependencies=[Depends(require_admin_or_person)])
async def broker_delete_mind(name: str):
    """Deregister a mind from the broker database. Admin-only.

    A mind that still has conversations is refused with 409 and a sentence
    saying so: every conversation names the mind it ran on, and the database
    keeps them from being orphaned.
    """
    try:
        deleted = await broker.delete_mind(name)
    except (broker.MindHasConversations, broker.MindStillReferenced,
            hive_data.errors.Conflict) as exc:
        # The last: the name moved to another mind while this ran.
        return JSONResponse({"error": str(exc)}, status_code=409)
    if not deleted:
        return JSONResponse({"error": f"Mind '{name}' not found"}, status_code=404)
    return {"ok": True, "name": name}


@app.post("/broker/messages", response_model=BrokerMessageResponse)
async def broker_post_message(body: BrokerMessageRequest, request: Request):
    """Receive an inter-mind message, write to DB, kick off background wakeup."""
    # Who it is *to* is open by design — that is what inter-mind messaging is.
    # Who it is *from* is not: the broker wakes the recipient with this name,
    # and a mind holder may only name itself.
    if not await _names_own_mind(_caller(request), body.from_mind):
        return JSONResponse({"error": "Mind not found"}, status_code=404)
    person = _caller(request)
    if person.role == user_access.USER_KEY and not person.sees_everything():
        # A person who is not an administrator writes only to a mind they own.
        target = await core.get_mind_by_id_or_name(str(body.to_mind or ""))
        if target is None or not await user_access.caller_may_change(person, dict(target)):
            return JSONResponse({"error": "Mind not found"}, status_code=404)
    if not await _mind_exists(body.to_mind):
        return JSONResponse(
            {"error": f"Mind '{body.to_mind}' not found in broker.minds. Register via POST /broker/minds."},
            status_code=404,
        )

    # A mind's key appends to a conversation only when it is already a party
    # to one. Without this any mind could post itself into a guessed
    # conversation_id — an inbound text thread is its sender's phone number —
    # and every message already in it became readable to it, because one
    # message now names the caller (review 887, C1). A conversation with no
    # message yet is how every inter-mind thread starts, so an absent one is
    # not a refusal; an existing one the caller is not in is, in the words
    # the reading routes give, so the id cannot be probed either way.
    #
    # An absent conversation is, however, how an inbound text thread would be
    # claimed before the first text ever arrives: the thread's id is the
    # sender's phone number, predictable, and the gateway's own inbound
    # insertion appends the text to `sms-<sender>` whatever is already
    # there, so the claimer reads every message the thread goes on to hold
    # (review 887, C1, reproduced on a scratch database). A mind's key is
    # therefore refused an `sms-` id the thread has never held a message
    # for — the same answer an id that exists and names none of the caller
    # already gives, so whether a number has ever texted cannot be probed
    # either. A reply into a thread the caller is in is a post into an
    # existing one and is not touched.
    if person.role == user_access.MIND:
        keys = await user_access.holder_keys(person)
        parties = await broker.conversation_parties(body.conversation_id)
        if not any(user_access.mind_is_named_in(keys, party)
                   for party in parties):
            if parties or body.conversation_id.startswith("sms-"):
                return JSONResponse(
                    {"error": "Conversation not found"}, status_code=404)

    # A dispatch naming a Discord channel lands its answer in that channel,
    # in the receiving mind's own conversation with its owner. Only that
    # owner may send one: a channel picked by anyone else is another person's
    # live conversation, and the answer posted into it is a mind of this hive
    # speaking in someone else's home (review 887, J2).
    channel = broker.channel_destination(body.metadata)
    if channel is not None:
        target_row = await core.get_mind_by_id_or_name(str(body.to_mind or ""))
        target_owner = user_access.normalize_username(
            (target_row or {}).get("owner"))
        sender_owner = await _sender_owner(_caller(request), body.from_mind)
        if not target_owner or not sender_owner or target_owner != sender_owner:
            return JSONResponse(
                {"error": "a Discord channel destination may be named only by "
                          "the receiving mind's own owner"},
                status_code=403,
            )

    message_id = body.message_id or str(uuid.uuid4())
    # Whose request this is: the person the posting credential belongs to, not
    # whatever `from_mind` the body names - a service credential may name any
    # mind. The admin credential is every holder at once, so it is the named
    # mind's owner, or the person the admin credential belongs to.
    metadata = dict(body.metadata or {})
    metadata[broker.SENDER_OWNER_KEY] = await _sender_owner(
        _caller(request), body.from_mind)

    result = await broker.insert_message(
        message_id=message_id,
        conversation_id=body.conversation_id,
        from_mind=body.from_mind,
        to_mind=body.to_mind,
        content=body.content,
        rolling_summary=body.rolling_summary,
        metadata=metadata,
        status="pending",
    )

    if result.get("existing"):
        return BrokerMessageResponse(
            status="exists",
            conversation_id=body.conversation_id,
            message_id=message_id,
        )

    asyncio.create_task(broker.wakeup_and_collect(
        session_mgr,
        message_id=message_id,
        conversation_id=body.conversation_id,
        from_mind=body.from_mind,
        to_mind=body.to_mind,
        content=body.content,
        rolling_summary=body.rolling_summary,
        message_number=result["message_number"],
        metadata=metadata,
    ))

    return BrokerMessageResponse(
        status="dispatched",
        conversation_id=body.conversation_id,
        message_id=message_id,
    )


async def _sender_owner(caller, from_mind: str) -> str:
    """The person a posted message's request belongs to, or "" for nobody."""
    if caller.role == user_access.USER_KEY:
        return user_access.normalize_username(caller.username)
    if caller.sees_everything():
        row = await core.get_mind_by_id_or_name(from_mind)
        owner = str((row or {}).get("owner") or "").strip().lower()
        if owner:
            return owner
        from comms.config import admin_credential_owner

        return admin_credential_owner()
    return user_access.normalize_username(caller.username)


async def _readable_conversation(request: Request, conversation_id: str) -> list[dict] | None:
    """A conversation's messages, if the caller may read them.

    A mind's own credential reads only conversations it is a party to; one
    mind could otherwise read any other's by id, and an inbound text's id is
    its sender's phone number. Admin and service holders are the machinery
    and read every one, as before.
    """
    messages = await broker.get_messages(conversation_id)
    caller = _caller(request)
    if caller.sees_everything() or caller.role != user_access.MIND:
        return messages
    for message in messages:
        for party in (message.get("from_mind"), message.get("to_mind")):
            if party and await _names_own_mind(caller, str(party)):
                return messages
    return None


@app.get("/broker/messages")
async def broker_get_messages(conversation_id: str, request: Request):
    """Get all messages for a conversation."""
    messages = await _readable_conversation(request, conversation_id)
    return messages if messages is not None else []


@app.get("/broker/conversations/{conversation_id}")
async def broker_get_conversation(conversation_id: str, request: Request):
    """Get conversation detail with all messages."""
    messages = await _readable_conversation(request, conversation_id)
    if not messages:
        return JSONResponse({"error": "Conversation not found"}, status_code=404)
    return {"conversation_id": conversation_id, "messages": messages}


# ---------------------------------------------------------------------------
# Secrets API — network-identity-based secret access for mind containers
# ---------------------------------------------------------------------------
class SecretScopeRequest(BaseModel):
    mind_name: str
    secret_keys: list[str]  # keys this mind is allowed to access


@app.get("/secrets/{key}")
async def secrets_get(key: str, request: Request):
    """Return a secret value to an identified and scoped mind container.

    Identifies the caller by Docker network reverse DNS (source IP).
    Checks the secret_scopes table for authorization.
    """
    # 1. Identify caller by source IP
    caller_ip = request.client.host if request.client else None
    if not caller_ip:
        return JSONResponse({"error": "forbidden"}, status_code=403)

    mind_name = await resolve_container_name(caller_ip)
    if mind_name is None:
        return JSONResponse({"error": "forbidden"}, status_code=403)

    # 2. Check scope
    allowed = await check_secret_scope(mind_name, key)
    if not allowed:
        return JSONResponse({"error": "forbidden"}, status_code=403)

    # 3. Retrieve secret
    value = get_credential(key)
    if value is None:
        return JSONResponse({"error": "secret not found"}, status_code=404)

    return {"key": key, "value": value}


async def _person_may_scope(request: Request, mind_name: str):
    """None when the caller is an administrator, else the refusal.

    The keyring is the hive's, not one person's: a secret named here can be
    every mind's and every service's, and `GET /secrets/{key}` serves the
    value to whichever container reverse DNS names as the scoped mind. A
    person who is not an administrator therefore grants nothing — not even to
    a mind they own (review 887, J4) — and a mind's key, a service and an
    unknown mind are refused in the same words as everyone else."""
    caller = _caller(request)
    if caller.role != user_access.USER_KEY or not caller.person_admin:
        return JSONResponse({"error": "Mind not found"}, status_code=404)
    target = await core.get_mind_by_id_or_name(str(mind_name or "").strip())
    if target is None:
        return JSONResponse({"error": "Mind not found"}, status_code=404)
    return None


@app.post("/secrets/scopes")
async def secrets_grant_scopes(body: SecretScopeRequest, request: Request):
    """Grant a mind access to one or more secret keys, with an administrator's
    own key. The scope decides which secrets a mind may read, and the keyring
    holds the hive's secrets, so the grant is an administrator's move."""
    refused = await _person_may_scope(request, body.mind_name)
    if refused is not None:
        return refused
    for key in body.secret_keys:
        await grant_secret_scope(body.mind_name, key)
    return {"ok": True, "mind_name": body.mind_name, "granted": body.secret_keys}


@app.delete("/secrets/scopes")
async def secrets_revoke_scopes(body: SecretScopeRequest, request: Request):
    """Revoke a mind's access to one or more secret keys, with an
    administrator's own key, as the grant is."""
    refused = await _person_may_scope(request, body.mind_name)
    if refused is not None:
        return refused
    for key in body.secret_keys:
        await revoke_secret_scope(body.mind_name, key)
    return {"ok": True, "mind_name": body.mind_name, "revoked": body.secret_keys}


@app.get("/secrets/scopes/{mind_name}")
async def secrets_list_scopes(mind_name: str, request: Request):
    """List all secret keys a mind is allowed to access.

    Auth paths:
    - Network identity (a mind listing its own scopes — caller IP resolves to mind_name)

    The gate in front of every route is already satisfied at this point;
    here we just decide whether the caller can read THIS specific mind's scopes.
    """
    caller_ip = request.client.host if request.client else None
    if not caller_ip:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    caller_name = await resolve_container_name(caller_ip)
    if caller_name != mind_name:
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    keys = await get_secret_scopes(mind_name)
    return {"mind_name": mind_name, "secret_keys": keys}


# ---------------------------------------------------------------------------
# SMS inbound webhook (sms-gate.app local-server mode)
# ---------------------------------------------------------------------------
from comms.sms_inbound import (
    build_broker_message_id,
    extract_message_fields,
    format_dispatch_content,
    verify_signature,
)


SMS_INBOUND_ENABLED_KEY = "sms_inbound_enabled"


async def _sms_inbound_enabled() -> bool:
    """Read the toggle flag. Default False — opt-in, off by default."""
    value = await broker.get_setting(
        SMS_INBOUND_ENABLED_KEY, default="false"
    )
    return value == "true"


def _refuse_mind_key(request: Request) -> None:
    """The inbound-text switch is the hive's, not a mind's: no mind's key, of
    any owner, reads or turns it. People, the console and the machinery keep it."""
    if _caller(request).role == user_access.MIND:
        raise HTTPException(404, "Not found")


@app.get("/sms/inbound/enabled")
async def get_sms_inbound_enabled(request: Request):
    """Report whether inbound SMS processing is active."""
    _refuse_mind_key(request)
    return {"enabled": await _sms_inbound_enabled()}


@app.put("/sms/inbound/enabled")
async def set_sms_inbound_enabled(body: dict, request: Request):
    """Toggle inbound SMS processing on or off."""
    _refuse_mind_key(request)
    if "enabled" not in body or not isinstance(body["enabled"], bool):
        raise HTTPException(400, "body must be {\"enabled\": bool}")
    await broker.set_setting(
        SMS_INBOUND_ENABLED_KEY,
        "true" if body["enabled"] else "false",
    )
    return {"enabled": body["enabled"]}


@app.post("/sms/inbound")
async def sms_inbound(request: Request):
    """Receive an SMS/MMS webhook from the sms-gate.app Android client.

    Verifies HMAC-SHA256 against `SMS_INBOUND_HMAC_SECRET`, extracts the
    message fields permissively (the public docs are stale on
    `mms:downloaded`), and dispatches a broker message to Ada keyed on the
    sender phone number so back-and-forth threads to one conversation.

    Honors the `sms_inbound_enabled` setting — when off, returns 200 with
    `{"status": "disabled"}` so sms-gate.app doesn't retry, but skips
    HMAC verification, broker insertion, and dispatch entirely.
    """
    if not await _sms_inbound_enabled():
        return {"status": "disabled"}

    secret = os.environ.get("SMS_INBOUND_HMAC_SECRET", "").strip()
    if not secret:
        log.error("sms/inbound: SMS_INBOUND_HMAC_SECRET not configured")
        return JSONResponse({"error": "server misconfigured"}, status_code=500)

    body = await request.body()
    signature = request.headers.get("x-signature", "")
    timestamp = request.headers.get("x-timestamp", "")

    if not verify_signature(body, timestamp, signature, secret):
        log.warning(
            "sms/inbound: HMAC verification failed sig_present=%s ts_present=%s body_bytes=%d",
            bool(signature), bool(timestamp), len(body),
        )
        return JSONResponse({"error": "invalid signature"}, status_code=401)

    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        log.warning("sms/inbound: invalid JSON body: %s", e)
        return JSONResponse({"error": "invalid json"}, status_code=400)

    fields = extract_message_fields(payload)
    log.info(
        "sms/inbound: event=%s sender=%s text_chars=%d message_id=%s",
        fields.get("event"), fields.get("sender"), len(fields.get("text") or ""), fields.get("message_id"),
    )

    # The mind an inbound text reaches is configuration, not a name compiled
    # into the gateway. `ada` was hardcoded here, so on a hive with several
    # users every text went to one person's mind whoever sent it, and a hive
    # with no mind by that name dropped them with a log line naming a mind its
    # operator may never have heard of.
    #
    # Routing on *who sent it* is not possible here and is not attempted: the
    # webhook payload carries `phoneNumber`, `message`, `messageId`,
    # `receivedAt`, `event` and `deviceId`, and no recipient number at all, so
    # there is nothing to resolve a person from. That needs the
    # surface-identity linking a separate story owns. Until then one mind is
    # named explicitly.
    recipient_name = os.environ.get("SMS_INBOUND_MIND", "").strip()
    if not recipient_name:
        log.error(
            "sms/inbound: SMS_INBOUND_MIND is unset — no mind to deliver to, "
            "dropping"
        )
        return JSONResponse({"status": "ack-no-recipient"}, status_code=200)
    recipient = await broker.get_mind(recipient_name)
    if not recipient:
        log.error(
            "sms/inbound: SMS_INBOUND_MIND=%s is not registered in "
            "broker.minds — dropping",
            recipient_name,
        )
        return JSONResponse({"status": "ack-no-recipient"}, status_code=200)

    sender = fields.get("sender") or "unknown"
    conversation_id = f"sms-{sender}"
    message_id = build_broker_message_id(sender, fields.get("message_id"))
    content = format_dispatch_content(sender, fields.get("text"))

    insert_result = await broker.insert_message(
        message_id=message_id,
        conversation_id=conversation_id,
        from_mind="sms-gateway",
        to_mind=recipient["id"],
        content=content,
        rolling_summary="",
        metadata={
            "source": "sms-inbound",
            "sender": sender,
            "gateway_message_id": fields.get("message_id"),
            "event": fields.get("event"),
            "received_at": fields.get("received_at"),
        },
        status="pending",
    )
    if insert_result.get("existing"):
        return {"status": "duplicate", "message_id": message_id}

    asyncio.create_task(broker.wakeup_and_collect(
        session_mgr,
        message_id=message_id,
        conversation_id=conversation_id,
        from_mind="sms-gateway",
        to_mind=recipient["id"],
        content=content,
        rolling_summary="",
        message_number=insert_result["message_number"],
        metadata={"source": "sms-inbound", "sender": sender},
    ))

    return {"status": "dispatched", "message_id": message_id}


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=config.server_port, log_config=None, access_log=False)
