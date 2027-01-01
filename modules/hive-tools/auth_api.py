"""Bearer token authentication for the API surface.

A key is recognised from the one record of keys in the hive database
(`core.credentials`) on every request: a key recorded, replaced or cut off
once there takes effect here on the next request. The tools register no keys
and hold no administrator credential.
"""

from __future__ import annotations

import contextvars
from dataclasses import dataclass, field
from typing import Any

import logging

from fastapi import HTTPException, Request
from hive_data import access

import store

log = logging.getLogger(__name__)


#: What a mind is told when it tries to decide a gate.
#: The sentence that matters first: the person needs to know the request is
#: still pending.
MIND_CANNOT_DECIDE = (
    "A mind cannot decide a gate; the request is still pending. "
    "The key sent is {holder}'s, and a mind's key may make gated calls "
    "but never approve or deny one. A person decides, on the hive site, "
    "signed in as themselves.")

#: Holders no mind may be named after.
RESERVED_HOLDERS = frozenset({"internal", "skippy", "shared-token-retired"})


def bearer_value(auth_header: str) -> str:
    """The token in a `Bearer` header, as it was meant.

    Trimmed, as the gateway and the memory store trim it: a value read out of
    a CRLF `.env` carries a carriage return, and the same key must open all
    three services or a mind is accepted by two and refused by the third.
    """
    return auth_header[7:].strip()


async def require_admin_bearer(request: Request) -> str:
    """FastAPI dependency: an administrator's own person key, and nothing else.

    The key is recognised from the one record of keys the gateway and the
    memory store read (`core.credentials`): a person's own key, the person an
    administrator and not disabled. A person who is not an administrator is
    refused, and so is a mind's key. The tools hold no administrator value.
    """
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid Authorization header")
    admin = await access.administrator_for(bearer_value(header))
    if admin is None:
        raise HTTPException(status_code=401, detail="This needs an administrator's own key")
    return admin.username


async def validate_token(raw_token: str) -> str | None:
    """The holder (a mind) a presented key belongs to, read from the one
    record of keys on this request, or None for an unknown or cut-off key."""
    key = await access.key_for(raw_token, service="tools")
    if key is None or key.role != access.MIND:
        # A person's own key is for administrator actions, never a tool call;
        # a service key is the machinery's value, and a role nobody named is
        # no holder's — every one of these tools is a mind's call, so only a
        # mind's key answers here (review 887, minor). A mind not yet moved
        # to its one key still answers: its old tools key resolves as a mind.
        return None
    return key.holder


async def require_api_token(request: Request) -> str:
    """FastAPI dependency: validate bearer token from Authorization header.

    Returns the caller mind name on success, raises 401 on failure.

    A person's own key is refused here (validate_token answers None for it):
    a person decides approvals and makes no gated call as a mind.
    """
    auth_header = request.headers.get("Authorization", "")

    if not auth_header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid Authorization header")

    raw = bearer_value(auth_header)
    name = await validate_token(raw)
    if name is None:
        raise HTTPException(status_code=401, detail="Invalid or revoked token")

    await _refuse_a_mind_of_someone_else(name)
    return name


async def require_api_token_or_person(request: Request) -> str:
    """A mind's key as `require_api_token` takes it, or a live person's own key.

    For the routes the hive site calls on a signed-in person's behalf (restart
    a mind, rename one, read an approval's outcome). The answer is the
    person's username, so the request that results is theirs. Every tool a
    mind calls on an account (mail, calendar, messages) keeps
    `require_api_token`, which still refuses a person's key.
    """
    header = request.headers.get("Authorization", "")
    if header.startswith("Bearer "):
        key = await access.key_for(bearer_value(header))
        if key is not None and key.role == access.USER_KEY:
            if (not key.username or key.username in RESERVED_HOLDERS
                    or await access.live_person(key.username) is None):
                raise HTTPException(status_code=401, detail="Invalid or revoked key")
            return key.username
    return await require_api_token(request)


async def require_api_token_or_administrator(request: Request) -> str:
    """As `require_api_token_or_person`, but a person's key must be an
    administrator's: the training pages are the administrator's."""
    who = await require_api_token_or_person(request)
    header = request.headers.get("Authorization", "")
    key = (await access.key_for(bearer_value(header))
           if header.startswith("Bearer ") else None)
    if key is not None and key.role == access.USER_KEY \
            and not await access.person_is_administrator(key.username):
        raise HTTPException(status_code=403,
                            detail="This needs an administrator's own key")
    return who


#: What a mind owned by someone who is not an administrator is told when it
#: reaches for a tool that is not a person's own connected account. Refused
#: outright, before any tool runs or any approval is raised.
NOT_THE_OWNERS_TOOLS = (
    "{holder} belongs to {owner}, who is not an administrator, so this tool "
    "is closed to {owner}'s minds. The machine's containers, the browser, "
    "text messages and local models are open only to an administrator's "
    "minds; Google and LinkedIn are open to {owner}'s minds, on accounts "
    "{owner} has connected. The call did not run.")


