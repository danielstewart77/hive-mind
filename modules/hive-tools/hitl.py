"""HITL (Human-in-the-Loop) gate dependency and helpers for HiveTools."""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import Depends, HTTPException, Request

import store
from auth_api import (ACCOUNT_CHANGED, account_for, require_api_token,
                      require_own_accounts_token, the_account, use_account,
                      with_fresh_sign_in)

log = logging.getLogger(__name__)

#: How long a call that needs a person's yes is held open, in seconds, when
#: `HITL_WAIT_SECONDS` names nothing usable. 110 seconds: just under a shell
#: tool's default call limit of two minutes, so the caller always sees the
#: refusal and not the shell's cut (Daniel, 27 Nov 2026); the hive site's 310
#: second gated calls outlast it with room to spare.
HITL_WAIT_DEFAULT_SECONDS = 110

#: The setting that overrides it. Zero means do not wait: the request is
#: recorded for the page and the call is refused at once.
HITL_WAIT_ENV = "HITL_WAIT_SECONDS"

# Auto-registration: every hitl_gate("tool_name") call records the name here
# at import time. sync_tool_registry() upserts these into tool_hitl_settings
# at startup so the control panel automatically lists every gated tool with
# a sane default mode. No manual seed step required for new tools.
_REGISTERED_TOOLS: set[str] = set()

AUTO_REGISTER_DEFAULT_MODE = "on"
AUTO_REGISTER_DEFAULT_SUDO_TIMEOUT_MINUTES = 15

#: The only two things a person can do to a pending request. Declared, because
#: the decision used to be `"approved" if action == "approve" else "denied"` -
#: so `{"action": "approved"}`, the natural past-tense mistake, and `"yes"`,
#: and an empty string, all denied the request irrevocably and answered 200
#: with `denied`. A caller told "denied" has no reason to think it meant
#: approve.
ACTIONS = {"approve": "approved", "deny": "denied"}


class UnknownAction(ValueError):
    """Raised for a decision that is neither approve nor deny."""


class UncapturableCall(ValueError):
    """Raised when a gated call cannot be stored as the call it was.

    A NUL byte is the case that exists. `errors="replace"` fixes invalid
    UTF-8 and leaves `\x00` alone, because a NUL *is* valid UTF-8; SQLite
    stored it and Postgres refuses it outright, so the same call was queued
    on one store and 500ed on the other.

    Refused at the route rather than escaped on the way in. An escaped body
    is a different body, and the whole purpose of recording it is that the
    person sees the call they are approving - so a gate that quietly rewrote
    it would show Daniel one call and run another. A caller whose body cannot
    be stored faithfully is told so, now, instead of being held against a
    request that does not show what it will run.
    """


def _capturable(text: str | None, what: str) -> str | None:
    """The captured text, or a refusal naming what cannot be stored."""
    if text is not None and "\x00" in text:
        raise UncapturableCall(
            f"this call's {what} holds a NUL byte, which the hive's database "
            "cannot store in a text column. The gate records the call so a "
            "person sees exactly what they approve, and a body stored with "
            "the NUL removed would show a different call - so the call is "
            "refused here rather than held against a request that does not "
            "show it.")
    return text


class HITLRefused(Exception):
    """A held call that a person denied, or that nobody answered in time.

    The same call is answered with this: a plain refusal that tells the mind
    no, and says why, rather than a promise of an answer later.
    """

    def __init__(self, request_id: str, status: str, decided_by: str | None,
                 waited: int, unannounced: str | None = None,
                 unconfirmed: str | None = None) -> None:
        self.request_id = request_id
        self.status = status
        self.decided_by = decided_by
        if status == "denied":
            who = decided_by or "a person"
            self.message = (
                f"Refused: {who} denied this request. The call did not run. "
                "Do not repeat it unless asked to.")
        else:
            self.message = (
                f"Refused: nobody approved this request within {waited} "
                "seconds, so it timed out. The call did not run. Tell the "
                "person you work for it is waiting for their approval on the "
                "hive site, and try again only if they ask.")
        if unannounced:
            # The mind is told, in plain words, that the owner was never
            # told on chat, so it says so rather than leaving a person
            # waiting for a message that was never sent.
            self.message += (
                f" The approval request could not be announced on chat: "
                f"{unannounced.rstrip('.')}. Say so, so it can be fixed.")
        elif unconfirmed:
            # The site does not know either way, so the mind is not told the
            # owner was not told: it is told that it is not known.
            self.message += (
                f" It is not known whether the owner was told on chat: "
                f"{unconfirmed.rstrip('.')}. Do not say the owner was not "
                "told; say it is not confirmed, so it can be fixed.")
        super().__init__(self.message)


