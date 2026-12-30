"""
Hive Mind — Session manager.

Owns the gateway's sessions — the `core` schema, reached through `hive_data`
— and dispatches over HTTP to each mind's own container (its `gateway_url`),
which spawns and owns the actual Claude/Codex CLI subprocess via its harness
module. This process never spawns one itself.
"""

import asyncio
import json
import logging
import os
import hashlib
import re
import secrets
import signal
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import hive_data
from hive_data import core, sessions_ops, staff, watches
from hive_data.errors import MissingReference
from hive_data import errors as data_errors
from hive_data.rows import UNSET

from comms.dashboard import LiveFeed
from fastapi import HTTPException

from comms.config import PROJECT_DIR
from hive_logging import log_event

_TRANSCRIPT_DIR = Path.home() / ".claude" / "projects" / "-usr-src-app"

log = logging.getLogger("hive-mind.sessions")


class SenderBusy(RuntimeError):
    """A wake found its sender mid-turn. Not a failure: the wake stays owed."""


class MindCallFailed(RuntimeError):
    """A call to a mind did not complete, so its effect is not confirmed.

    Distinct from a mind that answered. `release_on_mind` returning False means
    there was nothing to release; this means nobody knows. A caller that reads
    the two alike retargets ownership over a harness that may still be running.
    """


async def _mind_is_cut_off(mind_id: str) -> bool:
    """Whether this mind's one key has been cut off (its credential row is
    revoked). A mind with no row yet is not cut off, only not known."""
    row = await core.get_mind_by_id_or_name(mind_id)
    if row is None:
        return False
    for holder in (str(row["name"] or "").strip().lower(), str(row["mind_id"] or "").strip().lower()):
        if not holder:
            continue
        credential = await core.get_credential(holder)
        if credential is not None and credential.get("revoked_at"):
            return True
    return False


class MindSpawnNotStarted(MindCallFailed):
    """Spawn was refused or never connected; no remote process was accepted.

    ``said`` is the mind's own reason when it gave one, in its words: "codex
    is not logged in" has a remedy and "refused" does not.
    """
    reason = "spawn_refused"

    def __init__(self, message: str = "The mind did not start the session", *,
                 said: str | None = None):
        self.said = said
        super().__init__(f"{message}: {said}" if said else message)


class MindUnreachable(MindSpawnNotStarted):
    reason = "mind_unreachable"


class MindSpawnFailed(RuntimeError):
    """A mind answered the spawn with something other than a started session.

    A plain RuntimeError, and deliberately not a `MindCallFailed`: every
    caller that respawns a conversation (a turn, a rotation, a switch) lets
    this through as the failure it is, where a `MindCallFailed` is caught and
    read as "carry on with what was there". Creating a session is the one
    caller that reads ``kind``:

    - ``credential``: the mind refused the gateway's credential (401).
    - ``refused``: refused before anything started (a 4xx, or the preflight's
      explicit no-start).
    - ``failed``: any other answer. The harness may be half up.

    ``said`` is the mind's own reason when it gave one.
    """

    def __init__(self, message: str, *, kind: str, said: str | None = None):
        self.kind = kind
        self.said = said
        super().__init__(f"{message}: {said}" if said else message)


class MindCreationPending(MindCallFailed):
    """Nobody knows whether the mind started this session, and it cannot be asked.

    The request may have reached the mind and nothing came back, so the mind
    may still be starting the session. The row stays, so the session is not
    lost if it did start, and is settled by what the mind later says it is
    running.
    """
    reason = "spawn_outcome_unknown"

    def __init__(self, session_id: str):
        self.session_id = session_id
        super().__init__("Session creation is not confirmed yet")


#: A row whose spawn has not been confirmed. Nothing can be said into one or
#: changed on one; it can be settled (`reconcile_creation`) and it can be
#: deleted.
_CREATION_PENDING = ("starting", "creation_unknown")
#: How long a `starting` row is a creation still in flight, which nothing
#: else settles. Three times what the spawn call may take.
_CREATION_IN_FLIGHT_S = 30.0
#: How long a mind may still be starting a session nobody heard back about.
#: The gateway stops waiting after ten seconds and the mind does not: its
#: handler runs on, and registers the session when the harness is up. Until
#: this long after the row was written, a mind that does not list the session
#: has not said the session is not coming.
_CREATION_SETTLES_AFTER_S = 120.0
#: How much of a mind's own reason travels on.
_MIND_SAID_CHARS = 300


def _what_the_mind_said(text: str) -> str | None:
    """The mind's stated reason from a refusal body, or None.

    Only the ``error`` string of a JSON object, and only so much of it: that
    field is what a mind writes for a person to read. The rest of a body is
    whatever answered, and is neither shown nor logged.
    """
    try:
        body = json.loads(text)
    except (ValueError, TypeError):
        return None
    said = body.get("error") if isinstance(body, dict) else None
    if not isinstance(said, str) or not said.strip():
        return None
    return said.strip()[:_MIND_SAID_CHARS]
_CREATION_DB_FAILURES = (
    data_errors.WriteRejected, data_errors.SchemaMismatch,
    data_errors.Unreachable, data_errors.CredentialRefused,
    data_errors.DatabaseMissing, data_errors.TimedOut,
    data_errors.NoConnectionAvailable, data_errors.TransactionAborted,
)


def _refuse_pending_creation(row: dict) -> None:
    if row.get("status") in _CREATION_PENDING:
        raise HTTPException(
            409, "This session's start was never confirmed. Delete it, or settle it "
                 "with POST /sessions/{id}/reconcile-creation.")


class MindRefusedCredential(MindCallFailed):
    """A mind answered, and rejected the credential this gateway presented.

    Its own failure, never folded into one of the shapes that mean something
    else: a mind that is down, a mind with nothing to release, a mind holding
    no live terminal, or a mind offering no models. Each of those has a
    remedy, and three of them are remedies applied to the wrong machine.
    """
    reason = "gateway_credential_refused"


class SwitchWontFit(HTTPException):
    """A switch whose new model cannot hold even the harness's own overhead
    and the mind's soul under its threshold.

    Refused before anything is torn down, so the conversation stays where it
    is. An HTTP 409 wherever it surfaces: the conversation is fine, the move
    is what cannot happen.
    """

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(status_code=409, detail=f"{reason} It stays where it is.")


class SessionGone(ValueError):
    """A session cannot be activated because there is nothing there to activate.

    A `ValueError` subclass so every caller that already catches one is
    unchanged, and its own type so the HTTP route can answer which kind of
    gone it is. A bare 500 reads as "this gateway is broken" — a client that
    believes that retries the same dead id forever, which is precisely what
    the health app did for a month against a conversation that had rotated
    away under it.
    """


class SessionNotFound(SessionGone):
    """No row by that id. 404: there never was, or it was deleted."""


class SessionClosed(SessionGone):
    """The row is retired. 410: it existed, and a successor may carry it on."""


# ---------------------------------------------------------------------------
# Subprocess stderr drain — logs stderr lines at WARNING
# ---------------------------------------------------------------------------

async def _drain_stderr(proc: Any, session_id: str) -> None:
    """Read subprocess stderr line by line and log each non-empty line at WARNING.

    No-op if proc.stderr is None (e.g. SDK-based minds or stderr not piped).
    """
    if proc.stderr is None:
        return
    async for err_line in proc.stderr:
        err_text = err_line.decode().strip()
        if err_text:
            log.warning("subprocess stderr: session=%s line=%s", session_id, err_text[:200])


# ---------------------------------------------------------------------------
# Memory helpers — run in executor (synchronous neo4j/requests calls)
# ---------------------------------------------------------------------------

def _fetch_memories_sync(query: str, mind_id: str) -> str | None:
    """Retrieve relevant memories for context seeding. Non-fatal."""
    try:
        import json
        import sys
        agents_path = str(PROJECT_DIR / "agents")
        if agents_path not in sys.path:
            sys.path.insert(0, agents_path)
        from memory import memory_retrieve  # noqa: PLC0415
        data = json.loads(memory_retrieve(query=query, k=5, mind_id=mind_id))
        memories = data.get("memories", [])
        if not memories:
            return None
        lines = ["<context from memory>"]
        for m in memories:
            lines.append(f"- {m['content']}")
        lines.append("</context from memory>")
        return "\n".join(lines)
    except Exception:
        return None





#: The zone a message is stamped in when the install names none. This host's
#: own; an installed hive sets `TZ` from the machine it runs on.
DEFAULT_TIMEZONE = "America/Chicago"


def _local_zone() -> ZoneInfo:
    """The zone every message is stamped in: `TZ`, else the default.

    A blank `TZ` is unset rather than a zone — compose renders `TZ: ${TZ}`
    as an empty string on a host that exports none — and an unknown one is
    logged and passed over, because this runs on every message and a zone
    that raised would fail them all.
    """
    name = os.environ.get("TZ", "").strip()
    if name:
        try:
            return ZoneInfo(name)
        except (ValueError, KeyError, OSError):
            log.warning("TZ=%r names no known zone; stamping in %s",
                        name, DEFAULT_TIMEZONE)
    return ZoneInfo(DEFAULT_TIMEZONE)


_MCP_CONTAINER = PROJECT_DIR / ".mcp.container.json"
MCP_CONFIG = str(_MCP_CONTAINER if _MCP_CONTAINER.exists() else PROJECT_DIR / ".mcp.json")
_SPECS_DIR = PROJECT_DIR / "specs"

# Friendly names for known project paths granted via --allowedDirectory
# Populated from env vars — no hardcoded host paths
_PROJECT_DIR_NAMES: dict[str, str] = {}
if os.environ.get("HOST_MCP_DIR"):
    _PROJECT_DIR_NAMES[os.environ["HOST_MCP_DIR"]] = "Hivemind MCP"
if os.environ.get("HOST_SPARK_DIR"):
    _PROJECT_DIR_NAMES[os.environ["HOST_SPARK_DIR"]] = "Spark to Bloom"


# ---------------------------------------------------------------------------
# The rows, as this module and every caller of it speak them
# ---------------------------------------------------------------------------
# The schema is `hive_data`'s `core.sql`; nothing here creates or migrates a
# table. A row is handed to every caller under the schema's own column names
# (`conversation_id`, `surface`, `surface_id`, `opening_line`), which are the
# names the wire speaks too.
# Real booleans in Postgres, integers on the wire since the day they were
# SQLite columns. Handed back as 0/1 so a client comparing with 1 is unchanged.
_FLAGS = ("terminal_held", "context_has_images")
# A conversation nobody can type into any more.
_RETIRED = ("closed", "suspended", *_CREATION_PENDING)


def _session_row(row: dict | None) -> dict | None:
    """A `core.sessions` row as this module's callers read it."""
    if row is None:
        return None
    session = dict(row)
    for flag in _FLAGS:
        if session.get(flag) is not None:
            session[flag] = int(bool(session[flag]))
    return session


class _TurnAnswer:
    """The text a turn will be saved as, gathered from its assistant frames.

    Most harnesses send each message once and the saved copy is their words
    run together, as it always was. A dsh mind (`dsh=True`) sends each finished
    message as it happens and then its turn report's text again as a closing
    frame, and the report holds only the last message of the turn. So its
    messages are saved each once, in order with a blank line between, and the
    closing frame is left out exactly when the message just before it already
    said the same words. A turn with no messages (an older runner, or one that
    said nothing) has nothing to be a repeat of, so the closing frame, with its
    note about how the turn ended, is kept.
    """

    def __init__(self, dsh: bool = False) -> None:
        self.dsh = dsh
        self.pieces: list[str] = []
        self._report_text: str | None = None

    def expect_report(self, report: dict | None) -> None:
        """The turn report arrived: the next assistant frame is its closing text."""
        if self.dsh:
            self._report_text = str((report or {}).get("text") or "")

    def add(self, text: str) -> None:
        closing, self._report_text = self._report_text, None
        if (closing is not None and self.pieces and closing.strip()
                and self.pieces[-1].strip() == text.strip()):
            return
        self.pieces.append(text)

    def text(self) -> str:
        return ("\n\n" if self.dsh else "").join(self.pieces)


#: The stop key for a message the mind never took, followed by the id of its
#: row. A turn the mind took and then died on is keyed `t` and that id, so
#: the two are told apart by the stop kept for the row.
NEVER_TOOK_KEY = "n"


def _is_wake_text(content: str | None) -> bool:
    """Whether a message is a wake the gateway delivered, by its own opening."""
    return str(content or "").startswith("[wake]")


def _telegram_chat(row: dict | None) -> int | None:
    """The Telegram chat a conversation is on, or None when it is on none.

    The surface decides, never the shape of the id: a Discord channel id is
    an integer too, and one handed to a Telegram bot is retried for hours.
    """
    if str((row or {}).get("surface") or "").split(":", 1)[0] != "telegram":
        return None
    try:
        return int(row.get("surface_id"))
    except (TypeError, ValueError):
        return None


_FINISH_CAPABILITY = re.compile(r"finish capability: [0-9a-f]{64}")
_CAPABILITY_WITHHELD = "finish capability: (withheld from the record)"


def _without_capability(content: str) -> str:
    """A wake as the record and the observers' feed show it.

    The capability that ends a watch goes to the mind in the turn it is woken
    with and nowhere else: the ledger is readable through the history route
    by any caller of the same mind, and the live feed by anyone watching the
    session. Requirement 7 says no other conversation can end the watch, so
    the one place the secret travels is the turn handed to its owner.
    """
    return _FINISH_CAPABILITY.sub(_CAPABILITY_WITHHELD, content)


def _storable(value: Any) -> Any:
    """Text Postgres will take. A NUL character is refused by a `text`
    column where SQLite stored it, and conversation text carries raw tool
    output that can contain one: refused, the whole unit rolls back - a turn
    missing from the ledger, a handover that never lands and is retried every
    turn. Shown as the replacement character instead, so nothing is lost
    silently and nothing is refused."""
    if isinstance(value, str) and "\x00" in value:
        return value.replace("\x00", "\ufffd")
    return value


async def _update_session(session_id: str, *, unit: Any = None, **fields: Any) -> int:
    """Set columns on one row, named as this module names them.

    Returns how many rows changed, which is the answer to "is that session
    still there".
    """
    columns = {}
    for name, value in fields.items():
        if name in _FLAGS and value is not None:
            value = bool(value)
        value = _storable(value)
        columns[name] = value
    result = await core.update_session(session_id, unit=unit, **columns)
    return result["rows"]


async def _atomically(work: Any) -> Any:
    """Run ``work(unit)`` inside one unit of work, on a task of its own.

    A unit refuses to open with an async generator anywhere on the stack,
    and `send_message` is one: every write it makes - the ledger, the
    re-send stamp, a rotation - sits beneath it. The guard exists so that a
    transaction is never held across a yield to the caller. Here it is not:
    the unit opens, writes and commits inside the task, and the task is
    awaited to completion before anything yields again. Cancelling the
    awaiting coroutine cancels the task, which rolls the unit back.
    """
    async def _run() -> Any:
        async with hive_data.transaction() as unit:
            return await work(unit)

    return await asyncio.create_task(_run())


async def _bind_created_if_unchanged(unit, surface, client_ref, session_id, prior_id):
    """Publish by compare-and-set; never overwrite a newer surface selection.

    An absent key is arbitrated by INSERT ON CONFLICT, not a lock on a
    nonexistent row. A present predecessor is only an expected value: it is
    never restored or resurrected. Same-id ABA needs a binding generation and
    is outside this narrow operation.

    A predecessor that was deleted while the mind was starting took its
    binding with it, and that is nobody choosing something newer: the key is
    absent, and is taken the way an absent key is.
    """
    absent = ('INSERT INTO core.active_sessions (client_type, client_ref, session_id) '
              'VALUES ($1,$2,$3) ON CONFLICT (client_type,client_ref) DO NOTHING')
    if prior_id is None:
        return await unit.execute(absent, surface, client_ref, session_id)
    bound = await unit.execute(
        'UPDATE core.active_sessions SET session_id=$3 WHERE client_type=$1 '
        'AND client_ref=$2 AND session_id=$4', surface, client_ref, session_id, prior_id)
    if bound["rows"]:
        return bound
    return await unit.execute(absent, surface, client_ref, session_id)


def _mind_view(row: dict | None) -> dict | None:
    """A mind's registration as the gateway reads it: keyed ``id``.

    The credential is not in it - `core` withholds `session_token` from
    every read but the one that asks for it by name.
    """
    if row is None:
        return None
    mind = dict(row)
    mind["id"] = mind.pop("mind_id")
    return mind


# The owner type a conversation carries while a browser tile hosts it. One of
# `_ADOPTABLE_SURFACES`, so a chat's picker still offers it back.
TERMINAL_SURFACE = "terminal"

# Armed is armed. The flag once had two values because a chat rotation
# retired the row for a successor while a terminal rotation kept it, and a
# staged terminal read as merely "armed" would have been retired — now every
# surface rotates in place, so there is one state and one mechanism. What
# still differs is who fires the swap, and that is read off the pane hold
# rather than off this flag: a conversation a pane holds is swapped only by
# the pane's own typed turn, because a chat process answering it would
# respawn the pane under a user mid-keystroke.
ROTATION_ARMED = 1

# A tile's name has to fit on a tab and in a Telegram button; the store this
# replaced capped it at the same length, so no existing name is truncated by
# the move.
MAX_SESSION_NAME_CHARS = 40

# The most a handover may weigh, in bytes. The same ceiling a terminal
# rotation's seed is trimmed to, because a handover travels the same way.
HANDOVER_MAX_BYTES = 120_000

# A tile colour is a free hex value picked in the browser, and it is assigned
# straight into a style attribute on the way back out. Validated here rather
# than at the surface that happens to be asking: the check used to live in the
# browser terminal's own route, which is the route this replaces, and a check
# that dies with the code path it guarded was never guarding the value.
_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{3,8}$")


def normalised_name(name: str | None) -> str | None:
    """A conversation's name as the row stores it, or ``None`` for no name.

    One function for both writes that can set one — creating a conversation
    and renaming it. The trim, the cap and the empty-means-none rule were an
    inline expression in `set_session_name` while a rename was the only way a
    name could arrive; a second caller copying that expression is how the two
    drift until a name set at creation is stored at a length a rename would
    have cut, and no test fails.

    The text is laundered here rather than left to the insert, because a name
    is a label and losing one must never cost the conversation it labels —
    the same rule the broker states where it names a standing wake. Two
    characters would otherwise cost it: a NUL, which a `text` column refuses,
    and an unpaired surrogate, which no UTF-8 encoder will take. The rename
    path survives both because `_update_session` launders through `_storable`
    and the write is its own; a name given at creation rides the same unit of
    work as the session row and its surface binding, so either one would roll
    back the whole create and answer as though the mind were unreachable.
    """
    if name is None:
        return None
    # `errors="replace"` rather than a wider `_storable`: that helper carries
    # every text column in this module, turn content included, and a lone
    # surrogate there is a different question from one in a forty-character
    # label.
    trimmed = name.strip()[:MAX_SESSION_NAME_CHARS]
    storable = _storable(trimmed).encode("utf-8", errors="replace").decode("utf-8")
    return storable or None


def validated_color(color: str | None) -> str | None:
    """A tile colour as the row stores it, or ``ValueError``.

    Exactly the rule the rename write has always applied, in one place now
    that creation applies it too: a value that is sent and not empty is
    matched as sent, so `" #fff"` is refused rather than quietly trimmed into
    a colour. Not quite every form of it — a regex `$` matches before a
    trailing newline as well, so `"#fff\n"` is accepted and stored stripped.
    Left as it is deliberately: it is what every colour on this hive was
    stored by, and tightening it here would refuse a value some tile already
    holds. An empty string is not a colour, it is the absence of one — which
    is how a colour is cleared.
    """
    if color is None:
        return None
    if color and not _COLOR_RE.match(color):
        raise ValueError("color must be a hex value")
    return color.strip() or None


def effort_levels_of(model_row: dict | None) -> list[str]:
    """The effort levels a mind's model row declares; empty means none."""
    levels = (model_row or {}).get("effort_levels")
    if not isinstance(levels, list):
        return []
    return [str(level) for level in levels if isinstance(level, str) and level]


def normalise_harness(value: str | None) -> str:
    """A harness as the bare name every caller speaks: claude, codex, dsh.

    The broker row holds the mind's adapter module (`claude_cli`,
    `codex_cli`, `dsh_cli`) because that is what a mind registers; a
    conversation, a spawn and a command all name the harness itself.
    """
    return str(value or "").strip().lower().split("_", 1)[0]


#: Harnesses that hand the system prompt to ``execve`` as one argument, and so
#: are bound by the kernel's per-argument ceiling rather than by the model's
#: context window alone. Claude takes ``--append-system-prompt`` on argv; codex
#: passes the prompt on stdin and in a seed file, dsh holds it in a state dict,
#: and neither can hit that limit.
ARGV_BOUND_HARNESSES = frozenset({"claude"})


def harness_is_argv_bound(harness: str | None) -> bool:
    """Whether this harness's prompt has to survive ``execve`` as one argument."""
    return normalise_harness(harness) in ARGV_BOUND_HARNESSES


# The error code every adapter reports for a turn that hit its model's
# context limit, whatever the harness or provider called it.
CONTEXT_WINDOW_EXCEEDED = "CONTEXT_WINDOW_EXCEEDED"
# The outcome a goal run reports when the rotation check asked it to stop
# after a round so the conversation can be replaced under it.
ROTATION_NEEDED = "rotation_needed"
# How many characters of opening text are taken for a token when a
# conversation's size is estimated before its first turn has been measured.
ESTIMATED_CHARS_PER_TOKEN = 4
# A harness's own overhead — system prompt, tool definitions, project
# instructions — in tokens, used until this hive has measured one for a mind,
# harness and model. Taken from the first measured reports on record after a
# switch that opened on an empty handover, a 33-character message and a soul
# of 80 to 780 tokens: claude 42,280 and 42,519 (haiku 4.5), dsh 18,873 and
# 19,237 (haiku 4.5), codex 9,335 (gpt-5.6-luna, 780 of them soul). Rounded
# up to the next thousand after the soul; a harness not listed takes the
# largest.
DEFAULT_HARNESS_OVERHEAD_TOKENS = {"claude": 43_000, "dsh": 20_000, "codex": 9_000}
# What opened a conversation: a browser pane's interactive harness, handed
# its opening as a user turn alone, or a chat process, which also takes the
# composed prompt.
PANE, PROCESS = "pane", "process"


def measured_surface(reported: str | None) -> str | None:
    """The surface a context report measured, as overhead is keyed: a pane
    for ``terminal`` (what every pane's harness is stamped with), a process
    for any surface a chat process serves, and None for a report that names
    none — or ``local``, a harness nobody here opened — which teaches
    nothing."""
    value = (reported or "").strip().lower()
    if not value or value == "local":
        return None
    return PANE if value == "terminal" else PROCESS
# "Leave this column as it is", where None would write NULL.
_KEEP = object()
# The least a seed is rendered at. A budget of nothing reads as "no budget"
# to the mind's renderer, which then renders at its ceiling.
SEED_MIN_BYTES = 1_024
# How much of one tool call's input the failed-turn ledger quotes.
_TOOL_INPUT_CHARS = 300


def _positive_int(value: Any) -> int | None:
    """``value`` as a positive int, or None for anything else."""
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _nonnegative_int(value: Any) -> int | None:
    """An explicitly reported zero is known; negatives and invalid values are not."""
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def opening_room_bytes(threshold: Any, window: Any = None, overhead: int = 0) -> int | None:
    """The bytes a fresh conversation's own text may fill, or None when
    nothing about its model's size is known.

    The room is the threshold of the model taking the conversation — or,
    where nobody knows it, half that model's window — less what the harness
    itself puts in front of the conversation, at four bytes a token. Never
    below nothing.
    """
    room = _nonnegative_int(threshold)
    if room is None:
        half = (_positive_int(window) or 0) // 2
        room = half or None
    if room is None:
        return None
    return max(0, room - max(0, int(overhead or 0))) * 4


def seed_budget_bytes(
    threshold: Any, window: Any = None, system_prompt_blocks: str = "",
    message: str = "", overhead: int = 0,
) -> int:
    """How much carried text a fresh conversation may open on.

    The seed, the system prompt it rides beside, the message it opens with
    and the harness's own overhead must together sit under the threshold of
    the model taking the conversation — a seed that fills a small model's
    window rotates its successor on the first turn, or overflows it
    outright. So the seed's room is what `opening_room_bytes` leaves less the
    other two, never past the ceiling one opening turn can be delivered at,
    and with neither threshold nor window known, the ceiling.
    """
    fixed = len((system_prompt_blocks or "").encode("utf-8")) + len(
        (message or "").encode("utf-8")
    )
    room = opening_room_bytes(threshold, window, overhead)
    if room is None:
        return max(SEED_MIN_BYTES, HANDOVER_MAX_BYTES - fixed)
    return max(SEED_MIN_BYTES, min(HANDOVER_MAX_BYTES, room - fixed))


def completed_tool_calls(events: list[dict]) -> list[str]:
    """The tool calls a turn's events show as having run, one line each.

    A call has run when its result came back: Claude's stream pairs a
    ``tool_use`` block with a ``tool_result`` naming its id, and codex reports
    a finished item on its observer frame. A call with no result may or may
    not have done anything, and listing it as done would tell the next
    conversation to skip work that never happened.
    """
    calls: dict[str, str] = {}
    order: list[str] = []
    done: list[str] = []
    for event in events:
        kind = event.get("type")
        content = (event.get("message") or {}).get("content")
        if kind == "assistant" and isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    payload = json.dumps(block.get("input"), sort_keys=True)
                    if len(payload) > _TOOL_INPUT_CHARS:
                        payload = payload[:_TOOL_INPUT_CHARS] + "…"
                    calls[str(block.get("id"))] = f"{block.get('name')} {payload}"
                    order.append(str(block.get("id")))
        elif kind == "user" and isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    tool_id = str(block.get("tool_use_id"))
                    if tool_id in calls and tool_id not in done:
                        done.append(tool_id)
        elif kind == "codex_event":
            raw = event.get("event") or {}
            item = raw.get("item") or {}
            if raw.get("type") == "item.completed" and item.get("type") in (
                "command_execution", "mcp_tool_call", "file_change", "web_search",
            ):
                detail = item.get("command") or item.get("tool") or item.get("changes") or ""
                text = json.dumps(detail, sort_keys=True) if not isinstance(detail, str) else detail
                if len(text) > _TOOL_INPUT_CHARS:
                    text = text[:_TOOL_INPUT_CHARS] + "…"
                done.append(f"codex:{len(done)}")
                calls[done[-1]] = f"{item.get('type')} {text}"
    return [calls[tool_id] for tool_id in done]


def failed_turn_note(tool_calls: list[str], traffic: Any = None) -> str:
    """What a conversation replacing an overflowed one is told about the turn.

    The message is re-sent after this, so the note's job is the part the
    message cannot say: what the failed attempt already did.

    Only Claude's stream and codex's observer frames itemise calls. A
    harness that reports only a tally (dsh's ``traffic``) gets the tally,
    and one reporting neither gets no claim at all — "no tool calls ran" said
    of a turn nobody could see into would have the work done twice.
    """
    lines = [
        "<failed-turn>",
        "The previous conversation ran out of context while answering the "
        "message that follows, so it was replaced by this one and the "
        "message re-sent.",
    ]
    if tool_calls:
        lines.append(
            "These tool calls from that attempt already ran. They are done; "
            "do not run them again:"
        )
        lines.extend(f"- {call} (done)" for call in tool_calls)
    elif isinstance(traffic, dict) and _positive_int(traffic.get("succeeded")):
        lines.append(
            f"That attempt completed {int(traffic['succeeded'])} tool call(s) that "
            "are not itemised here. Check what they changed before doing it again."
        )
    elif isinstance(traffic, dict) and traffic.get("emitted") == 0:
        lines.append("That attempt ran no tool calls.")
    lines.append("</failed-turn>")
    return "\n".join(lines)


def _notice_event(text: str) -> dict:
    """A notice to the operator, shaped as assistant text every surface shows."""
    return {
        "type": "assistant",
        "notice": True,
        "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
    }