#: What a mind nobody owns is told. An approval is announced to the person
#: who owns the mind that asked, and a mind with no owner has nobody to
#: announce to or to decide, so the call is refused before anything is held.
NO_OWNER = (
    "{holder} has no owner, so there is nobody to ask for approval of this "
    "call and nobody whose accounts it could use. The call did not run. Tell "
    "the person you work for that {holder} needs an owner before it can make "
    "this call.")


async def owner_refusal(holder: str) -> str | None:
    """Why a call from `holder` may not use these integrations, or None.

    Raises HTTPException(503) when whose mind it is cannot be read.
    """
    try:
        owner = await store.mind_owner(holder)
        if owner is None:
            return None
        admins = await store.admin_usernames()
    except Exception as exc:  # noqa: BLE001 - fail closed, said why
        raise HTTPException(
            status_code=503,
            detail="hive-tools could not read whose mind this is, so the call "
                   "is refused") from exc
    if owner in admins:
        return None
    if not owner:
        return NO_OWNER.format(holder=holder)
    return NOT_THE_OWNERS_TOOLS.format(holder=holder, owner=owner)


async def _refuse_a_mind_of_someone_else(holder: str) -> None:
    """Refuse a mind whose owner is not an administrator, for a tool that is
    not a person's own connected account.

    DECIDED 2026-11-15 (Daniel), kept: the machine's containers, the browser,
    text messages and local models are an administrator's, and a call from
    the mind of anyone else is refused outright, never routed to anyone for
    approval. Google and LinkedIn are not among them: they are reached with
    `require_own_accounts_token`, and each person's minds use that person's
    own. A holder that is no mind - one minted for a service - is
    unchanged. A database that cannot answer refuses.
    """
    refused = await owner_refusal(holder)
    if refused:
        raise HTTPException(status_code=403, detail=refused)


async def require_own_accounts_token(request: Request) -> str:
    """FastAPI dependency for Google and LinkedIn: a mind's key, whoever owns
    the mind. Which account it may use is decided by `account_for`, from the
    person who owns it, so this takes no view on whether the owner is an
    administrator."""
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid Authorization header")
    name = await validate_token(bearer_value(auth_header))
    if name is None:
        raise HTTPException(status_code=401, detail="Invalid or revoked token")
    return name


# ------------------------------------------------- a person's own accounts

#: What each account is called to the mind that is told about it.
_WHAT = {"gmail": "a Google account", "calendar": "a Google account",
         "linkedin": "a LinkedIn account"}
_NAME = {"gmail": "Google", "calendar": "Google", "linkedin": "LinkedIn"}

NOT_A_PERSONS_MIND = (
    "{holder} is not the mind of any person, so there is no person's account "
    "for it to use. The call did not run.")

OWNER_SWITCHED_OFF = (
    "{owner}, who owns {holder}, is switched off or removed, so {holder}'s "
    "calls on {owner}'s accounts are refused. The call did not run.")

NOTHING_CONNECTED = (
    "{holder} belongs to {owner}, and {owner} has not connected {what}. "
    "Nothing was used and nobody was asked. Tell {owner} to connect it on "
    "the Connections page of the hive site, then try again.")

CONNECTION_STOPPED = (
    "{owner}'s {name} connection has stopped working: {reason}. Nothing was "
    "used. Tell {owner} to connect {name} again on the Connections page of "
    "the hive site.")

ACCOUNT_CHANGED = (
    "{owner}'s {name} connection changed while this request waited (it was "
    "disconnected, connected again, or {holder} changed hands), so the "
    "approval is not used and nothing ran. Ask again if it is still wanted.")


@dataclass(frozen=True)
class Account:
    """The connected account a mind's call is made on: its owner's, and no
    one else's. The sign-in is in `connection` and is never printed."""

    mind: str
    owner: str
    person_id: int
    service: str
    connection: dict[str, Any] = field(repr=False)

    @property
    def connection_id(self) -> int:
        return int(self.connection["id"])

    @property
    def token(self) -> str:
        return str(self.connection["token"])


async def account_for(mind: str, service: str) -> Account:
    """The account `mind` may use for `service`: its owner's connection.

    Read on the call, so a disconnect, a switched-off person or a mind given
    to someone else takes effect on the next request. Refused with the plain
    reason, as 403, when the mind has no owner, the owner is switched off,
    the owner has connected nothing, or the connection has stopped working;
    503 when whose it is cannot be read.
    """
    try:
        owner = await store.mind_owner(mind)
        person = await store.person(owner) if owner else None
        connection = (await store.connection(int(person["id"]), service)
                      if person is not None and person["disabled_at"] is None
                      else None)
    except Exception as exc:  # noqa: BLE001 - fail closed, said why
        raise HTTPException(
            status_code=503,
            detail="hive-tools could not read whose accounts these are, so "
                   "the call is refused") from exc
    if owner is None:
        raise HTTPException(403, NOT_A_PERSONS_MIND.format(holder=mind))
    if not owner:
        raise HTTPException(403, NO_OWNER.format(holder=mind))
    if person is None or person["disabled_at"] is not None:
        raise HTTPException(403, OWNER_SWITCHED_OFF.format(
            owner=owner, holder=mind))
    if connection is None:
        raise HTTPException(403, NOTHING_CONNECTED.format(
            holder=mind, owner=owner, what=_WHAT[service]))
    if connection["broken_at"] is not None:
        raise HTTPException(403, CONNECTION_STOPPED.format(
            owner=owner, name=_NAME[service],
            reason=str(connection["broken_reason"] or "it was refused")))
    return Account(mind=mind, owner=owner, person_id=int(person["id"]),
                   service=service, connection=connection)