async def _check_hitl(
    tool_name: str,
    caller_mind: str,
    params_json: str = "{}",
    tool_method: str | None = None,
    tool_path: str | None = None,
    tool_body: str | None = None,
    gone: Callable[[], Awaitable[bool]] | None = None,
    service: str | None = None,
) -> str:
    """The gate, then for a person's own account a sign-in that is good now.

    The renewal comes last, after any wait for a yes, so a call held for
    minutes still runs on a sign-in that is good when it does.
    """
    caller = await _gate(tool_name, caller_mind, params_json, tool_method,
                         tool_path, tool_body, gone, service)
    if service:
        await with_fresh_sign_in(the_account())
    return caller


async def _gate(
    tool_name: str,
    caller_mind: str,
    params_json: str = "{}",
    tool_method: str | None = None,
    tool_path: str | None = None,
    tool_body: str | None = None,
    gone: Callable[[], Awaitable[bool]] | None = None,
    service: str | None = None,
) -> str:
    """Core HITL logic. Returns caller_mind once the call is allowed (at once, or
    when a person approves the held call); raises HITLRefused if it is denied
    or times out.

    `service` is `gmail`, `calendar` or `linkedin` for a tool that is a
    person's own connected account. The account is the mind's owner's and is
    settled first, before the mode is read: a mind whose owner has connected
    nothing is refused in plain words and nobody is asked. The request, and
    any standing permission it earns, are made for that owner and that
    connection; a yes is used only while it is still that connection."""
    # Checked here rather than at each gated route, so a route added later
    # cannot ship without it. Before the mode is read, because a call that
    # cannot be captured is refused whether or not it would have been gated
    # - a tool whose gate is off today and on tomorrow must not change
    # whether the same body is accepted.
    params_json = _capturable(params_json, "parameters") or "{}"
    tool_body = _capturable(tool_body, "body")

    account = await account_for(caller_mind, service) if service else None
    if account is not None:
        use_account(account)
    owner = account.owner if account else None
    connection_id = account.connection_id if account else None

    row = await store.setting(tool_name)

    if row is None:
        # Fail closed. A gate whose setting row is gone — a seed that never
        # ran, a row deleted by hand — is no gate that lets itself off: the
        # call is refused in plain words rather than carried through without
        # the approval the tool is gated for (review 887, minor).
        raise HTTPException(
            status_code=503,
            detail=(f"the approval setting for {tool_name} is not in the "
                    "store, so this call cannot be gated and is refused. "
                    "The settings are seeded at startup; check the tools "
                    "service and the store's tool_hitl_settings rows."))

    mode = row["mode"]

    if mode == "off":
        return caller_mind

    if mode == "sudo":
        now = int(time.time())
        grant = await store.active_grant(tool_name, caller_mind, now,
                                         owner, connection_id)
        if grant is not None:
            return caller_mind

    # mode == "on" or "sudo" without valid grant: record the request and hold
    # the caller's own call open until a person decides it or the wait runs
    # out. Nothing is replayed later; the call that comes out of here is the
    # one the mind made, and it carries on to the tool.
    request_id = str(uuid.uuid4())
    now = _now()
    expires_at = now + wait_seconds()

    await store.create_request(
        request_id, tool_name, caller_mind, params_json, now, expires_at,
        tool_method, tool_path, tool_body, owner, connection_id,
    )

    try:
        await announce_approval(tool_name, caller_mind, request_id)
    except asyncio.CancelledError:
        # The caller hung up while the announcement was being written, before
        # the hold below began. The hold is what lets a request run out when
        # its caller goes, so it is done here too: a yes given afterwards
        # must not run a tool nobody is waiting on.
        await asyncio.shield(_abandon(request_id))
        raise

    status, decided_by = await _held(request_id, expires_at, gone)
    if status == "approved":
        if account is not None:
            # The yes was given to a call on one person's account. If that
            # account is no longer the one this mind would use, nothing runs.
            now_account = await account_for(caller_mind, service)
            if (now_account.owner != account.owner
                    or now_account.connection_id != account.connection_id):
                raise HTTPException(status_code=403, detail=ACCOUNT_CHANGED.format(
                    owner=account.owner, name=_NAMES[service],
                    holder=caller_mind))
            use_account(now_account)
        else:
            # A closed tool: the yes was given while the mind was an
            # administrator's. If it has changed hands since, nothing runs.
            from auth_api import owner_refusal
            refused = await owner_refusal(caller_mind)
            if refused:
                raise HTTPException(status_code=403, detail=(
                    f"A person approved this request, but it was not used: "
                    f"{refused}"))
        return caller_mind
    await _unconfirm_stuck()
    # A person who denied it plainly knew of it, so a notice the bot had not
    # yet sent is no fault worth telling the mind; one that failed is.
    said = await _unannounced(request_id, only_failed=status == "denied")
    kind, why = said if said else (None, None)
    raise HITLRefused(request_id, status, decided_by, wait_seconds(),
                      unannounced=why if kind == "failed" else None,
                      unconfirmed=why if kind == "unconfirmed" else None)


