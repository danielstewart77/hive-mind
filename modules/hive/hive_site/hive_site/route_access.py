"""Who may reach which route: one table, enforced in front of every route.

Every route is classified in a single table. The classes are:

- `public` — no sign-in (the sign-in page itself, health, static files, and
  routes that check a bearer of their own).
- `self` — any signed-in user, including one who must still change their
  password (the change-password page).
- `user` — any signed-in user; the handler filters what it lists to what
  the user owns (`visible_minds`, `visible_sessions`).
- `owner` — a route about one mind, named by a path parameter. The table
  declares which parameter and how it resolves (a mind's name or id, a
  session id, an operation's request id) to the owning user. An admin
  passes; anyone else passes only as that owner. An owner that cannot be
  resolved — comms down, an unknown mind, a mind with no owner — refuses.
- `admin` — admins only.
- `bearer` — reached only with the bearer the rule names (a mind
  publishing); no session admits it.

Any rule may also name a bearer (`Rule(..., bearer="design")`), or several
(`Rule(..., bearer=("cutover", "board"))` — one route two callers reach with
two unrelated credentials): a request presenting one is admitted by that
bearer and nothing else. The middleware verifies it against the table's
token before the route runs — scheme compared without regard to case, value
in constant time — and a wrong one is refused, never answered from the
cookie beside it. A route reads *which* bearer was verified with
`bearer_of(request)`; it never reads the header itself, and with two named
it must not assume it was the one it cares about. A
request carrying more than one Authorization header is refused outright,
since two readers of one request could otherwise each believe a different
one.

A long-lived connection — a websocket, a streamed response — is decided
again every `RECHECK_SECONDS` for as long as it stays open, so a disable, a
reset or an owner moved ends it rather than waiting for its next request.
A refused websocket is accepted and then closed with its reason's code
(4401, 4403, 4428), because a browser never sees the code of a socket closed
before it was accepted.

A route missing from the table is `admin`. That default is what makes a
page added later safe without its author doing anything; websocket routes
are classified the same way.

The middleware is pure ASGI so websockets pass through it too, and it
decides before the route runs, so a handler with no authorization code of
its own is still covered. This module knows nothing of the app around it:
the console and the terminal each hand it their own table and resolvers.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import hmac
import logging
import os
import urllib.parse
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field

import httpx
from starlette.requests import HTTPConnection
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import BaseRoute, Match, Mount
from starlette.websockets import WebSocket

from . import auth

_log = logging.getLogger(__name__)

PUBLIC = "public"
SELF = "self"
USER = "user"
OWNER = "owner"
ADMIN = "admin"
BEARER = "bearer"
_KINDS = {PUBLIC, SELF, USER, OWNER, ADMIN, BEARER}

# Set on every refusal this module makes, naming why ("admin" or "owner"),
# so a refusal here can never be mistaken for one a route made itself.
REFUSAL_HEADER = "x-hive-refused"
# How a refused websocket is closed, by reason: no session, a password that
# must be changed first, or a route this user may not reach.
CLOSE_UNAUTHENTICATED = 4401
CLOSE_MUST_CHANGE_PASSWORD = 4428
CLOSE_REFUSED = 4403
PASSWORD_PATH = "/password"
LOGIN_PATH = "/login"
# How often a connection that stays open is decided again.
RECHECK_SECONDS = 30.0
# Where the middleware records the bearer it verified for a request.
_BEARER_STATE_KEY = "hive_verified_bearer"
# ...and whom a recognised key turned out to belong to, when the bearer says.
_IDENTITY_STATE_KEY = "hive_verified_bearer_identity"


@dataclass(frozen=True)
class Rule:
    kind: str
    # For `owner`: the path parameter naming the mind, operation or session.
    param: str | None = None
    # The bearer, or bearers, (names in the table's `bearers`) that also
    # admit this route; the middleware verifies one before the route runs.
    # A tuple is for a route two different callers reach with two different
    # credentials — not a way to widen one caller's reach, since each name
    # still has to be attached to this route deliberately.
    bearer: str | tuple[str, ...] | None = None
    # A `user` rule only for these parameter values; any other is `admin`.
    only_when: tuple[tuple[str, frozenset[str]], ...] = ()
    # For a form a person posts: the page (a path, with the route's own path
    # parameters) to land on after signing in. A signed-out post is then sent
    # to sign-in as a page would be, and comes back to this page by GET, never
    # to the posted path, which answers a GET with 405.
    lands_on: str | None = None

    @property
    def bearers(self) -> tuple[str, ...]:
        """Every bearer this rule admits, however it was written."""
        if self.bearer is None:
            return ()
        if isinstance(self.bearer, str):
            return (self.bearer,)
        return tuple(self.bearer)

    def __post_init__(self):
        if self.kind not in _KINDS:
            raise ValueError(f"unknown route class {self.kind!r}")
        if self.kind == OWNER and not self.param:
            raise ValueError("an owner rule names the parameter it resolves")
        if self.kind == BEARER and not self.bearers:
            raise ValueError("a bearer rule names the bearer it takes")
        if len(set(self.bearers)) != len(self.bearers):
            raise ValueError("a rule names a bearer twice")


DEFAULT_RULE = Rule(ADMIN)
MOUNT = "MOUNT"
WEBSOCKET = "WS"

# A resolver turns a parameter's value into the owning username, or None.
Resolver = Callable[[str], Awaitable[str | None]]


@dataclass(frozen=True)
class BearerToken:
    """A credential a mind presents in place of a session.

    `token` reads the expected value at request time; empty means none is
    configured, answered with `unset_status` (503 where the route cannot
    work without one, 401 where it simply admits no bearer)."""

    token: Callable[[], str]
    unset_status: int = 401
    unset_message: str = "Authentication required"
    # Where the credential is a mind's own key, recognised from the one record
    # of keys rather than compared with a value set in the environment: given
    # the presented value, the name of whoever it belongs to when it is
    # recognised for this bearer, otherwise None. When set, `token` is unused.
    # A recogniser may raise `BearerRefused` to refuse with a reason of its
    # own instead of the table's one fixed answer.
    recognise: Callable[[str], Awaitable[str | None]] | None = None


class BearerRefused(Exception):
    """A bearer's recogniser refusing the presented value, with a reason.

    A recogniser that answers None is refused the table's one fixed answer,
    401 "Authentication required", which every surface gives word for word
    and a caller cannot tell a wrong key from a missing reach. A recogniser
    that raises this says why: the answer names what the caller lacks or
    what failed, so the caller is told and can act on it — a mind told it
    lacks the access, told its access was taken away, or told the lookup
    failed. Only the table whose recognisers raise gets the words; one whose
    recognisers answer None keeps the fixed answer unchanged.
    """

    def __init__(self, message: str, *, status: int = 403) -> None:
        self.message = str(message)
        self.status = int(status)
        super().__init__(self.message)


@dataclass
class RouteTable:
    rules: dict[tuple[str, str], Rule] = field(default_factory=dict)
    resolvers: dict[str, Resolver] = field(default_factory=dict)
    bearers: dict[str, BearerToken] = field(default_factory=dict)

    def add(self, rule: Rule, *routes: str) -> None:
        """Classify routes written as "METHOD /path/{param}" ("WS" for a
        websocket, "MOUNT" for a mounted app)."""
        for spec in routes:
            method, _, path = spec.partition(" ")
            key = (method.upper(), path)
            if key in self.rules:
                raise ValueError(f"{spec} is classified twice")
            if rule.kind == OWNER and rule.param not in self.resolvers:
                raise ValueError(f"no resolver for {rule.param!r}")
            for name in rule.bearers:
                if name not in self.bearers:
                    raise ValueError(f"no token for bearer {name!r}")
            self.rules[key] = rule

    def rule_for(self, method: str, path: str) -> Rule:
        method = "GET" if method.upper() == "HEAD" else method.upper()
        return self.rules.get((method, path), DEFAULT_RULE)

    def unlisted(self, app) -> list[tuple[str, str]]:
        """Every route the app serves that this table does not name."""
        missing = []
        for route in app.router.routes:
            for method in _route_methods(route):
                if (method, route.path) not in self.rules:
                    missing.append((method, route.path))
        return missing


def _route_methods(route: BaseRoute) -> list[str]:
    if isinstance(route, Mount):
        return [MOUNT]
    methods = getattr(route, "methods", None)
    if not methods:
        return [WEBSOCKET]
    return sorted(m for m in methods if m != "HEAD")


# ── names and owners ────────────────────────────────────────────────────


def normalize_mind_name(name: object) -> str:
    """The one place a mind's name is put in comparable form."""
    return str(name or "").strip().lower()