class SessionManager:
    # Idle interval after which the observer event stream emits a ping.
    # Must stay under intermediary idle timeouts (Cloudflare ~100s).
    EVENT_HEARTBEAT_SECONDS = 20.0
    # How often the live feed drops its per-conversation text buffers for
    # sessions that have finished. Nothing else runs on a timer here: a
    # session ends when somebody ends it, never because it went quiet.
    DASHBOARD_SWEEP_INTERVAL_SECONDS = 3600.0
    # How long a stored carry-forward stays applicable. Long enough that the
    # case it exists for — a pane that died before its first turn, recovered
    # whenever the user next opens a tile — is comfortably covered; short
    # enough that a seed whose clearing signal was lost cannot resurface on
    # top of a conversation that has moved on. See get_carry_forward.
    CARRY_FORWARD_TTL_SECONDS = 7 * 86400
    # The longest a rotation hook spends composing before it arms: what an
    # arm naming no conversation, and no start time, is held to.
    ARM_COMPOSITION_SECONDS = 15 * 60

    def __init__(self):
        # Last name seen per mind, so a read failure does not lose it.
        #: What is wrong with the remembered-names file, in words, until a save
        #: works again; told to every mind whose session opens meanwhile.
        self._names_file_problem: str = ""
        self._known_mind_names: dict[str, str] = self._load_known_mind_names()
        self._procs: dict[str, Any] = {}  # Process (Ada/CLI) or dict (Nagatha/SDK)
        self._mind_ids: dict[str, str] = {}  # session_id -> mind_id
        self._rc_procs: dict[str, asyncio.subprocess.Process] = {}  # RC subprocesses
        self._locks: dict[str, asyncio.Lock] = {}
        #: Sessions whose turn in flight somebody asked to stop (story 1058).
        #: Set by `interrupt_session` before it calls the mind, taken by the
        #: turn when its stream ends, so a stop asked for is told apart from a
        #: stream that broke. Cleared when the next turn takes the lock.
        self._interrupts_asked: dict[str, int] = {}
        #: Sessions whose last stop request was answered nothing_running with
        #: the pass's ending not yet read: the requests stand unconfirmed
        #: until the stream says which ending it is — a result or a
        #: replacement consumes them as the stop they were asked for, a
        #: stream that ends with no result takes them back (story 1058, PR
        #: 501 Major 1's codex window). Counted, so two deferrals are two
        #: take-backs. Cleared when the next turn takes the lock.
        self._interrupts_unconfirmed: dict[str, int] = {}
        #: Sessions whose turn has had a pass ending read off its stream. A
        #: stop asked from there is a stop of the turn between its passes —
        #: the replacement gap, where a per-turn mind runs no process and
        #: answers nothing_running — and the pass boundary must still hear it
        #: (PR 501 Major 1). Cleared when the next turn takes the lock, with
        #: the requests it guards.
        self._turn_result_seen: dict[str, bool] = {}
        #: Stop requests whose answer from the mind has not come back yet.
        #: A turn whose stream ends meanwhile waits for them, so a mind that
        #: died on its own as somebody pressed stop is not shown as a stop.
        self._interrupts_settling: dict[str, list[asyncio.Event]] = {}
        self._observer_queues: dict[str, set[asyncio.Queue]] = {}
        #: The hive-wide live view a dashboard reads. Text only, sequenced,
        #: and with an explicit notion of which conversations are producing —
        #: none of which the per-session observer stream provides.
        self.dashboard = LiveFeed()
        self._dashboard_sweep_task: asyncio.Task | None = None
        self._wake_sweep_task: asyncio.Task | None = None
        self._rechecking: set[str] = set()
        #: Wake deliveries in flight, held so they are not collected mid-turn.
        self._wake_tasks: set[asyncio.Task] = set()
        #: When this process began. A turn that began before it and has no
        #: ending was cut off by the restart, which is a turn that died.
        self._started_at = time.time()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    async def start(self):
        """Settle what a previous process left behind, and start the sweep.

        Opens nothing: the store is `hive_data`'s pool, which the process
        opens once in its lifespan before this runs. Called with no pool
        open, the first statement here says so.
        """
        # Give every row from before the harness column its mind's harness.
        await self._backfill_harness()
        # Backfill: every session owns a conversation id. Rows created before
        # the id was minted at session creation may still be blank — those are
        # sessions that never finished a turn, so there is no conversation on
        # disk to lose. Give them one now rather than leaving a hole any
        # attach would have to invent its way around.
        await sessions_ops.mint_missing_conversation_ids()
        # Mark any previously "running" sessions as idle (stale from crash)
        await core.reconcile_session_status(was="running", now="idle")
        self._dashboard_sweep_task = asyncio.create_task(self._dashboard_sweep_loop())
        # Settle the wakes a previous process left half-delivered, then keep
        # the slow check running. The first pass is a task of its own: it can
        # deliver turns, and a start must not wait on a model.
        await watches.release_stale_claims(time.time() + 1)
        await watches.reset_open_turns()
        self._wake_sweep_task = asyncio.create_task(self._wake_sweep_loop())
        log.info("Session manager started")

    async def _backfill_harness(self) -> None:
        """Give every row from before the harness column its mind's harness.

        Settled from each mind's registration, never re-derived later from a
        default that may have changed under a live conversation. A row whose
        mind is not registered stays NULL.
        """
        for mind in await core.list_minds():
            name = normalise_harness(mind.get("harness"))
            if name:
                await core.backfill_session_harness(
                    mind_id=mind["mind_id"], harness=name
                )

    async def shutdown(self):
        """Stop gateway-owned processes; Minds retain their conversations.

        Remote harnesses and tmux panes belong to Minds. Deleting them when
        the gateway restarts interrupts a terminal and defeats rename recovery.
        Explicit close/suspend still releases them through the normal routes.
        """
        if self._dashboard_sweep_task:
            self._dashboard_sweep_task.cancel()
            self._dashboard_sweep_task = None
        if self._wake_sweep_task:
            self._wake_sweep_task.cancel()
            self._wake_sweep_task = None
        # Kill RC subprocesses that may not have a corresponding main process
        for sid in list(self._rc_procs):
            await self.kill_rc_process(sid)
        self._procs.clear()
        self._mind_ids.clear()
        log.info("Session manager shut down")

    async def _dashboard_sweep_loop(self):
        """Periodically drop live-feed buffers for conversations that ended.

        `forget` covers the sessions somebody closed; this covers the far
        commoner case of one that simply finished, which otherwise
        accumulates for the life of the process.
        """
        while True:
            try:
                self.dashboard.sweep()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Dashboard sweep failed")
            await asyncio.sleep(self.DASHBOARD_SWEEP_INTERVAL_SECONDS)

    # ------------------------------------------------------------------
    # Wakes (feature 2.1): a stop of a watched session wakes its watcher
    # ------------------------------------------------------------------
    #: The slow check. Minutes, not seconds: it is the backstop for a wake the
    #: event path lost, never the mechanism, and with nothing owed a pass
    #: costs a few queries and no model turn.
    WAKE_SWEEP_INTERVAL_SECONDS = 300.0
    #: A claim older than this belongs to a delivery that never finished.
    WAKE_CLAIM_STALE_SECONDS = 600.0
    #: Once a terminal sender is found mid-turn, when to look again.
    TERMINAL_RECHECK_SECONDS = 100.0

    @staticmethod
    def _capability_digest(capability: str) -> bytes:
        return hashlib.sha256(capability.encode("utf-8")).digest()

    async def _watch_capability(self, watched_id: str, sender_id: str) -> str:
        """The capability that alone can mark this watch finished.

        Derived from a secret this gateway keeps, not drawn at random, so it
        can be handed to the owning conversation again: inside the wake that
        conversation is woken with, which no other conversation receives.
        A sender that rotated, and lost it with its context, gets it back
        with its next wake. Only its digest is stored with the watch.
        """
        import hmac
        stored = await core.put_auth_setting_if_absent(
            "watch_capability_secret", secrets.token_hex(32))
        secret = str((stored.get("row") or {}).get("value") or "")
        return hmac.new(secret.encode(), f"{watched_id}:{sender_id}".encode(),
                        hashlib.sha256).hexdigest()

    async def ask_watch(
        self, watched: dict, sender: dict, task: str, *,
        capability: str | None = None, armed_after: int | None = None,
    ) -> dict:
        """Ask to be woken at every stop of ``watched``, as ``sender``.

        Returns the watch and, only on the call that created it, the
        capability that alone can mark it finished: the gateway keeps its
        digest, so the value cannot be read back by another conversation of
        the same mind, which shares the credential and not this. A repeat
        ask presenting the capability may change the task; one that does not
        leaves the watch as it was.

        ``armed_after`` arms the watch at once, for a task briefed before
        the watch existed. Without it the watch stays unarmed until the
        brief's own turn starts, so a turn already running cannot wake it.
        """
        fresh = await self._watch_capability(watched["id"], sender["id"])
        row = await watches.ask(
            watched["id"], sender["id"], task, self._capability_digest(fresh),
            presented=self._capability_digest(capability) if capability else None,
        )
        if armed_after is not None:
            await watches.arm(watched["id"], sender["id"], armed_after)
            row = {**row, "armed": True}
        result = {k: v for k, v in row.items() if k != "created"}
        if row["created"]:
            result["capability"] = fresh
        return result

    async def armed_after_now(self, session_id: str) -> int:
        """Where a watch asked for after the fact starts counting stops.

        A turn running right now must still wake it, so a chat turn that is
        mid-flight (its user row written, its answer not) is counted from
        before that row; otherwise from the newest turn.
        """
        newest = await core.latest_turn(session_id)
        if newest is None:
            return 0
        lock = self._locks.get(session_id)
        if lock is not None and lock.locked() and newest["role"] != "assistant":
            return newest["id"] - 1
        return newest["id"]

    async def finish_watch(
        self, watched_id: str, sender_id: str, capability: str,
    ) -> str:
        """The owner says it is done with that session: `finished`, `absent`
        or `refused`. Discards wakes still waiting for it."""
        return await watches.finish(
            watched_id, sender_id, self._capability_digest(capability))

    async def watches_held_by(self, sender_id: str) -> list[dict]:
        return await watches.held_by(sender_id)

    async def latest_answer(self, session_id: str) -> dict | None:
        """What the briefed session said at the end of its newest turn.

        From the stored record, so it survives a restart of this gateway and
        a rotation of the asker. Never a partial answer: a session that is
        mid-turn says so and returns nothing else, and a turn that died
        returns no text rather than an older turn's.
        """
        row = await self._get_row(session_id)
        if not row:
            return None
        sid = row["id"]
        lock = self._locks.get(sid)
        if (lock is not None and lock.locked()) or await self._terminal_turn_open(sid, row):
            return {"session_id": sid, "state": "working", "outcome": None,
                    "answer": None, "stop_key": None, "stopped_at": None}
        stop = await watches.latest_stop(sid)
        if stop is None:
            # Nothing recorded as a stop: a session older than this record, or
            # one whose terminal never reported. The newest stored reply is
            # the best answer there is, and it says it is unverified.
            last = await core.latest_turn(sid, role="assistant")
            return {"session_id": sid, "state": "idle", "outcome": "unknown",
                    "answer": last["content"] if last else None,
                    "stop_key": None,
                    "stopped_at": last["created_at"] if last else None}
        answer = None
        if stop["outcome"] == "ended":
            turn_id = stop["answer_turn_id"] or stop["turn_id"]
            turn = await watches.turn_row(sid, turn_id) if turn_id else None
            if turn is not None and turn["role"] == "assistant":
                answer = turn["content"]
        return {"session_id": sid, "state": "idle", "outcome": stop["outcome"],
                "answer": answer, "stop_key": stop["stop_key"],
                "stopped_at": stop["stopped_at"]}

    async def _terminal_turn_open(self, session_id: str, row: dict | None = None) -> bool:
        """Whether a turn taken in a terminal pane is still running.

        A pane never says its turn ended, so the live feed infers it from
        silence. The mind's own Stop hook does say, through the context it
        reports: a report later than the last block, on a conversation the
        feed calls quiet, is the turn over. A size estimated when the
        conversation opened is not a Stop report.
        """
        state = self.dashboard.state(session_id)
        if not state.get("generating"):
            return False
        row = row or await self._get_row(session_id)
        observed = (row or {}).get("context_observed_at")
        last = state.get("last_block_at")
        if (state.get("quiet") and observed is not None and last is not None
                and (row or {}).get("context_kind") != "estimated"
                and float(observed) >= float(last) - 5.0):
            return False
        return True

    async def mind_idle_state(self, mind_id: str, *, since: float | None = None) -> dict:
        """What a mind would lose if its container went down now.

        `mid_turn` names the conversations of the mind that are producing; the
        gateway's own answer, the same one that holds a wake for a busy
        sender. `owed` counts wakes waiting for the mind, and
        `delivered_since` lists wakes handed to it after `since`, which a
        restart in that window may have cut off. Read only.
        """
        mid_turn = []
        for row in await sessions_ops.find_sessions(
                mind_id=mind_id, statuses_excluded=_RETIRED):
            if await self._sender_busy(row["id"]):
                mid_turn.append(row["id"])
        wakes = await watches.wake_state(mind_id, since=since)
        return {"mind_id": mind_id, "mid_turn": mid_turn, "owed": wakes["owed"],
                "delivered_since": wakes["delivered_since"]}

    async def _sender_busy(self, sender_id: str) -> bool:
        lock = self._locks.get(sender_id)
        if lock is not None and lock.locked():
            return True
        return await self._terminal_turn_open(sender_id)

    def _spawn_wake_task(self, coroutine: Any) -> None:
        task = asyncio.create_task(coroutine)
        self._wake_tasks.add(task)
        task.add_done_callback(self._wake_tasks.discard)

    async def _record_stop(
        self, session_id: str, stop_key: str, outcome: str, *, wake: bool,
        turn_id: int | None, answer_turn_id: int | None = None,
        unit: Any = None,
    ) -> list[str]:
        """Record a stop and who it owes a wake. Never raises: a stop that
        cannot be recorded is found again by the slow check."""
        try:
            return await watches.record_stop(
                session_id, stop_key, outcome, wake=wake, turn_id=turn_id,
                answer_turn_id=answer_turn_id, unit=unit)
        except MissingReference:
            # The session was ended: a kill takes no turn lock, and an ended
            # session sends no wake for its ending.
            return []
        except Exception:
            log.exception("could not record the stop of %s", session_id)
            return []

    def _wake(self, senders: list[str]) -> None:
        for sender in dict.fromkeys(senders):
            self._spawn_wake_task(self._deliver_wakes(sender))

    def _wake_when_idle(self, session_id: str) -> None:
        """Deliver what is held for this session once its turn lock is free.

        Called from inside the turn that is ending, where the lock is still
        held: a delivery attempted at once would find its sender busy and
        give up until the slow check. Waiting on the lock itself is exact.
        """
        async def later() -> None:
            lock = self._locks.get(session_id)
            if lock is not None:
                async with lock:
                    pass
            await self._deliver_wakes(session_id)

        self._spawn_wake_task(later())

    def run_detached(self, coroutine: Any) -> None:
        """Run work with no reader, kept alive until it ends."""
        self._spawn_wake_task(coroutine)

    async def _wake_text(self, claimed: list[dict]) -> str:
        """One message naming every stopped task. It carries no answer.

        It does carry, for each task, the capability for marking it finished:
        this turn is delivered to the owning conversation and to nobody else,
        and a conversation whose context rotated away from the first one
        needs it again.
        """
        lines = []
        for wake in claimed:
            # Plain words for the watcher: a stop somebody asked for is
            # told as one, never as a turn that merely ended or a mind
            # that died (story 1068).
            what = {"died": "died",
                    "stopped": "was stopped on request"}.get(
                wake["outcome"], "ended its turn")
            capability = await self._watch_capability(
                wake["watched_session_id"], wake["sender_session_id"])
            lines.append(
                f"- Session {wake['watched_session_id']} {what}. "
                f"Task: {wake['task']} (finish capability: {capability})")
        head = ("A session you are watching stopped." if len(lines) == 1 else
                f"{len(lines)} sessions you are watching stopped.")
        return (
            f"[wake] {head}\n" + "\n".join(lines) + "\n\n"
            "This is not a message to reply to and it carries no answer. "
            "Fetch the latest answer from the gateway "
            "(GET /sessions/<session id>/answer), then either brief that "
            "session again with a real new instruction, or mark the task "
            "finished. Do not send an acknowledgment.")

    async def _deliver_wakes(self, sender_id: str) -> None:
        """Hand a sender everything it is owed, as one turn, if it is idle.

        Idle is checked, then the wakes are claimed in one statement, then
        the turn is sent; `send_message` re-checks the lock with no await
        between the check and taking it, so a turn that began in the gap
        makes this a no-op rather than a second queued turn. A wake that
        could not be handed over is released and stays owed.
        """
        try:
            if await self._sender_busy(sender_id):
                if sender_id not in self._rechecking and not (
                        self._locks.get(sender_id) and self._locks[sender_id].locked()):
                    # A terminal pane never says its turn ended: the feed
                    # infers it from silence. Look once more when that
                    # inference will have settled; the slow check follows.
                    self._rechecking.add(sender_id)

                    async def again() -> None:
                        try:
                            await asyncio.sleep(self.TERMINAL_RECHECK_SECONDS)
                        finally:
                            self._rechecking.discard(sender_id)
                        await self._deliver_wakes(sender_id)

                    self._spawn_wake_task(again())
                return
            row = await self._get_row(sender_id)
            if not row or row.get("status") in _RETIRED:
                return
            claimed = await watches.claim_pending(sender_id)
            if not claimed:
                return
            ids = [w["id"] for w in claimed]
            try:
                text = await self._wake_text(claimed)
                woken_at = time.time()
                async for _ in self.send_message(
                    sender_id, text, _wake_ids=ids,
                ):
                    pass
                await self._hand_wake_answer_to_surface(row, woken_at)
            except SenderBusy:
                pass
            except Exception:
                log.exception("wake delivery to %s failed", sender_id)
            finally:
                await watches.release_claims(ids)
        except Exception:
            log.exception("could not deliver wakes to %s", sender_id)

    async def _hand_wake_answer_to_surface(self, row: dict, woken_at: float) -> None:
        """Give what a woken mind said to the surface its conversation is on.

        Nobody reads a wake turn's stream: the gateway sent it. So the mind's
        closing words reached its person only if the mind remembered to send
        them itself, by a command its skill told it to run. On 2026-11-24 a
        chief of staff's new conversation took eight wake turns and sent none
        of them, a planner's question among them, and the day before the ones
        it did send had no voice. The words are handed to the mind's own
        surface here instead, on the queue its bot already drains for every
        other turn a mind takes unprompted, so they are posted and spoken by
        the same code as those.

        Only a conversation on Telegram has such a queue. Best effort: the
        answer is in the record whatever happens here, so a failure is
        logged and the wake is still delivered.
        """
        try:
            chat_id = _telegram_chat(row)
            if chat_id is None:
                return
            said = await core.latest_turn(row["id"], role="assistant")
            text = str((said or {}).get("content") or "").strip()
            if not text or float(said.get("created_at") or 0) < woken_at:
                # Nothing said in this turn; an older answer is not this one.
                return
            mind_url = (self._procs.get(row["id"]) or {}).get("_mind_url")
            if not mind_url:
                return
            import aiohttp
            async with aiohttp.ClientSession() as http:
                async with http.post(
                    f"{mind_url}/sessions/{row['id']}/proactive",
                    json={"chat_id": chat_id, "text": text},
                    headers=await self._mind_auth_headers_for_session(
                        row["id"], row.get("mind_id")),
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as resp:
                    status = resp.status
            log_event(log, "wake.answer.handed_to_surface",
                      level=logging.INFO if status == 200 else logging.WARNING,
                      session_id=row["id"], mind_id=row.get("mind_id"),
                      status_code=status, content_chars=len(text))
        except Exception:
            log.exception("could not hand the wake answer of %s to its surface",
                          row.get("id"))

    async def _wake_sweep_loop(self) -> None:
        while True:
            try:
                await self.wake_sweep()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Wake sweep failed")
            await asyncio.sleep(self.WAKE_SWEEP_INTERVAL_SECONDS)

    #: How long a sub-agent record that belongs to no conversation may stay
    #: open before its ending is written. Longer than any turn this hive
    #: allows, because retiring a live child records work as abandoned that
    #: was not, and nothing afterwards can say it was wrong. Moved here from
    #: the old watch, the only thing that used to do this.
    AGENT_GRACE_SECONDS = float(os.environ.get("STAFF_AGENT_GRACE") or 4 * 60 * 60)

    async def _retire_stale_agents(self) -> None:
        """Close the sub-agent records whose child died with its turn.

        The Chief of Staff page reads these, and only the old watch ever
        closed them. A record whose conversation is still producing output is
        left alone; the grace window is only for records that name none.
        """
        try:
            alive = {entry["session_id"] for entry in self.dashboard.live()}
            await staff.retire_stale_agents(
                now=time.time(), timeout=self.AGENT_GRACE_SECONDS, alive=alive)
        except Exception:
            log.exception("could not retire stale sub-agent records")

    async def wake_sweep(self) -> int:
        """One pass of the slow check. Returns how many senders it nudged.

        Finds stops no event announced - a terminal turn whose report was
        lost, a turn cut off by a restart - records them, and then delivers
        whatever is owed. A wake already delivered is never owed again: the
        stop is one row, the wake for it one row, and delivery a conditional
        update.
        """
        await watches.release_stale_claims(time.time() - self.WAKE_CLAIM_STALE_SECONDS)
        await self._retire_stale_agents()
        for watch in await watches.armed_watches():
            watched = watch["watched_session_id"]
            lock = self._locks.get(watched)
            if lock is not None and lock.locked():
                # A chat turn is running: its reply is stored before its stop
                # is recorded, and the stop is its own to write.
                continue
            for turn in await watches.unrecorded_answers(
                    watched, watch["since_turn_id"]):
                self._wake(await self._record_stop(
                    watched, f"t{turn['id']}", "ended", wake=await watches.turn_is_wake(watched),
                    turn_id=turn["id"], answer_turn_id=turn["id"]))
            if await self._terminal_turn_open(watched):
                continue
            row = await self._get_row(watched)
            if row is None or self._pane_holds(row):
                # A pane's turn ends through its Stop hook's report, and after
                # a restart the live feed is empty, so nothing here can tell a
                # turn that died from one still running. The hook reports its
                # deaths itself.
                continue
            trailing = await watches.trailing_user_turn(watched, watch["since_turn_id"])
            if trailing is not None:
                turn = await core.latest_turn(watched)
                if turn and turn["id"] == trailing["id"] and turn["created_at"] < self._started_at:
                    self._wake(await self._record_stop(
                        watched, f"u{trailing['id']}", "died",
                        # A wake turn the restart cut off ends a wake turn,
                        # which wakes nobody (a wake never causes a wake).
                        wake=_is_wake_text(trailing.get("content")),
                        turn_id=trailing["id"]))
        owed = await watches.senders_owed()
        self._wake(owed)
        return len(owed)

    # ------------------------------------------------------------------
    # Session CRUD
    # ------------------------------------------------------------------
    async def create_session(
        self,
        surface: str,
        surface_id: str,
        client_ref: str,
        model: str | None = None,
        surface_prompt: str | None = None,
        allowed_directories: list[str] | None = None,
        *,
        mind_id: str,
        name: str | None = None,
        color: str | None = None,
    ) -> dict:
        """Create a new session, spawn process, return session info.

        Always a conversation that has no past. A rotation and a harness
        switch both replace the harness conversation under a row that
        already exists (see ``_replace_conversation``), so nothing reaches
        here carrying a handover, an *inherited* name or a predecessor's id.

        A name the caller chose is another matter, and it is stamped on the
        row in the same insert. A mind that opens a conversation for a job —
        the chief of staff opens one per task — could otherwise only label it
        with a second call, and a second call is a thing that gets skipped,
        refused, or lost with the turn that was going to make it: the row
        stays unnamed and every picker draws it as the mind's own name. One
        call cannot half-happen.
        """
        # Both checked before anything is written. Bootstrap precedes the row;
        # the surface binding is published only after the mind accepts spawn.
        session_name = normalised_name(name)
        session_color = validated_color(color)
        # The mind's preferred model lives in its registration (set from each
        # mind's own config). The caller can override per-session, but absent
        # that, the mind picks. No comms-wide silent fallback.
        from comms import bootstrap_loader  # noqa: PLC0415
        mind_row = _mind_view(await core.get_mind(mind_id))
        if mind_row is None:
            # Refused before anything is written. `sessions.mind_id` is a real
            # foreign key now, and the spawn below could never have reached a
            # mind nobody registered either.
            raise ValueError(f"Mind '{mind_id}' not found in broker.minds")
        mind_name = mind_row.get("name") or mind_id
        if not model:
            model = mind_row.get("model")
            if not model:
                raise ValueError(
                    f"no model: caller did not specify and mind_id={mind_id} "
                    "has no model registered"
                )

        await self._refuse_unavailable_harness(
            mind_id, normalise_harness(mind_row.get("harness"))
        )

        session_id = str(uuid.uuid4())
        # The conversation id is minted HERE and nowhere else. A session owns
        # one conversation from birth, before any surface has spoken to it, so
        # "which conversation is this?" always has an answer — for Telegram,
        # for the web terminal, for a session that has never taken a turn.
        # Minds are handed this id and pin the harness to it; they never mint
        # one of their own, and nothing downstream ever overwrites it.
        conversation_id = str(uuid.uuid4())
        now = time.time()

        harness = normalise_harness(mind_row.get("harness"))

        # Bootstrap before persistence: even a programming error or cancellation
        # here must not replace the surface's existing conversation.
        # Preserve the mind-name notice composed by the current bootstrap.
        if mind_row.get("name"):
            self._remember_mind_name(mind_id, mind_row["name"])
        system_prompt_blocks = await bootstrap_loader.compose_prompt_blocks(
            mind_id=mind_id,
            mind_name=mind_name,
            client_ref=client_ref,
            argv_bound=harness_is_argv_bound(harness),
            extra_failures=self._names_file_failures(),
        )

        # An earlier attempt from this address whose start was never confirmed
        # is settled before another is made. Without this every retry (a
        # standing wake, a bot, the scheduler) leaves one more such row for
        # as long as the mind cannot be reached.
        for unconfirmed in _CREATION_PENDING:
            for earlier in await sessions_ops.find_sessions(
                    surfaces=[surface], surface_id=surface_id, mind_id=mind_id,
                    status=unconfirmed):
                settled = await self.reconcile_creation(earlier["id"])
                if settled["outcome"] == "unknown":
                    raise MindCreationPending(earlier["id"])

        prior_binding = None

        async def _write(unit) -> None:
            nonlocal prior_binding
            prior_binding = await core.bound_session(surface, client_ref, unit=unit)
            await core.create_session(
                id=session_id, surface=surface, surface_id=surface_id,
                mind_id=mind_id, created_at=now, last_active=now,
                # Visible but not usable until acknowledged/reconciled. A
                # restart must not misrepresent possible remote work as ended.
                status="starting", conversation_id=conversation_id, model=model,
                harness=harness or None, conversation_started_at=now,
                name=session_name, color=session_color, unit=unit,
            )

        try:
            await _atomically(_write)
        except MissingReference as exc:
            # The mind was deregistered between the read above and the write.
            raise ValueError(f"Mind '{mind_id}' not found in broker.minds") from exc

        # Graph is authoritative; MIND.md soul_seed is one-time bootstrap only
        soul_file = None

        async def _discard_unstarted() -> None:
            try:
                await asyncio.wait_for(core.delete_session(session_id), timeout=5)
            except Exception as exc:
                # Cleanup failure must not replace the concrete spawn failure.
                # Cancellation still propagates. Starting remains discoverable
                # but blocked; log only type/identity, never driver secret text.
                log.error("Failed creation cleanup session=%s mind=%s error_type=%s",
                          session_id, mind_id, type(exc).__name__)

        import aiohttp
        try:
            await self._spawn(
                session_id,
                model,
                resume_sid=conversation_id,
                surface_prompt=surface_prompt,
                allowed_directories=allowed_directories,
                soul_file=soul_file,
                mind_id=mind_id,
                client_ref=client_ref,
                surface=surface,
                surface_id=surface_id,
                system_prompt_blocks=system_prompt_blocks,
            )
        except aiohttp.ClientConnectorError as exc:
            await _discard_unstarted()
            raise MindUnreachable("The mind could not be reached") from exc
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            # A timeout or a dropped connection: sent, perhaps, and nothing
            # came back. The mind's handler does not stop because the gateway
            # stopped listening, so it may yet finish starting the session.
            # Telling it to end one it has not registered does nothing, so
            # the row is kept and settled by what the mind later lists.
            await self._mark_creation_unknown(session_id)
            raise MindCreationPending(session_id) from exc
        except MindSpawnFailed as exc:
            if exc.kind == "failed":
                # The mind answered that starting failed, so its handler is
                # done, and whatever it left half up is ended before the row
                # goes. If it cannot be told, the row stays.
                if not await self._ended_on_mind(session_id, mind_id):
                    await self._mark_creation_unknown(session_id)
                    raise MindCreationPending(session_id) from exc
            # Delete only this newly minted row. No binding was changed, so
            # neither the previous conversation nor a concurrent rebind moves.
            await _discard_unstarted()
            if exc.kind == "credential":
                raise MindRefusedCredential(str(exc)) from exc
            raise MindSpawnNotStarted(said=exc.said) from exc
        except asyncio.CancelledError:
            await self._mark_creation_unknown(session_id)
            raise
        except Exception:
            # Raised before anything was sent: no credential to present, a
            # mind being renamed, the database failing under the spawn. The
            # session did not start, and the failure keeps its own meaning.
            await _discard_unstarted()
            raise

        async def _publish(unit) -> None:
            # A successful slow creator must not replace a newer selection.
            # The one that loses is still a session the mind started: it runs,
            # answers to its id, and is offered to every picker, like any
            # conversation no surface is holding.
            await _bind_created_if_unchanged(
                unit, surface, client_ref, session_id,
                prior_binding["session_id"] if prior_binding else None)
            changed = await core.update_session_if(
                session_id, expected={"status": "starting"}, status="running", unit=unit)
            if not changed["rows"]:
                raise MindCreationPending(session_id)

        try:
            await _atomically(_publish)
        except (*_CREATION_DB_FAILURES, MindCreationPending) as exc:
            if await self._get_row(session_id) is None:
                # Deleted while the mind was starting it. The mind has
                # started it by now, so it is told to end it: a 503 naming a
                # session that no longer exists helps nobody.
                await self._kill_process(session_id)
                raise MindSpawnNotStarted(
                    "The session was deleted while it was starting") from exc
            await self._mark_creation_unknown(session_id)
            raise MindCreationPending(session_id) from exc
        except asyncio.CancelledError:
            await self._mark_creation_unknown(session_id)
            raise
        log.info("Created session %s (model=%s, mind=%s, owner=%s)", session_id, model, mind_id, surface_id)
        log_event(
            log, "session.created", session_id=session_id, conversation_id=conversation_id,
            mind_id=mind_id, model=model, surface=surface, surface_id=surface_id,
            client_ref=client_ref,
        )
        return await self._session_dict(session_id)

    async def _mark_creation_unknown(self, session_id: str) -> None:
        try:
            await asyncio.wait_for(core.update_session_if(
                session_id, expected={"status": "starting"}, status="creation_unknown"), 5)
        except (*_CREATION_DB_FAILURES, asyncio.TimeoutError) as exc:
            # Do not log driver text: it can contain credentials. A surviving
            # starting row is equally visible/reconcilable after a DB outage.
            log.error("Creation state write unavailable session=%s error_type=%s",
                      session_id, type(exc).__name__)

    async def _ended_on_mind(self, session_id: str, mind_id: str) -> bool:
        """Ask the mind to end a session; whether the mind says it is gone.

        Ended, or never heard of it. A refusal (401, 503) or a fault is the
        mind not having ended anything, and no answer is not an answer.
        """
        import aiohttp
        try:
            mind = await self._get_mind_row(mind_id)
            headers = await self.mind_auth_headers(mind_id)
            async with aiohttp.ClientSession() as http:
                async with http.delete(f"{mind['gateway_url']}/sessions/{session_id}",
                                       headers=headers,
                                       timeout=aiohttp.ClientTimeout(total=5)) as response:
                    await response.read()
                    if response.status == 404 or 200 <= response.status < 300:
                        return True
                    log.warning("Mind %s did not end unconfirmed session %s (HTTP %s)",
                                mind_id, session_id, response.status)
                    return False
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - any failure here is "not ended"
            log.warning("Could not ask mind %s to end unconfirmed session %s (%s)",
                        mind_id, session_id, type(exc).__name__)
            return False

    async def reconcile_creation(self, session_id: str) -> dict:
        """Settle a session whose start was never confirmed, by asking the mind.

        One bounded query, GET /sessions, the mind's own list of what it is
        running. Three answers:

        - it lists the session: the session started, and the row says so. It
          is bound to no surface, and is picked up like any conversation
          nothing is holding.
        - it answers and does not list it, two minutes or more after the
          row was written: the session did not start, or did not survive. It
          is told to end it all the same, and the row is deleted.
        - it answers and does not list it sooner than that: it may still be
          starting it, so unknown.
        - it does not answer: unknown, and nothing changes.

        A `starting` row young enough to be a creation still in flight is
        left to the call that is making it. A gateway restart leaves no state
        this needs: the row is everything.
        """
        row = await self._get_row(session_id)
        if not row:
            raise SessionNotFound("Session not found")
        if row.get("status") not in _CREATION_PENDING:
            return {"session_id": session_id, "status": row["status"], "outcome": "unchanged"}
        age = time.time() - float(row.get("created_at") or 0)
        if row["status"] == "starting" and age < _CREATION_IN_FLIGHT_S:
            return {"session_id": session_id, "status": row["status"], "outcome": "in_progress"}
        unknown = {"session_id": session_id, "status": row["status"], "outcome": "unknown"}
        import aiohttp
        try:
            mind = await self._get_mind_row(row["mind_id"])
            headers = await self.mind_auth_headers(row["mind_id"])
            async with aiohttp.ClientSession() as http:
                async with http.get(f"{mind['gateway_url']}/sessions", headers=headers,
                                    timeout=aiohttp.ClientTimeout(total=5)) as response:
                    if response.status != 200:
                        return unknown
                    data = await response.json()
        except (aiohttp.ClientError, asyncio.TimeoutError, MindCallFailed, ValueError):
            return unknown
        if not isinstance(data, list):
            return unknown
        started = any(isinstance(item, dict) and item.get("id") == session_id for item in data)
        if not started:
            if age < _CREATION_SETTLES_AFTER_S:
                return unknown
            await self._ended_on_mind(session_id, row["mind_id"])
            await core.delete_session(session_id)
            log_event(log, "session.creation_settled", session_id=session_id,
                      mind_id=row["mind_id"], outcome="not_started")
            return {"session_id": session_id, "status": "gone", "outcome": "not_started"}
        changed = await core.update_session_if(
            session_id, expected={"status": row["status"]}, status="running")
        if changed["rows"]:
            self._procs[session_id] = {"_mind_url": mind["gateway_url"]}
            self._mind_ids[session_id] = row["mind_id"]
            log_event(log, "session.creation_settled", session_id=session_id,
                      mind_id=row["mind_id"], outcome="started")
        latest = await self._get_row(session_id)
        return {"session_id": session_id, "status": latest["status"] if latest else "gone",
                "outcome": "started" if changed["rows"] else "unchanged"}

    async def get_session(self, session_id: str) -> dict | None:
        """Get session details."""
        return await self._session_dict(session_id)

    async def list_sessions(
        self,
        surface_id: str | None = None,
        status: str | None = None,
        client_type: str | None = None,
        client_ref: str | None = None,
    ) -> list[dict]:
        """List sessions, optionally filtered."""
        sessions = [
            _session_row(row) for row in await sessions_ops.find_sessions(
                surface_id=surface_id or UNSET,
                surfaces=[client_type] if client_type else UNSET,
                status=status or UNSET,
            )
        ]

        # If client filtering requested, also check active_sessions.
        # A session that is the current active binding but is not live is
        # treated as INACTIVE — without this guard the bot will keep
        # picking it (e.g. after a rotation that didn't successfully retire
        # the binding) and the conversation can't transition to a new
        # session. Caller should fall through to ensure_session → create.
        if client_type and client_ref:
            active = await core.bound_session(client_type, client_ref)
            active_id = active["session_id"] if active else None
            for s in sessions:
                s["is_active"] = (
                    s["id"] == active_id
                    and s.get("status") not in _RETIRED
                )

        return sessions

    # Surfaces whose sessions a person can pick up somewhere else. A broker
    # or scheduler session is machine-driven — nobody is holding it, and
    # offering it in a chat picker is offering to hijack an errand.
    _ADOPTABLE_SURFACES = ("web", "terminal")

    @staticmethod
    def _surface_label(surface: str) -> str:
        """The human name of a surface, without its mind-uuid suffix."""
        base = (surface or "").split(":", 1)[0]
        return "terminal" if base in SessionManager._ADOPTABLE_SURFACES else base

    async def list_selectable_sessions(
        self,
        surface_id: str,
        client_type: str | None = None,
        client_ref: str | None = None,
        mind_id: str | None = None,
    ) -> list[dict]:
        """Sessions this surface can switch to — its own, plus live ones
        another surface is holding on the same mind.

        A conversation started in the browser terminal used to be invisible
        from Telegram: the surfaces share the conversation id and the
        transcript, but the session row is scoped by ``surface_id``, so a
        chat could only ever see what the chat had started. That is the
        whole gap — you had to be back at a browser to continue what you
        started at the desk. Adoptable rows carry ``adoptable: True`` so a
        picker can say where a session is currently living.

        Closed sessions are left out of both halves. A closed session has
        already had its memory harvested and has nothing to switch to, and
        a surface accumulates them without bound — this chat had 138 of
        them, which rendered a picker several times longer than Telegram
        will accept, so the reply was rejected and the command looked dead.
        """
        sessions = [
            s
            for s in await self.list_sessions(
                surface_id=surface_id, client_type=client_type, client_ref=client_ref
            )
            if s.get("status") != "closed"
        ]
        # `surface` is the raw address here as on every other session answer,
        # and the picker's display label is `surface_label`.
        for session in sessions:
            session["surface_label"] = self._surface_label(session.get("surface", ""))
            session["adoptable"] = False
        seen = {s["id"] for s in sessions}

        for row in await sessions_ops.find_sessions(
            surfaces=self._ADOPTABLE_SURFACES,
            statuses_excluded=("closed",),
            surface_id_not=surface_id,
            mind_id=mind_id or UNSET,
        ):
            session = _session_row(row)
            if session["id"] in seen:
                continue
            session["surface_label"] = self._surface_label(session.get("surface", ""))
            session["adoptable"] = True
            session["is_active"] = False
            sessions.append(session)

        return sessions

    async def session_names(self) -> dict[str, dict[str, str]]:
        """Every conversation's name and colour, keyed by session id.

        One read for a whole picker. Closed rows are included deliberately:
        the callers that must not offer a dead conversation filter by status
        already, and a surface showing history — the terminal's own rail
        among them — would otherwise draw a named conversation as unnamed the
        moment it ended.
        """
        return {
            row["id"]: {"name": row["name"] or "", "color": row["color"] or ""}
            for row in await sessions_ops.session_labels()
        }

    async def set_session_name(
        self,
        session_id: str,
        *,
        name: str | None = None,
        color: str | None = None,
    ) -> dict:
        """Name a conversation, or recolour it, on the row that owns both.

        A **partial** update: a field left as ``None`` is not touched. The
        route this replaced took the whole record, so a caller that knew only
        about names — the health app did exactly this — blanked the colour
        chosen at the tile on every rename, and the only client that dodged it
        did so by reading the record back first and rewriting both fields.
        Absent means unchanged, and then no caller needs to know the other
        field exists.

        An empty string is not absent: it clears. That is how a name is
        removed, and it leaves the conversation displaying whatever it
        displayed before it was ever named.

        Naming a closed session is refused. Its row stays writable and nothing
        reads it, so a rename addressed to a conversation that has already
        rotated away would commit, report success, and change nothing anybody
        can see — which is the failure this whole change exists to stop,
        arriving one layer further in. The ids come from buttons and prompts
        that deliberately never expire, so this is reachable by hand.

        *Clearing* a closed session is allowed. Ended conversations keep their
        names — nothing strips them on close, and a surface showing history
        draws them — so refusing here would leave a name on screen with the
        button that removes it permanently answering 409.
        """
        if name is None and color is None:
            raise ValueError("nothing to set: give a name, a colour, or both")
        # Refused before the row is read, as it always was: a colour this
        # module will not store is not a reason to go looking for a session.
        checked_color = validated_color(color)
        row = await self._get_row(session_id)
        if not row:
            raise LookupError(f"Session not found: {session_id}")
        # `_get_row` resolves a short id by prefix; the write must use the id it
        # resolved to. Addressing the update with the argument instead matched
        # zero rows, committed, and answered 200 with the row's old name — a
        # write that reports success and changes nothing, which is the shape
        # this route exists to refuse.
        session_id = row["id"]
        # Clearing means every field the caller sent is empty. Keyed on what was
        # sent rather than on the name alone: a colour cleared by itself on an
        # ended conversation is the same tidying act, and refusing it left the
        # swatch with a button that answered 409 forever.
        provided = [v for v in (name, color) if v is not None]
        clearing = bool(provided) and not any(v.strip() for v in provided)
        if not clearing:
            if row["status"] == "closed":
                raise PermissionError(f"Session is closed: {session_id}")

        fields: dict[str, Any] = {}
        if name is not None:
            fields["name"] = normalised_name(name)
        if color is not None:
            fields["color"] = checked_color
        await _update_session(session_id, **fields)
        return await self._session_dict(session_id)

    async def release_on_mind(self, session_id: str, surface: str) -> bool:
        """Ask the mind to end one surface's process, keeping the session.

        The conversation lives in the transcript, so ending a process is
        not ending the conversation — the next surface resumes it. Minds
        that predate the route simply answer 404, which is not an error
        here: nothing to release is the same outcome as released.
        """
        mind_url = (self._procs.get(session_id) or {}).get("_mind_url")
        if not mind_url:
            mind_url = await self._mind_url_for_session(
                session_id, self._mind_ids.get(session_id)
            )
        if not mind_url:
            log.warning("No mind_url for session %s, cannot release %s", session_id, surface)
            return False

        try:
            import aiohttp
            async with aiohttp.ClientSession() as http:
                async with http.post(
                    f"{mind_url}/sessions/{session_id}/release",
                    params={"surface": surface},
                    headers=await self._mind_auth_headers_for_session(session_id),
                    timeout=aiohttp.ClientTimeout(total=5),
                ) as resp:
                    if resp.status == 404:
                        log.info("Mind at %s has no release route — nothing to hand over", mind_url)
                        return False
                    if resp.status in (401, 503):
                        # Not "nothing to release". The harness is still
                        # running, and a caller that reads this as False
                        # retargets ownership and respawns `--resume` beside
                        # it — two processes writing one transcript.
                        await resp.read()
                        raise MindRefusedCredential(
                            f"mind at {mind_url} refused the gateway's credential "
                            f"on release (HTTP {resp.status})"
                        )
                    body = await resp.json()
                    released = bool(body.get("released"))
        except MindCallFailed:
            raise
        except Exception as exc:
            # Not False. False is "the mind has nothing to release", which a
            # caller acts on by proceeding. This is "the release did not
            # happen and the harness may still be running", which has the same
            # two-processes-on-one-transcript ending as a refusal.
            log.exception("Failed to release %s for session %s", surface, session_id)
            raise MindCallFailed(
                f"could not release {surface} for session {session_id}: {exc}"
            ) from exc
        if surface == "terminal":
            # Released, or nothing there to release: either way no pane holds
            # it now.
            await _update_session(session_id, terminal_held=False)
        return released

    async def get_active_session(self, client_type: str, client_ref: str) -> dict | None:
        """Get the active session for a client surface, only if it's still
        actually running. A closed session that the active_sessions table
        still points at is treated as no active session — caller must create
        a fresh one. Prevents zombie sessions from being resurrected."""
        session_id = await sessions_ops.active_session_id(
            client_type, client_ref, statuses_excluded=_RETIRED
        )
        if not session_id:
            return None
        return await self._session_dict(session_id)

    async def publish_pty_activity(self, session_id: str, blocks: list) -> dict:
        """Put a terminal's work on the dashboard feed, opening its column.

        A pty publishes no harness events, so nothing else in this process
        ever learns that a terminal turn has started. The mind's tailer sees
        the user's own submission in the transcript and posts it here, which
        is what puts a column on screen the instant enter is pressed rather
        than whenever the first sentence happens to land.

        Opening is `begin`, which is rotation-aware: a terminal rotation
        keeps the session row and swaps the conversation beneath it, and
        without the id the replaced conversation's work stays on screen
        under a context count that has just reset.
        """
        if not blocks:
            return {"ok": False, "error": "no blocks"}
        conversation_id = None
        mind_id = self._mind_ids.get(session_id, "")
        try:
            row = await self._get_row(session_id)
            if not row:
                return {"ok": False, "error": "session not found"}
            conversation_id = row["conversation_id"]
        except Exception:  # noqa: BLE001 — a view, never the conversation
            log.debug("activity feed could not read %s", session_id, exc_info=True)
            row = None
        # The same ownership guard `publish_pty_text` carries, and for the
        # same reason. A tile can be open on a session Telegram is driving —
        # `_mirror_turn_to_pty` exists for exactly that — and in that case
        # `send_message` is already feeding this conversation from the very
        # transcript the mind's tailer is reading. Accepting here too puts
        # every sentence, command and result in the column twice, in order,
        # with valid sequence numbers that nothing downstream can tell apart
        # from the mind repeating itself.
        if row is not None:
            surface = (row["surface"] or "").split(":", 1)[0]
            if surface not in self._ADOPTABLE_SURFACES:
                return {"ok": False, "error": "not a terminal-owned session"}
        self.dashboard.begin(
            session_id, mind_id=mind_id, conversation_id=conversation_id
        )
        self.dashboard.observe_blocks(session_id, blocks)
        return {"ok": True, "blocks": len(blocks)}

    async def publish_pty_text(self, session_id: str, text: str) -> dict:
        """Put one block of a terminal's prose on the session's event stream.

        The tile's speaker reads assistant events off ``/sessions/{id}/events``
        and speaks what it finds. Those events have exactly one source today,
        ``send_message``, so a conversation hosted in a pty — whose keystrokes
        are raw bytes and which never calls it — emits none at all, and the
        speaker has nothing to say. The mind tails the harness's own transcript
        and posts each prose block here as it lands, which is what makes a
        terminal speak while it is still writing rather than after it stops.

        Refused for a chat-owned session, and that is the whole of the
        double-speaking guard. When Telegram is driving, ``send_message`` is
        already publishing this same prose — the mind's tailer is watching the
        very transcript that process writes — so accepting it here would put
        each sentence on the stream twice and a listening tile would say it
        twice in a row. Gating on ownership rather than on whether a stream
        happens to be in flight leaves no window for a straggling post to
        slip through between turns.
        """
        text = (text or "").strip()
        if not text:
            return {"ok": False, "error": "empty text"}
        session = await self._get_row(session_id)
        if not session:
            return {"ok": False, "error": "session not found"}
        surface = (session["surface"] or "").split(":", 1)[0]
        if surface not in self._ADOPTABLE_SURFACES:
            return {"ok": False, "error": "not a terminal-owned session"}
        await self._publish_session_event(
            session_id,
            {
                "type": "assistant",
                "session_id": session_id,
                "content": text,
                # A whole block, not a fragment of one. ``send_message``
                # streams deltas, so a listener has to wait out a quiet gap
                # before it knows a sentence ended; these arrive complete,
                # and a listener that waits anyway turns "speaks as it
                # writes" back into "speaks a beat behind".
                "block_complete": True,
            },
        )
        return {"ok": True, "published": True}

    async def report_context(
        self,
        session_id: str,
        *,
        tokens: int | None = None,
        threshold: int | None = None,
        window: int | None = None,
        kind: str | None = None,
        has_images: bool | None = None,
        model: str | None = None,
        conversation_id: str | None = None,
        surface: str | None = None,
        now: float | None = None,
    ) -> dict:
        """Record how full a conversation's context is, as its mind measured it.

        The mind is the only party that can. The count comes from the turn's
        own last model request on the machine running it — the provider's
        figure when it gave one (``kind`` "usage"), the harness's estimate
        when it did not ("estimated") — and the threshold is the model's
        rotation percentage of the window of the model that turn ran on. A gateway
        recomputing either would be guessing at numbers it cannot see.

        Fields arrive independently and only what is given is written: a
        reporter that knows the count but not the window must not blank a
        window some other reporter established.

        ``conversation_id`` names the conversation measured. A report for one
        this row no longer runs — a Stop hook finishing after a switch or a
        rotation replaced it — is dropped: its count belongs to a transcript
        left behind, and written here it would read as the fresh
        conversation already being that full.
        """
        moment = time.time() if now is None else now
        row = await self._get_row(session_id)
        if conversation_id:
            if not row:
                return {"ok": False, "error": "session not found"}
            current = {row.get("conversation_id"), row.get("harness_sid")} - {None, ""}
            if current and conversation_id not in current:
                log.info(
                    "dropping context report for replaced conversation %s on session %s",
                    conversation_id, session_id,
                )
                return {"ok": False, "error": "stale conversation",
                        "session_id": session_id}
        if kind == "none":
            # The reporter could not read the transcript, so it measured
            # nothing. A size already recorded — the estimate a fresh
            # conversation opened with among them — stands, with its own age,
            # model and images: a zero written over it would fit every model,
            # and a fresh timestamp would make a stale figure look current.
            # Only a row holding no size at all takes the report as before.
            result = await sessions_ops.record_unmeasured_context(
                session_id, observed_at=moment, tokens=tokens,
                threshold=threshold, window=window,
            )
            if not result["rows"]:
                return {"ok": False, "error": "session not found"}
            return {"ok": True, "session_id": session_id, "observed_at": moment}
        fields: dict[str, Any] = {}
        for column, value in (
            ("context_tokens", tokens),
            ("context_threshold", threshold),
            ("context_window", window),
        ):
            if value is None:
                continue
            if column in ("context_tokens", "context_threshold"):
                normalized = _nonnegative_int(value)
            else:
                normalized = _positive_int(value)
            if normalized is not None:
                fields[column] = normalized
        if kind:
            fields["context_kind"] = str(kind)
        if has_images is not None:
            fields["context_has_images"] = bool(has_images)
        if model:
            fields["context_model"] = str(model)
        if not fields:
            return {"ok": False, "error": "nothing to record"}
        fields["context_observed_at"] = moment
        # Only a provider count naming the conversation now on the row: one
        # naming none may be a straggler from the conversation it replaced.
        teaches = tokens is not None and kind == "usage" and bool(conversation_id)
        if teaches:
            # The first provider count is the one that can say what the
            # harness added to the opening; it is spent once read. A
            # harness's own estimate counts the transcript and not what the
            # harness sent, so it leaves the opening for a count that does.
            fields["context_opening_tokens"] = None
        if not await _update_session(session_id, **fields):
            return {"ok": False, "error": "session not found"}
        if teaches and row:
            await self._learn_overhead(row, tokens, surface)
        return {"ok": True, "session_id": session_id, "observed_at": moment}

    async def report_context_for_client(
        self,
        client_type: str,
        client_ref: str,
        **figures: Any,
    ) -> dict:
        """As `report_context`, addressed the way a mind's hook can address it.

        The reporter is a Stop hook on the mind's own machine. It knows the
        surface it is running on and the conversation it is bound to, which
        is what `record_turn` is already keyed by; it does not know the
        gateway's session id. Resolving that here keeps the hook from having
        to learn a second addressing scheme for the same conversation.
        """
        active = await self.get_active_session(client_type, client_ref)
        if not active:
            return {"ok": False, "error": "no active session"}
        return await self.report_context(active["id"], **figures)

    async def harness_overhead(
        self, mind_id: str, harness: str, model: str, surface: str = PROCESS,
    ) -> int:
        """What ``harness`` puts in front of a conversation of this mind's on
        ``model`` in ``surface``, in tokens.

        Learned from this hive's own reports: the exact mind, harness, model
        and surface first; then the same mind, harness and surface under any
        model, the least learned — every learned figure is the harness's
        overhead plus whatever its first turn added, so the least is the
        closest, and one heavy first turn on one model cannot spread to every
        other; and only then the harness's default.
        """
        harness = normalise_harness(harness)
        exact = await core.get_overhead(
            mind_id=mind_id, harness=harness, model=model, surface=surface
        )
        if exact is not None and exact["tokens"] is not None:
            return int(exact["tokens"])
        least = await sessions_ops.least_overhead_on_surface(
            mind_id=mind_id, harness=harness, surface=surface
        )
        if least is not None:
            return least
        return DEFAULT_HARNESS_OVERHEAD_TOKENS.get(
            harness, max(DEFAULT_HARNESS_OVERHEAD_TOKENS.values())
        )

    async def _learn_overhead(self, row: dict, tokens: int, surface: str | None) -> None:
        """Record what a conversation's first provider count says its harness
        added to the opening it was estimated at.

        Only from the conversation's first turn: a count taken later holds
        everything said since. And the least difference seen stands, because
        the first turn's own message, tool calls and reply only ever add to
        it — a heavy first turn cannot inflate what later switches leave room
        for, and a light one brings it down to the harness's real figure. A
        difference of nothing or less says nothing about the harness.
        """
        opening = row.get("context_opening_tokens")
        opened_on = row.get("context_opening_surface") or PROCESS
        # Only the surface that opened the conversation can say what its
        # harness added: a conversation opened in a process and first
        # answered in a pane was measured on a different prompt.
        if opening is None or measured_surface(surface) != opened_on:
            return
        asked = await core.count_turns(
            row["id"], roles=("user", "human"),
            since=row.get("conversation_started_at") or 0,
        )
        if asked > 1:
            return
        overhead = int(tokens) - int(opening)
        harness = normalise_harness(await self.conversation_harness(row))
        # Keyed by the row's model, the name every lookup asks by; a report
        # may carry the provider's longer name for the same model.
        model = row.get("model") or ""
        if overhead <= 0 or not harness or not model:
            return
        # The least reading stands: `record_overhead` keeps the lower of the
        # stored and the new figure, and the moment of whichever that is.
        await core.record_overhead(
            mind_id=row["mind_id"], harness=harness, model=model,
            surface=opened_on, tokens=overhead, observed_at=time.time(),
        )

    async def _open_conversation_size(
        self, session_id: str, model: str, *opened_with: str,
        mind_id: str, harness: str, surface: str, threshold: int | None,
        window: Any = _KEEP, prompt_cap: int | None = None,
    ) -> None:
        """Start a new conversation's figures at the size of what it opened on.

        A conversation started over under its row — a harness switch, a model
        handover, a rotation — is a different conversation, so the old one's
        figures go. It has no measured size until its first reply, and a
        size nobody knows is never assumed to fit: a model change in that
        gap would hand a small conversation over as a summary. What it was
        opened with is text this gateway composed, so its size is known
        here: characters over four, marked as an estimate, which the first
        real report replaces.

        The harness's own overhead is part of it: the conversation's first
        measurement counts it, so an estimate without it would read as room
        the conversation does not have. The opening's own size is kept
        beside it, so that first measurement can say what the overhead was.

        One statement, so nothing ever reads the row between the old figure
        going and the new one arriving. ``threshold`` is the room of the
        model now running it; ``window`` is left as it stands unless given.
        ``prompt_cap`` is the most the composed prompt may weigh when a
        respawn recomposes it beside the same carry-forward.
        """
        opening = sum(len(text or "") for text in opened_with) // ESTIMATED_CHARS_PER_TOKEN
        tokens = opening + await self.harness_overhead(mind_id, harness, model, surface)
        fields: dict[str, Any] = {
            "context_tokens": tokens, "context_kind": "estimated",
            "context_model": model, "context_has_images": False,
            "context_observed_at": time.time(), "context_threshold": threshold,
            "context_opening_tokens": opening, "context_opening_surface": surface,
            "carry_forward_prompt_cap": prompt_cap,
        }
        if window is not _KEEP:
            fields["context_window"] = window
        await _update_session(session_id, **fields)

    @staticmethod
    def _context_reading(row: Any, moment: float) -> dict:
        """A row's context figures as the dashboard reads them."""
        observed_at = row["context_observed_at"]
        has_images = row["context_has_images"]
        return {
            "tokens": row["context_tokens"],
            "threshold": row["context_threshold"],
            "window": row["context_window"],
            "kind": row["context_kind"],
            "has_images": None if has_images is None else bool(has_images),
            "model": row["context_model"],
            "observed_at": observed_at,
            # The age is what stops a per-turn measurement being read as a
            # live one. It is never zero-filled: a conversation whose mind has
            # never reported has no count, which is a different claim from a
            # count of nothing.
            "age_seconds": (moment - observed_at) if observed_at else None,
        }

    async def live_dashboard(self, now: float | None = None) -> dict:
        """Every conversation producing right now, with its context figures,
        and every other open conversation with the figures it last reported.

        The feed knows what is live; the table knows how full each one is.
        Joining them here rather than in the console keeps the console from
        needing a second round trip per column, and keeps "which sessions
        are generating" answered by the only process that can see it.

        A conversation that is not producing is still somewhere between
        empty and its threshold, and how close is the question the operator
        asks before typing into it — so the idle ones come back too, under
        their own key, read from the table alone.
        """
        moment = time.time() if now is None else now
        live = self.dashboard.live(now=moment)
        rows = []
        live_ids: set[str] = set()
        for entry in live:
            row = await self._get_row(entry["session_id"])
            if not row:
                # Live in the feed, gone from the table: the session was
                # deleted mid-turn. Dropping it is right — there is nothing
                # left to show a column for — but the feed should stop
                # carrying it too.
                self.dashboard.forget(entry["session_id"])
                continue
            live_ids.add(row["id"])
            rows.append(
                {
                    **entry,
                    "mind_id": entry.get("mind_id") or row["mind_id"],
                    "model": row["model"],
                    "opening_line": row["opening_line"],
                    "surface": row["surface"],
                    "context": self._context_reading(row, moment),
                }
            )
        # Open means bound to a surface and neither closed nor suspended: a
        # retired row is a conversation nobody can type into any more.
        idle = []
        for row in map(_session_row, await sessions_ops.find_sessions(
            statuses_excluded=_RETIRED, bound=True,
        )):
            if row["id"] in live_ids:
                continue
            idle.append(
                {
                    "session_id": row["id"],
                    "generating": False,
                    "mind_id": row["mind_id"],
                    "model": row["model"],
                    "opening_line": row["opening_line"],
                    "name": row["name"],
                    "surface": row["surface"],
                    "last_active": row["last_active"],
                    "context": self._context_reading(row, moment),
                }
            )
        return {"sessions": rows, "idle": idle, "observed_at": moment}

    async def record_turn(
        self, client_type: str, client_ref: str, role: str, content: str,
        conversation_id: str | None = None, *, died: bool = False,
    ) -> dict:
        """Append one turn to the active session's ``session_turns`` ledger.

        The chat/SSE path (``send_message``) writes both roles as they
        happen; the browser terminal never calls ``send_message`` (its
        keystrokes are a raw pty byte bridge), so the per-mind
        ``rotation_check`` Stop hook calls this once per turn instead —
        gated on ``HIVE_SURFACE == "terminal"`` so chat surfaces don't get
        double-written. This is what makes terminal turns visible to
        ``get_late_turns``/the ``<pending-continuation>`` handoff.
        """
        active = await self.get_active_session(client_type, client_ref)
        if not active:
            return {"ok": False, "error": "no active session"}
        now = time.time()
        if died:
            return await self._record_terminal_death(active["id"])
        written: dict = {}

        async def _write(unit) -> None:
            stored = await core.record_turn(
                session_id=active["id"], role=role, content=_storable(content),
                created_at=now, unit=unit,
            )
            written["id"] = stored["row"]["id"]
            # This is the only write a browser-terminal turn ever makes, so it
            # is also the only chance to say the session was used.
            # `send_message` keeps `last_active` current for chat surfaces;
            # without the same here a terminal in daily use looks untouched
            # since the day it was created.
            await _update_session(active["id"], last_active=now, unit=unit)
            # A completed turn is the only evidence a rotation actually took:
            # the seeded conversation has a transcript now, so `--resume`
            # carries the context by itself and the stored copy has done its
            # job. Leaving it would re-apply the seed on top of a
            # conversation that already contains it.
            #
            # Scoped to the conversation the turn was typed into, when the
            # caller says which. A rotation's composition runs for minutes
            # and the user keeps typing through it — that is what the
            # late-turn ledger exists for — so a detached Stop child can still
            # be posting a turn from the old conversation after the new seed
            # has been written. Unscoped, that straggler clears a seed
            # composed after it, for a conversation it never saw, and the pane
            # it was meant for opens bare. A codex hook knows only the thread
            # codex minted, which the row holds as `harness_sid` beside the
            # gateway's own id; either names the current conversation.
            await sessions_ops.clear_carry_forward(
                active["id"], typed_into=conversation_id or None, unit=unit,
            )

        try:
            await _atomically(_write)
        except MissingReference:
            # The session was ended between finding it and writing to it: a
            # kill takes no turn lock. Nothing to record the turn against.
            return {"ok": False, "error": "no active session"}
        if role == "assistant":
            # One stop for each assistant post, never for each post: the Stop
            # hook posts the user's part and then the assistant's.
            is_wake = await watches.turn_is_wake(active["id"])
            owed = await self._record_stop(
                active["id"], f"t{written['id']}", "ended", wake=is_wake,
                turn_id=written["id"], answer_turn_id=written["id"])
            if is_wake:
                await watches.end_wake_turn(active["id"])
            self._wake(owed)
            self._wake_when_idle(active["id"])
        return {"ok": True, "session_id": active["id"]}

    async def _record_terminal_death(self, session_id: str) -> dict:
        """A terminal turn that died: no answer to store, but a stop to tell of.

        A failed terminal turn leaves no row behind it - the hook ledgers only
        turns that finished - so there is nothing to key the death on, and the
        newest row is some earlier turn's. Keyed on that, a second death with
        nothing recorded between the two collided with the first and woke
        nobody, and a first death right after a watch was asked for after the
        fact counted as older than the watch. So a death is a stop of its own
        with no turn behind it: it owes every armed watch, once per report.
        The hook reports each failure once. A turn failing only because the
        conversation overflowed and is being re-sent never reaches here: the
        hook reports nothing for it.
        """
        is_wake = await watches.turn_is_wake(session_id)
        owed = await self._record_stop(
            session_id, f"d{uuid.uuid4().hex}", "died", wake=is_wake, turn_id=None)
        if is_wake:
            await watches.end_wake_turn(session_id)
        self._wake(owed)
        self._wake_when_idle(session_id)
        return {"ok": True, "session_id": session_id, "died": True}

    async def get_carry_forward(
        self, session_id: str, conversation_id: str
    ) -> str | None:
        """The stored carry-forward for ``conversation_id``, if it is still owed one.

        Answers only for the conversation the seed was composed for. A mind
        reattaching asks about the id it is about to resume, and a stored seed
        belonging to some earlier conversation is not an answer to that
        question — replaying it would graft one conversation's context onto
        another's. A blank ``conversation_id`` matches nothing for the same reason.

        None means "nothing to apply", which is the ordinary case: either no
        rotation is outstanding, or its first turn already landed and
        ``record_turn`` cleared it.

        A seed also expires on its own after ``CARRY_FORWARD_TTL_SECONDS``.
        Clearing depends on a turn being reported, and every reporter is
        fire-and-forget: the terminal Stop hook swallows a failed POST and
        the detached child that made it exits immediately, so a gateway
        restart or a timeout at the wrong moment drops the only signal there
        will ever be. Without a bound, that one lost POST arms the seed
        permanently and some reattach weeks later replays a dead
        conversation's context over a live one. Re-applying a seed the user
        genuinely never used is worth minutes; it is not worth months.
        """
        if not (conversation_id or "").strip():
            return None
        row = await core.get_session(session_id, private=True)
        if not row or row.get("carry_forward_sid") != conversation_id:
            return None
        stored_at = row["carry_forward_at"]
        if stored_at is not None and time.time() - stored_at > self.CARRY_FORWARD_TTL_SECONDS:
            log.info("Discarding a carry-forward for session %s stored %.0fs ago",
                     session_id, time.time() - stored_at)
            return None
        return row["carry_forward"]

    # ------------------------------------------------------------------
    # Rotation arming (finalize-on-user-turn)
    # ------------------------------------------------------------------
    async def arm_rotation(
        self, client_type: str, client_ref: str, surface: str = "",
        conversation_id: str = "", started_at: float | None = None,
    ) -> dict:
        """Prepare the active session for (client_type, client_ref) to rotate.

        Called by the per-mind ``rotation_check`` Stop hook once it has
        written the carry-forward, INSTEAD of clearing the session inline.
        The Stop hook fires on an *assistant* turn, so swapping anything here
        can land mid-reply to a message that arrived during the rotation
        window; both surfaces therefore defer the swap to the next user turn.
        A chat surface finalizes in ``send_message``; a terminal, whose raw
        byte bridge never reaches ``send_message``, is *staged* here and
        fired by the pane's own hook through ``fire_rotation``.

        ``surface`` is reported by the hook, which runs inside the pane and
        is the only party that knows one is there. ``surface_id`` cannot
        answer this: a Telegram session adopted into a terminal keeps its
        chat ownership while living in a pane, and keying on it would arm
        that conversation for a successor row while a pane holds it.

        ``conversation_id`` is the conversation the hook measured. A harness
        switch replaces the conversation under the row while that hook's
        composition can still be running, and its arm would rotate a
        conversation that has only just begun — so an arm for any
        conversation but the current one is ignored.

        A hook that names no conversation cannot be checked that way, so it
        is checked by time: an arm from a hook that started before the
        conversation under the row did is about the one replaced. A hook that
        gives no start either is held to the longest a composition runs —
        a conversation replaced more recently than that may be the one the
        arm was composed for, or may not, and arming the wrong one rotates a
        conversation that has only just begun.
        """
        active = await self.get_active_session(client_type, client_ref)
        if not active:
            return {"ok": False, "error": "no active session"}
        # A codex hook measures the thread codex minted, not the gateway's id.
        current = {active.get("conversation_id"), active.get("harness_sid")} - {None, ""}
        if conversation_id and current and conversation_id not in current:
            log.info(
                "ignoring rotation arm for replaced conversation %s on session %s",
                conversation_id, active["id"],
            )
            return {"ok": False, "error": "stale conversation", "session_id": active["id"]}
        if not conversation_id:
            began = (await self._get_row(active["id"]) or {}).get("conversation_started_at")
            if began is not None:
                cutoff = started_at if started_at is not None else (
                    time.time() - self.ARM_COMPOSITION_SECONDS
                )
                if began > cutoff:
                    log.info(
                        "ignoring id-less rotation arm on session %s, whose "
                        "conversation began after the hook did", active["id"],
                    )
                    return {"ok": False, "error": "stale conversation",
                            "session_id": active["id"]}
        # One UPDATE, whatever the surface. Arming composes nothing: this
        # runs inside a mind's rotation hook on a 30-second timeout, and a
        # composition that hangs there leaves the hook reporting failure
        # while the gateway recorded success — the two then disagree about
        # whether a rotation is pending, in a log file nobody reads. The seed
        # is composed on the turn that replaces the conversation, by the one
        # mechanism that replaces it.
        await _update_session(active["id"], rotation_armed=ROTATION_ARMED)
        log.info(
            "armed rotation: session=%s client=%s/%s", active["id"], client_type, client_ref
        )
        return {"ok": True, "session_id": active["id"]}

    async def fire_rotation(
        self, client_type: str, client_ref: str, *,
        conversation_id: str = "", prompt: str = "",
    ) -> dict:
        """Replace the harness conversation under a pane, carrying the message.

        Called by the pane's ``UserPromptSubmit`` hook, which is the only
        thing that sees a typed turn: the terminal is a raw byte bridge and
        never reaches ``send_message``. The swap itself is
        ``_replace_conversation`` — the same mechanism a chat turn and a
        harness switch use — so the row, its id, its label and its ledger
        survive, and only the conversation beneath them is new.

        The difference from a chat turn is who submits the message. A chat
        caller re-sends it after the swap; here the respawn is the
        submission, so what the user typed rides in on the opening turn.

        Failure replaces nothing and stays armed, so the next typed turn
        tries again and this one is answered where it was typed.
        """
        active = await self.get_active_session(client_type, client_ref)
        if not active:
            return {"ok": False, "error": "no active session"}
        session_id = active["id"]
        # The raw row, not the public dict: the armed flag and the stored
        # handover are both stripped from anything a listing may return.
        row = await self._get_row(session_id)
        if (row or {}).get("rotation_armed") != ROTATION_ARMED:
            return {"ok": False, "error": "not armed", "session_id": session_id}

        # The hook reports the conversation the message was typed into. A
        # straggling hook process from before an earlier swap would otherwise
        # fire this one's rotation against a pane that has already moved on.
        # A codex hook reports codex's thread id rather than the gateway's.
        current = {active.get("conversation_id"), active.get("harness_sid")} - {None, ""}
        if conversation_id and current and conversation_id not in current:
            return {"ok": False, "error": "stale conversation", "session_id": session_id}

        # Read before the swap: a turn typed during the composition belongs
        # in the replay, and the pane's screen is gone the moment it
        # respawns.
        last_exchange = await self._last_exchange(session_id)
        try:
            await self._replace_conversation(
                row or active,
                model=(row or active)["model"],
                effort=(row or active).get("effort"),
                window=(row or active).get("context_window"),
                threshold=(row or active).get("context_threshold"),
                message=prompt,
                deliver_message=True,
            )
        except (MindCallFailed, SwitchWontFit, ValueError) as exc:
            # Armed either way, so the next typed turn retries. What changes
            # is the account of why: the pane is fine.
            log.error("fire-rotation: %s; staying armed", exc)
            refused = isinstance(exc, MindRefusedCredential)
            return {
                "ok": False,
                "error": (
                    "mind refused the gateway's credential" if refused
                    else f"the conversation could not be replaced: {exc}"
                ),
                "session_id": session_id,
            }

        new_row = await self._get_row(session_id) or {}
        # The pane was respawned, so the tile's screen and scrollback went
        # with it — the conversation it was showing is gone from the display
        # even though nothing it tracks changed. This is the only account of
        # what was on that screen, and the tile draws it as a banner beside
        # the terminal rather than into it: the harness owns the pane, runs
        # on the alternate screen and repaints over anything written there.
        await self._publish_session_event(
            session_id,
            {
                "type": "session_rotated",
                "session_id": session_id,
                "exchange": last_exchange,
            },
        )
        log.info(
            "rotation: session %s now on conversation %s",
            session_id, new_row.get("conversation_id"),
        )
        return {
            "ok": True,
            "session_id": session_id,
            "rotated": True,
            "conversation_id": new_row.get("conversation_id"),
        }

    async def _last_exchange(self, session_id: str) -> dict:
        """The last exchange of a conversation, as an actual exchange.

        Replay material for the rotated pane, taken from the durable
        ``session_turns`` ledger — the terminal's own Stop hook posts every
        turn there (see ``record_turn``), which is the only record of a
        conversation held in a raw pty bridge.

        Strictly the final turn plus its immediate predecessor. Taking the
        newest of each role independently would look equivalent and is not:
        the session row outlives every rotation, so a conversation whose last
        turn has no recorded reply would pair today's prompt with an answer
        from before the previous rotation and present the two as one
        exchange. A pair that isn't adjacent isn't an exchange, and only the
        turn that is actually last is shown.
        """
        turns = [
            {"role": r["role"], "content": r["content"]}
            for r in await sessions_ops.last_turns(session_id, 2)
            if (r["content"] or "").strip()
        ]
        exchange: dict = {}
        for turn in turns:
            key = "user" if turn["role"] in ("user", "human") else "assistant"
            # Two turns of the same role are not an exchange either; the
            # later one wins and the other is dropped.
            exchange[key] = turn["content"]
        return exchange

    @staticmethod
    def _pane_holds(session: dict) -> bool:
        """Whether a browser pane holds this conversation's row."""
        return bool(session.get("terminal_held")) or (
            (session.get("surface") or "").split(":", 1)[0] == TERMINAL_SURFACE
        )

    async def stream_session_events(self, session_id: str):
        """Yield live session events to passive observers.

        Emits a ping event whenever the stream has been idle for
        EVENT_HEARTBEAT_SECONDS — sessions can sit silent for minutes
        between turns, and proxies in front of web surfaces (Cloudflare
        idles out around 100s) sever quiet connections, dropping every
        event published before the observer reconnects.
        """
        session = await self._get_row(session_id)
        # A conversation that has ended is reported as ended, whether its row
        # is gone — the ordinary shape now — or merely marked. Raising here
        # escaped the attach endpoint as an abnormal close the browser has no
        # case for, and the tile reattached with backoff until it gave up.
        if not session or session.get("status") == "closed":
            yield {"type": "session_closed", "session_id": session_id}
            return
        if session.get("status") == "suspended":
            yield {"type": "session_suspended", "session_id": session_id}
            return

        queue: asyncio.Queue = asyncio.Queue(maxsize=200)
        self._observer_queues.setdefault(session_id, set()).add(queue)

        try:
            while True:
                try:
                    event = await asyncio.wait_for(
                        queue.get(), timeout=self.EVENT_HEARTBEAT_SECONDS
                    )
                except asyncio.TimeoutError:
                    yield {"type": "ping", "session_id": session_id}
                    continue
                yield event
                if event.get("type") in ("session_closed", "session_suspended"):
                    return
        finally:
            watchers = self._observer_queues.get(session_id)
            if watchers is not None:
                watchers.discard(queue)
                if not watchers:
                    self._observer_queues.pop(session_id, None)

    async def _note_dashboard_event(self, session_id: str, event: dict[str, Any]) -> None:
        """Keep the hive-wide live feed in step with this conversation.

        Hooked here because this is the one place both publishers meet:
        ``send_message`` for chat and ``publish_pty_text`` for a terminal's
        tailer. Deriving liveness from the events themselves is also the
        only honest source — ``sessions.status`` is written to 'running' at
        creation and never written back, so anything keyed on it reports
        every session that ever took a turn as working right now.

        The turn's own boundaries are in the stream: ``user`` is the
        dispatch, ``result`` is the end. A terminal has neither — its prose
        arrives as bare assistant blocks — so an assistant block for a
        conversation the feed has not seen opens one.
        """
        kind = event.get("type")
        if kind not in ("user", "result", "assistant"):
            return
        mind_id = self._mind_ids.get(session_id, "")
        if kind == "result":
            self.dashboard.end(session_id)
            return
        if kind == "assistant" and self.dashboard.state(session_id).get("known"):
            # The hot path: every block of a streaming turn lands here, and
            # the conversation is already open. No row read.
            self.dashboard.observe(session_id, event)
            return
        # Opening a conversation costs one row read, which happens once per
        # turn rather than once per block. The conversation id is what makes
        # a rotation visible: a terminal rotation keeps the session id and
        # swaps the harness conversation underneath, so without it the
        # replaced conversation's words stay on screen under a context count
        # that has just reset to nearly nothing.
        conversation_id = None
        try:
            row = await self._get_row(session_id)
            if row:
                conversation_id = row["conversation_id"]
        except Exception:  # noqa: BLE001 — a view, never the conversation
            log.debug("dashboard feed could not read %s", session_id, exc_info=True)
        self.dashboard.begin(
            session_id, mind_id=mind_id, conversation_id=conversation_id
        )
        if kind == "user":
            # Only the chat path brackets its turns. Saying so is what lets a
            # pty conversation — which never publishes a `result` — be held to
            # the shorter silence ceiling instead of lingering for a quarter
            # of an hour in a column somebody could be using.
            self.dashboard.frame(session_id)
        # And then observed regardless of which branch opened it. Every
        # harness `tool_result` rides on an entry of type `user`, so framing
        # and returning showed a column full of commands going out with
        # nothing ever coming back.
        self.dashboard.observe(session_id, event)

    async def _publish_session_event(self, session_id: str, event: dict[str, Any]) -> None:
        """Fan out a session event to all passive observers."""
        # Never let a feed bookkeeping fault break the delivery it rides on:
        # the observers below are a live conversation, the feed is a view of it.
        try:
            await self._note_dashboard_event(session_id, event)
        except Exception:  # noqa: BLE001
            log.debug("dashboard feed ignored an event for %s", session_id, exc_info=True)
        watchers = list(self._observer_queues.get(session_id, ()))
        for queue in watchers:
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                continue

    @staticmethod
    def terminal_client_ref(session_id: str) -> str:
        """The surface key a browser tile holds a conversation under.

        Derived from the conversation rather than from the tile, because the
        key is a primary key: `active_sessions` is keyed `(client_type,
        client_ref)`, so any key shared between conversations lets one
        conversation's attach silently unbind another's. A shared constant is
        the worst case — every open tile overwrites one row, the Stop hook's
        pre-flight answers yes on somebody else's binding, `arm_rotation`
        stages the carry-forward onto the wrong session and `respawn-pane -k`
        lands on a pane nowhere near its threshold. One key per conversation
        makes that collision unrepresentable.
        """
        return f"terminal-{session_id}"

    async def adopt_into_terminal(self, session_id: str) -> dict:
        """Hand a conversation to a browser tile, and to nothing else.

        A tile reaches `attach-pty` directly, so before this nothing bound the
        conversation to a surface at all: the row sat in `sessions` with no row
        in `active_sessions`. `_routing_for` then yielded no `client_ref` for
        the pane's environment, and the Stop hook's liveness pre-flight — which
        asks whether this conversation is its surface's active one — was
        answered truthfully with no on every fire, so a rotation was never
        armed. One pane ran eight days to 1834 messages and `Prompt is too
        long`.

        The repair is an adoption, not a second binding beside the chat's. A
        conversation cannot be hosted by two surfaces: `send_message` decides
        whether a harness is already running by looking at its own process
        table, which knows nothing of tmux, so a chat whose active binding
        pointed at a pane-hosted conversation would spawn a rival
        `--resume` on one transcript and both would append. So the tile takes
        it: the chat-side process is released first, ownership is retargeted to
        the terminal surface, and the chat's own key is left exactly where it
        was, pointing at whatever conversation the chat was already on.

        Releasing before retargeting is the same order `activate_session`
        uses and for the same reason — a refusal from the mind must abort the
        handover rather than leave a second writer running, so
        `MindCallFailed` propagates and the caller refuses the attach.

        A chat-armed rotation is cleared on the way through. Only
        `send_message` finalizes that flag and the chat will never call it for
        this conversation again, so leaving it set strands the session on a
        rotation nothing can complete; the pane's own hook re-arms as a staged
        terminal rotation on its next turn.

        Returns the routing the pane should carry.
        """
        session = await self._get_row(session_id)
        if not session:
            raise ValueError(f"Session not found: {session_id}")
        # The row's own id, never the caller's argument: `get_session`
        # resolves an id by prefix, and inserting the prefix writes a binding
        # that fails the foreign key — unhandled, before the handshake, which
        # the tile reads as a mind with no attach route.
        sid = session["id"]
        client_ref = self.terminal_client_ref(sid)
        routing = {
            "surface": TERMINAL_SURFACE,
            "surface_id": client_ref,
            "client_ref": client_ref,
        }

        already_here = (
            session.get("surface") == TERMINAL_SURFACE
            and session.get("surface_id") == client_ref
        )
        if not already_here:
            # Releasing ends the chat-side process whatever it is doing, and
            # a turn it is in the middle of dies with it: the sender's stream
            # just stops. A terminal opened on a conversation that is
            # answering somebody waits its turn instead - the attach is
            # refused, the same way a failed release refuses it, and nothing
            # has been touched.
            if self.dashboard.state(sid)["generating"]:
                raise MindCallFailed(
                    f"session {sid} is mid-turn on {session.get('surface')!r}; "
                    "a terminal may take it once the turn has finished"
                )
            # Ends the chat-side harness only. The pane being attached to is
            # the `terminal` surface and releasing that would kill the tmux
            # session this attach is for.
            await self.release_on_mind(sid, "stream")

        async def _adopt(unit) -> None:
            # Serialized across processes as well as within this one: the
            # sequence is a delete followed by a write, and two of them
            # interleaved leave two bindings for one conversation with no
            # key to catch it.
            await unit.hold(f"session:{sid}")
            # The arm survives the adoption. It used to be cleared, because
            # an arm meant "retire this row for a successor" and a pane's row
            # must not be retired; now it means "replace the conversation
            # under this row", which is what the pane's own fire will do.
            # Clearing it here left a conversation over its threshold with
            # nothing able to rotate it — one pane ran eight days to 1834
            # messages that way.
            await _update_session(
                sid, surface=TERMINAL_SURFACE, surface_id=client_ref,
                terminal_held=True, unit=unit,
            )
            await core.unbind_session(sid, unit=unit)
            await core.bind_surface(
                client_type=TERMINAL_SURFACE, client_ref=client_ref,
                session_id=sid, unit=unit,
            )

        lock = self._locks.setdefault(sid, asyncio.Lock())
        async with lock:
            try:
                await _atomically(_adopt)
            except MissingReference as exc:
                # Ended between the read above and the binding.
                raise ValueError(f"Session not found: {session_id}") from exc
        if not already_here:
            log.info(
                "Session %s adopted by terminal (was %s/%s)",
                sid, session.get("surface"), session.get("surface_id"),
            )
            log_event(
                log, "session.adopted", session_id=sid,
                surface=TERMINAL_SURFACE, surface_id=client_ref,
                previous_surface=session.get("surface"),
                previous_surface_id=session.get("surface_id"),
            )
        return routing

    async def activate_session(
        self, session_id: str, client_type: str, client_ref: str,
        surface: str | None = None, surface_id: str | None = None,
    ) -> dict:
        """Set a session as active on a client surface. Respawn if idle.

        Passing ``surface``/``surface_id`` makes this an *adoption*: a
        session another surface holds moves here. That means ending the
        outgoing process — two harness processes on one conversation each
        hold it in memory, neither sees the other's turns, and both append
        turns the other doesn't know happened — and retargeting the row so
        replies and unsolicited turns follow the session to its new home.
        The conversation itself is untouched: it lives in the transcript,
        and the respawn below resumes it with everything the other surface
        said still in it.
        """
        lock = self._locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            session = await self._get_row(session_id)
            if not session:
                raise SessionNotFound(f"Session not found: {session_id}")
            _refuse_pending_creation(session)
            if session["status"] == "closed":
                raise SessionClosed(f"Session {session_id} is closed")
            resuming = session["status"] == "suspended"
            adopting = bool(surface_id) and (
                session["surface_id"] != surface_id or session["surface"] != surface
            )
            if adopting:
                # A refusal here must stop the adoption. The rule underneath every
                # handover is one live harness process per conversation, and
                # retargeting ownership over a terminal that is still running puts
                # a `--resume` process beside it, both appending to one transcript.
                # Better a `/switch` that fails out loud. Done before the unit:
                # it is a call to the mind, and no transaction waits on one.
                try:
                    await self.release_on_mind(session_id, "terminal")
                except MindCallFailed as exc:
                    log.error("Refusing to adopt session %s: %s", session_id, exc)
                    raise

            # Waking, retargeting and binding are one change: a failure between
            # them left a session re-owned but bound to nothing, or awake and
            # bound nowhere. `resume_session` makes the same writes as one unit.
            async def _take(unit) -> None:
                await unit.hold(f"session:{session_id}")
                if adopting:
                    await _update_session(
                        session_id, surface=surface, surface_id=surface_id,
                        status="idle", unit=unit,
                    )
                    await core.unbind_session(session_id, unit=unit)
                elif resuming:
                    await _update_session(session_id, status="idle", unit=unit)
                await core.bind_surface(
                    client_type=client_type, client_ref=client_ref,
                    session_id=session_id, unit=unit,
                )

            try:
                await _atomically(_take)
            except MissingReference as exc:
                # Ended under the lock's nose: a kill takes no turn lock.
                raise SessionNotFound(f"Session not found: {session_id}") from exc
            if adopting:
                log.info("Session %s adopted by %s/%s (was %s/%s)", session_id,
                         surface, surface_id, session["surface"], session["surface_id"])
                log_event(
                    log, "session.adopted", session_id=session_id,
                    surface=surface, surface_id=surface_id,
                    previous_surface=session["surface"], previous_surface_id=session["surface_id"],
                )
            session = await self._get_row(session_id)
            if session is None:
                raise SessionNotFound(f"Session not found: {session_id}")

            if session["status"] == "idle" and session_id not in self._procs:
                # A row that never took a turn is a new conversation in all
                # but name, and is held to the same rule as one.
                if not await self._had_turns(session_id):
                    await self._refuse_unavailable_harness(
                        session["mind_id"], await self.conversation_harness(session)
                    )
                routing = await self._routing_for(session)
                await self._spawn(
                    session_id,
                    session["model"],
                    resume_sid=session["conversation_id"],
                    mind_id=session["mind_id"],
                    **routing,
                )
                await _update_session(session_id, status="running")

            return await self._session_dict(session_id)

    # ------------------------------------------------------------------
    # Messaging
    # ------------------------------------------------------------------
    async def send_message(
        self,
        session_id: str,
        content: str,
        images: list[dict] | None = None,
        *,
        goal_rounds: int | None = None,
        resend: bool = False,
        brief_from: str | None = None,
        _wake_ids: list[int] | None = None,
    ):
        """Send a message and yield NDJSON response events.

        ``goal_rounds`` is passed to the mind for a dispatch that asks for a
        goal. ``resend`` marks this turn as the one re-send a message gets
        after its turn overflowed the window: a second overflow is reported
        and stops, rather than rotating again.

        Two endings replace the conversation before the caller sees an end.
        A turn that overflowed its model's window is rotated straight away
        and the same message sent again on the fresh conversation, so the
        message is not lost to a conversation that can no longer take it. A
        goal run that stopped after a round because the conversation reached
        its threshold is rotated and the goal dispatched again, with the
        rounds it had left, onto the fresh one.

        ``brief_from`` names the conversation that asked to be woken about
        this message; its watch arms when this turn is written. ``_wake_ids``
        is set only by the gateway delivering a wake: such a turn is refused
        when the sender is mid-turn, and when it ends it wakes nobody.

        However the turn ends - a result, an error, a cut stream, a caller
        that went away - exactly one stop is recorded afterwards, and the
        watchers of this session are woken from it.
        """
        lock = self._locks.setdefault(session_id, asyncio.Lock())
        if _wake_ids is not None and lock.locked():
            # Checked here, with no await before the acquire below, so a turn
            # cannot begin in the gap: a wake is held, never queued behind.
            raise SenderBusy(session_id)
        turn: dict = {}
        finished = False

        async def finish() -> None:
            nonlocal finished
            if not finished:
                finished = True
                await asyncio.shield(self._finish_turn(
                    session_id, turn, brief_from=brief_from, wake_ids=_wake_ids))

        try:
            # The lock is held across the replacement and the turn that
            # follows it. The conversation is replaced under this same row,
            # so a message typed meanwhile queues behind the re-send rather
            # than overtaking it onto the fresh conversation.
            async with lock:
                # An interrupt asked while nothing was running, or asked of a
                # turn that finished first, must not make this turn's own
                # dropped stream read as a stop somebody asked for.
                self._interrupts_asked.pop(session_id, None)
                self._interrupts_unconfirmed.pop(session_id, None)
                self._turn_result_seen.pop(session_id, None)
                outcome: dict = {}
                # Story 1067: a rotation — or a goal run continuing into its
                # next round — is one turn seen from the outside, and a stop
                # asked at any moment of it stops the turn. A pass dispatched
                # as a re-send is such a continuation from its first moment —
                # a gateway restarted between the overflow and the re-send
                # resumes the debt as exactly this pass — and every pass the
                # continuation goes on with is told it is one.
                rotation_pass = bool(resend)
                try:
                    from comms import mind_maintenance
                    row = await self._get_row(session_id)
                    if row:
                        await mind_maintenance.check(row['mind_id'])
                    while True:
                        outcome: dict = {}
                        async for event in self._send_locked(
                            session_id, content, images, goal_rounds=goal_rounds,
                            resend=resend, outcome=outcome, turn=turn,
                            brief_from=brief_from,
                            wake_ids=_wake_ids, rotation_pass=rotation_pass,
                        ):
                            if event.get("type") == "result":
                                turn["result"] = event
                            yield event
                        if outcome.get("started"):
                            turn["user_turn_id"] = outcome.get("user_turn_id")
                            turn["answer_turn_id"] = outcome.get("answer_turn_id")
                            turn["unaccepted"] = bool(outcome.get("unaccepted"))
                            turn["content"] = content
                            turn["resend"] = resend
                        follow = outcome.get("next")
                        # A request to stop belongs to the pass it was asked
                        # of — unless the pass ended needing a replacement
                        # (story 1067). A rotation or a goal run's continuation
                        # is one turn seen from the outside: a stop asked at
                        # any moment of it, during a pass's stream or while
                        # the conversation is being replaced beneath the lock,
                        # stops the turn where it stands, and the re-send
                        # never begins. Checked here
                        # and not only inside a stream, because the replacement
                        # runs between the two: a stop asked while the
                        # conversation is being replaced is asked of no stream,
                        # and the pass-boundary clearing below would otherwise
                        # lose it exactly as it was asked. The request is
                        # consumed, never left for the next pass to read —
                        # and it is consumed only after the owed re-send has
                        # been cleared: the clear is the write that makes the
                        # stop true on the row, a gateway restarted with the
                        # debt still there sends the message the operator
                        # stopped, so spending the request first would leave
                        # the stop gone and the debt standing should that one
                        # write fail (PR 501 Minor 2). A clear that fails
                        # propagates: the turn ends as the failure it is,
                        # loudly, and the request stands unspent.
                        if follow and self._interrupts_asked.get(session_id, 0) > 0:
                            # The clear is retried a few times: it is the
                            # write that makes the stop true on the row, a
                            # database that refuses it once may refuse it a
                            # moment less, and the debt standing on the row
                            # is what a restart would send. A clear that
                            # fails every time still propagates — the debt
                            # standing is named by the failure, not hidden
                            # by it (PR 501 Minor 2).
                            for _attempt in range(3):
                                try:
                                    await self._clear_resend(session_id)
                                    break
                                except Exception:
                                    if _attempt == 2:
                                        raise
                                    log.warning(
                                        "clear of the owed re-send for "
                                        "session %s refused (attempt %d); "
                                        "retrying", session_id, _attempt + 1)
                                    await asyncio.sleep(0.05 * (_attempt + 1))
                            if await self._take_interrupt_request(session_id):
                                stopped = self._stopped_on_request_event(session_id)
                                await self._publish_session_event(session_id, stopped)
                                turn["result"] = stopped
                                yield stopped
                                break
                            # The stop did not stand: the mind refused the
                            # gateway's credential, was unreachable, or never
                            # answered within the wait, and its request is
                            # withdrawn or discarded. The turn goes on as the
                            # re-send it was, and the debt is put back on the
                            # row before it does: the clear above was the
                            # write that made the stop true on the row while
                            # the stop was weighed, and a gateway restarted
                            # during a re-send whose debt was already off
                            # sends nothing on resume — the message is never
                            # answered, with nothing said (PR 501 Minor 2).
                            # The restore is shielded: a consumer that walks
                            # away during its write or its backoff sleeps ends
                            # the turn, and the debt is put back on the row
                            # anyway — a cancel there used to end the turn
                            # with the debt off the row, the same silent state
                            # (PR 501 Minor 5 of the re-review). A restore
                            # that fails every time still ends as the failure
                            # it is, loudly: the turn ends on it while its
                            # consumer is there, and the shielded task reports
                            # it when the consumer is gone — errors are never
                            # silent.
                            if follow.get("resend"):
                                async def _restore_owed_re_send() -> None:
                                    for _attempt in range(3):
                                        try:
                                            # The write names the state the
                                            # boundary's clear left the slot
                                            # in: the debt goes back only
                                            # while the slot is still empty,
                                            # so a stalled restore that lands
                                            # after a newer message has owed
                                            # its own debt cannot overwrite
                                            # it — the newer message is the
                                            # one a restart sends, and the
                                            # older one's restore is skipped,
                                            # said not hidden (PR 501 Minor 5
                                            # of the re-review, the edges'
                                            # completion).
                                            changed = await core.update_session_if(
                                                session_id,
                                                expected={"resend_content": None},
                                                resend_content=follow["content"],
                                                resend_images=(
                                                    json.dumps(follow["images"])
                                                    if follow.get("images") else None),
                                                resend_goal_rounds=follow.get("goal_rounds"),
                                                resend_dispatched_at=None,
                                            )
                                            if not changed["rows"]:
                                                # The row count cannot say which
                                                # of the two it found: a newer
                                                # message's debt has taken the
                                                # slot, or the conversation was
                                                # killed during the restore — a
                                                # kill takes no turn lock — and
                                                # the row is gone. What is known
                                                # is said, not the cause that
                                                # may be false (PR 501 Nit 4 of
                                                # the re-review).
                                                log.warning(
                                                    "the owed re-send for session %s "
                                                    "was not restored: the debt slot "
                                                    "was not the empty one this "
                                                    "restore was written against — a "
                                                    "newer message's debt holds it, "
                                                    "or the conversation was killed "
                                                    "and the row is gone — and what "
                                                    "a restart acts on is the row as "
                                                    "it stands", session_id)
                                            return
                                        except Exception:
                                            if _attempt == 2:
                                                raise
                                            log.warning(
                                                "restore of the owed re-send for "
                                                "session %s refused (attempt %d); "
                                                "retrying", session_id, _attempt + 1)
                                            await asyncio.sleep(0.05 * (_attempt + 1))

                                _restore = asyncio.ensure_future(
                                    _restore_owed_re_send())

                                def _restore_failed(task: asyncio.Future) -> None:
                                    # The consumer may be gone with the turn
                                    # that walked away from it; the failure is
                                    # reported here rather than lost with the
                                    # generator.
                                    if (not task.cancelled()
                                            and task.exception() is not None):
                                        log.error(
                                            "restore of the owed re-send for "
                                            "session %s failed: %s",
                                            session_id, task.exception())

                                _restore.add_done_callback(_restore_failed)
                                await asyncio.shield(_restore)
                        # A request to stop belongs to the pass it was asked
                        # of. A replacement pass (rotation, overflow re-send,
                        # next goal round) is a different turn and starts
                        # clean, so a request left standing after a pass that
                        # ends without one is cleared here.
                        self._interrupts_asked.pop(session_id, None)
                        if not follow:
                            break
                        # From here on every pass is a continuation — a
                        # rotation's re-send or a goal run's next round — and
                        # the turn is one the operator's stop can end at any
                        # moment (story 1067).
                        rotation_pass = True
                        turn.pop("result", None)
                        content = follow["content"]
                        images = follow.get("images")
                        goal_rounds = follow.get("goal_rounds")
                        resend = bool(follow.get("resend"))
                except BaseException:
                    turn["raised"] = True
                    turn["unaccepted"] = bool(outcome.get("unaccepted"))
                    if outcome.get("started"):
                        turn["user_turn_id"] = outcome.get("user_turn_id")
                        turn["content"] = content
                        turn["resend"] = resend
                    raise
                finally:
                    # Inside the lock: a message queued behind this turn must
                    # not begin before this turn's ending is on the record,
                    # or it could read this turn's wake mark as its own.
                    await finish()
        finally:
            # Never reached the lock (cancelled while queued): nothing began.
            await finish()

    async def _undo_unaccepted_turn(
        self, session_id: str, user_turn_id: int, wake_ids: list[int] | None,
    ) -> None:
        async def _undo(unit) -> None:
            await core.delete_turn(user_turn_id, unit=unit)
            if wake_ids:
                await watches.undeliver(wake_ids, unit=unit)
            else:
                # A wake sent again after a restart: the ids are gone, and the
                # wakes it carried are the sender's delivered ones whose turn
                # is still open.
                await watches.undeliver_open(session_id, unit=unit)

        try:
            await _atomically(_undo)
        except Exception:
            log.exception("could not undo an unaccepted turn of %s", session_id)

    @staticmethod
    def _turn_succeeded(result: dict | None) -> bool:
        """Whether a turn's final result is one that finished, not one that died."""
        if not result:
            return False
        reason = result.get("stop_reason") or result.get("outcome")
        return not (
            result.get("is_error") or result.get("error_code")
            # Cut short by a request to stop: a turn that did not finish,
            # recorded as its own `stopped` outcome and told to the watcher
            # as a stop asked for (story 1068); a cut stream is still a death.
            or result.get("stopped_on_request")
            or result.get("subtype") == "error"
            or reason in ("error", "failed", "cancelled", ROTATION_NEEDED))

    @staticmethod
    def _result_says_cut_short(event: dict) -> bool:
        """A result the harness itself marks as stopped before it finished."""
        return (
            event.get("stop_reason") in ("stopped", "cancelled")
            or event.get("error_code") == "TURN_INCOMPLETE"
            or event.get("subtype") in ("interrupted", "error_during_execution")
        )

    async def _take_interrupt_request(self, session_id: str,
                                      *, on_drop: bool = False) -> bool:
        """Whether somebody asked to stop this session's turn; asking is spent.

        A stop still waiting on the mind's answer is waited for first, bounded
        by that call's own five seconds: until the mind has said it stopped
        something, a stream that ended may equally be a mind that fell over.

        `on_drop` — the drop paths' call, a stream that ended with no result
        or a transport error: the requests a nothing_running answer deferred
        are weighed after the wait, not before it. An answer landing during
        the wait defers its request after a weigh-before-pop would have
        passed, and the drop would read as the stop it was not (PR 501
        edges): the deferred requests are taken back first — the mind carried
        nothing out, and the drop that followed is the drop it is (story
        1058) — and a confirmed request, if one stands beside them, still
        reads the ending. A stop asked after the wait began is waited for in
        turn: the settling list is re-snapshot and the weigh runs again until
        no answer is in flight and no deferral stands, so a second
        nothing_running landing after the first weigh is taken back with it.
        """
        waiting = list(self._interrupts_settling.get(session_id, ()))
        while True:
            if waiting:
                try:
                    await asyncio.wait_for(
                        asyncio.gather(*(event.wait() for event in waiting)), timeout=6)
                except asyncio.TimeoutError:
                    log.error("stop request on session %s never settled; a drop is shown as a fault",
                              session_id)
                    self._interrupts_asked.pop(session_id, None)
                    # Once asked is discarded wholesale, the deferrals are
                    # stale by definition: a count left standing would take
                    # back a request the next pass never deferred.
                    self._interrupts_unconfirmed.pop(session_id, None)
                    return False
            if not on_drop:
                return self._interrupts_asked.pop(session_id, 0) > 0
            for _ in range(self._interrupts_unconfirmed.pop(session_id, 0)):
                self._withdraw_interrupt_request(session_id)
            if (not self._interrupts_settling.get(session_id)
                    and not self._interrupts_unconfirmed.get(session_id)):
                return self._interrupts_asked.pop(session_id, 0) > 0
            waiting = list(self._interrupts_settling.get(session_id, ()))

    def _withdraw_interrupt_request(self, key: str) -> None:
        """Take back one request that stopped nothing, leaving any other standing.

        Counted, so a second stop that finds nothing running (the first already
        ended the process) cannot erase the first one's request.
        """
        left = self._interrupts_asked.get(key, 0) - 1
        if left > 0:
            self._interrupts_asked[key] = left
        else:
            self._interrupts_asked.pop(key, None)

    @staticmethod
    def _stopped_on_request_event(session_id: str) -> dict:
        """The result a turn ends on when somebody asked for it to stop.

        `stop_reason: stopped` is what the dsh harness already says for a turn
        killed on purpose, so a surface reads one word for every harness.
        """
        return {
            "type": "result", "session_id": session_id,
            "stop_reason": "stopped", "is_error": False,
            "stopped_on_request": True,
        }

    async def _finish_turn(
        self, session_id: str, turn: dict, *, brief_from: str | None,
        wake_ids: list[int] | None,
    ) -> None:
        """Record how a turn ended and wake the session's watchers from it.

        The one place every ending passes: it runs in the `finally` of
        `send_message`. A turn that never began - refused before its user
        row was written - is no stop of this session, so it wakes nobody,
        except that the conversation that asked to be woken about a brief
        which was accepted and then failed to begin is told it died.
        """
        try:
            user_turn = turn.get("user_turn_id")
            if user_turn is not None and turn.get("unaccepted"):
                # A wake is known by its ids, or, for one sent again after a
                # restart (which carries none), by the sender's wake turn
                # still being open: the gateway's own record, not the text,
                # so a person's message that merely begins "[wake]" is never
                # taken for one.
                if wake_ids is not None or (
                        turn.get("resend") and await watches.turn_is_wake(session_id)):
                    # A wake the mind never took was not delivered: it is no
                    # stop of this session, the row it wrote goes so the
                    # history shows no failed attempt, and the wakes it
                    # carried go back to being owed for the next check.
                    await self._undo_unaccepted_turn(session_id, user_turn, wake_ids)
                    return
                # Any other message the mind never took stays in the history
                # (feature 2.1 had erased it) and is one turn that died: one
                # stop keyed on the turn, which the slow check skips because the turn
                # already has a stop, so it never records a second one. The key
                # says the mind never took it (a turn it took and died on is
                # `t`): a switch hands a conversation over only if a transcript
                # exists. A brief's watch was armed
                # just below this row, so that stop is also the one wake its
                # sender is owed.
                owed = await self._record_stop(
                    session_id, f"{NEVER_TOOK_KEY}{user_turn}", "died",
                    wake=await watches.turn_is_wake(session_id), turn_id=user_turn)
                self._wake(owed)
                self._wake_when_idle(session_id)
                return
            if user_turn is None:
                if brief_from:
                    await watches.owe_wake(
                        session_id, brief_from, f"b{uuid.uuid4().hex}", "died")
                    self._wake([brief_from])
                return
            result = turn.get("result")
            # A turn cut short by a request to stop says so in its own
            # result, on every harness: the stop is recorded as `stopped`,
            # and its watcher is told in plain words it was stopped on
            # request (story 1068), never folded into "ended" or "died".
            stopped = bool(result) and bool(result.get("stopped_on_request"))
            ended = (not stopped and not turn.get("raised")
                     and self._turn_succeeded(result))
            # The stop record and the ending's clear are kept apart: a
            # database error on the stop record is reported here and costs
            # neither the wake nor the clear. In the shape where the consumer
            # walked away, the ending's clear is the only clear of the thread
            # the turn left unfinished, and a clear a failing stop record
            # skipped leaves the row keeping the dropped thread for a respawn
            # to resume (PR 501 Minor 4 of the re-review).
            try:
                is_wake = (wake_ids is not None
                           or await watches.turn_is_wake(session_id))
                owed = await self._record_stop(
                    session_id, f"t{user_turn}",
                    "stopped" if stopped else ("ended" if ended else "died"),
                    wake=is_wake, turn_id=user_turn,
                    # Named even when the turn died: a reply it stored before
                    # failing is part of this stop, and left unnamed the slow
                    # check would find it and announce it as a stop of its own.
                    answer_turn_id=turn.get("answer_turn_id"))
                if is_wake:
                    await watches.end_wake_turn(session_id)
                self._wake(owed)
                # A sender that was busy goes idle here: what was held for it
                # arrives now, as one message.
                self._wake_when_idle(session_id)
            except Exception:
                log.exception("could not record how a turn of %s ended",
                              session_id)
            # A turn that ends without reading a result left its thread
            # unfinished exactly as a stop or a death does. The durable copy
            # is cleared here — in the shielded ending, which runs even when
            # the consumer walked away and the stream's own drop paths never
            # ran — and not by the adapter's report alone: the report travels
            # a second connection and can be lost, and a row keeping the
            # dropped thread is the story 1072 failure a respawn then
            # resumes (PR 501 Minor 3). It runs last, past the turn the mind
            # never took and the turn that never began — a turn of neither
            # left a thread of its own unfinished — and past the stop record
            # and the wake, so a clear that fails cannot cost either; and it
            # runs whatever the stop record did, a stop record that fails
            # cannot cost the clear (PR 501 edges; Minor 4 of the re-review).
            # The thread is this turn's own, on the turn's dictionary: an
            # ending that outlives its lock after a double cancel pops the
            # thread of the turn it belongs to, and the expected-thread guard
            # then refuses a later turn's newer thread (PR 501 Minor 2 of the
            # re-review).
            thread = turn.pop("harness_thread", None)
            if thread and not turn.get("result") and not turn.get("unaccepted"):
                try:
                    await self._clear_dropped_thread(session_id, thread)
                except Exception:
                    log.exception("could not clear the thread a turn of %s "
                                  "left unfinished", session_id)
        except Exception:
            log.exception("could not record how a turn of %s ended", session_id)

    async def _send_locked(
        self,
        session_id: str,
        content: str,
        images: list[dict] | None,
        *,
        goal_rounds: int | None,
        resend: bool,
        outcome: dict,
        turn: dict,
        brief_from: str | None = None,
        wake_ids: list[int] | None = None,
        rotation_pass: bool = False,
    ):
        """One turn of `send_message`, under its lock.

        A turn ending in a replacement leaves what to send next in
        ``outcome["next"]``. ``rotation_pass`` says this pass runs inside a
        rotation whose replacement has already been owed once: a stop asked
        at any moment of that rotation stops the turn (story 1067), so the
        result below reads it differently from a first pass's.
        """
        replaced: dict | None = None
        session = await self._get_row(session_id)
        if not session:
            raise ValueError(f"Session not found: {session_id}")

        # Refuse to send to deliberately-closed sessions. Without this
        # guard, the respawn path below would resurrect the session
        # (with its old conversation_id as --resume) and the rotation cycle
        # never actually transitions the conversation to a fresh one.
        _refuse_pending_creation(session)
        if session.get("status") in ("closed", "suspended"):
            status = session["status"]
            log.info("send_message: refusing %s session=%s", status, session_id)
            raise ValueError(f"Session {session_id} is {status}")

        # A pending rotation happens HERE, on the user's turn. The Stop hook
        # armed this row after writing the carry-forward; the harness
        # conversation under it is replaced now, and this message is then
        # delivered normally as the first turn of the new one. The row, its
        # id, its label and its ledger are untouched — the only thing that
        # rotates is the conversation.
        #
        # Never a row a pane holds. That conversation is also answered by
        # chat processes — the console's message route, a model change — and
        # replacing it from here would respawn the pane under somebody
        # mid-keystroke. Its turns go on to the current conversation until
        # the pane's own hook fires.
        if (session.get("rotation_armed") == ROTATION_ARMED
                and not self._pane_holds(session)):
            try:
                await self._replace_conversation(
                    session,
                    model=session["model"],
                    effort=session.get("effort"),
                    window=session.get("context_window"),
                    threshold=session.get("context_threshold"),
                )
            except (MindCallFailed, SwitchWontFit, ValueError) as exc:
                # Still armed, so the next turn tries again. This one is
                # answered in the conversation it was typed into, which is
                # over its threshold but intact — the alternative is
                # refusing a message the user has already sent.
                log.error(
                    "rotation: could not replace the conversation of %s: %s; "
                    "delivering on the conversation it was typed into",
                    session_id, exc,
                )
            else:
                # The row is the same row; its conversation is not. Every
                # read below — the respawn check, the conversation id, the
                # status — has to be of the conversation that now exists.
                session = await self._get_row(session_id) or session

        mind_id = session["mind_id"]
        log.info("send_message: start session=%s mind=%s", session_id, mind_id)
        log_event(
            log, "turn.started", session_id=session_id, mind_id=mind_id,
            content_chars=len(content), image_count=len(images or []),
        )
        t0 = time.monotonic()

        # Respawn if needed
        needs_respawn = session_id not in self._procs
        if not needs_respawn:
            proc_or_state = self._procs[session_id]
            # CLI processes have returncode; SDK state dicts do not
            if hasattr(proc_or_state, "returncode") and proc_or_state.returncode is not None:
                needs_respawn = True

        if needs_respawn:
            log.info("send_message: respawn session=%s mind=%s model=%s", session_id, mind_id, session["model"])
            log_event(log, "session.respawn.started", session_id=session_id,
                      mind_id=mind_id, model=session["model"])
            routing = await self._routing_for(session)
            await self._spawn(
                session_id,
                session["model"],
                resume_sid=session["conversation_id"],
                mind_id=mind_id,
                **routing,
            )
            await _update_session(session_id, status="running")

        # Prepend current datetime so Claude always has temporal context
        now_str = datetime.now(_local_zone()).strftime("%A, %B %-d, %Y at %-I:%M %p %Z")
        stamped_content = f"[{now_str}]\n{content}"

        # Mark this conversation active and running for the duration
        await _update_session(session_id, last_active=time.time(), status="running")

        # What the ledger and the live feed hold of this message. A wake's
        # capability reaches the mind in `stamped_content` and goes no further.
        recorded = _without_capability(content)

        # Update summary + seed context on first message
        if session["opening_line"] == "New session":
            await _update_session(session_id, opening_line=recorded[:100].strip())

            # Memory-3: prepend relevant past memories to first message
            loop = asyncio.get_event_loop()
            seeded = await loop.run_in_executor(None, _fetch_memories_sync, content, mind_id)
            if seeded:
                stamped_content = f"{seeded}\n\n{stamped_content}"
                log.debug("Context seeding injected %d chars", len(seeded))

        await self._publish_session_event(
            session_id,
            {
                "type": "user",
                "session_id": session_id,
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": recorded}],
                },
            },
        )

        async def _ledger(unit) -> int:
            turn = await core.record_turn(
                session_id=session_id, role="user", content=_storable(recorded),
                created_at=time.time(), unit=unit,
            )
            if resend:
                # Dispatched: from here a gateway restart must not send it
                # again, since the mind may already be answering it.
                await _update_session(
                    session_id, resend_dispatched_at=time.time(), unit=unit
                )
            if wake_ids:
                # Handed to the sender in the same change that writes the
                # turn: a crash leaves the wake owed, or delivered, never both.
                await watches.mark_delivered(wake_ids, unit=unit)
            if brief_from:
                # The brief's own turn exists now. Only stops of turns from
                # here on wake the watch.
                await watches.arm(
                    session_id, brief_from, turn["row"]["id"] - 1, unit=unit)
            return turn["row"]["id"]

        try:
            user_turn_id = await _atomically(_ledger)
        except MissingReference as exc:
            # Ended mid-turn: a kill takes no turn lock, so the row can go
            # between the read at the top and this write.
            raise ValueError(
                f"Session {session_id} ended — caller should open a new session"
            ) from exc
        # A stored user turn is the point at which a turn exists. A refusal
        # before it invents no stop; anything after it is a turn that ended
        # or died, and `send_message` records which.
        outcome["started"] = True
        outcome["user_turn_id"] = user_turn_id
        outcome["answer_turn_id"] = None

        # Route message to mind container via HTTP, stream SSE response
        proc_info = self._procs.get(session_id)
        if not proc_info or not proc_info.get("_mind_url"):
            outcome["unaccepted"] = True
            raise ValueError(f"No mind container URL for session {session_id}")

        mind_url = proc_info["_mind_url"]

        import aiohttp
        retried = False
        _answer = _TurnAnswer(
            dsh=await self.conversation_harness(session) == "dsh")
        _pinned_sid = session.get("conversation_id") or None
        _harness_sid = session.get("harness_sid") or None
        _sid_warned = False
        _turn_events: list[dict] = []
        body = {"content": stamped_content, "images": images}
        if goal_rounds:
            body["goal_rounds"] = int(goal_rounds)
        while True:
            # Each pass's stream opens with this pass's ending unread: a stop
            # answered nothing_running mid-pass defers until this pass's
            # result is read, and a flag a previous pass left must not keep
            # it standing unconfirmed-free (PR 501 edges).
            self._turn_result_seen.pop(session_id, None)
            # The thread this pass opens on is the row's, until the pass
            # mints one. `_finish_turn` reads it back to clear the durable
            # copy of a turn that ends without a result (PR 501 Minor 3).
            # It is held on the turn's own dictionary, never on one keyed by
            # session: an ending that outlives its lock — a second cancel
            # while the lock's finally awaits the shielded ending — must pop
            # the thread of the turn it belongs to, not a later turn's that
            # has since written the shared key (PR 501 Minor 2 of the
            # re-review).
            if _harness_sid:
                turn["harness_thread"] = _harness_sid
            else:
                turn.pop("harness_thread", None)
            # The credential is resolved before the post, never inside its
            # arguments: a lookup that fails — the mind's key cut off, the
            # broker read of it failing — raises before any connection opens,
            # and the mind never took the turn. Marking it unaccepted keeps
            # the row's thread, which belongs to the previous completed turn:
            # a turn the mind never took clears nothing (PR 501 Major 1).
            # The guard takes BaseException, not only Exception: the lookup
            # suspends on the broker and key reads, and a cancel landing
            # there — a websocket or SSE disconnect, a gateway shutdown —
            # arrives as CancelledError, which is a BaseException. The turn
            # it ends was never taken by the mind either, and the same
            # invariant holds for it (PR 501 Major 1, the edges' completion).
            try:
                headers = await self._mind_auth_headers_for_session(
                    session_id, mind_id
                )
            except BaseException:
                outcome["unaccepted"] = True
                raise
            try:
                async with aiohttp.ClientSession(read_bufsize=10 * 1024 * 1024) as http:
                    async with http.post(
                        f"{mind_url}/sessions/{session_id}/message",
                        json=body,
                        headers=headers,
                        # Long Claude turns (heavy thinking + tool use) can exceed 10 min.
                        # Cap on no-data-received instead of total elapsed so we don't
                        # truncate legitimate long turns (which the bot then sees as
                        # ClientPayloadError / TransferEncodingError).
                        timeout=aiohttp.ClientTimeout(total=None, sock_read=600),
                    ) as resp:
                        if resp.status == 404:
                            # Session doesn't exist on mind container. If
                            # the conversation was deliberately ended, don't
                            # resurrect it — raising lets the caller fall
                            # through to ensure_session and open a fresh one.
                            # Otherwise (idle eviction etc.) respawn once.
                            # A row that is *gone* is the ordinary shape of
                            # an ended conversation now, and reads as final
                            # for the same reason a closed one did: a kill
                            # takes no turn lock, so it lands mid-turn, and
                            # falling through here would spawn a harness on
                            # the transcript of the conversation just ended.
                            outcome["unaccepted"] = True
                            fresh = await self._get_row(session_id)
                            if not fresh or fresh.get("status") == "closed":
                                log.info(
                                    "Session %s has ended; not respawning",
                                    session_id,
                                )
                                raise ValueError(
                                    f"Session {session_id} ended — caller should open a new session"
                                )
                            if not retried:
                                retried = True
                                log.info("Session %s not found on %s, respawning", session_id, mind_url)
                                routing = await self._routing_for(session)
                                await self._spawn(
                                    session_id, session["model"],
                                    resume_sid=session.get("conversation_id"),
                                    mind_id=mind_id,
                                    **routing,
                                )
                                continue
                            raise ValueError(f"Session {session_id} not found after respawn")

                        if resp.status == 401:
                            # The mind is up and said no. Reported as
                            # itself: a credential the broker never
                            # learned, or one that has since rotated,
                            # looks nothing like a mind that is down and
                            # must not be diagnosed as one.
                            await resp.read()
                            outcome["unaccepted"] = True
                            log.error(
                                "Mind %s refused the gateway's credential "
                                "for session %s", mind_id, session_id,
                            )
                            err_event = {
                                "type": "result",
                                "subtype": "error",
                                "is_error": True,
                                "result": (
                                    f"Mind '{mind_id}' refused this "
                                    f"gateway's credential. Re-register "
                                    f"the mind so the broker holds its "
                                    f"current session token."
                                ),
                            }
                            await self._publish_session_event(session_id, err_event)
                            if resend:
                                # The mind answered with an error, so the
                                # re-send is settled, not pending: a
                                # restart sending it again would answer a
                                # message the operator was told failed.
                                await self._clear_resend(session_id)
                            yield err_event
                            return

                        if resp.status != 200:
                            # Any other error from the mind: surface the
                            # real failure instead of silently ending the
                            # stream (the SSE line-reader below would find
                            # no `data:` lines in a JSON error body and
                            # yield nothing, so the surface shows a
                            # useless generic error).
                            body_text = await resp.text()
                            outcome["unaccepted"] = True
                            try:
                                detail = json.loads(body_text).get("error", body_text)
                            except (json.JSONDecodeError, AttributeError):
                                detail = body_text
                            detail = detail or f"HTTP {resp.status}"
                            log.error(
                                "Mind %s returned HTTP %s for session %s: %s",
                                mind_id, resp.status, session_id, detail,
                            )
                            err_event = {
                                "type": "result",
                                "subtype": "error",
                                "is_error": True,
                                "result": (
                                    f"ERROR from mind '{mind_id}' "
                                    f"(HTTP {resp.status}): {detail}"
                                ),
                            }
                            await self._publish_session_event(session_id, err_event)
                            if resend:
                                # The mind answered with an error, so the
                                # re-send is settled, not pending: a
                                # restart sending it again would answer a
                                # message the operator was told failed.
                                await self._clear_resend(session_id)
                            yield err_event
                            return

                        outcome["unaccepted"] = False
                        async for line in resp.content:
                            line = line.decode().strip()
                            if not line or not line.startswith("data: "):
                                continue
                            data = line[6:]  # strip "data: " prefix
                            try:
                                event = json.loads(data)
                            except json.JSONDecodeError:
                                continue

                            observer_only = bool(event.pop("_observer_only", False))
                            _turn_events.append(event)
                            if event.get("type") == "dsh_report":
                                _answer.expect_report(event.get("report"))
                            if event.get("type") == "result":
                                # The pass has an ending on this stream now.
                                # A stop asked from here is of the turn
                                # between its passes — the replacement gap —
                                # and the boundary must still hear it (PR 501
                                # Major 1), so it is remembered for
                                # `interrupt_session` to weigh.
                                self._turn_result_seen[session_id] = True

                            ending = self._replacing_ending(event, resend)
                            if ending:
                                replaced = {**ending, "session": session,
                                            "events": _turn_events,
                                            "goal_rounds": goal_rounds,
                                            "user_turn_id": user_turn_id}
                                break

                            # Codex cannot adopt conversation_id. Its structured
                            # observer event is the authoritative moment a
                            # provider thread is minted; retain that second
                            # identity before hiding the observer-only event
                            # from chat surfaces.
                            if event.get("type") == "codex_event":
                                raw_event = event.get("event") or {}
                                if raw_event.get("type") == "thread.started":
                                    thread_id = (raw_event.get("thread_id") or "").strip()
                                    if thread_id:
                                        await self.set_harness_sid(session_id, thread_id)
                                        _harness_sid = thread_id
                                        # The thread this turn is running on,
                                        # for the ending's own clear (PR 501
                                        # Minor 3): a turn that ends without
                                        # a result leaves it unfinished.
                                        turn["harness_thread"] = thread_id

                            # Detect stale --resume
                            if (
                                not retried
                                and event.get("type") == "result"
                                and event.get("is_error")
                                and any(
                                    "No conversation found" in e
                                    for e in event.get("errors", [])
                                )
                            ):
                                log.warning("Stale resume for session %s — retrying", session_id)
                                retried = True
                                await self._kill_process(session_id)
                                # Mint the replacement here rather than
                                # blanking the column and letting the mind
                                # invent one: a session is never without a
                                # conversation id, not even for the width
                                # of a respawn.
                                fresh_sid = str(uuid.uuid4())
                                await _update_session(
                                    session_id, conversation_id=fresh_sid,
                                    conversation_started_at=time.time(),
                                )
                                _pinned_sid = fresh_sid
                                _sid_warned = False
                                routing = await self._routing_for(session)
                                await self._spawn(
                                    session_id, session["model"],
                                    resume_sid=fresh_sid,
                                    mind_id=mind_id,
                                    **routing,
                                )
                                break

                            # The physical ending of the turn, captured
                            # before any relabelling: a stop asked during a
                            # rotation's re-send that the pass answers anyway
                            # is reported as stopped (story 1067), but the
                            # turn ran on its thread to completion and the
                            # thread is valid — the clear below follows the
                            # physical ending, not the reported one. A
                            # result the mind emitted before it spawned
                            # anything carries no stop_reason and drops no
                            # thread, so it clears nothing either.
                            _turn_did_not_finish = (
                                event.get("type") == "result"
                                and event.get("stop_reason")
                                in ("stopped", "cancelled", "error")
                            )

                            if event.get("type") == "result" and await self._take_interrupt_request(session_id):
                                # The turn ended on a result of its own. If that
                                # result says it was cut short, it was cut short
                                # by the stop somebody asked for; a result that
                                # says anything else (an error, an answer) is
                                # reported as it came, never relabelled — unless
                                # the stop was asked during a continuation pass,
                                # a rotation's re-send or a goal run's next
                                # round (story 1067). There such a pass is one
                                # turn seen from the outside and a stop asked
                                # at any moment of it stops the turn, so an
                                # answer that raced
                                # in behind the stop is not an ending the
                                # operator let happen. The reply the mind wrote
                                # is still recorded below; it is the ending that
                                # says what happened. A failing re-send is not
                                # relabelled: the error is the ending, and an
                                # error is never silent — replacing it with
                                # "stopped on request" would drop its code and
                                # message, and read as a turn that completed
                                # without error, spending a handover that never
                                # landed (PR 501 Major 2). A first pass reports
                                # its error as it came the same way.
                                if self._result_says_cut_short(event):
                                    event = {**event, "stopped_on_request": True}
                                elif rotation_pass and not event.get("is_error"):
                                    event = self._stopped_on_request_event(session_id)
                            if _turn_did_not_finish:
                                # A turn that did not finish leaves its thread
                                # unfinished on the mind, and the adapter
                                # reports the drop — but that report travels a
                                # second connection and can be lost. Reading
                                # the ending here is ordered after every event
                                # of this turn in this stream, and before the
                                # consumer can walk away from the result, so
                                # the row's durable copy is cleared here too:
                                # a respawn is never handed a thread whose last
                                # turn did not finish, and the message after
                                # the stop is answered as itself (story 1072).
                                # A row gone mid-turn is the ordinary shape of
                                # an ended conversation, as it is for every
                                # write in this loop.
                                await _update_session(session_id,
                                                      harness_sid=None)
                            await self._publish_session_event(session_id, event)
                            if observer_only:
                                continue
                            yield event

                            # Accumulate assistant text for turn storage
                            if event.get("type") == "assistant":
                                msg = event.get("message") or {}
                                _content = msg.get("content") or event.get("content") or event.get("delta") or event.get("text") or ""
                                if isinstance(_content, list):
                                    _content = "".join(c.get("text", "") for c in _content if isinstance(c, dict) and c.get("type") == "text")
                                if isinstance(_content, str) and _content:
                                    _answer.add(_content)

                            now = time.time()
                            await _update_session(session_id, last_active=now)

                            # The harness echoes the conversation id we
                            # pinned it to. It is not news, and it is not
                            # authority: the row was written at session
                            # creation. Log a divergence, never follow it.
                            event_sid = event.get("session_id")
                            if (
                                event_sid
                                and event_sid not in (_pinned_sid, _harness_sid)
                                and not _sid_warned
                            ):
                                _sid_warned = True
                                log.warning(
                                    "Mind %s reported conversation %s for session %s, "
                                    "which is pinned to %s — ignoring",
                                    mind_id, event_sid, session_id, _pinned_sid,
                                )

                            if event.get("type") == "result":
                                if resend:
                                    # The re-send got its answer, or its
                                    # error: either way it is not owed.
                                    await self._clear_resend(session_id)
                                # Same reasoning as record_turn: a completed
                                # turn is the evidence the rotation took. The
                                # terminal Stop hook is not the only way a
                                # rotated conversation gets its first turn —
                                # a `/switch` hands the conversation to a chat
                                # surface, and without this the seed would
                                # outlive it and be re-applied on top of the
                                # transcript the next time a tile opened cold.
                                #
                                # Only a turn that completed without error:
                                # a handover the harness choked on has not
                                # landed, and the next spawn must carry it
                                # again.
                                outcome["answer_turn_id"] = await self._close_turn(
                                    session_id, _answer.text(), now,
                                    landed=_pinned_sid if not event.get("is_error") else None,
                                )
                                elapsed = time.monotonic() - t0
                                log.info("send_message: result session=%s elapsed=%.1fs", session_id, elapsed)
                                log_event(
                                    log, "turn.completed", session_id=session_id,
                                    mind_id=mind_id, elapsed_ms=round(elapsed * 1000, 1),
                                )
                                if elapsed > 30:
                                    log.warning("send_message: slow response session=%s mind=%s elapsed=%.1fs", session_id, mind_id, elapsed)
                                return
                        else:
                            # The stream ended with no result. Somebody asking
                            # for the stop is the one cause the gateway knows
                            # of, so it says so: without this the surface sees
                            # only a stream that ended, which is what a broken
                            # connection looks like too. A request deferred by
                            # a mind that answered nothing_running is taken
                            # back after the settling wait — the mind carried
                            # nothing out, and the drop that followed is the
                            # drop it is (story 1058).
                            #
                            # A turn that ran on a thread and ended here left
                            # that thread unfinished: the durable copy is
                            # cleared by the gateway that read the drop
                            # itself, before the settling wait and not by the
                            # adapter's report alone — the report travels a
                            # second connection and can be lost, and the row
                            # keeping the dropped thread is the story 1072
                            # failure a respawn then resumes (PR 501 Minor 3).
                            if _harness_sid:
                                await self._clear_dropped_thread(
                                    session_id, _harness_sid)
                            if await self._take_interrupt_request(session_id,
                                                                  on_drop=True):
                                stopped = self._stopped_on_request_event(session_id)
                                if resend:
                                    await self._clear_resend(session_id)
                                await self._publish_session_event(session_id, stopped)
                                yield stopped
                            return  # stream exhausted
            except aiohttp.ClientError as exc:
                # Not taken only while the mind never answered. Once it has
                # said 200 it took the turn and may still be running it, so
                # the turn stays on the record and ends as a death: undoing
                # it would owe the wake again and a second copy would go out
                # beside the first.
                if not _turn_events and outcome.get("unaccepted") is not False:
                    outcome["unaccepted"] = True
                # As above: a turn the mind took and then lost left its
                # thread unfinished, and the durable copy is cleared here —
                # not by the adapter's report alone, which can be lost (PR
                # 501 Minor 3). A turn the mind never took has no thread of
                # this turn to clear.
                if _harness_sid and outcome.get("unaccepted") is False:
                    await self._clear_dropped_thread(session_id, _harness_sid)
                # A request deferred by a nothing_running answer is taken back
                # after the settling wait, as above: the transport that
                # followed it is the drop it is, not the stop (story 1058).
                if not outcome.get("unaccepted") and await self._take_interrupt_request(
                        session_id, on_drop=True):
                    # The interrupt closes the mind's end of this stream, and a
                    # closed stream can surface here as a transport error. It is
                    # the stop that was asked for, not a mind that fell over.
                    stopped = self._stopped_on_request_event(session_id)
                    if resend:
                        await self._clear_resend(session_id)
                    await self._publish_session_event(session_id, stopped)
                    yield stopped
                    return
                log.error("Mind container %s unreachable for session %s: %s", mind_url, session_id, exc)
                if resend:
                    await self._clear_resend(session_id)
                yield {"type": "result", "is_error": True, "errors": [f"Mind container unreachable: {exc}"]}
                return
            break  # exit retry loop on success

        if replaced is not None:
            if replaced["kind"] == "goal" and _answer.pieces:
                outcome["answer_turn_id"] = await self._close_turn(
                    session_id, _answer.text(), time.time(), landed=None,
                )
            settled = await self._settle_replacing_ending(replaced, content, images)
            for notice in settled.get("notices") or []:
                yield notice
            if settled.get("next"):
                outcome["next"] = settled["next"]


    async def _close_turn(
        self, session_id: str, reply: str, at: float, *, landed: str | None,
    ) -> int | None:
        """Put a turn's reply on the ledger, and clear the seed it delivered.

        ``landed`` names the conversation a turn completed on without error;
        a carry-forward composed for it has reached a transcript and is
        spent. One unit, so the ledger never shows the reply while the seed
        that turn delivered is still owed. A row ended mid-turn has no
        ledger left to write to, and that is not this turn's failure.
        """
        if not reply and not landed:
            return None
        written: dict = {}

        async def _write(unit) -> None:
            if reply:
                stored = await core.record_turn(
                    session_id=session_id, role="assistant", content=_storable(reply),
                    created_at=at, unit=unit,
                )
                written["id"] = stored["row"]["id"]
            if landed:
                await core.update_session_if(
                    session_id, expected={"carry_forward_sid": landed},
                    carry_forward=None, carry_forward_sid=None,
                    carry_forward_at=None, unit=unit,
                )

        try:
            await _atomically(_write)
        except MissingReference:
            log.info("session %s ended before its reply was recorded", session_id)
            return None
        return written.get("id")

    @staticmethod
    def _replacing_ending(event: dict, resend: bool) -> dict | None:
        """Whether this event ends the turn by needing the conversation replaced.

        An overflow, on any harness, arrives as a result carrying
        ``CONTEXT_WINDOW_EXCEEDED``; a re-sent message overflowing again is
        its own kind, because it is reported rather than rotated a second
        time. A goal run asking to rotate says ``rotation_needed`` and names
        the goal with the rounds it has left; one with none left is simply
        finished.
        """
        if event.get("type") != "result":
            return None
        if event.get("error_code") == CONTEXT_WINDOW_EXCEEDED:
            return {"kind": "overflow_again" if resend else "overflow", "result": event}
        outcome = event.get("stop_reason") or event.get("outcome")
        goal = event.get("goal")
        if outcome == ROTATION_NEEDED and isinstance(goal, dict):
            rounds = _positive_int(goal.get("roundsLeft", goal.get("rounds_left")))
            objective = str(goal.get("objective") or "").strip()
            if rounds and objective:
                return {"kind": "goal", "result": event, "objective": objective,
                        "rounds": rounds}
        return None

    async def _settle_replacing_ending(
        self, replaced: dict, content: str, images: list[dict] | None,
    ) -> dict:
        """Replace the conversation a turn ended needing replaced.

        Returns the notices to yield and, under ``next``, the turn to send
        on the fresh conversation. Runs under the session's lock, and the
        replacement keeps the row, so the caller sends that turn under the
        same lock.
        """
        session = replaced["session"]
        session_id = session["id"]
        model = session["model"]
        kind = replaced["kind"]
        if kind == "overflow_again":
            # Not sent again, and not answered: the turn never happened, and
            # nothing is owed. One change, so the ledger and the debt agree.
            async def _forget(unit) -> None:
                await unit.hold(f"session:{session_id}")
                await core.delete_turn(replaced["user_turn_id"], unit=unit)
                await self._clear_resend(session_id, unit=unit)

            await _atomically(_forget)
            row = await self._get_row(session_id) or {}
            size = len(content.encode("utf-8")) // 4
            threshold = _nonnegative_int(row.get("context_threshold"))
            text = (
                f"{model} ran out of room again, on a fresh conversation, so I've "
                f"stopped rather than rotate a second time. Your message is about "
                f"{size:,} tokens on its own"
                + (f" and this conversation rotates at {int(threshold):,}"
                   if threshold is not None else "")
                + ". Nothing more was sent."
            )
            log_event(log, "turn.overflow_repeated", session_id=session_id,
                      mind_id=session["mind_id"], model=model, message_tokens=size,
                      threshold=threshold)
            notice = _notice_event(text)
            await self._publish_session_event(session_id, notice)
            failed = {**replaced["result"], "result": text}
            await self._publish_session_event(session_id, failed)
            return {"notices": [notice, failed]}

        window = _positive_int(session.get("context_window"))
        threshold = _nonnegative_int(session.get("context_threshold"))
        if not window:
            # A conversation that never reported still has a model, and the
            # model has a window: the listing is where it is written down.
            try:
                offered = await self.mind_model_row(
                    session["mind_id"], model,
                    harness=await self.conversation_harness(session),
                )
            except MindCallFailed:
                offered = None
            window = _positive_int((offered or {}).get("context_window"))
            if window and threshold is None:
                percent = self._rotation_percent(session, offered)
                threshold = window * percent // 100 if percent is not None else None
        if kind == "overflow":
            note = failed_turn_note(
                completed_tool_calls(replaced["events"]),
                (replaced["result"] or {}).get("traffic"),
            )
            message = content
        else:
            note = ""
            message = replaced["objective"]
        try:
            await self._replace_conversation(
                session, model=model, effort=session.get("effort"), window=window,
                threshold=threshold, note=note, message=message,
            )
        except Exception as exc:
            log.exception("could not replace the conversation of session %s", session_id)
            what = "ran out of room" if kind == "overflow" else "reached its threshold mid-goal"
            why = exc.reason if isinstance(exc, SwitchWontFit) else str(exc)
            notice = _notice_event(
                f"This conversation {what} on {model} and couldn't be moved to a "
                f"fresh one: {why}"
            )
            await self._publish_session_event(session_id, notice)
            await self._publish_session_event(session_id, replaced["result"])
            return {"notices": [notice, replaced["result"]]}
        if kind == "goal":
            log_event(log, "session.goal_rotated", session_id=session_id,
                      mind_id=session["mind_id"], rounds_left=replaced["rounds"])
            return {"next": {"content": replaced["objective"],
                             "goal_rounds": replaced["rounds"]}}

        # The failed turn never happened as far as the conversation is
        # concerned: the message is about to be sent again, and a ledger
        # holding it twice puts it twice into any late-turn fold. Taken out
        # only now the fresh conversation exists; a replacement that failed
        # leaves the message on record where it was typed.
        #
        # And the debt is recorded in the same change, before anything is
        # sent, so a gateway that dies in the gap still knows the message is
        # owed (see resume_pending_resends) - with everything it was sent
        # with. Two units here once lost the message from the ledger with
        # nothing recording that it was owed.
        goal_rounds = replaced.get("goal_rounds")

        async def _owe(unit) -> None:
            await unit.hold(f"session:{session_id}")
            await core.delete_turn(replaced["user_turn_id"], unit=unit)
            await _update_session(
                session_id, resend_content=content,
                resend_images=json.dumps(images) if images else None,
                resend_goal_rounds=goal_rounds, resend_dispatched_at=None,
                unit=unit,
            )

        await _atomically(_owe)
        tokens = session.get("context_tokens")
        text = (
            f"{model} ran out of room for this conversation"
            + (f" (about {int(tokens):,} tokens)" if tokens else "")
            + ". It's moved to a fresh conversation carrying a summary, and your "
            "message is being sent again there."
        )
        log_event(log, "turn.overflow_rotated", session_id=session_id,
                  mind_id=session["mind_id"], model=model, tokens=tokens)
        notice = _notice_event(text)
        await self._publish_session_event(session_id, notice)
        return {"notices": [notice],
                "next": {"content": content, "images": images,
                         "goal_rounds": goal_rounds, "resend": True}}

    async def _clear_resend(self, session_id: str, *, unit: Any = None) -> None:
        """Nothing is owed a re-send on this row any more."""
        await _update_session(
            session_id, resend_content=None, resend_images=None,
            resend_goal_rounds=None, resend_dispatched_at=None, unit=unit,
        )

    async def pending_resends(self) -> list[dict]:
        """Messages owed a re-send that no gateway has dispatched yet."""
        owed = []
        for row in await core.pending_resends(statuses_excluded=_RETIRED):
            try:
                images = json.loads(row["resend_images"]) if row["resend_images"] else None
            except ValueError:
                images = None
            owed.append({"session_id": row["id"], "content": row["resend_content"],
                         "images": images, "goal_rounds": row["resend_goal_rounds"]})
        return owed

    async def resume_pending_resends(self) -> int:
        """Send every message a restart interrupted between rotation and re-send.

        The surface that sent it is no longer waiting on this stream, so the
        answer reaches it the way every observer's does — the session's event
        stream — and the ledger. One that was already dispatched is left
        alone: the mind may well have answered it, and a message sent twice
        is the failure the dispatch stamp exists to prevent.
        """
        count = 0
        for owed in await self.pending_resends():
            count += 1
            try:
                async for _event in self.send_message(
                    owed["session_id"], owed["content"], images=owed["images"],
                    goal_rounds=owed["goal_rounds"], resend=True,
                ):
                    pass
            except Exception:
                log.exception("re-send for session %s failed", owed["session_id"])
        return count

    # ------------------------------------------------------------------
    # Model switching
    # ------------------------------------------------------------------
    def _claim_turn_lock(self, session_id: str) -> asyncio.Lock:
        """Take the session's turn lock for an operation that respawns in place.

        A harness switch kills the harness process and starts a
        new one. Done while a turn is streaming, that destroys the answer being
        written and leaves the surface awaiting a stream with nothing behind
        it — on Telegram a typing indicator that never stops, indistinguishable
        from a mind still thinking.

        The lock is *taken*, not merely tested. Testing it and proceeding is
        check-then-act across the `/models` round trip that follows, which runs
        to ten seconds: a message typed in that window passes `send_message`'s
        own idle check, takes this lock and starts streaming, and the switch
        then kills it anyway. Worse, `send_message` decides whether to respawn
        on `session_id not in self._procs`, which `_kill_process` has just
        emptied — so that turn spawns a second harness process on the same
        conversation, untracked and therefore never reaped.

        Acquiring an uncontended `asyncio.Lock` does not yield, so there is no
        window between finding it free and holding it.
        """
        lock = self._locks.setdefault(session_id, asyncio.Lock())
        if lock.locked():
            raise ValueError(
                "This conversation is mid-answer. Let it finish, or interrupt "
                "it, then try again."
            )
        return lock

    async def switch_model(self, session_id: str, model: str) -> dict:
        """Move this conversation onto another model on the same harness.

        A conversation the new model can hold resumes under the same id, the
        way it always has. One it cannot is handed over instead: resumed, it
        would either overflow on its first turn or rotate straight away, and
        a model that takes no images would be handed a transcript full of
        them. "Cannot hold" is the last measured size over the new model's
        *threshold* — the point it would rotate at, not the hard limit — and
        a size nobody measured is never assumed to fit.

        Either way the row takes the new model's window and threshold now,
        so the dashboard and the next rotation check read the room the
        conversation actually has rather than the room it had.
        """
        session = await self._get_row(session_id)
        if not session:
            raise ValueError(f"Session not found: {session_id}")

        lock = self._claim_turn_lock(session_id)
        async with lock:
            # Read again under the lock: a switch that held it before this
            # call took it has replaced the conversation the first read saw.
            session = await self._get_row(session_id) or session
            _refuse_pending_creation(session)
            offered = await self.mind_model_row(
                session["mind_id"], model,
                harness=await self.conversation_harness(session),
            )
            if offered is None:
                raise ValueError(
                    f"Model {model!r} is not one this mind may run. "
                    "Its provider decides that, not the hive."
                )
            # An effort the new model does not take drops to that model's own
            # default rather than spawning the harness on a value it rejects.
            effort = session.get("effort")
            if effort not in effort_levels_of(offered):
                effort = None

            window = _positive_int(offered.get("context_window"))
            percent = self._rotation_percent(session, offered)
            threshold = (window * percent // 100
                         if window is not None and percent is not None else None)
            why = await self._why_it_will_not_fit(session, model, offered, threshold)
            if why:
                new_id = await self._replace_conversation(
                    session, model=model, effort=effort, window=window,
                    threshold=threshold,
                )
                log_event(
                    log, "session.model_handover", session_id=session_id,
                    mind_id=session["mind_id"],
                    model=model, previous_model=session["model"],
                    tokens=session.get("context_tokens"), threshold=threshold,
                )
                answer = await self._session_dict(new_id) or {}
                answer["warning"] = (
                    f"{why} — so it moved to a fresh conversation on {model}, "
                    f"carrying a summary of this one."
                )
                answer["handed_over"] = True
                return answer

            await self._kill_process(session_id)
            await _update_session(
                session_id, model=model, effort=effort, status="running",
                context_window=window, context_threshold=threshold,
            )

            routing = await self._routing_for(session)
            await self._spawn(
                session_id,
                model,
                resume_sid=session["conversation_id"],
                mind_id=session["mind_id"],
                **routing,
            )

        return await self._session_dict(session_id)

    async def _why_it_will_not_fit(
        self, session: dict, model: str, offered: dict, threshold: int | None,
    ) -> str:
        """Why ``model`` cannot take this conversation as it stands, or "".

        Images first: a model that does not take them cannot read the
        transcript at all, whatever its size. A model whose image support
        nobody has recorded is trusted only while the conversation is not
        known to hold any.
        """
        if session.get("context_has_images") and offered.get("accepts_images") is not True:
            return f"This conversation holds images and {model} doesn't take them"
        tokens = session.get("context_tokens")
        if tokens is None:
            # Nothing measured. A conversation that has had no turn has
            # nothing to outgrow anything; one that has is never assumed to
            # fit, since the failure that assumption buys is an overflow.
            if not await self._had_turns(session["id"]) and not session.get("carry_forward"):
                return ""
            return (
                f"This conversation's size hasn't been measured, so there's "
                f"no telling whether {model} can hold it"
            )
        if threshold is None:
            # Its size is the opening it was given, and with nothing in it
            # there is nothing to carry over: it moves as it stands.
            if not await self._had_turns(session["id"]) and not session.get("carry_forward"):
                return ""
            return (
                f"There's no knowing where {model} would rotate, so there's no "
                f"telling whether it can hold this conversation"
            )
        if int(tokens) >= threshold:
            return (
                f"This conversation is about {int(tokens):,} tokens and {model} "
                f"rotates at {threshold:,}"
            )
        return ""

    @staticmethod
    def _rotation_percent(session: dict, offered: dict | None) -> int | None:
        """The percentage this mind reports for its model, or unknown.

        Capacity is model-owned; the rotation percentage is mind-owned. The
        ratio implied by a previous report cannot stand in for a missing live
        preference, especially after changing models or saving a new value.
        """
        del session
        value = (offered or {}).get("rotation_threshold_percent")
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 100:
            return None
        return value

    async def _rotation_seed_budget(
        self, session_id: str | None, surface: str = PROCESS,
    ) -> int | None:
        """The room a rotation of this conversation has for its seed, or None
        when nothing about its model's size is known. The harness's own
        overhead sits under the threshold beside it."""
        row = await self._get_row(session_id) if session_id else None
        if not row or (row.get("context_threshold") is None
                       and not row.get("context_window")):
            return None
        overhead = await self.harness_overhead(
            row["mind_id"], await self.conversation_harness(row), row.get("model") or "",
            surface,
        )
        return seed_budget_bytes(
            row.get("context_threshold"), row.get("context_window"), overhead=overhead,
        )

    async def _plan_opening(
        self, *, mind_id: str, client_ref: str | None, harness: str, model: str,
        threshold: int | None, window: int | None, held: bool, message: str = "",
    ) -> tuple[str, int]:
        """Compose the prompt and size the handover a conversation about to
        open on ``model`` will carry, or refuse the move.

        The room is the new model's threshold (half its window where nobody
        knows the threshold) less the harness's own overhead and the message
        the conversation opens with. The handover is always sized as if the
        composed prompt rides beside it, a pane's included: a pane can be
        gone by the time it lands, or adopted by a chat surface later, and
        either way a process opens on both. The prompt is trimmed — session
        memory, then recent memory — to at most half the room; the soul is
        never trimmed. The handover has whatever the prompt leaves.

        A model with no room for the harness and the soul beside the least
        handover worth sending is refused with ``SwitchWontFit`` before
        anything is torn down. A conversation a pane holds is sized against
        the larger of the pane's and the process's overhead. With nothing
        about the model's size known, the prompt is whole and the handover
        has the ceiling less it.

        Returns the prompt and the handover's byte budget.
        """
        overhead = await self.harness_overhead(mind_id, harness, model, PROCESS)
        if held:
            overhead = max(overhead, await self.harness_overhead(mind_id, harness, model, PANE))
        room = opening_room_bytes(threshold, window, overhead)
        fixed = len((message or "").encode("utf-8"))
        available = None if room is None else room - fixed
        prompt = await self._compose_soul(
            mind_id, client_ref,
            max_bytes=None if available is None else max(0, available // 2),
            harness=harness,
        )
        carried = len(prompt.encode("utf-8"))
        if available is None:
            return prompt, max(SEED_MIN_BYTES, HANDOVER_MAX_BYTES - carried - fixed)
        budget = available - carried
        if budget < SEED_MIN_BYTES:
            limit = (
                f"rotates at {int(threshold):,} tokens" if _nonnegative_int(threshold) is not None
                else f"has room for about {(_positive_int(window) or 0) // 2:,} tokens"
            )
            raise SwitchWontFit(
                f"{model} can't take this conversation: it {limit}, {harness} "
                f"puts about {overhead:,} in front of it, and the soul alone is "
                f"about {carried // ESTIMATED_CHARS_PER_TOKEN:,}, which leaves no "
                f"room for the conversation itself."
            )
        return prompt, min(HANDOVER_MAX_BYTES, budget)

    async def _replace_conversation(
        self,
        session: dict,
        *,
        model: str,
        effort: str | None,
        window: int | None,
        threshold: int | None,
        note: str = "",
        message: str = "",
        deliver_message: bool = False,
    ) -> str:
        """Start a fresh conversation under this row, carrying this one forward.

        The handover is the same render a harness switch uses — the mind
        reads its own transcript and cuts it to size — sized so that it, the
        soul beside it and ``message`` together sit under ``threshold``.
        ``note`` goes on the end of it. ``deliver_message`` folds ``message``
        into the opening turn rather than leaving it to the caller to send:
        a pane's rotation is fired from its ``UserPromptSubmit`` hook, so the
        respawn is what submits what the user typed, and a caller that could
        re-send it does not exist.

        The row is kept, as a harness switch keeps it: its id, name and
        ledger are the conversation's identity, and only the harness
        conversation under it is new. A live pane is respawned onto the new
        conversation in place; anything else is respawned the way a switch
        respawns it. Any rotation armed or staged belonged to the
        conversation being replaced, and goes with it — its on-disk marker
        included, which only the mind can reach.

        Returns the session id, which is unchanged.
        """
        session_id = session["id"]
        mind_id = session["mind_id"]
        harness = await self.conversation_harness(session)
        routing = await self._routing_for(session)
        held = bool(session.get("terminal_held")) or (
            (session.get("surface") or "").split(":", 1)[0] == TERMINAL_SURFACE
        )
        system_prompt_blocks, budget = await self._plan_opening(
            mind_id=mind_id, client_ref=routing["client_ref"], harness=harness,
            model=model, threshold=threshold, window=window, held=held,
            message=f"{note}\n\n{message}" if note else message,
        )
        prior = await self.get_carry_forward(
            session_id, session.get("conversation_id") or ""
        ) or ""
        undelivered = (
            session.get("carry_forward_sid")
            and session.get("carry_forward_sid") == session.get("conversation_id")
        )
        handover = await self._render_handover_on_mind(
            mind_id,
            harness=harness,
            conversation_id=session.get("conversation_id") or "",
            harness_sid=session.get("harness_sid") or "",
            summary=await self._latest_session_memory(session),
            budget_bytes=budget,
            had_turns=not undelivered and await self._had_turns(session_id),
            prior_handover=prior,
            session_id=session_id,
        )
        if note:
            handover = f"{handover}\n\n{note}" if handover else note

        # What the conversation opens on. A pane's own typed turn rides in
        # here because the respawn is the only thing that will submit it.
        opening = f"{handover}\n\n{message}" if (deliver_message and message) else handover

        new_sid = str(uuid.uuid4())
        respawned_pane = False
        if held:
            try:
                await _update_session(session_id, model=model, effort=effort)
                respawned_pane = await self._rotate_pty_on_mind(
                    session_id=session_id, new_conversation_id=new_sid, model=model,
                    mind_id=mind_id, system_prompt=system_prompt_blocks,
                    user_prompt=opening,
                    client_ref=routing["client_ref"],
                    surface=session.get("surface"),
                    surface_id=session.get("surface_id"),
                )
            except MindCallFailed as exc:
                await _update_session(
                    session_id, model=session["model"], effort=session.get("effort")
                )
                raise ValueError(
                    f"Couldn't move the terminal onto {model}: {exc}"
                ) from exc
        if not respawned_pane:
            # No pane took the new conversation, so a process has to: a new
            # id with nothing behind it would strand the row on a
            # conversation that was never started.
            await self._kill_process(session_id)
        old_sid = session.get("conversation_id") or ""
        now = time.time()
        await _update_session(
            session_id, model=model, effort=effort, conversation_id=new_sid,
            harness_sid=None, rotation_armed=0, carry_forward=opening,
            carry_forward_sid=new_sid, carry_forward_at=now, status="running",
            last_active=now, conversation_started_at=now,
        )
        # Both surfaces open on the soul: a pane takes it as the respawn's
        # system prompt, a process as its prompt blocks. A pane handed the
        # handover alone would be a conversation that remembers what it was
        # doing and not who it is.
        # A message the caller will send itself is counted beside the
        # opening; one delivered inside it is already in there.
        await self._open_conversation_size(
            session_id, model, system_prompt_blocks, opening,
            "" if deliver_message else message,
            mind_id=mind_id, harness=harness, surface=PANE if respawned_pane else PROCESS,
            window=window, threshold=threshold,
            prompt_cap=len(system_prompt_blocks.encode("utf-8")),
        )
        self.dashboard.forget(session_id)
        await self._clear_rotation_marker_on_mind(session_id, mind_id, old_sid)
        if not respawned_pane:
            await self._spawn(
                session_id, model,
                resume_sid=new_sid,
                mind_id=mind_id,
                system_prompt_blocks=system_prompt_blocks,
                **routing,
            )
        return session_id

    async def _clear_rotation_marker_on_mind(
        self, session_id: str, mind_id: str, conversation_id: str,
    ) -> None:
        """Have the mind drop a staged rotation's marker for a replaced conversation.

        The marker lives on the mind's disk, keyed by the conversation it was
        staged for. That conversation is gone; a marker left behind would
        have the next typed message wait on a summary of it. Best-effort: a
        mind predating the route answers 404, and the marker then expires on
        its own.
        """
        if not conversation_id:
            return
        mind_url = await self._mind_url_for_session(session_id, mind_id)
        if not mind_url:
            return
        import aiohttp
        try:
            async with aiohttp.ClientSession() as http:
                async with http.delete(
                    f"{mind_url}/sessions/{session_id}/rotation-marker",
                    params={"conversation_id": conversation_id},
                    headers=await self._mind_auth_headers_for_session(session_id, mind_id),
                    timeout=aiohttp.ClientTimeout(total=5),
                ) as resp:
                    await resp.read()
                    if resp.status >= 400:
                        log.info("rotation-marker clear on mind %s answered %s",
                                 mind_id, resp.status)
        except Exception as exc:
            log.info("rotation-marker clear on mind %s failed: %s", mind_id, exc)

    # ------------------------------------------------------------------
    # Harness switching
    # ------------------------------------------------------------------
    async def switch_harness(self, session_id: str, harness: str, model: str) -> dict:
        """Move this conversation onto another harness and model.

        The same row throughout — its id, label and ledger are the
        conversation's identity — under a fresh conversation id, since no
        harness can resume another's transcript. What carries the
        conversation across is the handover: the old conversation rendered
        to plain text by the mind, stored on the row, and delivered to the
        new harness as its opening user turn by every spawn until a turn
        completes without error.

        The order is the guarantee. The handover is rendered *before*
        anything is killed, so a conversation that cannot be rendered is
        refused with the old harness still running. And a new harness that
        will not start puts the row back — harness, model, conversation id,
        thread id and effort — and respawns the old one, so a failed switch
        leaves the conversation where it was rather than nowhere.
        """
        session = await self._get_row(session_id)
        if not session:
            raise ValueError(f"Session not found: {session_id}")
        _refuse_pending_creation(session)
        session_id = session["id"]
        mind_id = session["mind_id"]
        target = normalise_harness(harness)

        # A pane's harness lives in tmux, out of reach of the kill below, so a
        # conversation a pane holds is moved by respawning that pane in place
        # onto the new harness's CLI rather than by a kill and a chat spawn.
        held = bool(session.get("terminal_held")) or (
            (session.get("surface") or "").split(":", 1)[0] == TERMINAL_SURFACE
        )
        # The same harness is not a handover: its own transcript resumes.
        if target == await self.conversation_harness(session):
            return await self.switch_model(session_id, model)

        lock = self._claim_turn_lock(session_id)
        async with lock:
            listing = await self.mind_harnesses(mind_id)
            if not listing:
                raise ValueError(
                    "Couldn't read which harnesses this mind offers right now."
                )
            entry = next(
                (h for h in listing.get("harnesses") or [] if h.get("name") == target),
                None,
            )
            if entry is None:
                raise ValueError(f"This mind has no {target!r} harness.")
            if not entry.get("available"):
                raise ValueError(
                    f"{target} isn't available on this mind: "
                    f"{entry.get('reason') or 'no reason given'}."
                )
            offered = await self.mind_model_row(mind_id, model, harness=target)
            if offered is None:
                raise ValueError(
                    f"Model {model!r} is not one {target} may run on this mind."
                )
            effort = session.get("effort")
            if effort not in effort_levels_of(offered):
                effort = None
            # The percentage is the new model's own. The row's ratio belongs
            # to the model being left, which is never this one.
            window = _positive_int(offered.get("context_window"))
            percent = self._rotation_percent(session, offered)
            threshold = (window * percent // 100
                         if window is not None and percent is not None else None)

            old_harness = await self.conversation_harness(session)
            # Composed before the render, and before anything else is asked
            # of the mind: the soul and the new harness's own overhead sit
            # beside the handover under the new model's threshold, so the
            # handover is sized around them — and a model with no room for
            # them is refused while nothing has moved.
            routing = await self._routing_for(session)
            system_prompt_blocks, budget = await self._plan_opening(
                mind_id=mind_id, client_ref=routing["client_ref"], harness=target,
                model=model, threshold=threshold, window=window, held=held,
            )
            await self._check_skills_on_mind(mind_id)
            # Switched again before any turn: the previous handover never
            # reached a transcript, so the mind is handed it to render in
            # front of whatever the current conversation has written, and the
            # conversation has had no turns of its own — the row's ledger
            # holds those of the conversation that handover replaced.
            prior = await self.get_carry_forward(
                session_id, session.get("conversation_id") or ""
            ) or ""
            undelivered = (
                session.get("carry_forward_sid")
                and session.get("carry_forward_sid") == session.get("conversation_id")
            )
            handover = await self._render_handover_on_mind(
                mind_id,
                harness=old_harness,
                conversation_id=session.get("conversation_id") or "",
                harness_sid=session.get("harness_sid") or "",
                summary=await self._latest_session_memory(session),
                budget_bytes=budget,
                had_turns=not undelivered and await self._had_turns(session_id),
                prior_handover=prior,
                session_id=session_id,
            )

            if held:
                new_conversation_id = await self._switch_pane(
                    session, target=target, model=model, effort=effort,
                    handover=handover, routing=routing,
                )
                await self._open_conversation_size(
                    session_id, model, handover, mind_id=mind_id, harness=target,
                    surface=PANE, window=window, threshold=threshold,
                    prompt_cap=len(system_prompt_blocks.encode("utf-8")),
                )
                self.dashboard.forget(session_id)
                log_event(
                    log, "session.harness_switched", session_id=session_id,
                    conversation_id=new_conversation_id, mind_id=mind_id,
                    harness=target, previous_harness=old_harness, model=model,
                    surface=TERMINAL_SURFACE,
                )
                return await self._session_dict(session_id)

            await self._kill_process(session_id, forget_thread=True)
            new_conversation_id = str(uuid.uuid4())
            now = time.time()
            # Any rotation armed or staged belonged to the conversation being
            # replaced; the handover is this conversation's carry-forward now.
            await _update_session(
                session_id, harness=target, model=model, effort=effort,
                conversation_id=new_conversation_id, harness_sid=None, rotation_armed=0,
                carry_forward=handover, carry_forward_sid=new_conversation_id,
                carry_forward_at=now, status="running", last_active=now,
                conversation_started_at=now,
            )

            try:
                await self._spawn(
                    session_id,
                    model,
                    resume_sid=new_conversation_id,
                    mind_id=mind_id,
                    system_prompt_blocks=system_prompt_blocks,
                    **routing,
                )
            except Exception as exc:
                log.error(
                    "harness switch: %s failed to start for session %s; restoring %s: %s",
                    target, session_id, old_harness, exc,
                )
                # Not forgetting the thread: the old harness resumes its own.
                await self._kill_process(session_id)
                # Everything the switch wrote goes back, the rotation and an
                # undelivered handover included — the conversation is where it
                # was, owed what it was owed.
                await _update_session(
                    session_id, harness=session.get("harness") or old_harness or None,
                    model=session["model"], effort=session.get("effort"),
                    conversation_id=session["conversation_id"],
                    harness_sid=session.get("harness_sid"),
                    rotation_armed=session.get("rotation_armed") or 0,
                    carry_forward=session.get("carry_forward"),
                    carry_forward_sid=session.get("carry_forward_sid"),
                    carry_forward_at=session.get("carry_forward_at"),
                    conversation_started_at=session.get("conversation_started_at"),
                )
                try:
                    await self._spawn(
                        session_id,
                        session["model"],
                        resume_sid=session["conversation_id"],
                        harness_sid=session.get("harness_sid"),
                        # The prompt the switch composed was trimmed for the
                        # new model; the old one takes its own.
                        system_prompt_blocks=await self._compose_soul(
                            mind_id, routing["client_ref"],
                            harness=await self.conversation_harness(session),
                        ),
                        mind_id=mind_id,
                        **routing,
                    )
                except Exception:
                    log.exception(
                        "harness switch: could not respawn %s for session %s either",
                        old_harness, session_id,
                    )
                raise ValueError(
                    f"{target} didn't start, so this conversation stays on "
                    f"{old_harness}: {exc}"
                ) from exc

            # A different conversation under the same row: the old one's
            # fullness and its words on the live feed belong to a transcript
            # left behind. What it holds now is what it was opened on —
            # written before the lock goes, so a model change queued behind
            # this switch judges the new conversation, not a gap.
            await self._open_conversation_size(
                session_id, model, system_prompt_blocks, handover,
                mind_id=mind_id, harness=target, surface=PROCESS,
                window=window, threshold=threshold,
                prompt_cap=len(system_prompt_blocks.encode("utf-8")),
            )
        self.dashboard.forget(session_id)
        log.info(
            "harness switch: session %s now on %s/%s as conversation %s",
            session_id, target, model, new_conversation_id,
        )
        log_event(
            log, "session.harness_switched", session_id=session_id,
            conversation_id=new_conversation_id, mind_id=mind_id,
            harness=target, previous_harness=old_harness, model=model,
        )
        return await self._session_dict(session_id)

    async def _switch_pane(
        self, session: dict, *, target: str, model: str, effort: str | None,
        handover: str, routing: dict,
    ) -> str:
        """Move a pane-held conversation onto ``target`` without touching the tile.

        The row is written first, because the pane rotation reads the
        conversation's harness and effort off it. The mind then respawns the
        pane in place onto the new harness's CLI, opened on the handover as
        its first user turn — the tmux client, the pty and the browser tile
        above it are left alone. A mind with no live pane leaves the row
        switched and the handover stored, so the next attach opens the new
        harness on it; no chat process is started beside a conversation a
        pane owns. A mind that refuses or cannot be reached puts the row back
        exactly as it was, and the pane keeps the old harness.

        Returns the new conversation id.
        """
        session_id = session["id"]
        mind_id = session["mind_id"]
        new_conversation_id = str(uuid.uuid4())
        now = time.time()
        await _update_session(
            session_id, harness=target, model=model, effort=effort,
            conversation_id=new_conversation_id, harness_sid=None, rotation_armed=0,
            carry_forward=handover or None,
            carry_forward_sid=new_conversation_id if handover else None,
            carry_forward_at=now if handover else None,
            context_opening_tokens=None, last_active=now,
            conversation_started_at=now,
        )
        try:
            await self._rotate_pty_on_mind(
                session_id=session_id, new_conversation_id=new_conversation_id, model=model,
                mind_id=mind_id, user_prompt=handover,
                client_ref=routing["client_ref"],
                surface=session.get("surface"),
                surface_id=session.get("surface_id"),
                switch=True,
            )
        except MindCallFailed as exc:
            await _update_session(
                session_id, harness=session.get("harness"), model=session["model"],
                effort=session.get("effort"), conversation_id=session["conversation_id"],
                harness_sid=session.get("harness_sid"),
                rotation_armed=session.get("rotation_armed") or 0,
                carry_forward=session.get("carry_forward"),
                carry_forward_sid=session.get("carry_forward_sid"),
                carry_forward_at=session.get("carry_forward_at"),
                last_active=session.get("last_active"),
                conversation_started_at=session.get("conversation_started_at"),
            )
            raise ValueError(
                f"Couldn't move the terminal onto {target}, so it stays where it "
                f"was: {exc}"
            ) from exc
        await self._clear_rotation_marker_on_mind(
            session_id, mind_id, session.get("conversation_id") or ""
        )
        log.info(
            "harness switch: session %s's terminal now on %s/%s as conversation %s",
            session_id, target, model, new_conversation_id,
        )
        return new_conversation_id

    async def _latest_session_memory(self, session: dict) -> str:
        """The latest rotation summary written for this conversation, as text.

        The rotation hook files its summary under the conversation id it
        knows — the gateway's ``conversation_id``, or codex's own thread id — so
        those are asked first, newest wins; a summary filed under the row's
        id is the fallback. Rows are a JSON envelope whose ``carry_forward``
        is the rendered summary; older rows are the summary itself.
        """
        row = None
        for keys in (
            [k for k in (session.get("conversation_id"), session.get("harness_sid")) if k],
            [session["id"]],
        ):
            row = await sessions_ops.latest_session_memory_for(keys)
            if row:
                break
        raw = (row["body"] if row else "") or ""
        try:
            envelope = json.loads(raw)
        except (ValueError, TypeError):
            return raw.strip()
        if isinstance(envelope, dict):
            text = envelope.get("carry_forward")
            return text.strip() if isinstance(text, str) else ""
        return raw.strip()

    async def _compose_soul(
        self, mind_id: str, client_ref: str | None, max_bytes: int | None = None,
        *, harness: str | None = None,
    ) -> str:
        """The system-prompt blocks a new harness process opens on, trimmed
        to ``max_bytes`` the way a rotation's successor prompt is.

        ``harness`` decides whether the kernel's per-argument ceiling applies
        on top of that budget; only claude carries the prompt on argv. A
        caller that does not name one is held to the ceiling, which is the
        safe side of the choice."""
        from comms import bootstrap_loader  # noqa: PLC0415
        unresolved = ""
        try:
            mind_row = await self._get_mind_row(mind_id)
            if not (mind_row or {}).get("name"):
                unresolved = "this mind's own record names no mind"
            else:
                self._remember_mind_name(mind_id, mind_row["name"])
        except ValueError:
            mind_row, unresolved = None, "this mind has no record in the hive"
        except Exception as exc:
            log.exception("mind record read failed for %s", mind_id)
            mind_row = None
            unresolved = ("this mind's own record could not be read "
                          f"({type(exc).__name__})")
        return await bootstrap_loader.compose_prompt_blocks(
            mind_id=mind_id,
            # Never the identifier standing in for a name: a lookup under it
            # finds nothing and says nothing, and a switch set by name misses.
            # When the record cannot be had now, the name last seen for this
            # mind stands in, so a switch set by name still matches.
            mind_name=((mind_row or {}).get("name")
                       or self._known_mind_names.get(mind_id, "")),
            client_ref=client_ref,
            max_bytes=max_bytes,
            argv_bound=(True if harness is None
                        else harness_is_argv_bound(harness)),
            mind_unresolved=unresolved,
            extra_failures=self._names_file_failures(),
        )

    _NAMES_PROBLEM = ("the hive's saved record of this mind's name %s, so a soul "
                      "switched off by mind name cannot be relied on after a gateway "
                      "restart; if one was set for this mind, its soul may show "
                      "when it should not")

    def _names_file_failures(self) -> list[tuple[str, str]]:
        return ([("the remembered name for this mind", self._names_file_problem)]
                if self._names_file_problem else [])

    @staticmethod
    def _mind_names_file() -> Path:
        return Path(os.environ.get("HIVE_MIND_NAMES_FILE", "/data/mind_names.json"))

    def _load_known_mind_names(self) -> dict[str, str]:
        """The last name seen for each mind, kept across a gateway restart so a
        switch set by name still matches when a mind's record cannot be read at
        the first start. A file that is absent is a first run; one that cannot
        be read is logged, never ignored quietly."""
        path = self._mind_names_file()
        try:
            data = json.loads(path.read_text())
            return {str(k): str(v) for k, v in data.items()}
        except FileNotFoundError:
            return {}
        except Exception as exc:
            log.exception("the remembered mind names could not be read from %s", path)
            self._names_file_problem = self._NAMES_PROBLEM % (
                f"could not be read ({type(exc).__name__})")
            return {}

    def _remember_mind_name(self, mind_id: str, name: str) -> None:
        """Refresh the name on every good read (so a rename is followed) and
        write it down when it changed."""
        if self._known_mind_names.get(mind_id) == name and not self._names_file_problem:
            return
        self._known_mind_names[mind_id] = name
        path = self._mind_names_file()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._known_mind_names))
            tmp.replace(path)
            self._names_file_problem = ""
        except Exception as exc:
            log.exception("the remembered mind names could not be written to %s", path)
            self._names_file_problem = self._NAMES_PROBLEM % (
                f"could not be saved ({type(exc).__name__})")

    async def _had_turns(self, session_id: str) -> bool:
        """Whether this session's ledger holds a turn a mind took.

        A message the mind never took stays in the ledger (it is history), but
        it left no transcript behind, so a conversation holding nothing else is
        still a new one: a harness or model switch made to get past the failure
        must find nothing to read, not refuse for want of a transcript. A turn
        the mind took and then died on with no reply is not that: its
        transcript holds the message and any work, and it is handed over as
        before. The two are told apart by the stop kept for the newest row,
        keyed as never taken only for a message the mind never took. If that
        stop could not be written the row reads as taken, which errs towards
        asking for a transcript: a switch that is refused, never one that
        loses a conversation.
        """
        newest = await core.latest_turn(session_id)
        if newest is None:
            return False
        if newest["role"] == "assistant":
            return True
        if await core.latest_turn(session_id, role="assistant") is not None:
            return True
        stop = await watches.latest_stop(session_id)
        never_took = (stop is not None
                      and stop["stop_key"] == f"{NEVER_TOOK_KEY}{newest['id']}")
        return not never_took

    async def _refuse_unavailable_harness(self, mind_id: str, harness: str) -> None:
        """Refuse a new conversation on a harness the mind reports unavailable.

        Never moved to another harness: the mind's default is the operator's
        choice, and a quiet substitute is how a wrong harness goes unnoticed.
        A mind that cannot answer — one predating the listing among them —
        is not refused here; its spawn reports its own failure.
        """
        if not harness:
            return
        try:
            listing = await self.mind_harnesses(mind_id)
        except MindCallFailed as exc:
            log.warning("not checking harness %s for mind %s: %s", harness, mind_id, exc)
            return
        if not listing:
            log.info("mind %s gave no harness listing; not checking %s", mind_id, harness)
            return
        entry = next(
            (h for h in listing["harnesses"] if h.get("name") == harness), None,
        )
        if entry is not None and not entry.get("available"):
            raise ValueError(
                f"{harness} isn't available on this mind: "
                f"{entry.get('reason') or 'no reason given'}."
            )

    async def conversation_harness(self, session: dict) -> str:
        """The harness this conversation runs on, as a bare name.

        Every row carries one: written at creation, and filled by the
        start-up backfill for rows from before the column. A row the
        backfill could not settle — its mind was not registered then — is
        answered from the mind's registration now, without writing it.
        Empty when the mind cannot be resolved.
        """
        if session.get("harness"):
            return session["harness"]
        try:
            mind_row = await self._get_mind_row(session["mind_id"])
        except Exception:
            return ""
        return normalise_harness((mind_row or {}).get("harness"))

    # ------------------------------------------------------------------
    # Effort
    # ------------------------------------------------------------------
    async def effort_options(self, session_id: str) -> dict:
        """The levels this conversation's model takes, and the one it is on."""
        session = await self._get_row(session_id)
        if not session:
            raise ValueError(f"Session not found: {session_id}")
        offered = await self._current_model_row(session)
        return {
            "model": session["model"],
            "levels": effort_levels_of(offered),
            "current": session.get("effort"),
        }

    async def _current_model_row(self, session: dict) -> dict:
        """The mind's row for the model this conversation is on.

        A model absent from the listing is not a model with no effort: an
        empty listing is a mind or proxy that could not be asked, and saying
        "this model takes no effort setting" would aim the operator at the
        wrong fact entirely.
        """
        listing = await self.mind_models(
            session["mind_id"], harness=await self.conversation_harness(session)
        )
        if not listing:
            raise ValueError(
                f"Couldn't read which models this mind offers right now, so "
                f"there is no telling what effort {session['model']} takes."
            )
        for row in listing:
            if str(row.get("name")) == session["model"]:
                return row
        raise ValueError(
            f"{session['model']} is no longer offered to this mind — switch "
            f"model with /model first."
        )

    async def set_effort(self, session_id: str, level: str) -> dict:
        """Run this conversation at `level`: kill, record, respawn on --resume.

        The same teardown as a model switch, under the same lock and for the
        same reason — done mid-answer it destroys the answer.
        """
        session = await self._get_row(session_id)
        if not session:
            raise ValueError(f"Session not found: {session_id}")
        _refuse_pending_creation(session)
        level = str(level or "").strip().lower()

        lock = self._claim_turn_lock(session_id)
        async with lock:
            session = await self._get_row(session_id) or session
            _refuse_pending_creation(session)
            offered = await self._current_model_row(session)
            levels = effort_levels_of(offered)
            # "default" hands the conversation back to the harness's own
            # configured level; without it a chosen level could never be undone.
            if level == "default":
                level = None
            elif level not in levels:
                if not levels:
                    raise ValueError(
                        f"{session['model']} takes no effort setting."
                    )
                raise ValueError(
                    f"{session['model']} takes {', '.join(levels)}, not {level!r}."
                )

            await self._kill_process(session_id)
            await _update_session(session_id, effort=level, status="running")

            routing = await self._routing_for(session)
            await self._spawn(
                session_id,
                session["model"],
                resume_sid=session["conversation_id"],
                mind_id=session["mind_id"],
                **routing,
            )
        return await self._session_dict(session_id)

    # ------------------------------------------------------------------
    # Interrupt (SIGINT without killing)
    # ------------------------------------------------------------------
    async def interrupt_session(self, session_id: str) -> dict:
        """Interrupt the current run and recycle the live process.

        This approximates an interactive escape keypress: stop the current
        request, discard the stale subprocess, but keep the logical session
        active so the next message can respawn with ``conversation_id``.

        Raises:
            LookupError: If session_id does not exist in the database.
            ValueError: If the live session has no mind container URL.
            RuntimeError: If the mind container is unreachable.
        """
        session = await self._get_row(session_id)
        if not session:
            raise LookupError(f"Session not found: {session_id}")
        _refuse_pending_creation(session)

        # Keyed by the name the turn took its lock under, which is the one it
        # will look the flag up by. Only a turn actually in flight is stopped
        # by it; an idle session's next turn is not made to read as a stop
        # nobody asked it to have.
        asked = bool(self._locks.get(session_id) and self._locks[session_id].locked())
        proc_info = self._procs.get(session_id)
        if not proc_info:
            # Story 1067: no process is registered, but a turn holds the
            # lock — the gap of a replacement, the old process killed before
            # the new one spawns. A stop asked there is a stop of that turn:
            # it is recorded so the pass boundary reads it and the re-send
            # never begins. The answer stays an honest nothing_running,
            # because there is no process for a mind to have stopped, and
            # with no turn in flight nothing is recorded, as before.
            if asked:
                self._interrupts_asked[session_id] = self._interrupts_asked.get(session_id, 0) + 1
            return {
                "ok": True,
                "session_id": session_id,
                "message": "nothing_running",
                "resume_ready": bool(session.get("conversation_id")),
            }

        mind_url = proc_info.get("_mind_url")
        if not mind_url:
            raise ValueError(f"No mind container URL for session {session_id}")

        import aiohttp
        # Recorded before the mind is asked: the mind's end of the stream may
        # close before this call returns, and the turn reads the flag then.
        settled = asyncio.Event()
        if asked:
            self._interrupts_asked[session_id] = self._interrupts_asked.get(session_id, 0) + 1
            self._interrupts_settling.setdefault(session_id, []).append(settled)
        try:
            try:
                async with aiohttp.ClientSession() as http:
                    async with http.post(
                        f"{mind_url}/sessions/{session_id}/interrupt",
                        headers=await self._mind_auth_headers_for_session(session_id),
                        timeout=aiohttp.ClientTimeout(total=5),
                    ) as resp:
                        if resp.status in (401, 503):
                            # `{"error": "unauthorized"}` is a dict, so without
                            # this it passes the isinstance guard below and returns
                            # as the interrupt's own result — a turn reported as
                            # interrupted that is still running.
                            await resp.read()
                            raise MindRefusedCredential(
                                f"mind refused the gateway's credential on interrupt "
                                f"for session {session_id} (HTTP {resp.status})"
                            )
                        result = await resp.json()
            except aiohttp.ClientError as exc:
                if asked:
                    self._withdraw_interrupt_request(session_id)
                raise RuntimeError(
                    f"Mind container unreachable for session {session_id}: {exc}"
                ) from exc
            except BaseException:
                # The mind refused it (or this call was cancelled), so nothing was
                # stopped on request and a stream that breaks now is a fault.
                if asked:
                    self._withdraw_interrupt_request(session_id)
                raise

            if asked and (
                not isinstance(result, dict)
                or result.get("error") or result.get("ok") is False
                # Only a mind that says it stopped something counts: Claude's
                # SIGINT answers with no message, every other harness with
                # "interrupted". "nothing_running" stopped nothing.
                or result.get("message") not in (None, "interrupted")
            ):
                # The mind did not stop anything, so a stream that breaks after
                # this is a fault and must not be told as a stop asked for.
                # The one answer that is not withdrawn is nothing_running
                # once the pass's ending has been read off the stream: a
                # per-turn harness runs no process between a pass ending and
                # the next one spawning, so mid-replacement it answers
                # nothing_running to a stop that is the turn's own —
                # withdrawing it would lose the stop and let the re-send run.
                # The request stays recorded for the pass boundary to read, as
                # it does when no process entry is registered at all, and the
                # answer stays an honest nothing_running.
                if (isinstance(result, dict)
                        and result.get("message") == "nothing_running"
                        and self._turn_result_seen.get(session_id)):
                    pass  # kept for the pass boundary, above.
                elif (isinstance(result, dict)
                        and result.get("message") == "nothing_running"):
                    # The pass's ending is not known yet, and it may be
                    # imminent: the codex adapter's own turn-end runs its
                    # rotation check before the result leaves it, and a stop
                    # asked in that window finds a mind whose process is
                    # already gone — an honest nothing_running. The request
                    # stands unconfirmed until the stream says which ending
                    # it is: a result or a replacement pass consumes it as
                    # the stop it was asked for; a stream that ends with no
                    # result withdraws it, as story 1058 requires, and the
                    # drop reads as the drop it is. Counted: two stops both
                    # deferred are two requests both taken back, and neither
                    # is read as the other's confirmed stop.
                    self._interrupts_unconfirmed[session_id] = (
                        self._interrupts_unconfirmed.get(session_id, 0) + 1)
                else:
                    self._withdraw_interrupt_request(session_id)
        finally:
            if asked:
                self._interrupts_settling[session_id].remove(settled)
                if not self._interrupts_settling[session_id]:
                    del self._interrupts_settling[session_id]
                settled.set()

        # The interrupted subprocess is no longer trustworthy. Remove the live
        # process so the next message respawns cleanly against the saved thread.
        await self._kill_process(session_id)

        if not isinstance(result, dict):
            result = {"ok": True}
        result.setdefault("session_id", session_id)
        result["resume_ready"] = bool(session.get("conversation_id"))
        return result

    # ------------------------------------------------------------------
    # Suspend / resume / close
    # ------------------------------------------------------------------
    async def suspend_session(self, session_id: str) -> dict:
        """Stop all processes while preserving a resumable conversation."""
        session = await self._get_row(session_id)
        if not session:
            raise ValueError(f"Session not found: {session_id}")
        _refuse_pending_creation(session)
        if session["status"] == "closed":
            raise ValueError(f"Session {session_id} is closed")

        if session["status"] != "suspended":
            await self.kill_rc_process(session_id)
            for surface in ("terminal", "stream"):
                # Suspending is not adopting: nothing is about to start a
                # second harness on this conversation, and a release that
                # could not be delivered must not leave the row in neither
                # state. Both surfaces get asked, the row reaches 'suspended',
                # and the failure is named.
                try:
                    await self.release_on_mind(session_id, surface)
                except MindCallFailed as exc:
                    log.error(
                        "Suspending session %s with %s possibly still running: %s",
                        session_id, surface, exc,
                    )
        async def _retire(unit) -> None:
            await unit.hold(f"session:{session_id}")
            await _update_session(
                session_id, status="suspended", rotation_armed=0, unit=unit
            )
            await core.unbind_session(session_id, unit=unit)

        await _atomically(_retire)
        await self._publish_session_event(
            session_id,
            {"type": "session_suspended", "session_id": session_id},
        )
        return await self._session_dict(session_id)

    async def resume_session(
        self, session_id: str, client_type: str, client_ref: str
    ) -> dict:
        """Return a suspended conversation to the active working set."""
        session = await self._get_row(session_id)
        if not session:
            raise ValueError(f"Session not found: {session_id}")
        _refuse_pending_creation(session)
        if session["status"] == "closed":
            raise ValueError(f"Session {session_id} is closed")
        if session["status"] != "suspended":
            raise ValueError(f"Session {session_id} is not suspended")

        async def _rebind(unit) -> None:
            await unit.hold(f"session:{session_id}")
            await core.unbind_session(session_id, unit=unit)
            await core.bind_surface(
                client_type=client_type, client_ref=client_ref,
                session_id=session_id, unit=unit,
            )
            await _update_session(session_id, status="idle", unit=unit)

        try:
            await _atomically(_rebind)
        except MissingReference as exc:
            raise ValueError(f"Session not found: {session_id}") from exc
        # Resume is not a turn ending, so it is its own trigger for the
        # wakes held while this conversation was suspended.
        self._wake([session_id])
        return await self._session_dict(session_id)

    async def set_harness_sid(self, session_id: str, harness_sid: str,
                              expected_thread: str | None = None) -> dict:
        """Persist a provider-native thread id reported by the owning mind.

        An empty ``harness_sid`` clears the row. Given with an
        ``expected_thread``, the clear lands only while the row still holds
        that very thread: a drop reported late — the mind's abandoned-stream
        cleanup racing a retry that has already minted a newer thread — must
        not wipe the newer thread (story 1072).
        """
        session = await self._get_row(session_id)
        if not session:
            raise ValueError(f"Session not found: {session_id}")
        value = (harness_sid or "").strip()
        if not value:
            current = (session.get("harness_sid") or "").strip()
            if expected_thread is not None and current != expected_thread.strip():
                # The row has moved to another thread since this one was
                # dropped; the clear is not this drop's to make.
                return await self._session_dict(session_id)
            await _update_session(session_id, harness_sid=None)
            return await self._session_dict(session_id)
        current = (session.get("harness_sid") or "").strip()
        if current and current != value:
            raise ValueError(
                f"Session {session_id} is already bound to harness thread {current}"
            )
        await _update_session(session_id, harness_sid=value)
        return await self._session_dict(session_id)

    async def _clear_dropped_thread(self, session_id: str,
                                    thread_id: str) -> None:
        """Clear the durable copy of a thread a turn left unfinished.

        The clear names the thread the turn ran on, so a row that has moved
        to a newer thread is left alone (story 1072). A row gone mid-turn is
        the ordinary shape of an ended conversation, as it is for every write
        in the loop: there is no durable copy left to clear.
        """
        try:
            await self.set_harness_sid(session_id, None,
                                       expected_thread=thread_id)
        except ValueError:
            log.info("the harness thread of session %s was dropped with its "
                     "turn; the row is gone", session_id)

    async def kill_session(self, session_id: str) -> dict:
        """End a conversation: SIGTERM the process, then remove the row.

        A session is deleted rather than tombstoned. Nothing reads an ended
        one — a rotation no longer leaves a predecessor behind, the console's
        listings filter it out, and every other reader of a row concerns a
        live conversation — so the row, its turn ledger and its surface
        bindings all go. What was durable went to the hive's memory through
        the Stop hook, and the harness's own transcript is still on the
        mind's disk.

        One statement. ``session_turns`` and ``active_sessions`` reference
        ``sessions(id)`` ON DELETE CASCADE, so the ledger and the bindings go
        with the row atomically, and a turn arriving from a mind's Stop hook
        at the same moment either lands before the delete and goes with it,
        or arrives after and is refused for want of a session — which every
        writer of a turn reports as an ended conversation, not a fault.
        Nothing refuses the delete itself: the one other foreign key into
        ``sessions``, a design session's conversation, is ON DELETE SET NULL.
        Either the conversation is entirely gone or it is entirely there.

        One thing names the session and stays: the chief of staff's ledger,
        ``staff.task_sessions``, holds the session id as plain text with no
        foreign key, so the record that this session worked a task outlives
        the row. Its tick reads a paired id with no session as one that has
        ended.
        """
        session = await self._get_row(session_id)
        if not session:
            raise ValueError(f"Session not found: {session_id}")

        # A session whose start was never confirmed is ended like any other:
        # the mind is told to end it, which is right whether it started or
        # not, and the row goes. Refusing this left a row nothing could remove.
        # The watches on this session end first, so the dying turn's own
        # ending cannot slip a "died" wake out: no wake is sent for an ending.
        await watches.end_on_session(session["id"])
        await self._kill_process(session_id)
        await core.delete_session(session["id"])
        await self._publish_session_event(
            session_id,
            {"type": "session_closed", "session_id": session_id},
        )

        # The conversation is over, so the live view of it goes rather than
        # ageing out: the retention window exists for a tile reconnecting
        # just after a turn ended, not for a session somebody closed.
        self.dashboard.forget(session_id)

        uptime = time.time() - session["created_at"]
        return {
            "id": session_id,
            "opening_line": session["opening_line"],
            # The name, so the surface reporting the kill calls the conversation
            # what the button that killed it called it. Without it every caller
            # falls back to the summary, which for a browser-terminal
            # conversation is the literal "New session" forever — so the one
            # command where naming the wrong conversation is most alarming was
            # the one that named it wrongly.
            "name": session.get("name"),
            "color": session.get("color"),
            "model": session["model"],
            "uptime_seconds": uptime,
            "status": "closed",
        }

    # ------------------------------------------------------------------
    # Subprocess management
    # ------------------------------------------------------------------
    async def _get_mind_row(self, mind_id: str) -> dict:
        """Resolve a mind_id to its registration, or raise."""
        row = _mind_view(await core.get_mind(mind_id))
        if not row:
            raise ValueError(f"Mind '{mind_id}' not found in broker.minds")
        return row

    async def mind_auth_headers(self, mind_id: str | None) -> dict[str, str]:
        """The credential this gateway presents when it calls that mind.

        What the gateway shows the mind is made from the mind's one key
        (`user_access.gateway_credential`) and kept as that calculated value,
        never the key. Empty when the broker holds none for the mind — one
        running a build that predates this has nothing to check, which is what
        lets the fleet move a machine at a time. A mind whose key was cut off
        is not called. The admin token is deliberately not a fallback: it unlocks `PATCH /runtime`, the skills write-back and the
        file editor, and putting it on the wire for every chat turn would make
        a routine path carry the credential that owns the machine.
        """
        if not mind_id:
            return {}
        try:
            token = await core.mind_session_token(mind_id)
            cut_off = await _mind_is_cut_off(mind_id)
        except Exception as exc:
            # Not `{}`. An uncredentialed call gets a 401 whose handler tells
            # the operator to re-register the mind — a remedy aimed at the
            # mind for a fault entirely inside this process.
            log.exception("Could not read session token for mind %s", mind_id)
            raise MindCallFailed(
                f"could not read mind {mind_id}'s credential from the broker: "
                f"{exc}"
            ) from exc
        if cut_off:
            # Its key was cut off on purpose: it is not called, and the
            # gateway does not show it a credential made from a dead key.
            raise MindCallFailed(
                f"mind {mind_id}'s key has been cut off, so it is not called")
        return {"Authorization": f"Bearer {token}"} if token else {}

    async def _mind_auth_headers_for_session(
        self, session_id: str, mind_id: str | None = None
    ) -> dict[str, str]:
        """`mind_auth_headers` for a call that knows a session, not a mind.

        The in-memory binding is empty for every session after a restart, and
        for any session born in the browser terminal, so the row is the
        fallback — a credential the gateway fails to look up is a mind it
        cannot talk to.
        """
        if not mind_id:
            mind_id = self._mind_ids.get(session_id)
        if not mind_id:
            row = await self._get_row(session_id)
            mind_id = (row or {}).get("mind_id")
        return await self.mind_auth_headers(mind_id)

    async def _spawn(
        self,
        session_id: str,
        model: str,
        resume_sid: str | None = None,
        surface_prompt: str | None = None,
        allowed_directories: list[str] | None = None,
        soul_file: Path | None = None,
        *,
        mind_id: str,
        client_ref: str | None = None,
        surface: str | None = None,
        surface_id: str | None = None,
        system_prompt_blocks: str = "",
        harness_sid: str | None = None,
    ) -> Any:
        # Every spawn carries the session's conversation id. A mind handed
        from comms import mind_maintenance
        await mind_maintenance.check(mind_id)
        # none would have to invent one, and an invented id is a conversation
        # only that process knows about — the blank-terminal bug in one line.
        if not resume_sid:
            raise ValueError(
                f"refusing to spawn session {session_id} without a conversation id"
            )
        row = await self._get_mind_row(mind_id)
        # The effort is read off the row on every spawn, never passed in, so
        # no spawn path can forget it: a respawn after a restart, a rotation
        # successor and a model switch all run at what the row says.
        session_row = await self._get_row(session_id)
        if harness_sid is None:
            harness_sid = session_row.get("harness_sid") if session_row else None
        effort = (session_row or {}).get("effort") or None
        # Like the effort: the conversation's own harness, read off the row,
        # and the stored handover for the conversation being spawned, which
        # every spawn re-applies until a turn completes without error.
        harness = await self.conversation_harness(session_row) if session_row else ""
        opening_turn = await self.get_carry_forward(session_id, resume_sid) or ""
        # An opening turn opens a process that has never seen the soul, so
        # whichever path respawns it — a chat respawn, an activation, a retry
        # — composes one if it was not handed one.
        if opening_turn and not system_prompt_blocks:
            # No larger than the prompt the switch that opened it composed,
            # so a respawn never reopens the conversation on more than its
            # handover was sized beside.
            cap = (
                session_row.get("carry_forward_prompt_cap")
                if session_row and session_row.get("carry_forward_sid") == resume_sid
                else None
            )
            system_prompt_blocks = await self._compose_soul(
                mind_id, client_ref, max_bytes=cap,
                harness=(session_row or {}).get("harness"),
            )
        mind_url = row["gateway_url"]
        mind_name = row["name"]
        # Before the request is opened: a failure to find the credential is
        # then a failure with nothing sent.
        spawn_headers = await self.mind_auth_headers(mind_id)
        import aiohttp
        async with aiohttp.ClientSession() as http:
            # ``async with`` on the response, not just the session. A bare
            # await leaves the body unread on the success path — the only
            # path that does not touch it — so the connection is never
            # released and aiohttp logs "Unclosed connection" at ERROR when
            # the session closes. Once per spawn, which was 159 ERRORs in
            # twelve hours: enough noise to hide a real one.
            async with http.post(
                f"{mind_url}/sessions",
                json={
                    "session_id": session_id,
                    "model": model,
                    "resume_sid": resume_sid,
                    "harness_sid": harness_sid,
                    "surface_prompt": surface_prompt,
                    "allowed_directories": allowed_directories,
                    "mind_name": mind_name,
                    "client_ref": client_ref,
                    # The raw surface address and its reference.
                    "surface": surface,
                    "surface_id": surface_id,
                    # The surface this process will serve (telegram, terminal,
                    # discord, ...). The address carries a mind-uuid suffix and
                    # a web/terminal split that are routing concerns; minds get
                    # the clean human label so they can shape behavior per
                    # surface without knowing gateway naming conventions.
                    "surface_label": self._surface_label(surface or ""),
                    "system_prompt_blocks": system_prompt_blocks,
                    "effort": effort,
                    "harness": harness or None,
                    "opening_turn": opening_turn,
                },
                headers=spawn_headers,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status == 401:
                    await resp.read()
                    raise MindSpawnFailed(
                        f"Mind {mind_id} refused this gateway's credential on "
                        f"spawn. Re-register the mind so the broker holds its "
                        f"current session token.", kind="credential",
                    )
                if resp.status != 200:
                    # The mind's own reason travels on, and nothing else of
                    # the body does. A refusal before anything started (a
                    # 4xx, or the preflight's explicit no-start) is known not
                    # to have started; any other failure may have left a
                    # harness half up, which creating a session settles.
                    text = await resp.text()
                    said = _what_the_mind_said(text)
                    try:
                        refusal = json.loads(text)
                    except (ValueError, TypeError):
                        refusal = None
                    preflight = (
                        resp.status == 503 and isinstance(refusal, dict)
                        and refusal.get("spawn_started") is False
                        and refusal.get("reason") == "preflight_refused")
                    raise MindSpawnFailed(
                        f"Mind container {mind_id} spawn failed (HTTP {resp.status})",
                        kind="refused" if preflight or 400 <= resp.status < 500 else "failed",
                        said=said)

        self._procs[session_id] = {"_mind_url": mind_url}
        self._mind_ids[session_id] = mind_id
        log.info("Spawned %s session %s via %s", mind_id, session_id, mind_url)
        log_event(log, "session.spawned", session_id=session_id, mind_id=mind_id,
                  model=model, mind_url=mind_url)
        return self._procs[session_id]

    async def _rotate_pty_on_mind(
        self,
        *,
        session_id: str,
        new_conversation_id: str,
        model: str,
        mind_id: str,
        system_prompt: str = "",
        user_prompt: str = "",
        client_ref: str | None = None,
        surface: str | None = None,
        surface_id: str | None = None,
        switch: bool = False,
    ) -> bool:
        """Ask a mind to start a fresh conversation in a live terminal.

        The mind respawns the pane's process on the new conversation, seeded
        with the carry-forward, leaving the tmux session, the pty, the
        proxied socket and the browser tile untouched. Returns False when the
        mind holds no live terminal for this session.

        ``user_prompt``, when given, makes the seed the successor's opening
        *user* turn rather than its system prompt — a staged rotation carries
        the message the user typed, and a system prompt submits nothing and
        reaches no transcript, so the pane would open at an empty prompt with
        what they typed gone.

        ``switch`` moves the pane onto the conversation's harness when it runs
        another one; without it a mind refuses that as a stale rotation. False
        means only what the mind said with ``{"rotated": false}``: it holds no
        live pane. Any other answer raises — a refusal is about a pane that may
        be running, and a caller reading False as "no pane" would end it.
        """
        mind_url = await self._mind_url_for_session(session_id, mind_id)
        if not mind_url:
            # Not asked is not answered: a mind nobody could find has said
            # nothing about its pane.
            raise MindCallFailed(
                f"no address for the mind holding session {session_id}'s terminal"
            )
        # The pane respawns on the conversation's own harness and effort,
        # never on whatever the mind would default a fresh terminal to.
        session_row = await self._get_row(session_id) or {}
        harness = await self.conversation_harness(session_row) if session_row else ""
        import aiohttp
        try:
            async with aiohttp.ClientSession() as http:
                # The success path below reads the body and so releases the
                # connection by itself; the non-200 early return does not.
                # Holding the response open makes both paths release.
                async with http.post(
                    f"{mind_url}/sessions/{session_id}/rotate-pty",
                    headers=await self._mind_auth_headers_for_session(
                        session_id, mind_id
                    ),
                    json={
                        "new_conversation_id": new_conversation_id,
                        "model": model,
                        "system_prompt": system_prompt,
                        "user_prompt": user_prompt,
                        "client_ref": client_ref,
                        "surface": surface,
                        "surface_id": surface_id,
                        "surface_label": self._surface_label(surface or ""),
                        "harness": harness or None,
                        "effort": session_row.get("effort") or None,
                        "switch": switch,
                    },
                    timeout=aiohttp.ClientTimeout(total=20),
                ) as resp:
                    if resp.status in (401, 503):
                        # A refusal, reported as itself. Folded into the
                        # generic non-200 it reaches the fire path as "this
                        # mind has no live terminal", which is the one
                        # diagnosis that sends somebody looking at the pane.
                        await resp.read()
                        raise MindRefusedCredential(
                            f"mind at {mind_url} refused the gateway's credential "
                            f"on rotate-pty for session {session_id} "
                            f"(HTTP {resp.status})"
                        )
                    if resp.status != 200:
                        log.warning(
                            "rotate-pty on %s for session %s returned %s",
                            mind_url, session_id, resp.status,
                        )
                        # Only a mind answering that it holds no live pane
                        # means there is none. Any other refusal is about a
                        # pane that may well be running, and the callers that
                        # read False as "no pane" would end it to start a
                        # process in its place.
                        raise MindCallFailed(
                            f"the mind would not "
                            f"{'move' if switch else 'rotate'} session "
                            f"{session_id}'s terminal (HTTP {resp.status}: "
                            f"{(await resp.text())[:200]})"
                        )
                    data = await resp.json()
        except MindCallFailed:
            raise
        except Exception as exc:
            log.exception("rotate-pty on %s for session %s failed", mind_url, session_id)
            raise MindCallFailed(
                f"rotate-pty on {mind_url} for session {session_id} did not "
                f"complete: {exc}"
            ) from exc
        if not isinstance(data, dict) or not isinstance(data.get("rotated"), bool):
            raise MindCallFailed(
                f"rotate-pty on {mind_url} for session {session_id} answered "
                f"{str(data)[:200]!r}, not whether it rotated"
            )
        return data["rotated"]

    async def _mind_operator_call(
        self, mind_id: str, mind_row: dict | None, method: str, url: str, **kwargs
    ) -> tuple[int, str]:
        """One call to a mind's `/models`, `/harnesses`, `/handover` or
        `/skills/check`; its status and body text.

        Made with that mind's own session credential and nothing else. A
        refusal is returned as a refusal: the gateway holds no hive-wide key to
        try next, and anything at the address a mind registered - which a mind
        may change with its own credential - would receive it. A mind that
        refuses its credential is put right for that one mind (paste or
        replace its key), not worked around here.
        """
        import aiohttp

        headers = await self.mind_auth_headers(mind_id)
        async with aiohttp.ClientSession() as http:
            async with getattr(http, method)(url, headers=headers, **kwargs) as resp:
                return resp.status, await resp.text()

    async def mind_models(self, mind_id: str, harness: str | None = None) -> list[dict]:
        """What a mind reports it may run, asked of the mind.

        ``harness`` names whose listing: one model may be offered to one
        harness and withheld from another, so a conversation's picker and
        its checks ask for the harness that conversation is on.

        The gateway holds no table of models and no map of model to provider:
        a mind queries the inference proxy with its own key, and the proxy
        routes on the model name. Anything the gateway cached here would be a
        second opinion about someone else's permissions, wrong the moment a
        provider row changed.
        """
        try:
            mind_row = await self._get_mind_row(mind_id)
        except Exception:
            return []
        gateway_url = str((mind_row or {}).get("gateway_url") or "").rstrip("/")
        if not gateway_url:
            return []
        harness = normalise_harness(harness)
        import aiohttp
        try:
            status, text = await self._mind_operator_call(
                mind_id, mind_row, "get", f"{gateway_url}/models",
                params={"harness": harness} if harness else None,
                timeout=aiohttp.ClientTimeout(total=10),
            )
            if status in (401, 503):
                # Raised, not returned as []. An empty list reaches the
                # console as "this mind offers nothing" and makes
                # `mind_offers_model` refuse a model change with the
                # wrong reason entirely.
                raise MindRefusedCredential(
                    f"mind {mind_id} refused the gateway's credential on "
                    f"/models (HTTP {status})"
                )
            if status != 200:
                return []
            body = json.loads(text)
        except MindCallFailed:
            raise
        except Exception:
            log.warning("Could not read models from mind %s", mind_id)
            return []
        rows = body.get("models") if isinstance(body, dict) else None
        return [r for r in rows if isinstance(r, dict) and r.get("name")] if isinstance(rows, list) else []

    async def mind_offers_model(self, mind_id: str, model: str) -> bool:
        """Whether `model` is one this mind's own credential can address.

        A mind that cannot be reached, or a proxy that is down, yields an empty
        listing — and an empty listing must not silently approve every name, or
        the one moment the check matters is the moment it stops working.
        """
        return await self.mind_model_row(mind_id, model) is not None

    async def mind_harnesses(self, mind_id: str) -> dict | None:
        """The harnesses a mind offers, each available or not with its reason.

        None when the mind cannot be asked — distinct from a mind that
        answered, so nobody is told a harness is missing when it was the
        question that never arrived.
        """
        try:
            mind_row = await self._get_mind_row(mind_id)
        except Exception:
            return None
        gateway_url = str((mind_row or {}).get("gateway_url") or "").rstrip("/")
        if not gateway_url:
            return None
        import aiohttp
        try:
            status, text = await self._mind_operator_call(
                mind_id, mind_row, "get", f"{gateway_url}/harnesses",
                timeout=aiohttp.ClientTimeout(total=10),
            )
            if status in (401, 503):
                raise MindRefusedCredential(
                    f"mind {mind_id} refused the gateway's credential on "
                    f"/harnesses (HTTP {status})"
                )
            if status != 200:
                return None
            body = json.loads(text)
        except MindCallFailed:
            raise
        except Exception:
            log.warning("Could not read harnesses from mind %s", mind_id)
            return None
        if not isinstance(body, dict) or not isinstance(body.get("harnesses"), list):
            return None
        return {
            "harnesses": [h for h in body["harnesses"] if isinstance(h, dict) and h.get("name")],
            "default": body.get("default"),
        }

    async def _check_skills_on_mind(self, mind_id: str) -> None:
        """Have the mind fold any in-place skill edit back into its reference.

        Run before the handover, so a skill tuned under the outgoing harness
        is already rendered for the incoming one. Best-effort: a mind that
        predates the route, or a check that fails, never blocks the switch —
        the mind's own Stop hooks and start-up run the same check.
        """
        mind_row = await self._get_mind_row(mind_id)
        gateway_url = str((mind_row or {}).get("gateway_url") or "").rstrip("/")
        import aiohttp
        try:
            status, _ = await self._mind_operator_call(
                mind_id, mind_row, "post", f"{gateway_url}/skills/check",
                timeout=aiohttp.ClientTimeout(total=30),
            )
            if status >= 400:
                log.info("skill check on mind %s answered %s", mind_id, status)
        except Exception as exc:
            log.info("skill check on mind %s failed: %s", mind_id, exc)

    async def _render_handover_on_mind(
        self,
        mind_id: str,
        *,
        harness: str,
        conversation_id: str,
        harness_sid: str,
        summary: str,
        budget_bytes: int,
        had_turns: bool = False,
        prior_handover: str = "",
        session_id: str = "",
    ) -> str:
        """Ask the mind to render a conversation on ``harness`` as plain text.

        Raises ValueError when the mind reports the transcript unreadable
        with no summary to stand in for it, and for any other failure: a
        switch with nothing to hand over is refused rather than opened on a
        blank conversation.
        """
        mind_row = await self._get_mind_row(mind_id)
        gateway_url = str((mind_row or {}).get("gateway_url") or "").rstrip("/")
        import aiohttp
        try:
            status, text = await self._mind_operator_call(
                mind_id, mind_row, "post", f"{gateway_url}/handover",
                json={
                    "harness": harness,
                    "conversation_id": conversation_id,
                    "harness_sid": harness_sid,
                    "summary": summary,
                    "budget_bytes": budget_bytes,
                    # A conversation that took turns has a transcript;
                    # one missing then is unreadable, not empty.
                    "had_turns": had_turns,
                    # A handover not yet delivered, rendered in front.
                    "prior_handover": prior_handover,
                    # Lets a codex mind find the thread from its own map
                    # when the row holds no thread id.
                    "session_id": session_id,
                },
                timeout=aiohttp.ClientTimeout(total=30),
            )
            if status in (401, 503):
                raise MindRefusedCredential(
                    f"mind {mind_id} refused the gateway's credential on "
                    f"/handover (HTTP {status})"
                )
            if status == 422:
                raise ValueError(
                    "This conversation's transcript can't be read and "
                    "there is no summary to carry instead, so it stays "
                    f"on {harness}."
                )
            if status != 200:
                raise ValueError(
                    f"The mind couldn't render this conversation for "
                    f"handover (HTTP {status}): {text}"
                )
            try:
                body = json.loads(text) if text.strip() else None
            except json.JSONDecodeError as exc:
                raise MindCallFailed(
                    f"mind {mind_id} answered the handover with no JSON: {exc}"
                ) from exc
        except (MindCallFailed, ValueError):
            raise
        except Exception as exc:
            raise MindCallFailed(
                f"could not reach mind {mind_id} to render the handover: {exc}"
            ) from exc
        text = (body or {}).get("text") if isinstance(body, dict) else None
        if not isinstance(text, str):
            raise ValueError("The mind answered the handover with no text.")
        return text

    async def mind_model_row(
        self, mind_id: str, model: str, harness: str | None = None,
    ) -> dict | None:
        """The mind's own row for `model`, matched exactly, or None."""
        for row in await self.mind_models(mind_id, harness=harness):
            if str(row.get("name")) == model:
                return row
        return None

    async def _mind_url_for_session(self, session_id: str, mind_id: str | None = None) -> str | None:
        """Resolve a session's mind base URL from the database.

        The fallback path for anything the in-memory process cache doesn't
        know about.
        """
        if not mind_id:
            row = await self._get_row(session_id)
            mind_id = (row or {}).get("mind_id")
        if not mind_id:
            return None
        try:
            mind_row = await self._get_mind_row(mind_id)
        except Exception:
            log.warning("Cannot resolve mind %s for session %s", mind_id, session_id)
            return None
        return (mind_row or {}).get("gateway_url")

    async def _kill_process(self, session_id: str, *, forget_thread: bool = False):
        """Kill a session on its mind container via HTTP.

        ``forget_thread`` also drops the mind's own record of the session's
        codex thread, which a harness switch leaves behind with the
        conversation it belonged to.
        """
        await self.kill_rc_process(session_id)

        proc = self._procs.pop(session_id, None)
        mind_id = self._mind_ids.pop(session_id, None)

        mind_url = (proc or {}).get("_mind_url")
        if not mind_url:
            # Nothing in memory doesn't mean nothing is running. A session
            # born in the browser terminal never went through _spawn, and
            # after a hive-comms restart the cache is empty for every live
            # session. Either way the mind still holds a process (the web
            # terminal's pty outlives its socket by design), so resolve the
            # mind from the DB instead of leaking it.
            mind_url = await self._mind_url_for_session(session_id, mind_id)
        if not mind_url:
            log.warning("No mind_url for session %s, cannot kill", session_id)
            return

        try:
            import aiohttp
            async with aiohttp.ClientSession() as http:
                async with http.delete(
                    f"{mind_url}/sessions/{session_id}",
                    params={"forget_thread": "1"} if forget_thread else None,
                    headers=await self._mind_auth_headers_for_session(
                        session_id, mind_id
                    ),
                    timeout=aiohttp.ClientTimeout(total=5),
                ) as resp:
                    if resp.status in (401, 503):
                        # The row closes either way — the caller is already
                        # past the point of keeping it — but the harness and
                        # its tmux session live on, holding a context and a
                        # model slot until the box reboots. Saying "killed"
                        # here is how that leak accumulates unseen, one per
                        # ended session.
                        log.error(
                            "Mind %s refused the gateway's credential on kill: "
                            "session %s is closed here but its harness is still "
                            "running there (HTTP %s)",
                            mind_id, session_id, resp.status,
                        )
                        log_event(log, "session.kill.refused", session_id=session_id,
                                  mind_id=mind_id, mind_url=mind_url,
                                  status=resp.status)
                        return
        except Exception:
            # The row closes regardless — the caller is past the point of
            # keeping it — but the harness and its tmux session are still
            # there. Falling through to "Killed session" is how that leak
            # accumulates with nothing in the log disagreeing.
            log.exception("Failed to kill session %s on %s", session_id, mind_url)
            log_event(log, "session.kill.failed", session_id=session_id,
                      mind_id=mind_id, mind_url=mind_url)
            return
        log.info("Killed session %s (mind=%s, url=%s)", session_id, mind_id, mind_url)
        log_event(log, "session.closed", session_id=session_id, mind_id=mind_id,
                  mind_url=mind_url)

    # ------------------------------------------------------------------
    # Remote Control subprocess management
    # ------------------------------------------------------------------
    _ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")
    _RC_URL_RE = re.compile(r"(https://claude\.ai/code/\S+)")

    async def spawn_rc_process(self, session_id: str, timeout: float = 10.0) -> dict:
        """Spawn a Remote Control subprocess for an existing session.

        Reads the session's conversation_id from the database, spawns
        ``claude --remote-control --resume <conversation_id> --name <Mind>``,
        parses the session URL from stdout, and returns it.

        Args:
            session_id: The gateway session ID.
            timeout: Seconds to wait for the RC URL to appear on stdout.

        Returns:
            Dict with ``url``, ``session_id``, and ``rc_pid``.

        Raises:
            LookupError: If the session does not exist.
            ValueError: If the session has no ``conversation_id``.
            RuntimeError: If the URL cannot be parsed within *timeout*.
        """
        row = await self._get_row(session_id)
        if not row:
            raise LookupError(f"Session not found: {session_id}")
        _refuse_pending_creation(row)

        # Only an acknowledged conversation may replace an existing RC process.
        if session_id in self._rc_procs:
            await self.kill_rc_process(session_id)

        conversation_id = row.get("conversation_id")
        if not conversation_id:
            raise ValueError(f"Session {session_id} has no conversation_id — cannot start Remote Control")

        # The name the mind is registered under, which is what the operator
        # sees in the Remote Control list. Capitalising the `mind_id` named a
        # conversation after a capitalised uuid, and the `"ada"` default it
        # fell back on put somebody else's name on it — on a row that names
        # no mind, which is a row nothing should be resumed from at all.
        mind_id = row.get("mind_id")
        if not mind_id:
            raise ValueError(
                f"Session {session_id} names no mind — cannot start Remote Control"
            )
        mind_row = await core.get_mind(mind_id)
        mind_name = (mind_row or {}).get("name") or mind_id

        cmd = [
            "claude",
            "--remote-control",
            "--resume", conversation_id,
            "--name", mind_name,
        ]

        env = os.environ.copy()
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            cwd=str(PROJECT_DIR),
        )

        # Read stdout lines until we find the session URL or timeout
        url: str | None = None
        assert proc.stdout is not None  # guaranteed by stdout=PIPE
        try:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + timeout
            while loop.time() < deadline:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                try:
                    line_bytes = await asyncio.wait_for(
                        proc.stdout.readline(), timeout=remaining
                    )
                except asyncio.TimeoutError:
                    break
                if not line_bytes:
                    break  # EOF
                line = line_bytes.decode("utf-8", errors="replace")
                # Strip ANSI escape codes
                line = self._ANSI_ESCAPE_RE.sub("", line).strip()
                match = self._RC_URL_RE.search(line)
                if match:
                    url = match.group(1)
                    break
        except Exception:
            # On any unexpected error, kill the process
            try:
                proc.kill()
                await proc.wait()
            except ProcessLookupError:
                pass
            raise

        if url is None:
            # Kill the orphaned process
            try:
                proc.kill()
                await proc.wait()
            except ProcessLookupError:
                pass
            raise RuntimeError(
                f"Failed to parse RC URL from stdout within {timeout}s for session {session_id}"
            )

        self._rc_procs[session_id] = proc
        log.info(
            "Spawned RC process for session %s (pid=%d, url=%s)",
            session_id, proc.pid, url,
        )
        return {"url": url, "session_id": session_id, "rc_pid": proc.pid}

    async def kill_rc_process(self, session_id: str) -> None:
        """Kill the Remote Control subprocess for a session, if any.

        No-op if no RC process is tracked for *session_id*.
        """
        proc = self._rc_procs.pop(session_id, None)
        if proc is None:
            return
        if proc.returncode is None:
            try:
                proc.send_signal(signal.SIGTERM)
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()
            except ProcessLookupError:
                pass
        log.info("Killed RC process for session %s", session_id)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    async def _get_row(self, session_id: str) -> dict | None:
        """The whole row, private columns included, by id or unique prefix."""
        # Exact match first
        row = await core.get_session(session_id, private=True)
        if row:
            return _session_row(row)
        # Prefix match for short IDs (e.g. "85d44986")
        matches = await core.find_session_by_prefix(session_id)
        if len(matches) == 1:
            return _session_row(
                await core.get_session(matches[0]["id"], private=True)
            )
        return None

    async def _routing_for(self, session: dict) -> dict:
        """Resolve (surface, surface_id, client_ref) for an existing session
        so respawn paths inject the same env into the subprocess that the
        original create_session call did. The rotation Stop hook reads
        CLIENT_REF/SURFACE/SURFACE_ID from env; if respawn loses any of
        them, the hook bails on every Stop with "missing client_ref" and
        rotation silently breaks.

        surface / surface_id live on the sessions row. client_ref lives
        on active_sessions, keyed by session_id.
        """
        surface = session.get("surface") or ""
        surface_id = session.get("surface_id") or ""
        client_ref = ""
        try:
            for binding in await core.bindings_for_session(session["id"]):
                if binding["client_ref"]:
                    client_ref = binding["client_ref"]
                    break
        except Exception as exc:
            log.exception("client_ref lookup failed for session=%s", session.get("id"))
            # Not carried on quietly: the opening prompt is told the notes from
            # the previous session could not be looked for.
            from comms.bootstrap_loader import LostReference  # noqa: PLC0415
            client_ref = LostReference(
                "the hive could not look up which chat this conversation belongs "
                f"to, so the notes could not be looked for ({type(exc).__name__})")
        return {"surface": surface, "surface_id": surface_id, "client_ref": client_ref}

    async def get_session_turns(self, session_id: str) -> list[dict]:
        """Return stored turn history for a session from the session_turns table."""
        return [
            {"role": row["role"], "content": row["content"]}
            for row in await core.list_turns(session_id)
        ]

    async def get_late_turns(
        self, client_type: str, client_ref: str, since: float
    ) -> dict:
        """Return the active session's turns committed after a watermark.

        The session-rotation Stop hook records a ``rotation_started_at``
        watermark when it begins its multi-minute Ollama work. Any user
        turn accepted during that window is written to ``session_turns``
        immediately (in ``send_message``) but is invisible to the
        transcript-tail reread if the assistant reply never completed
        before ``/clear``. This is the durable merge source of truth the
        hook queries before clearing: every turn with
        ``created_at > since`` for the surface's currently-active session.

        ``client_type`` is the session's ``surface`` (the
        ``active_sessions`` table keys on it). Returns
        ``{"session_id": <id|None>, "turns": [{role, content, created_at}]}``;
        an empty turn list when there is no active session.
        """
        active = await self.get_active_session(client_type, client_ref)
        if not active:
            return {"session_id": None, "turns": []}
        session_id = active["id"]
        return {
            "session_id": session_id,
            "turns": [
                {"role": r["role"], "content": r["content"], "created_at": r["created_at"]}
                # Strictly after the watermark, as the hook asks it:
                # `list_turns` reads from the watermark inclusive.
                for r in await core.list_turns(session_id, since=since)
                if r["created_at"] > since
            ],
        }

    async def get_transcript_path(self, session_id: str) -> Path | None:
        """Get the path to a session's Claude transcript JSONL file.

        Returns the path if the session has a conversation_id and the file exists on disk,
        otherwise returns None.
        """
        result = await core.get_session(session_id)
        if not result or not result["conversation_id"]:
            return None
        path = _TRANSCRIPT_DIR / f"{result['conversation_id']}.jsonl"
        if path.exists():
            return path
        return None

    async def _session_dict(self, session_id: str) -> dict | None:
        row = await self._get_row(session_id)
        if not row:
            return None
        return {
            "id": row["id"],
            "conversation_id": row["conversation_id"],
            "harness_sid": row.get("harness_sid"),
            "surface": row["surface"],
            "surface_id": row["surface_id"],
            "opening_line": row["opening_line"],
            # This allowlist is hand-written while the bulk listing is a
            # `SELECT *` with a denylist, so a column added to the table shows
            # up there for free and is silently absent here — and this is what
            # every single-session answer reads: `GET /sessions/{id}`, the
            # `/switch` reply, a tile's reattach. A name missing from here is a
            # rename that landed, reads back correctly in the picker, and still
            # reports "New session" the moment you switch to it.
            "name": row.get("name"),
            "color": row.get("color"),
            "model": row["model"],
            "effort": row.get("effort"),
            "harness": row.get("harness"),
            "created_at": row["created_at"],
            "last_active": row["last_active"],
            "status": row["status"],
            "mind_id": row.get("mind_id"),
        }