def wait_seconds() -> int:
    """How long a call needing a person's yes is held open: the setting
    `HITL_WAIT_SECONDS`, or 110 seconds when it is unset or not a whole
    number of seconds. Zero means not at all: the request is recorded for the
    page and the call is refused at once. Read on each call, so a changed
    setting needs no code change."""
    raw = os.environ.get(HITL_WAIT_ENV, "").strip()
    try:
        seconds = int(raw)
    except ValueError:
        return HITL_WAIT_DEFAULT_SECONDS
    return seconds if seconds >= 0 else HITL_WAIT_DEFAULT_SECONDS


#: The clock the hold reads. A seam, so the hold's deadline is proven with
#: an injected time rather than by sleeping through it.
def _now() -> int:
    return int(time.time())


#: Requests being held, each with the signal its decision sets. The signal is
#: only a prompt to look at the record sooner: the record is what is believed.
_WAKE: dict[str, asyncio.Event] = {}

#: How often a held call looks at its record when nothing has signalled, so a
#: decision made through another process is still seen.
HOLD_POLL_SECONDS = 2.0


async def _pause(event: asyncio.Event, seconds: float) -> None:
    """Wait up to `seconds` for the signal. The other half of the clock seam."""
    try:
        await asyncio.wait_for(event.wait(), seconds)
    except asyncio.TimeoutError:
        pass


async def _held(request_id: str, expires_at: int,
                gone: Callable[[], Awaitable[bool]] | None = None,
                ) -> tuple[str, str | None]:
    """Hold until the request is decided or its time runs out.

    Returns `(status, decided_by)`: `approved`, `denied`, or `expired`. The
    record is read each time round and its expiry is the rule that ends the
    hold (`effective_status`), so a request past its time is refused here as
    it is everywhere else, whatever else happens.

    A caller that goes away (`gone` says the connection dropped, or the hold
    is cancelled as the process stops) ends the hold; its request is then let
    run out, so that a yes given afterwards cannot run a tool nobody is
    waiting on.
    """
    event = _WAKE.setdefault(request_id, asyncio.Event())
    try:
        while True:
            row = await store.request(request_id)
            if row is None:
                return "expired", None
            now = _now()
            await _unconfirm_stuck()
            status = effective_status(row, now)
            if status != "pending":
                return status, row.get("decided_by")
            if gone is not None and await gone():
                await _abandon(request_id)
                return "expired", None
            if now >= row["expires_at"]:
                # Time is up. Closed in the one statement the decision is
                # guarded by, so a yes landing at this very second either
                # wins (and is read next time round) or finds it closed.
                await store.run_out(request_id, now)
                continue
            event.clear()
            await _pause(event, min(HOLD_POLL_SECONDS,
                                    row["expires_at"] - now))
    except asyncio.CancelledError:
        await asyncio.shield(_abandon(request_id))
        raise
    finally:
        _WAKE.pop(request_id, None)