def _comms_url() -> str:
    return (os.getenv("GATEWAY_API_URL") or "http://hive-comms:8424").rstrip("/")


#: Who the registry is read for, and with which key. This library holds no key
#: of its own for the gateway and keeps none for anyone: every read is made for
#: the signed-in person of the request being served and carries the key that
#: came with that click (the sign-in cookie). Both are set by the middleware
#: for the length of one request and put back when it ends; nothing is kept
#: between requests.
_ACTING: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "route_access_acting", default=None)
_ACTING_KEY: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "route_access_acting_key", default=None)


def acting_person() -> str | None:
    """The person the request being served is for, or None."""
    return _ACTING.get()


def acting_key() -> str | None:
    """The sign-in key that came with the request being served, or None
    outside one (or when nobody is signed in). Read it where it is used and do
    not keep it."""
    return _ACTING_KEY.get()


def begin_acting(username: str | None, key: str | None):
    """Act as this person, with this key, for the work that follows in this
    request. Returns what `end_acting` needs to put both back."""
    return (_ACTING.set(str(username or "").strip().lower() or None),
            _ACTING_KEY.set(key or None))


def end_acting(tokens) -> None:
    _ACTING.reset(tokens[0])
    _ACTING_KEY.reset(tokens[1])


async def _comms_headers() -> dict[str, str]:
    """The key that came with this request as the gateway's bearer. Nobody
    acting, or no key: no header, which the gateway refuses, and the caller
    reads that as the registry not being readable."""
    key = _ACTING_KEY.get()
    if not _ACTING.get() or not key:
        return {}
    return {"Authorization": f"Bearer {key}"}


