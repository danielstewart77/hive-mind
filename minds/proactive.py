"""Proactive (unsolicited) delivery plumbing shared by CLI-Claude mind backends.

In the containerised deployment the mind backend (``minds/<name>/implementation``)
and the Telegram surface (``surfaces.telegram``) run in **separate** containers, so
they cannot share an in-process ``asyncio.Queue`` the way the single-process
operator minds (Skippy, Mordecai) do.

This module is the cross-container adaptation of that fix:

* :func:`idle_drain` reads the Claude CLI subprocess stdout **only while no
  solicited request is in flight** (guarded by the session's ``stdout_lock``),
  extracts assistant ``text`` blocks from the stream-json events, and appends
  ``{"chat_id", "text"}`` items to an in-memory per-backend buffer.
* :func:`make_proactive_router` exposes ``GET /proactive`` on the backend's
  FastAPI app. The endpoint is bearer-protected and pops-and-returns the
  buffered items as JSON. Each mind's own Telegram bot polls it and posts the
  items to Telegram.

Only the **claude_cli** minds (Ada, Bob) run a long-lived subprocess with a
drainable stdout. The Codex minds (Bilby, Nagatha, Hex) spawn a fresh
subprocess per turn with stdin closed and no idle stream to drain, so they do
not start the drain — their buffer simply stays empty and ``GET /proactive``
returns ``[]``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets

from fastapi import APIRouter, Header
from fastapi.responses import JSONResponse

from core.hive_logging import log_event

log = logging.getLogger("hive-mind.proactive")
NAME = os.environ.get("MIND_NAME", "")

#: The one buffer of unsolicited turns in this process, whichever adapter
#: produced them. Owned here rather than by an adapter because `GET /proactive`
#: is one route and a surface polls it once: a second buffer behind a second
#: adapter is a turn that is written, never read, and lost on restart — which
#: is what happened to every unsolicited turn the dsh adapter could have
#: delivered while this list was claude's alone.
BUFFER: list[dict] = []


def extract_assistant_texts(event: dict) -> list[str]:
    """Return the text of every ``text`` content block in an assistant event.

    Deterministically ignores non-assistant events (system, result,
    stream_event deltas, etc.) and non-text blocks (tool_use, tool_result).
    This mirrors what the solicited stream in ``send_message`` treats as
    displayable assistant output.
    """
    if event.get("type") != "assistant":
        return []
    message = event.get("message") or {}
    content = message.get("content")
    if not isinstance(content, list):
        return []
    texts: list[str] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            text = block.get("text")
            if text:
                texts.append(text)
    return texts


# The surfaces whose ``client_ref`` is a Telegram chat id. The gateway labels
# a chat ``telegram`` or ``telegram:<mind>``, so the base is what decides.
_TELEGRAM_SURFACES = ("telegram",)


def proactive_chat_id(session: dict) -> int | None:
    """Telegram chat id for this session, or None if the surface can't take one.

    Being numeric is not what makes a ref a Telegram destination. A Discord
    channel or user id is a snowflake — nineteen digits, which ``int()`` takes
    without complaint — so reading the ref alone handed a Discord-owned
    session's unsolicited turn to the Telegram queue as chat
    1556059743968039065. Telegram answers that "Chat not found", the consumer
    retried it sixty times over three hours, and every attempt logged a
    warning the sensor read as an anomaly: 180 lines of one window on
    2026-10-15.

    So the surface decides and the ref is only parsed. A session naming no
    surface is not assumed to be Telegram — that guess is the defect.
    """
    surface = str(session.get("surface") or "")
    if surface.split(":", 1)[0] not in _TELEGRAM_SURFACES:
        return None
    try:
        return int(session.get("chat_id"))
    except (TypeError, ValueError):
        return None


async def idle_drain(session: dict, buffer: list[dict]) -> None:
    """Buffer unsolicited assistant output while no request is live.

    Runs per CLI session for its lifetime. When a request is in flight the
    solicited reader in ``send_message`` owns stdout (it holds ``stdout_lock``),
    so this backs off. When idle it acquires the lock, reads harness
    stream-json lines, and appends assistant ``text`` blocks to ``buffer`` as
    ``{"chat_id": int, "text": str}`` items. The bot polls the ``/proactive``
    endpoint to drain ``buffer`` and deliver each item. Cancelled by the
    session kill path.
    """
    proc = session.get("proc")
    if proc is None or getattr(proc, "stdout", None) is None:
        return

    lock: asyncio.Lock = session["stdout_lock"]
    while True:
        if session.get("in_flight"):
            await asyncio.sleep(0.2)
            continue

        async with lock:
            # Re-check after acquiring: a request may have started while we
            # were waiting for the lock. If so, back off and let it read.
            if session.get("in_flight"):
                await asyncio.sleep(0.2)
                continue
            try:
                line = await asyncio.wait_for(proc.stdout.readline(), timeout=0.2)
            except asyncio.TimeoutError:
                continue
            if not line:  # EOF — subprocess exited
                return
            decoded = line.decode().strip()
            if not decoded:
                continue
            try:
                event = json.loads(decoded)
            except json.JSONDecodeError:
                continue
            chat_id_int = proactive_chat_id(session)
            texts = extract_assistant_texts(event)
            if chat_id_int is None:
                # The last copy. The buffer is process memory and the harness
                # has already let go of this text, so a surface with nowhere
                # to deliver it means the record is the only place it will
                # ever exist.
                for text in texts:
                    log.warning(
                        "undeliverable unsolicited turn (surface %r): %s",
                        session.get("surface"), text,
                    )
                continue
            for text in texts:
                buffer.append({"chat_id": chat_id_int, "text": text})
                # A write is the only evidence this channel carries anything.
                # The read empties the buffer, so without this line the
                # question "has an unsolicited turn ever been produced on this
                # mind" has no answer but somebody's reading of the code.
                log_event(
                    log, "proactive.buffered", mind_name=NAME,
                    surface=session.get("surface") or "",
                    client_ref=chat_id_int, content_chars=len(text),
                )


def make_proactive_router(buffer: list[dict], token) -> APIRouter:
    """Return a FastAPI router exposing ``GET /proactive``.

    The endpoint drains ``buffer`` (pop-all) and returns the items as JSON. It
    is protected with ``token`` (a value, or a function read at each request),
    which is the mind's own key: the bot serves this one mind and presents the
    same key it presents to the gateway, read from the mind's key folder. A
    mind started the old way falls back to what it was started with. It used to be described as "the token the backend
    already trusts", meaning the one gateway token every caller in the stack
    shared; once each holder got its own, a bot presenting the gateway token
    it holds was refused on every poll. When ``token`` is falsy the endpoint
    is unauthenticated (parity with the backend's other routes, which are
    network-trusted).
    """
    router = APIRouter()

    @router.get("/proactive")
    async def proactive(authorization: str | None = Header(default=None)):  # noqa: ANN202
        wanted = token() if callable(token) else token
        if wanted:
            expected = f"Bearer {wanted}"
            # Constant-time, on bytes: the presented value is a raw client
            # header, and a plain `!=` both leaks the comparison in time and
            # answers a non-ASCII header with a 500 instead of a clean 401
            # (review 887, minor; the same reading `minds.runtime_api`
            # applies to its own tokens).
            presented = (authorization or "").encode("utf-8", "surrogateescape")
            if not secrets.compare_digest(
                    presented, expected.encode("utf-8", "surrogateescape")):
                return JSONResponse({"error": "unauthorized"}, status_code=401)
        # Pop-all: hand the buffered items to the caller and empty the buffer.
        items = buffer[:]
        buffer.clear()
        return items

    return router


def make_handoff_router(buffer: list[dict]) -> APIRouter:
    """Return a router exposing ``POST /sessions/{sid}/proactive``.

    The gateway calls it with what a mind said in a turn nobody was reading:
    a turn the gateway itself started, to wake the mind because a session it
    briefed stopped. The text joins the buffer ``GET /proactive`` drains, so
    the mind's surface posts and speaks it like any other unprompted turn.
    Under ``/sessions`` so that the mind's session guard covers it: the
    caller is the gateway, with the credential it sends every turn with.
    """
    router = APIRouter()

    @router.post("/sessions/{sid}/proactive")
    async def hand_off(sid: str, body: dict):  # noqa: ANN202
        text = body.get("text")
        try:
            chat_id = int(body.get("chat_id"))
        except (TypeError, ValueError):
            return JSONResponse({"error": "chat_id must be a number"}, status_code=422)
        if not isinstance(text, str) or not text.strip():
            return JSONResponse({"error": "text must not be empty"}, status_code=422)
        buffer.append({"chat_id": chat_id, "text": text})
        log_event(log, "proactive.buffered", mind_name=NAME, session_id=sid,
                  client_ref=chat_id, content_chars=len(text), source="gateway")
        return {"queued": True}

    return router