async def _abandon(request_id: str) -> None:
    """Let a request whose caller has gone run out now."""
    try:
        await store.run_out(request_id, _now())
    except Exception:
        log.warning("HITL request %s could not be closed after its caller "
                    "went away", request_id, exc_info=True)


async def close_waiting_requests() -> int:
    """At start: every request still waiting belongs to a call this process
    never held (the one that held it died with the last process), so a yes
    given now would run nothing. Let each run out."""
    closed = 0
    now = _now()
    for row in await store.waiting_requests(now):
        closed += await store.run_out(str(row["id"]), now)
    return closed


#: What each connected account is called, for the words a mind is told.
_NAMES = {"gmail": "Google", "calendar": "Google", "linkedin": "LinkedIn"}


def hitl_gate(tool_name: str, who=None, service: str | None = None):
    """Factory that returns a FastAPI dependency for HITL checks.

    Side effect: records `tool_name` in `_REGISTERED_TOOLS` at import time so
    `sync_tool_registry` can upsert it into `tool_hitl_settings` at startup.

    `who` is the dependency that names the caller: a mind's key by default;
    the routes the hive site calls for a person pass one that also takes a
    person's own key.

    `service` marks a tool that is a person's own connected account (`gmail`,
    `calendar`, `linkedin`). Its caller is any mind with a key, and the
    account it uses is its owner's. Every other tool keeps the default, which
    refuses the mind of anyone who is not an administrator.
    """
    _REGISTERED_TOOLS.add(tool_name)
    if service is not None and who is not None:
        raise ValueError("a tool on a person's own account names its caller "
                         "itself; `who` and `service` are not both given")

    async def _check(
        request: Request,
        caller_mind: str = Depends(
            who or (require_own_accounts_token if service else require_api_token)),
    ) -> str:
        body_bytes = await request.body()
        return await _check_hitl(
            tool_name,
            caller_mind,
            tool_method=request.method,
            tool_path=str(request.url.path),
            tool_body=body_bytes.decode("utf-8", errors="replace"),
            gone=request.is_disconnected,
            service=service,
        )

    return _check


# Default HITL settings: tool_name -> mode
_DEFAULT_HITL_SETTINGS: list[tuple[str, str, int]] = [
    # Calendar read tools -- off
    ("calendar_list_events", "off", 15),
    ("calendar_get_event", "off", 15),
    ("calendar_list", "off", 15),
    ("calendar_check_availability", "off", 15),
    # Calendar write tools -- on
    ("calendar_create_event", "on", 15),
    ("calendar_quick_add", "on", 15),
    ("calendar_update_event", "on", 15),
    ("calendar_delete_event", "on", 15),
    ("calendar_invite", "on", 15),
    # Gmail read tools -- off
    ("gmail_read_emails", "off", 15),
    ("gmail_get_email", "off", 15),
    ("gmail_list_labels", "off", 15),
    # Gmail write tools -- on
    ("gmail_send_email", "on", 15),
    ("gmail_reply_email", "on", 15),
    ("gmail_delete_email", "on", 15),
    ("gmail_move_email", "on", 15),
    ("gmail_create_label", "on", 15),
    ("gmail_unsubscribe", "on", 15),
    # LinkedIn -- on
    ("linkedin_post", "on", 15),
    # Docker mutating -- on
    ("docker_compose_up", "on", 15),
    ("docker_compose_restart", "on", 15),
    ("docker_compose_down", "on", 15),
    # Docker read-only -- off
    ("docker_compose_logs", "off", 15),
    ("docker_compose_status", "off", 15),
    ("docker_list_containers", "off", 15),
    ("docker_list_networks", "off", 15),
    # Browser -- on for actions that introduce external content or change page state
    ("browser_navigate", "on", 15),
    ("browser_click", "on", 15),
    ("browser_type", "on", 15),
    ("browser_web_search", "on", 15),
    # Ollama generic LLM endpoints — read-only side effects, no approval needed
    ("ollama_structured", "off", 15),
    ("ollama_chat", "off", 15),
    # Schema mutation — always HITL-gated. Adding new node/edge types is a
    # durable schema decision and should never auto-execute.
    ("schema_new_type", "on", 15),
    # Training pipeline — off, because the only caller is the console and a
    # console click is already a human act taken behind a login. Gating them
    # would page the same person who just pressed the button, and the panel
    # would sit on a pending response with nothing to show.
    ("training_curate", "off", 15),
    ("training_export", "off", 15),
    ("training_train", "off", 15),
    ("training_deploy", "off", 15),
]