async def _comms_get(path: str) -> object | None:
    headers = await _comms_headers()
    if not headers:
        return None
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(f"{_comms_url()}{path}", headers=headers)
    except httpx.HTTPError:
        return None
    if response.status_code != 200:
        return None
    try:
        return response.json()
    except ValueError:
        return None


async def registered_minds() -> list[dict] | None:
    """Comms' registry, or None when it cannot be read."""
    rows = await _comms_get("/broker/minds")
    if not isinstance(rows, list):
        return None
    return [row for row in rows if isinstance(row, dict)]


def find_mind(minds: Iterable[dict], key: str) -> dict | None:
    """A mind by its id, or failing that by its name."""
    minds = list(minds)
    for mind in minds:
        if str(mind.get("id") or "") == key:
            return mind
    wanted = normalize_mind_name(key)
    for mind in minds:
        if normalize_mind_name(mind.get("name")) == wanted:
            return mind
    return None


def owner_of(mind: dict | None) -> str | None:
    """A mind's owner, or None when it has none (a mind registered before
    owners existed, or by a comms that does not report them)."""
    owner = auth.normalize_username(str((mind or {}).get("owner") or ""))
    return owner or None


async def owner_of_mind(key: str) -> str | None:
    minds = await registered_minds()
    if minds is None:
        return None
    return owner_of(find_mind(minds, key))


async def owner_of_session(session_id: str) -> str | None:
    quoted = urllib.parse.quote(session_id, safe="")
    session = await _comms_get(f"/sessions/{quoted}")
    if not isinstance(session, dict):
        return None
    mind_id = str(session.get("mind_id") or "")
    return await owner_of_mind(mind_id) if mind_id else None


def owns(user: dict | None, mind: dict) -> bool:
    if not user:
        return False
    return bool(user.get("is_admin")) or owner_of(mind) == user.get("username")


def visible_minds(user: dict | None, minds: list[dict]) -> list[dict]:
    """The minds a listing shows this user: all of them to an admin."""
    if user and user.get("is_admin"):
        return list(minds)
    return [mind for mind in minds if owns(user, mind)]