async def account_changed(mind: str, service: str, owner: str,
                          connection_id: int | None) -> bool:
    """Whether the account a request was made on is no longer the one its
    mind would use now: another owner, or a connection disconnected, stopped
    or made again since. Asked when a yes arrives. When whose account it is
    cannot be read (503), that is not a change: it is raised, so the yes is not
    recorded and the person is told something failed."""
    try:
        now = await account_for(mind, service)
    except HTTPException as exc:
        if exc.status_code == 503:
            log.error("a yes for %s's %s request could not be checked: whose "
                      "account it is could not be read; the yes was not "
                      "recorded", mind, service)
            raise
        return True
    return now.owner != owner or now.connection_id != connection_id


async def with_fresh_sign_in(account: Account) -> Account:
    """The account with a sign-in that is good now, renewed first if it was
    not, under the lock that makes one renewal of it at a time. A connection
    the account refuses to renew is marked stopped and the mind is told so; an
    account that could not be reached is said so and nothing is marked."""
    import connections

    service = account.service
    try:
        row = await store.renewed_connection(
            account.person_id, service, connections.FRESH[service],
            connections.RENEW[service])
    except store.ConnectionStopped as exc:
        raise HTTPException(403, CONNECTION_STOPPED.format(
            owner=account.owner, name=_NAME[service], reason=str(exc))) from exc
    except connections.Unreachable as exc:
        log.warning("renewing %s's %s sign-in failed: %s", account.owner,
                    service, exc)
        raise HTTPException(503, (
            f"{exc}, so {account.owner}'s {_NAME[service]} sign-in could not "
            "be renewed. Nothing was used. Try again in a moment, and tell "
            f"{account.owner} if it keeps failing.")) from exc
    except Exception as exc:  # noqa: BLE001 - said in words, never a bare 500
        log.error("renewing %s's %s sign-in failed: %s", account.owner,
                  service, type(exc).__name__, exc_info=True)
        raise HTTPException(503, (
            f"{account.owner}'s {_NAME[service]} sign-in could not be "
            "renewed just now (the hive's database or the account did not "
            "answer in time). Nothing was used. Try again in a moment, and "
            f"tell {account.owner} if it keeps failing.")) from exc
    if row is not None and row["broken_at"] is not None:
        # Stopped by another of this person's minds while this call waited.
        raise HTTPException(403, CONNECTION_STOPPED.format(
            owner=account.owner, name=_NAME[service],
            reason=str(row["broken_reason"] or "it was refused")))
    if row is None or int(row["id"]) != account.connection_id:
        raise HTTPException(403, ACCOUNT_CHANGED.format(
            owner=account.owner, name=_NAME[service], holder=account.mind))
    fresh = Account(mind=account.mind, owner=account.owner,
                    person_id=account.person_id, service=service,
                    connection=row)
    use_account(fresh)
    return fresh


#: The account the call in hand is on, set once by the gate and read by the
#: tool that makes the call. A context variable, so it ends with the request
#: and never reaches another one (the board does the same with whose it is).
_ACCOUNT: contextvars.ContextVar[Account | None] = contextvars.ContextVar(
    "account", default=None)


def use_account(account: Account) -> None:
    _ACCOUNT.set(account)


def the_account() -> Account:
    """The account this call is on. A tool reaching for one when the gate has
    not named it is a route added without its gate, and refuses."""
    account = _ACCOUNT.get()
    if account is None:
        raise RuntimeError(
            "a tool on a person's own account ran with no account named. "
            "Its route must take `hitl_gate(..., service=...)`, which names "
            "the mind's owner's connection before anything runs.")
    return account


async def require_person(request: Request) -> str:
    """FastAPI dependency for everything an approval asks of a person.

    Only a person's own key passes, and the answer is that person's
    username. A mind's key - any mind's, the operator mind's included - is
    refused with 403 before anything is read or decided, so the request stays
    pending. Nothing else (no bot credential, no service value) is a way to
    decide.
    """
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid Authorization header")

    key = await access.key_for(bearer_value(auth_header))
    if key is None:
        raise HTTPException(status_code=401, detail="Invalid or revoked key")
    if key.role != access.USER_KEY:
        raise HTTPException(status_code=403,
                            detail=MIND_CANNOT_DECIDE.format(holder=key.holder))
    if await access.live_person(key.username) is None:
        raise HTTPException(status_code=401, detail="Invalid or revoked key")
    return key.username


async def may_decide(person: str, caller_mind: str) -> bool:
    """Whether `person` may decide a request `caller_mind` asked for: the
    owner of that mind, or any administrator. Read on the call."""
    owner = await store.mind_owner(caller_mind)
    if owner and owner == person.strip().lower():
        return True
    return await access.person_is_administrator(person)