async def seed_default_hitl_settings() -> None:
    """Give each shipped tool its mode only if it has none.

    Insert-if-absent, and that is the point: this runs on every boot, so a
    replacing write would re-arm every approval gate the operator had turned
    off, on every deploy, silently.
    """
    for tool_name, mode, timeout in _DEFAULT_HITL_SETTINGS:
        await store.seed_setting(tool_name, mode, timeout)


async def sync_tool_registry(
    default_mode: str = AUTO_REGISTER_DEFAULT_MODE,
    default_sudo_timeout_minutes: int = AUTO_REGISTER_DEFAULT_SUDO_TIMEOUT_MINUTES,
) -> int:
    """Upsert any tool name discovered at hitl_gate import time.

    Existing rows in tool_hitl_settings are left alone (insert-if-absent)
    so the shipped modes in seed_default_hitl_settings and user-edited modes
    both survive. Returns the number of new rows inserted.
    """
    inserted = 0
    for name in sorted(_REGISTERED_TOOLS):
        inserted += await store.seed_setting(
            name, default_mode, default_sudo_timeout_minutes)
    if inserted:
        log.info("sync_tool_registry: registered %d new gated tool(s)", inserted)
    return inserted


def effective_status(row: dict[str, Any], now: int) -> str:
    """What a request's status actually is at `now`.

    Nothing ever writes `expired` to a row: the expiry is a rule applied
    when the row is read. One function for it rather than the rule inline at
    each reader, because the approvals page had its own copy - which is to
    say it had none, and drew working Approve and Deny buttons on eleven
    requests that had been past their expiry for up to ninety-six days.
    """
    if row["status"] == "pending" and now > row["expires_at"]:
        return "expired"
    return str(row["status"])