def visible_sessions(
    user: dict | None, sessions: list[dict], minds: list[dict]
) -> list[dict]:
    """Sessions of the minds this user may see; `minds` must carry owners."""
    if user and user.get("is_admin"):
        return list(sessions)
    keys: set[str] = set()
    for mind in visible_minds(user, minds):
        keys.add(str(mind.get("id") or ""))
        keys.add(normalize_mind_name(mind.get("name")))
    keys.discard("")
    return [
        session
        for session in sessions
        if isinstance(session, dict)
        and (
            str(session.get("mind_id") or "") in keys
            or normalize_mind_name(session.get("mind_id")) in keys
        )
    ]


# ── the middleware ──────────────────────────────────────────────────────


def bearer_of(conn: HTTPConnection) -> str | None:
    """The bearer the middleware verified for this request, by its table
    name, or None when the request was admitted by a session."""
    return (conn.scope.get("state") or {}).get(_BEARER_STATE_KEY)


def identity_of(conn: HTTPConnection) -> str | None:
    """Whom the verified bearer belongs to (a mind's name), when its bearer
    recognises keys; None for a bearer compared with a value."""
    return (conn.scope.get("state") or {}).get(_IDENTITY_STATE_KEY)


def _authorization_headers(scope) -> list[bytes]:
    return [value for name, value in scope.get("headers") or [] if name.lower() == b"authorization"]


def _presented_bearer(header: bytes) -> bytes | None:
    scheme, _, value = header.strip().partition(b" ")
    if scheme.lower() != b"bearer":
        return None
    return value.strip()


def _wants_page(route: BaseRoute, method: str) -> bool:
    response_class = getattr(route, "response_class", None)
    return method == "GET" and isinstance(response_class, type) and issubclass(
        response_class, HTMLResponse
    )


#: The parameters of an owner rule that name a mind.
MIND_PARAMS = frozenset({"name", "mind_id"})
NO_SUCH_MIND = "No such mind."


def _refusal(why: str, page: bool, mind: bool = False) -> Response:
    """`mind`: the refusal is of a mind to somebody who neither owns it nor
    is an admin. They are answered as though it were not there (Daniel,
    2026-11-17: "If this mind is not owned by me, I can't see the mind at
    all"), and a mind that really is not there is answered the same, so the
    answer tells them nothing about which it was."""
    headers = {REFUSAL_HEADER: why}
    if mind:
        if page:
            return HTMLResponse(
                f"<h1>Not found</h1><p>{NO_SUCH_MIND}</p>", 404, headers=headers)
        return JSONResponse({"detail": NO_SUCH_MIND}, 404, headers=headers)
    message = (
        "This needs an admin." if why == ADMIN else "That mind is not yours."
    )
    if page:
        return HTMLResponse(f"<h1>Not allowed</h1><p>{message}</p>", 403, headers=headers)
    return JSONResponse({"detail": message}, 403, headers=headers)


def _unavailable(message: str, page: bool) -> Response:
    if page:
        return HTMLResponse(f"<h1>{message}</h1><p>Try again shortly.</p>", 503)
    return JSONResponse({"detail": message}, 503)


def _close_code(refusal: Response) -> int:
    if refusal.status_code == 401:
        return CLOSE_UNAUTHENTICATED
    if refusal.status_code == 303 and refusal.headers.get("location") == PASSWORD_PATH:
        return CLOSE_MUST_CHANGE_PASSWORD
    return CLOSE_REFUSED


async def _close_socket(scope, receive, send, code: int) -> None:
    """Accept, then close with `code`: a socket closed before it is accepted
    reaches a browser as a bare 1006, whatever code the server meant."""
    websocket = WebSocket(scope, receive, send)
    await websocket.accept()
    await websocket.close(code=code)