async def respond_to_hitl(
    request_id: str, action: str, decided_by: str | None = None
) -> dict[str, Any] | None:
    """Approve or deny a HITL request.

    The decision is one statement guarded on the request still being pending
    and not yet expired, so two people reaching the queue at the same moment
    produce one decision. What it changed is what it hands back: a request
    that was already settled, or that expired while the page was open,
    changes nothing and is reported as already resolved rather than being
    overwritten.

    The decision and the sudo grant it may earn are **one** unit of work.
    Separately committed they leave an end state nothing can recover from: a
    grant that fails after the decision lands leaves the request saying
    approved with no grant, and un-decidable for ever because the decision is
    guarded on `pending`.

    Nothing runs here. The call that asked is being held open on this
    request (`_held`); the decision wakes it, and it carries on to the tool
    as the mind's own call. Nothing is saved to be replayed later.
    """
    try:
        new_status = ACTIONS[action]
    except KeyError:
        raise UnknownAction(
            f"{action!r} is not a decision. A request is approved or denied, "
            f"and nothing else: {', '.join(sorted(ACTIONS))}. Anything "
            "unrecognised used to be taken as a denial, so the past-tense "
            "spelling of approve denied the request and answered 200.") \
            from None
    now = _now()
    earns_no_grant = False
    account_moved = False

    if new_status == "approved":
        # Asked again at the decision: a request on one of the closed tools
        # made before the mind's owner changed must not run for a mind of
        # someone who is not an administrator. The person's yes is still
        # recorded as a yes; it is not turned into a no. The held call looks
        # again when the yes arrives, runs nothing and tells the mind in words
        # that say so, and no standing permission is made from it.
        from auth_api import account_changed, owner_refusal

        pending = await store.request(request_id)
        if (pending is not None and pending.get("owner") is None
                and await owner_refusal(str(pending.get("caller_mind") or ""))):
            earns_no_grant = True
        # A request made on a person's own account is likewise left a yes:
        # the held call looks again and says the account changed. And no
        # standing permission is made from it, so a yes that was not used
        # leaves nothing behind for the account's first owner to run on.
        elif (pending is not None and pending.get("owner") is not None
                and await account_changed(
                    str(pending.get("caller_mind") or ""),
                    _service_of(str(pending.get("tool_name") or "")),
                    str(pending["owner"]), pending.get("connection_id"))):
            earns_no_grant = True
            account_moved = True
    async with store.transaction():
        row = await store.decide_request(request_id, new_status, now, now,
                                         decided_by)

        if row is None:
            # Nothing was decided. Say which of the three reasons it was,
            # because "no such request" and "somebody got there first" are
            # different sentences, and an expired one is neither.
            existing = await store.request(request_id)
            if existing is None:
                return None
            if existing["status"] != "pending":
                return {"error": "already_resolved",
                        "current_status": existing["status"]}
            return {"error": "already_resolved", "current_status": "expired"}

        if new_status == "approved" and not earns_no_grant:
            setting = await store.setting(row["tool_name"])
            if setting and setting["mode"] == "sudo":
                timeout_minutes = int(setting["sudo_timeout_minutes"])
                await store.grant_sudo(
                    row["tool_name"], row["caller_mind"], now,
                    now + timeout_minutes * 60, row.get("owner"),
                    row.get("connection_id"))

    result = {
        "hitl_request_id": request_id,
        "status": new_status,
        "tool_name": row["tool_name"],
        "caller_mind": row["caller_mind"],
        "decided_at": now,
        "decided_by": decided_by,
    }
    if account_moved:
        result["note"] = (
            "Your yes is recorded, but the account this request was made on "
            "has changed since (the mind changed hands, or the account was "
            "disconnected or connected again), so nothing will run on it and "
            "no standing permission is made. If the mind's call is still waiting it "
            "is told so; if not, nothing runs.")
    elif earns_no_grant:
        result["note"] = (
            "Your yes is recorded, but the mind that asked now belongs to "
            "someone who is not an administrator, so this tool is closed to "
            "it: nothing will run. If the mind's call is still waiting it is told "
            "so.")
    # The call that asked is held open on this request: wake it to read the
    # decision. Only after the decision has committed.
    wake = _WAKE.get(request_id)
    if wake is not None:
        wake.set()
    return result


def _service_of(tool_name: str) -> str:
    """The connected account a tool runs on: `gmail_send_email` is `gmail`."""
    return tool_name.split("_", 1)[0]


def approval_url(request_id: str) -> str:
    """Where a person decides `request_id`: a page on the hive site.

    The link carries the request's identifier and nothing else; holding it
    decides nothing and shows nothing, the page asks who is signed in. With
    no public address of the site configured it is the path, and the notice
    says it is on the hive site.
    """
    base = (os.environ.get("HIVE_SITE_PUBLIC_URL", "").strip().rstrip("/"))
    return f"{base}/approvals/{request_id}"


async def review_of(request_id: str, now: int) -> dict[str, Any] | None:
    """Everything an approval page shows of one request, or None.

    The content is the call being held for the person's yes: the method, path
    and body of the call, as stored.
    """
    row = await store.request_payload(request_id)
    if row is None:
        return None
    full = await store.request(request_id)
    assert full is not None
    status = effective_status(full, now)
    return {
        "hitl_request_id": request_id,
        "caller_mind": full["caller_mind"],
        "tool_name": full["tool_name"],
        "status": status,
        "created_at": full["created_at"],
        "expires_at": full["expires_at"],
        "decided_at": full["decided_at"],
        "decided_by": full.get("decided_by"),
        "params": row["params_json"],
        "method": row["tool_method"],
        "path": row["tool_path"],
        "body": row["tool_body"],
    }