class AccessMiddleware:
    def __init__(self, app, table: RouteTable, *,
                 resets: Iterable[Callable[[], None]] = ()):
        self.app = app
        self.table = table
        #: Callables the app hands the middleware to clear at the end of
        #: every request — per-request state the app owns and this module
        #: knows nothing of, the console's board-door memo among them. The
        #: clear sits in the ``finally``, so it runs on every exit path,
        #: exceptions and cancellation included: every request leaves the
        #: context as it found it, and a server that serves several
        #: requests in one task starts each from what the previous one's
        #: finally left. Nothing at a request's start needs clearing,
        #: because no request path leaves anything there.
        self.resets = tuple(resets)

    def _match(self, scope) -> tuple[BaseRoute | None, dict]:
        router_app = scope.get("app")
        routes = getattr(getattr(router_app, "router", None), "routes", None) or []
        for route in routes:
            match, child = route.matches(scope)
            if match == Match.FULL:
                return route, dict(child.get("path_params") or {})
        return None, {}

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        acting = _ACTING.set(None)
        acting_key_token = _ACTING_KEY.set(None)
        try:
            await self._serve(scope, receive, send)
        finally:
            _ACTING_KEY.reset(acting_key_token)
            _ACTING.reset(acting)
            for reset in self.resets:
                reset()

    async def _serve(self, scope, receive, send):
        route, params = self._match(scope)
        if route is None:
            await self.app(scope, receive, send)
            return
        is_socket = scope["type"] == "websocket"
        method = MOUNT if isinstance(route, Mount) else (
            WEBSOCKET if is_socket else scope["method"]
        )
        rule = self.table.rule_for(method, getattr(route, "path", ""))
        page = not is_socket and (
            _wants_page(route, method) or (rule.lands_on is not None and method == "POST"))

        authorization = _authorization_headers(scope)
        if len(authorization) > 1:
            refusal: Response | None = JSONResponse(
                {"detail": "More than one Authorization header."}, 400
            )
            await self._refuse(scope, receive, send, refusal, is_socket)
            return
        presented = _presented_bearer(authorization[0]) if authorization else None
        if rule.bearers and presented is not None:
            admitted, refusal, identity = await self._verify_bearer(
                rule.bearers, presented)
            if refusal is not None:
                await self._refuse(scope, receive, send, refusal, is_socket)
                return
            scope.setdefault("state", {})[_BEARER_STATE_KEY] = admitted
            if identity:
                scope["state"][_IDENTITY_STATE_KEY] = identity
            await self.app(scope, receive, send)
            return
        if rule.kind == BEARER:
            refusal = JSONResponse({"detail": "Authentication required"}, 401)
            await self._refuse(scope, receive, send, refusal, is_socket)
            return
        if rule.kind == PUBLIC:
            await self.app(scope, receive, send)
            return

        refusal = await self._decide(scope, rule, params, page)
        if refusal is not None:
            await self._refuse(scope, receive, send, refusal, is_socket)
            return
        await self._run_watched(scope, receive, send, rule, params, is_socket)

    async def _verify_bearer(
        self, names: tuple[str, ...], presented: bytes
    ) -> tuple[str | None, Response | None, str | None]:
        """Which of the rule's bearers this value is, or why it is refused.

        Every name is compared, in constant time and to the end, so the
        answer cannot be read off how long the refusal took. A rule naming
        two bearers is two separate credentials reaching one route, so a
        value matching either is admitted as that one and `bearer_of` tells
        the route which — never merely that some bearer passed.

        `unset_message` is reported only when *no* named bearer is
        configured: where one is, the install has issued a credential for
        this route and a wrong value is a refusal, not a misconfiguration.
        """
        admitted: str | None = None
        identity: str | None = None
        unset: BearerToken | None = None
        refused: BearerRefused | None = None
        for name in names:
            bearer = self.table.bearers[name]
            if bearer.recognise is not None:
                if admitted is None:
                    try:
                        who = await bearer.recognise(
                            presented.decode("utf-8", "replace"))
                    except BearerRefused as exc:
                        # Said, but kept beside the other bearers: a route
                        # naming two is two credentials reaching one route,
                        # and a value the later one admits is admitted.
                        if refused is None:
                            refused = exc
                        continue
                    if who:
                        admitted, identity = name, who
                continue
            expected = bearer.token() or ""
            if not expected:
                if unset is None:
                    unset = bearer
                continue
            if hmac.compare_digest(
                presented, expected.encode("utf-8", "surrogatepass")
            ) and admitted is None:
                admitted = name
        if admitted is not None:
            return admitted, None, identity
        if refused is not None:
            return None, JSONResponse(
                {"detail": refused.message}, refused.status), None
        if unset is not None and all(
            self.table.bearers[name].recognise is None
            and not (self.table.bearers[name].token() or "") for name in names
        ):
            return None, JSONResponse(
                {"detail": unset.unset_message}, unset.unset_status
            ), None
        return None, JSONResponse({"detail": "Authentication required"}, 401), None

    async def _refuse(self, scope, receive, send, refusal: Response, is_socket: bool) -> None:
        if is_socket:
            await _close_socket(scope, receive, send, _close_code(refusal))
        else:
            await refusal(scope, receive, send)

    async def _run_watched(self, scope, receive, send, rule, params, is_socket) -> None:
        """Run the route, deciding again every RECHECK_SECONDS while it is
        still running: an open socket is closed, a streaming response is
        ended. A request that finishes first is never touched."""
        state = {"open": False, "done": False}

        async def watched_send(message):
            kind = message["type"]
            if state["done"]:
                return
            if kind in ("websocket.accept", "http.response.start"):
                state["open"] = True
            elif kind == "websocket.close" or (
                kind == "http.response.body" and not message.get("more_body", False)
            ):
                state["done"] = True
            await send(message)

        app_task = asyncio.ensure_future(self.app(scope, receive, watched_send))
        try:
            await self._watch(app_task, state, send, scope, rule, params, is_socket)
        finally:
            if not app_task.done():
                app_task.cancel()

    async def _watch(self, app_task, state, send, scope, rule, params, is_socket) -> None:
        while True:
            done, _ = await asyncio.wait({app_task}, timeout=RECHECK_SECONDS)
            if done:
                app_task.result()
                return
            if not state["open"] or state["done"]:
                continue
            fresh = dict(scope, state={})
            try:
                refusal = await self._decide(fresh, rule, params, page=False)
            except Exception as exc:  # noqa: BLE001 - a failed recheck is not a refusal
                # Kept open, as an unreachable sign-in service keeps it open
                # (the 503 below): an outage must not cut every live terminal.
                # But said, because a disabled user's socket stays up for as
                # long as this goes on.
                _log.warning("access recheck failed, connection kept open: %s",
                             exc)
                refusal = None
            if refusal is None or refusal.status_code == 503:
                continue
            state["done"] = True
            app_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await app_task
            if is_socket:
                await send({"type": "websocket.close", "code": _close_code(refusal), "reason": ""})
            else:
                await send({"type": "http.response.body", "body": b"", "more_body": False})
            return

    async def _decide(self, scope, rule: Rule, params: dict, page: bool) -> Response | None:
        conn = HTTPConnection(scope)
        try:
            user = await auth.resolve_user(conn)
        except auth.ServiceUnavailable as exc:
            return _unavailable(exc.message, page)
        if user is not None:
            # From here on, in this request, the registry is read as this
            # person with the key that came with the click (see
            # `_comms_headers`); `__call__` puts both back when it ends.
            _ACTING.set(auth.normalize_username(str(user.get("username") or "")) or None)
            _ACTING_KEY.set(auth.session_token(conn) or None)
        if user is None:
            if page:
                path = rule.lands_on.format(**params) if rule.lands_on else conn.url.path
                target = urllib.parse.quote(path, safe="/")
                return RedirectResponse(f"{LOGIN_PATH}?next={target}", 303)
            return JSONResponse({"detail": "Authentication required"}, 401)
        if user.get("must_change") and rule.kind != SELF:
            return RedirectResponse(PASSWORD_PATH, 303)
        kind = rule.kind
        if kind == USER and rule.only_when:
            matched = all(
                str(params.get(name, "")) in allowed for name, allowed in rule.only_when
            )
            kind = USER if matched else ADMIN
        if user.get("is_admin") or kind in (SELF, USER):
            return None
        if kind == ADMIN:
            return _refusal(ADMIN, page)
        param = rule.param or ""
        owner = await self.table.resolvers[param](str(params.get(param, "")))
        if owner is None or owner != user.get("username"):
            return _refusal(OWNER, page, mind=param in MIND_PARAMS)
        return None