def approval_notice(tool_name: str, caller_mind: str, request_id: str) -> str:
    """The words announced to the owner. No buttons: a decision is made on the
    hive site, signed in as the person, so the notice says where."""
    _TOOL_ICONS = {
        "gmail": "📧",
        "calendar": "📅",
        "docker": "🐳",
        "linkedin": "💼",
    }
    prefix = tool_name.split("_")[0]
    icon = _TOOL_ICONS.get(prefix, "🔧")
    label = tool_name.replace(f"{prefix}_", "").replace("_", " ").title()
    return (f"{icon} {label}\nRequested by: {caller_mind}\n"
            f"Approve or deny it on the hive site, signed in: "
            f"{approval_url(request_id)}")


async def announce_approval(tool_name: str, caller_mind: str,
                            request_id: str) -> None:
    """Announce a request to the person who owns the mind that asked, on that
    mind's own bot, and to nobody else.

    The tools hold no bot and no chat. Which chat is that person's is the
    gateway's record, read through the shared data package; the notice is
    written onto the request, and the mind's own bot collects it from the
    gateway and sends it, because the bot is the only program holding the
    bot's key and Telegram will not let a bot write to someone who never
    opened it. When there is no chat to announce to, that is recorded on the
    request with the reason, and logged; it never falls back to another
    person's chat. The request is still waiting on the hive site.
    """
    try:
        where = await store.announcement_chat(caller_mind)
        text = approval_notice(tool_name, caller_mind, request_id)
        reason = None if where["chat_ref"] else where["reason"]
        await store.announce_request(request_id, text, reason)
        if reason:
            log.warning("HITL request %s was not announced: %s",
                        request_id, reason)
    except Exception as exc:  # noqa: BLE001 - recorded and said, never silent
        log.warning("HITL announcement failed for %s", request_id,
                    exc_info=True)
        reason = (f"the hive could not look up where to announce "
                  f"({type(exc).__name__}).")
        try:
            await store.announce_request(
                request_id, approval_notice(tool_name, caller_mind, request_id),
                reason)
        except Exception:  # noqa: BLE001
            log.warning("HITL request %s: the failure to announce could not "
                        "be recorded either", request_id, exc_info=True)


async def _unconfirm_stuck() -> None:
    """Record every notice the bot took and never reported on, past the time
    allowed, as unconfirmed, and log each where it will be seen. The mind that
    asked reads it from the record when its request ends. A failure to do so
    is logged, never swallowed quietly."""
    try:
        for row in await store.unconfirm_stuck_announcements(_now()):
            log.warning("HITL request %s: the bot took the notice for %s and "
                        "never reported whether it was sent",
                        row["id"], row["caller_mind"])
    except Exception:  # noqa: BLE001
        log.warning("HITL: could not check for notices the bot never "
                    "reported on", exc_info=True)


async def _unannounced(request_id: str, only_failed: bool = False
                       ) -> tuple[str, str] | None:
    """What is known of how the owner was told on chat about a request that
    ended without a yes: `("failed", why)` when the notice is known not to
    have gone, `("unconfirmed", why)` when it is not known either way, or None
    when they were told. Said to the mind that asked."""
    try:
        row = await store.request(request_id)
    except Exception:  # noqa: BLE001
        log.warning("HITL request %s: could not read how its announcement "
                    "went", request_id, exc_info=True)
        return None
    if row is None:
        return None
    state = row.get("announce_state")
    if state == "delivered":
        return None
    if state == "failed":
        return "failed", str(row.get("announce_detail") or
                             "no reason was recorded.")
    if state == "unconfirmed":
        return "unconfirmed", str(row.get("announce_detail") or
                                  "the bot never said whether it was sent.")
    if only_failed:
        return None
    if state == "sending":
        return "unconfirmed", ("the mind's chat bot took the notice and had "
                               "not said whether it was sent before this "
                               "ended.")
    if state == "queued":
        return "unconfirmed", ("the mind's chat bot had not collected the "
                               "notice before this ended.")
    return None
