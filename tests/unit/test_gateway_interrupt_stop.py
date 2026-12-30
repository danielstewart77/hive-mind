"""An interrupt somebody asked for reaches the surface as a stop, not a fault (story 1058).

Driven against the real session manager and a scratch Postgres of its own. Only
the process that stops being ours is faked: the mind's HTTP endpoint, which
streams a turn, can be held open mid-turn, and ends the stream without a
finishing event when it is interrupted, as a mind killed by an interrupt does.
Left to itself the fake answers an interrupt as a real per-turn harness does:
"interrupted" while a turn is held open, "nothing_running" when none is (PR 501
Major 1 — a replacement test passed only while the fake claimed a stop no real
harness would have carried out).
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import uuid

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

NS = os.path.join(os.path.dirname(__file__), "..", "..", "nervous-system")
sys.path.insert(0, os.path.abspath(NS))

from hive_data import core  # noqa: E402

from comms import sessions as sessions_module  # noqa: E402
from comms_broker_pg import broker_store, put_mind  # noqa: E402,F401

MIND = "stop-mind-1"
PARTIAL = {"type": "assistant", "message": {"content": [{"type": "text", "text": "Half an answ"}]}}


class FakeMind:
    """A mind's HTTP endpoint that holds a turn open until it is interrupted."""

    def __init__(self) -> None:
        self.entered: dict[str, asyncio.Event] = {}
        self.released: dict[str, asyncio.Event] = {}
        #: What the mind answers when asked to interrupt. None answers as a
        #: real per-turn harness answers: "interrupted" while a turn is held
        #: open, "nothing_running" when none is — a per-turn mind runs no
        #: process between turns, and the replacement gap is between turns.
        self.interrupt_answer: dict | None = None
        #: Whether a turn is held open right now, as a per-turn mind knows.
        self.turn_running = False
        #: Whether the stream ends when interrupted (a mind that is really stopped).
        self.ends_on_interrupt = True
        #: What the stream ends with when interrupted: nothing, a result, or a cut.
        self.final_event: dict | None = None
        self.abort_on_interrupt = False
        self.calls = 0
        #: When set, the first pass ends on this result instead of `final_event`.
        self.first_pass_result: dict | None = None
        #: HTTP status of the interrupt answer (401: the credential is refused).
        self.interrupt_status = 200
        #: HTTP status of the message answer (404: the mind never found the session).
        self.message_status = 200
        #: When set, the interrupt's answer is held until this is set.
        self.interrupt_gate: asyncio.Event | None = None
        #: Answers handed out in order, each (gate or None, body); falls back to interrupt_answer.
        self.scripted: list[tuple[asyncio.Event | None, dict]] = []
        #: Observer-only events (a codex thread mint, say) written before the
        #: hold, after the partial answer.
        self.mint_events: list[dict] = []
        #: Visible events written after the mints, before the hold.
        self.post_mint_events: list[dict] = []
        self.app = web.Application()
        self.app.router.add_post("/sessions/{sid}/message", self._message)
        self.app.router.add_post("/sessions/{sid}/interrupt", self._interrupt)
        self.app.router.add_delete("/sessions/{sid}", self._kill)
        self.app.router.add_post("/sessions", self._spawn)
        self.server = TestServer(self.app)

    async def _message(self, request: web.Request) -> web.StreamResponse:
        sid = request.match_info["sid"]
        self.calls += 1
        if self.message_status != 200:
            return web.json_response({"error": "session not found"},
                                     status=self.message_status)
        if self.calls > 1:
            # A later pass on the same conversation holds open afresh.
            self.released[sid] = asyncio.Event()
        self.entered.setdefault(sid, asyncio.Event()).set()
        self.turn_running = True
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        await response.write(f"data: {json.dumps(PARTIAL)}\n\n".encode())
        for event in self.mint_events:
            await response.write(f"data: {json.dumps(event)}\n\n".encode())
        for event in self.post_mint_events:
            await response.write(f"data: {json.dumps(event)}\n\n".encode())
        await self.released.setdefault(sid, asyncio.Event()).wait()
        if self.abort_on_interrupt:
            self.turn_running = False
            request.transport.abort()
            return response
        ending = (self.first_pass_result or self.final_event) if self.calls == 1 else self.final_event
        if ending:
            await response.write(f"data: {json.dumps(ending)}\n\n".encode())
        await response.write_eof()
        self.turn_running = False
        return response

    async def _interrupt(self, request: web.Request) -> web.Response:
        sid = request.match_info["sid"]
        gate, answer = self.interrupt_gate, self.interrupt_answer
        if self.scripted:
            gate, answer = self.scripted.pop(0)
        if answer is None:
            # As a real per-turn harness answers: a held-open turn is
            # stopped; with no turn running there is nothing to stop, and
            # the mind says so rather than claiming a stop.
            answer = ({"ok": True, "message": "interrupted"}
                      if self.turn_running else
                      {"ok": True, "message": "nothing_running"})
        if self.ends_on_interrupt and answer.get("message") != "nothing_running":
            self.released.setdefault(sid, asyncio.Event()).set()
        if gate is not None:
            await gate.wait()
        return web.json_response(answer, status=self.interrupt_status)

    async def _spawn(self, request: web.Request) -> web.Response:
        body = await request.json()
        return web.json_response({"session_id": body["session_id"], "status": "running"})

    async def _kill(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True})


@pytest.fixture
async def mind():
    fake = FakeMind()
    await fake.server.start_server()
    yield fake
    await fake.server.close()


@pytest.fixture
async def gateway(broker_store, mind):
    manager = sessions_module.SessionManager()
    url = str(mind.server.make_url("")).rstrip("/")
    await put_mind(MIND, MIND, owner="daniel", gateway_url=url)
    manager.test_mind = mind
    yield manager


async def _session(manager) -> dict:
    session_id = f"s-{uuid.uuid4().hex[:8]}"
    now = time.time()
    await core.create_session(
        id=session_id, surface="broker", surface_id="x", mind_id=MIND,
        created_at=now, last_active=now, status="idle",
        conversation_id=str(uuid.uuid4()), model="m", opening_line="opened")
    url = str(manager.test_mind.server.make_url("")).rstrip("/")
    manager._procs[session_id] = {"_mind_url": url}
    manager._mind_ids[session_id] = MIND
    return await manager._get_row(session_id)


async def _turn(manager, session_id: str) -> list[dict]:
    return [event async for event in manager.send_message(session_id, "go")]


async def _resumed_turn(manager, session_id: str, content: str) -> list[dict]:
    """The re-send a gateway restart resumes, as resume_pending_resends drives it."""
    return [event async for event in manager.send_message(session_id, content, resend=True)]


async def _interrupted_turn(manager, mind, session_id: str) -> list[dict]:
    """A turn in flight, then the interrupt, as the surfaces' stop command makes it."""
    turn = asyncio.ensure_future(_turn(manager, session_id))
    await asyncio.wait_for(mind.entered.setdefault(session_id, asyncio.Event()).wait(), 5)
    await manager.interrupt_session(session_id)
    return await asyncio.wait_for(turn, 5)


async def test_a_turn_stopped_by_an_interrupt_ends_on_a_result_that_says_it_was_asked_for(
        gateway, mind):
    session = await _session(gateway)

    events = await _interrupted_turn(gateway, mind, session["id"])

    assert events[0] == PARTIAL
    assert events[-1]["type"] == "result"
    assert events[-1]["stopped_on_request"] is True and events[-1]["is_error"] is False


async def test_a_stream_that_ends_with_nothing_asked_of_it_ends_with_no_result_at_all(
        gateway, mind):
    session = await _session(gateway)
    turn = asyncio.ensure_future(_turn(gateway, session["id"]))
    await asyncio.wait_for(mind.entered.setdefault(session["id"], asyncio.Event()).wait(), 5)
    # The mind's end closes with nobody having asked: a connection that dropped.
    mind.released.setdefault(session["id"], asyncio.Event()).set()

    assert await asyncio.wait_for(turn, 5) == [PARTIAL]


async def test_a_stream_that_drops_after_the_turn_minted_its_thread_clears_the_durable_copy_itself(
        gateway, mind):
    session = await _session(gateway)
    # PR 501 Minor 3: the turn mints a thread on its stream, then the stream
    # ends with no result: the turn left that thread unfinished. The gateway
    # that read the drop clears the durable copy itself — the adapter's
    # report travels a second connection and can be lost, and a row keeping
    # the dropped thread is the story 1072 failure a respawn then resumes.
    mind.mint_events = [{"type": "codex_event", "session_id": session["id"],
                         "event": {"type": "thread.started",
                                   "thread_id": "thread-dropped"},
                         "_observer_only": True}]

    turn = asyncio.ensure_future(_turn(gateway, session["id"]))
    await asyncio.wait_for(mind.entered.setdefault(session["id"], asyncio.Event()).wait(), 5)
    # The gateway reads the mint off the stream: the row holds the thread
    # the turn is running on.
    row = {}
    for _ in range(100):
        row = await gateway._get_row(session["id"])
        if row.get("harness_sid") == "thread-dropped":
            break
        await asyncio.sleep(0.05)
    assert row.get("harness_sid") == "thread-dropped"
    # The stream ends with no result: a drop, not an ending.
    mind.released.setdefault(session["id"], asyncio.Event()).set()

    events = await asyncio.wait_for(turn, 5)
    assert events == [PARTIAL]
    row = await gateway._get_row(session["id"])
    assert row["harness_sid"] is None


async def test_a_turn_whose_consumer_walked_away_clears_the_thread_it_left_unfinished(
        gateway, mind):
    session = await _session(gateway)
    # PR 501 Minor 3, the shape where the gateway's own stream never saw a
    # drop: the consumer walks away mid-turn, the generator is closed, and
    # the stream's drop paths never run. The shielded ending still clears
    # the durable copy of the thread the turn left unfinished — the clear
    # does not rest on the adapter's report, which can be lost.
    mind.mint_events = [{"type": "codex_event", "session_id": session["id"],
                         "event": {"type": "thread.started",
                                   "thread_id": "thread-walked-away"},
                         "_observer_only": True}]
    mind.post_mint_events = [{"type": "assistant", "message": {
        "content": [{"type": "text", "text": "More work"}]}}]

    agen = gateway.send_message(session["id"], "go")
    first = await asyncio.wait_for(agen.__anext__(), 5)
    assert first == PARTIAL
    # Pulling past the second visible event means the gateway has read the
    # mint off the stream: the row holds the thread.
    second = await asyncio.wait_for(agen.__anext__(), 5)
    assert second == mind.post_mint_events[0]
    row = await gateway._get_row(session["id"])
    assert row["harness_sid"] == "thread-walked-away"
    # The consumer goes away: the generator is closed mid-stream.
    await agen.aclose()
    mind.released.setdefault(session["id"], asyncio.Event()).set()
    row = await gateway._get_row(session["id"])
    assert row["harness_sid"] is None


async def test_a_turn_that_minted_nothing_clears_the_rows_own_thread_when_the_consumer_walks_away(
        gateway, mind):
    session = await _session(gateway)
    # PR 501 Minor 2, the re-review: the pass records the row's thread when
    # it opens, and the ending's clear names it. A turn that runs on the
    # row's existing thread — a resumed one — mints none of its own, and
    # ends without a result left that thread unfinished exactly as a stop
    # does. Without the pass-opening record the ending's clear finds no
    # thread of this turn's and the row keeps the dropped one, which a
    # respawn then resumes (story 1072).
    await sessions_module._update_session(session["id"],
                                          harness_sid="thread-resumed")

    agen = gateway.send_message(session["id"], "go")
    first = await asyncio.wait_for(agen.__anext__(), 5)
    assert first == PARTIAL
    # No mint events: the turn runs on the row's thread and mints none.
    # The consumer goes away: the generator is closed mid-stream and the
    # stream's own drop paths never run — the ending's clear is the only
    # clear, and it names the thread the pass opened on.
    await agen.aclose()
    mind.released.setdefault(session["id"], asyncio.Event()).set()
    row = await gateway._get_row(session["id"])
    assert row["harness_sid"] is None


async def test_a_stale_clear_does_not_wipe_a_row_that_moved_to_a_newer_thread(
        gateway, mind, monkeypatch):
    session = await _session(gateway)
    # PR 501 Minor 2, the re-review: the gateway's own clear names the
    # thread the turn ran on, so a row that moved to a newer thread before
    # the stale clear lands is left alone — a drop reported late cannot
    # wipe a retry's newer thread. The ending is held at the stop record,
    # which runs before the clear, while the row moves; the clear that then
    # lands names the dropped thread and skips.
    mind.mint_events = [{"type": "codex_event", "session_id": session["id"],
                         "event": {"type": "thread.started",
                                   "thread_id": "thread-dropped"},
                         "_observer_only": True}]
    mind.post_mint_events = [{"type": "assistant", "message": {
        "content": [{"type": "text", "text": "More work"}]}}]

    record_hold = asyncio.Event()
    release = asyncio.Event()
    real_record_stop = gateway._record_stop

    async def held_record_stop(*args, **kwargs):
        record_hold.set()
        await release.wait()
        return await real_record_stop(*args, **kwargs)

    monkeypatch.setattr(gateway, "_record_stop", held_record_stop)

    agen = gateway.send_message(session["id"], "go")
    first = await asyncio.wait_for(agen.__anext__(), 5)
    assert first == PARTIAL
    second = await asyncio.wait_for(agen.__anext__(), 5)
    assert second == mind.post_mint_events[0]
    row = await gateway._get_row(session["id"])
    assert row["harness_sid"] == "thread-dropped"
    # The consumer goes away mid-turn: the shielded ending runs and is held
    # at the stop record — provably before the ending's clear.
    close = asyncio.ensure_future(agen.aclose())
    await asyncio.wait_for(record_hold.wait(), 5)
    # The row moves to a newer thread while the stale clear waits: the way
    # a retry's thread replaces a dropped one on the row.
    await sessions_module._update_session(session["id"],
                                          harness_sid="thread-newer")
    release.set()
    await asyncio.wait_for(close, 5)
    mind.released.setdefault(session["id"], asyncio.Event()).set()
    # The clear named the dropped thread, the row holds a newer one: the
    # clear is not this drop's to make, and the newer thread stands.
    row = await gateway._get_row(session["id"])
    assert row["harness_sid"] == "thread-newer"


async def test_an_ending_that_outlives_its_lock_after_a_double_cancel_cannot_clear_a_later_turns_thread(
        gateway, mind, monkeypatch):
    session = await _session(gateway)
    # PR 501 Minor 2 of the re-review: the ending held the thread it ran on
    # in a dictionary keyed by session, shared across turns. A second cancel
    # lands while the lock's finally awaits the shielded ending: it leaves
    # the await, the lock is released, and the ending keeps running. When it
    # resumes after a later turn has run, it pops the key that later turn
    # wrote, and the expected-thread guard — naming that very thread against
    # that very row — matches, and the ending clears a live thread. The
    # thread is held on the turn's own dictionary: the ending that outlives
    # its lock pops the thread of the turn it belongs to, names a thread the
    # row no longer holds, and the guard refuses. The same-thread shape — a
    # later turn running on the very thread the cancelled turn held, where
    # the guard cannot tell them apart — is narrow but reachable: the
    # adapter's drop report travels a second connection and can be lost, as
    # the report paths in sessions.py say of themselves, and a turn that
    # completed on the mind's side keeps its thread there, so a later turn
    # can resume the very thread a stalled ending then clears. What this
    # fix closes is the different-thread shape, the one Minor 2 named.
    mind.mint_events = [{"type": "codex_event", "session_id": session["id"],
                         "event": {"type": "thread.started",
                                   "thread_id": "thread-first"},
                         "_observer_only": True}]
    mind.post_mint_events = [{"type": "assistant", "message": {
        "content": [{"type": "text", "text": "More work"}]}}]

    record_hold = asyncio.Event()
    release = asyncio.Event()
    real_record_stop = gateway._record_stop

    async def held_record_stop(*args, **kwargs):
        record_hold.set()
        await release.wait()
        return await real_record_stop(*args, **kwargs)

    monkeypatch.setattr(gateway, "_record_stop", held_record_stop)

    # The ending's clear is watched, not stubbed: the watch sets its event
    # only once the clear has landed, so the row read below reads the row
    # after the clear and never before it — a wrong clear landing after the
    # read could not pass for a caught one (PR 501 Minor 5).
    clear_ran = asyncio.Event()
    real_clear = gateway._clear_dropped_thread

    async def watched_clear(session_arg, thread_arg):
        cleared = await real_clear(session_arg, thread_arg)
        clear_ran.set()
        return cleared

    monkeypatch.setattr(gateway, "_clear_dropped_thread", watched_clear)

    agen = gateway.send_message(session["id"], "go")
    first = await asyncio.wait_for(agen.__anext__(), 5)
    assert first == PARTIAL
    second = await asyncio.wait_for(agen.__anext__(), 5)
    assert second == mind.post_mint_events[0]
    row = await gateway._get_row(session["id"])
    assert row["harness_sid"] == "thread-first"

    # The consumer walks away: the shielded ending runs and stalls at the
    # stop record, provably before its clear. The lock is held across that
    # await.
    close = asyncio.ensure_future(agen.aclose())
    await asyncio.wait_for(record_hold.wait(), 5)

    # A second cancel lands while the turn is in that await: it leaves the
    # await, the lock is released, and the shielded ending keeps running.
    close.cancel()
    with pytest.raises(asyncio.CancelledError):
        await close

    # The row moves to a later turn's thread, and that turn runs on it: its
    # pass opens on the row's thread and records it — on the unfixed code,
    # the shared key is overwritten by the turn that runs now.
    await sessions_module._update_session(session["id"],
                                          harness_sid="thread-later")
    mind.mint_events = []
    later = asyncio.ensure_future(_turn(gateway, session["id"]))
    for _ in range(100):
        if mind.calls >= 2:
            break
        await asyncio.sleep(0.05)
    assert mind.calls >= 2

    # The first ending resumes: it pops the thread — its own, on the fixed
    # code — and reaches its clear.
    release.set()
    await asyncio.wait_for(clear_ran.wait(), 5)

    # The later turn's thread stands: the ending that outlived its lock
    # named the thread of a turn it no longer belongs to, and the row's live
    # thread is not that turn's to clear.
    row = await gateway._get_row(session["id"])
    assert row["harness_sid"] == "thread-later"

    # The later turn is ended cleanly: its stream is released and it ends as
    # a turn that left its thread unfinished — its own clear then, which is
    # this turn's to make.
    mind.released.setdefault(session["id"], asyncio.Event()).set()
    await asyncio.wait_for(later, 5)
    row = await gateway._get_row(session["id"])
    assert row["harness_sid"] is None


async def test_a_turn_whose_wake_check_fails_still_clears_the_thread_it_left_unfinished(
        gateway, mind, monkeypatch):
    session = await _session(gateway)
    # PR 501 Minor 4, the re-review, retargeted by the edges pass: the
    # ending's clear and the stop-record cluster shared one try — a failure
    # anywhere in the cluster skipped the clear whole, and in the shape
    # where the consumer walked away the clear is the only clear: the row
    # keeps the dropped thread, the adapter's report is the only thing left
    # to clear it, and a respawn then resumes the dropped thread. The stop
    # record itself never raises — it swallows and reports by design, a stop
    # it cannot record the slow check finds again — so the reachable
    # failures in the cluster are the watches calls around it; this drives
    # the wake check's. The clear runs whatever the cluster did; the failure
    # is reported, not silent.
    mind.mint_events = [{"type": "codex_event", "session_id": session["id"],
                         "event": {"type": "thread.started",
                                   "thread_id": "thread-dropped"},
                         "_observer_only": True}]
    mind.post_mint_events = [{"type": "assistant", "message": {
        "content": [{"type": "text", "text": "More work"}]}}]

    async def failing_turn_is_wake(session_arg):
        raise RuntimeError("the database refused the read")

    monkeypatch.setattr(sessions_module.watches, "turn_is_wake",
                        failing_turn_is_wake)

    agen = gateway.send_message(session["id"], "go")
    first = await asyncio.wait_for(agen.__anext__(), 5)
    assert first == PARTIAL
    second = await asyncio.wait_for(agen.__anext__(), 5)
    assert second == mind.post_mint_events[0]
    row = await gateway._get_row(session["id"])
    assert row["harness_sid"] == "thread-dropped"
    # The consumer goes away: the ending runs, the cluster fails at its
    # first watches call, and the clear still runs — it is the only clear
    # of the dropped thread.
    await agen.aclose()
    mind.released.setdefault(session["id"], asyncio.Event()).set()
    row = await gateway._get_row(session["id"])
    assert row["harness_sid"] is None


async def test_a_consumer_that_walks_away_from_the_restore_still_puts_the_debt_back_on_the_row(
        gateway, mind, monkeypatch):
    session = await _session(gateway)
    # PR 501 Minor 5 of the re-review, Bob's window: the restore was not
    # shielded — a consumer that walked away during its write or its
    # backoff sleeps ended the turn with the debt off the row, and a
    # gateway restarted then sends nothing on resume: the message is never
    # answered, with nothing said. The restore is shielded: the turn ends
    # and the debt lands anyway.
    mind.first_pass_result = {
        "type": "result", "is_error": True, "error_code": "CONTEXT_WINDOW_EXCEEDED"}
    mind.ends_on_interrupt = False
    mind.interrupt_status = 401
    refuse = asyncio.Event()
    mind.scripted = [(refuse, {"error": "unauthorized"})]

    settling = asyncio.Event()
    release = asyncio.Event()

    async def replaced(replacement, content, images):
        # The overflow wrote the re-send it owes, undispatched, the way the
        # real replacement leaves it on the row.
        await sessions_module._update_session(
            session["id"], resend_content=content, resend_dispatched_at=None)
        settling.set()
        await release.wait()
        return {"next": {"content": content, "images": images, "resend": True}}

    monkeypatch.setattr(gateway, "_settle_replacing_ending", replaced)

    # The restore's write is held while the consumer walks away from it:
    # the hold lifts only after the turn is gone, and the write lands then.
    hold_enabled = asyncio.Event()
    hold_release = asyncio.Event()
    restore_started = asyncio.Event()
    restore_written = asyncio.Event()
    real_restore = sessions_module.core.update_session_if

    async def held_restore(session_arg, **kwargs):
        restore_write = (hold_enabled.is_set()
                         and kwargs.get("expected") == {"resend_content": None}
                         and kwargs.get("resend_content") is not None)
        if restore_write:
            restore_started.set()
            await hold_release.wait()
        written = await real_restore(session_arg, **kwargs)
        if restore_write:
            restore_written.set()
        return written

    monkeypatch.setattr(sessions_module.core, "update_session_if",
                        held_restore)

    turn = asyncio.ensure_future(_turn(gateway, session["id"]))
    await asyncio.wait_for(mind.entered.setdefault(session["id"], asyncio.Event()).wait(), 5)
    # Pass one runs to its overflow; the replacement holds with the debt owed.
    mind.released.setdefault(session["id"], asyncio.Event()).set()
    await asyncio.wait_for(settling.wait(), 5)
    # The stop is asked while the conversation is being replaced; the mind
    # refuses the credential, so the stop does not stand and the restore
    # opens.
    stop = asyncio.ensure_future(gateway.interrupt_session(session["id"]))
    await asyncio.sleep(0.2)
    release.set()
    hold_enabled.set()
    refuse.set()
    with pytest.raises(sessions_module.MindRefusedCredential):
        await asyncio.wait_for(stop, 5)
    # The boundary ran: it cleared the debt, the stop did not stand, and
    # the restore is held at its write. The consumer walks away from it.
    await asyncio.wait_for(restore_started.wait(), 5)
    turn.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(turn, 5)
    # The hold lifts: the shielded restore still writes. The debt is back
    # on the row, and a gateway restarted sends the message it owes.
    hold_release.set()
    try:
        await asyncio.wait_for(restore_written.wait(), 5)
    except asyncio.TimeoutError:
        pass  # the restore never landed; the assertion below names it
    row = await gateway._get_row(session["id"])
    assert row["resend_content"] is not None


async def test_a_stalled_restore_does_not_overwrite_a_newer_debt(
        gateway, mind, monkeypatch):
    session = await _session(gateway)
    # PR 501 Minor 5, the edges pass' completion: the restore outlives the
    # turn that started it, and an unconditional write landing after a
    # newer message has owed its own debt overwrites it — a restart then
    # re-sends the older message while the newer one's debt stands gone,
    # with nothing said. The write names the state the boundary's clear
    # left the slot in: it lands only while the slot is still empty, and a
    # newer debt standing is left standing, said not hidden.
    mind.first_pass_result = {
        "type": "result", "is_error": True, "error_code": "CONTEXT_WINDOW_EXCEEDED"}
    mind.ends_on_interrupt = False
    mind.interrupt_status = 401
    refuse = asyncio.Event()
    mind.scripted = [(refuse, {"error": "unauthorized"})]

    settling = asyncio.Event()
    release = asyncio.Event()

    async def replaced(replacement, content, images):
        # The overflow wrote the re-send it owes, undispatched, the way the
        # real replacement leaves it on the row.
        await sessions_module._update_session(
            session["id"], resend_content=content, resend_dispatched_at=None)
        settling.set()
        await release.wait()
        return {"next": {"content": content, "images": images, "resend": True}}

    monkeypatch.setattr(gateway, "_settle_replacing_ending", replaced)

    hold_enabled = asyncio.Event()
    hold_release = asyncio.Event()
    restore_started = asyncio.Event()
    restore_written = asyncio.Event()
    real_restore = sessions_module.core.update_session_if

    async def held_restore(session_arg, **kwargs):
        restore_write = (hold_enabled.is_set()
                         and kwargs.get("expected") == {"resend_content": None}
                         and kwargs.get("resend_content") is not None)
        if restore_write:
            restore_started.set()
            await hold_release.wait()
        written = await real_restore(session_arg, **kwargs)
        if restore_write:
            restore_written.set()
        return written

    monkeypatch.setattr(sessions_module.core, "update_session_if",
                        held_restore)

    turn = asyncio.ensure_future(_turn(gateway, session["id"]))
    await asyncio.wait_for(mind.entered.setdefault(session["id"], asyncio.Event()).wait(), 5)
    mind.released.setdefault(session["id"], asyncio.Event()).set()
    await asyncio.wait_for(settling.wait(), 5)
    stop = asyncio.ensure_future(gateway.interrupt_session(session["id"]))
    await asyncio.sleep(0.2)
    release.set()
    hold_enabled.set()
    refuse.set()
    with pytest.raises(sessions_module.MindRefusedCredential):
        await asyncio.wait_for(stop, 5)
    # The boundary ran: the debt is cleared, the stop did not stand, and
    # the restore is held at its write. The consumer walks away.
    await asyncio.wait_for(restore_started.wait(), 5)
    turn.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(turn, 5)
    # A newer message owes its own debt while the restore waits — the way
    # a second turn's overflow leaves it on the row.
    await sessions_module._update_session(
        session["id"], resend_content="the newer message",
        resend_dispatched_at=None)
    hold_release.set()
    try:
        await asyncio.wait_for(restore_written.wait(), 5)
    except asyncio.TimeoutError:
        pass  # the restore never wrote; the assertion below names it
    # The restore found the slot taken and left the newer debt standing:
    # a restart sends the newer message, not the older one.
    row = await gateway._get_row(session["id"])
    assert row["resend_content"] == "the newer message"


async def test_a_turn_the_mind_never_took_leaves_the_rows_thread_alone(gateway, mind):
    session = await _session(gateway)
    # PR 501 Minor 3, the other half: the mind is down, the turn never took,
    # and the thread on the row is the previous turn's — a completed one,
    # not this turn's to drop. A drop that belonged to no thread clears
    # nothing.
    await sessions_module._update_session(session["id"],
                                          harness_sid="valid-thread")
    gateway._procs[session["id"]] = {"_mind_url": "http://127.0.0.1:9"}

    events = await _turn(gateway, session["id"])

    assert events[-1]["is_error"] is True
    row = await gateway._get_row(session["id"])
    assert row["harness_sid"] == "valid-thread"


async def test_a_turn_the_mind_never_found_leaves_the_rows_thread_alone(gateway, mind):
    session = await _session(gateway)
    # PR 501 edges: the mind answers 404 twice across the respawn, and the
    # turn ends without a result and without being taken — the thread on the
    # row is the previous turn's, a completed one: the ending clears nothing.
    await sessions_module._update_session(session["id"],
                                          harness_sid="valid-thread")
    mind.message_status = 404

    with pytest.raises(ValueError):
        await _turn(gateway, session["id"])

    row = await gateway._get_row(session["id"])
    assert row["harness_sid"] == "valid-thread"


async def test_a_turn_refused_at_the_credential_leaves_the_rows_thread_alone(
        gateway, mind, monkeypatch):
    session = await _session(gateway)
    # PR 501 Major 1: the mind's key is cut off, or the broker read of its
    # credential fails, and the lookup raises before any connection opens —
    # the mind never took the turn. The turn fails loudly, which is correct,
    # and the row's thread — the previous completed turn's — stays: a turn
    # the mind never took clears nothing. Without the credential resolved
    # and marked unaccepted before the post, the ending's clear reads the
    # turn as taken and wipes the row, and after the mind restarts the next
    # message opens a fresh thread with nothing behind it, silently.
    await sessions_module._update_session(session["id"],
                                          harness_sid="valid-thread")

    async def refused_credential(*args, **kwargs):
        raise sessions_module.MindCallFailed(
            "mind stop-mind-1 key has been cut off, so it is not called")

    monkeypatch.setattr(gateway, "_mind_auth_headers_for_session",
                        refused_credential)

    with pytest.raises(sessions_module.MindCallFailed):
        await _turn(gateway, session["id"])

    row = await gateway._get_row(session["id"])
    assert row["harness_sid"] == "valid-thread"


async def test_a_turn_cancelled_at_the_credential_leaves_the_rows_thread_alone(
        gateway, mind, monkeypatch):
    session = await _session(gateway)
    # PR 501 Major 1, the edges' completion: a cancel lands while the
    # credential lookup is suspended — a websocket or SSE disconnect, a
    # gateway shutdown — and CancelledError is a BaseException, not an
    # Exception. The guard must take it too: a turn cancelled before the
    # mind took it was never taken by the mind either, and the ending's
    # clear must not read it as taken and wipe the row's previous thread,
    # silently, so the next message opens a fresh one with nothing behind
    # it.
    await sessions_module._update_session(session["id"],
                                          harness_sid="valid-thread")
    hold = asyncio.Event()
    release = asyncio.Event()

    async def held_credential(*args, **kwargs):
        hold.set()
        await release.wait()
        return {}

    monkeypatch.setattr(gateway, "_mind_auth_headers_for_session",
                        held_credential)

    turn = asyncio.ensure_future(_turn(gateway, session["id"]))
    await asyncio.wait_for(hold.wait(), 5)
    # The consumer walks away while the lookup is suspended.
    turn.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(turn, 5)
    release.set()
    row = await gateway._get_row(session["id"])
    assert row["harness_sid"] == "valid-thread"


async def test_an_interrupt_the_mind_did_not_carry_out_does_not_make_a_later_drop_read_as_a_stop(
        gateway, mind):
    session = await _session(gateway)
    mind.interrupt_answer = {"ok": True, "session_id": session["id"], "message": "nothing_running"}
    mind.ends_on_interrupt = False

    turn = asyncio.ensure_future(_turn(gateway, session["id"]))
    await asyncio.wait_for(mind.entered.setdefault(session["id"], asyncio.Event()).wait(), 5)
    await gateway.interrupt_session(session["id"])
    mind.released.setdefault(session["id"], asyncio.Event()).set()

    assert await asyncio.wait_for(turn, 5) == [PARTIAL]


async def test_an_interrupt_asked_when_nothing_was_running_does_not_colour_the_next_turn_given_both_guards(
        gateway, mind):
    session = await _session(gateway)
    # Guards the pair, not either alone: the running-turn check and the clearing
    # of every standing request when the next turn takes the lock each prevent
    # the colouring, so removing only one of them leaves this passing.
    mind.interrupt_answer = {"ok": True, "session_id": session["id"], "message": "interrupted"}
    await gateway.interrupt_session(session["id"])
    # The interrupt recycled the live process; the next turn is on a respawned one.
    gateway._procs[session["id"]] = {"_mind_url": str(mind.server.make_url("")).rstrip("/")}

    turn = asyncio.ensure_future(_turn(gateway, session["id"]))
    await asyncio.wait_for(mind.entered.setdefault(session["id"], asyncio.Event()).wait(), 5)
    mind.released.setdefault(session["id"], asyncio.Event()).set()

    assert await asyncio.wait_for(turn, 5) == [PARTIAL]


async def test_a_mind_that_answers_the_interrupt_with_an_error_leaves_a_later_drop_a_fault(
        gateway, mind):
    session = await _session(gateway)
    mind.interrupt_answer = {"error": "refused"}
    mind.ends_on_interrupt = False

    turn = asyncio.ensure_future(_turn(gateway, session["id"]))
    await asyncio.wait_for(mind.entered.setdefault(session["id"], asyncio.Event()).wait(), 5)
    await gateway.interrupt_session(session["id"])
    mind.released.setdefault(session["id"], asyncio.Event()).set()

    assert await asyncio.wait_for(turn, 5) == [PARTIAL]


async def test_a_mind_that_says_it_stopped_nothing_leaves_a_later_drop_a_fault(gateway, mind):
    session = await _session(gateway)
    mind.interrupt_answer = {"ok": True, "session_id": session["id"], "message": "something_else"}
    mind.ends_on_interrupt = False

    turn = asyncio.ensure_future(_turn(gateway, session["id"]))
    await asyncio.wait_for(mind.entered.setdefault(session["id"], asyncio.Event()).wait(), 5)
    await gateway.interrupt_session(session["id"])
    mind.released.setdefault(session["id"], asyncio.Event()).set()

    assert await asyncio.wait_for(turn, 5) == [PARTIAL]


async def test_a_mind_that_refuses_the_gateways_credential_on_interrupt_leaves_a_later_drop_a_fault(
        gateway, mind):
    session = await _session(gateway)
    mind.interrupt_status = 401
    mind.interrupt_answer = {"error": "unauthorized"}
    mind.ends_on_interrupt = False

    turn = asyncio.ensure_future(_turn(gateway, session["id"]))
    await asyncio.wait_for(mind.entered.setdefault(session["id"], asyncio.Event()).wait(), 5)
    with pytest.raises(sessions_module.MindRefusedCredential):
        await gateway.interrupt_session(session["id"])
    mind.released.setdefault(session["id"], asyncio.Event()).set()

    assert await asyncio.wait_for(turn, 5) == [PARTIAL]


async def test_a_mind_that_dies_just_as_stop_is_pressed_is_shown_as_a_drop_not_a_stop(
        gateway, mind):
    session = await _session(gateway)
    mind.ends_on_interrupt = False
    answer_now = asyncio.Event()
    mind.interrupt_gate = answer_now
    mind.interrupt_answer = {"ok": True, "message": "nothing_running"}

    turn = asyncio.ensure_future(_turn(gateway, session["id"]))
    await asyncio.wait_for(mind.entered.setdefault(session["id"], asyncio.Event()).wait(), 5)
    stop = asyncio.ensure_future(gateway.interrupt_session(session["id"]))
    await asyncio.sleep(0.2)
    # The stream ends on its own while the mind has not yet answered the stop.
    mind.released.setdefault(session["id"], asyncio.Event()).set()
    await asyncio.sleep(0.2)
    answer_now.set()
    await stop

    assert await asyncio.wait_for(turn, 5) == [PARTIAL]


async def test_an_interrupt_the_mind_never_received_leaves_a_later_drop_a_fault(gateway, mind):
    session = await _session(gateway)
    turn = asyncio.ensure_future(_turn(gateway, session["id"]))
    await asyncio.wait_for(mind.entered.setdefault(session["id"], asyncio.Event()).wait(), 5)
    # Only the interrupt goes to a dead address; the turn is already streaming.
    gateway._procs[session["id"]] = {"_mind_url": "http://127.0.0.1:9"}
    with pytest.raises(RuntimeError):
        await gateway.interrupt_session(session["id"])
    mind.released.setdefault(session["id"], asyncio.Event()).set()

    assert await asyncio.wait_for(turn, 5) == [PARTIAL]


async def test_the_minds_own_cut_short_result_after_an_interrupt_is_told_as_asked_for(
        gateway, mind):
    session = await _session(gateway)
    mind.final_event = {"type": "result", "stop_reason": "stopped", "is_error": False}

    events = await _interrupted_turn(gateway, mind, session["id"])

    assert events[-1]["stopped_on_request"] is True


async def test_an_error_result_after_an_interrupt_is_reported_as_the_error_it_is(gateway, mind):
    session = await _session(gateway)
    mind.final_event = {"type": "result", "is_error": True, "errors": ["boom"]}

    events = await _interrupted_turn(gateway, mind, session["id"])

    assert events[-1] == mind.final_event and "stopped_on_request" not in events[-1]


async def test_a_stream_closed_by_the_interrupt_as_a_transport_error_is_still_a_stop(
        gateway, mind):
    session = await _session(gateway)
    mind.abort_on_interrupt = True

    events = await _interrupted_turn(gateway, mind, session["id"])

    assert events[-1]["stopped_on_request"] is True


async def test_a_stale_request_to_stop_does_not_colour_the_next_turn(gateway, mind):
    session = await _session(gateway)
    gateway._interrupts_asked[session["id"]] = 1

    turn = asyncio.ensure_future(_turn(gateway, session["id"]))
    await asyncio.wait_for(mind.entered.setdefault(session["id"], asyncio.Event()).wait(), 5)
    mind.released.setdefault(session["id"], asyncio.Event()).set()

    assert await asyncio.wait_for(turn, 5) == [PARTIAL]


async def test_a_second_stop_that_finds_nothing_running_does_not_undo_the_first(gateway, mind):
    session = await _session(gateway)
    mind.ends_on_interrupt = False
    first_answers = asyncio.Event()
    # Both stops are in flight at once: the first is still waiting for its
    # answer when the second is answered "nothing_running" and withdraws.
    mind.scripted = [
        (first_answers, {"ok": True, "message": "interrupted"}),
        (None, {"ok": True, "message": "nothing_running"}),
    ]
    turn = asyncio.ensure_future(_turn(gateway, session["id"]))
    await asyncio.wait_for(mind.entered.setdefault(session["id"], asyncio.Event()).wait(), 5)
    first = asyncio.ensure_future(gateway.interrupt_session(session["id"]))
    await asyncio.sleep(0.2)
    await gateway.interrupt_session(session["id"])
    first_answers.set()
    await first
    mind.released.setdefault(session["id"], asyncio.Event()).set()

    events = await asyncio.wait_for(turn, 5)
    assert events[-1]["stopped_on_request"] is True


async def test_a_second_stop_deferred_after_the_weigh_is_taken_back_with_the_first(
        gateway, mind):
    session = await _session(gateway)
    # PR 501 Minor 1: the drop paths' take re-snapshots the settling list
    # and re-weighs until no answer is in flight and no deferral stands. A
    # second nothing_running landing after the first weigh is taken back
    # with it: cut to one weigh, the first deferral's take-back leaves the
    # second request standing, and the drop reads as the stop it was not.
    mind.ends_on_interrupt = False
    first_answers = asyncio.Event()
    second_answers = asyncio.Event()
    mind.scripted = [
        (first_answers, {"ok": True, "message": "nothing_running"}),
        (second_answers, {"ok": True, "message": "nothing_running"}),
    ]

    turn = asyncio.ensure_future(_turn(gateway, session["id"]))
    await asyncio.wait_for(mind.entered.setdefault(session["id"], asyncio.Event()).wait(), 5)
    # The first stop is in flight: its answer is held.
    first = asyncio.ensure_future(gateway.interrupt_session(session["id"]))
    await asyncio.sleep(0.2)
    # The stream ends with no result: the drop paths' take begins its wait
    # on the first stop's answer.
    mind.released.setdefault(session["id"], asyncio.Event()).set()
    await asyncio.sleep(0.2)
    # The second stop is asked while the wait runs — the process is still
    # registered, the first interrupt has not completed — and its answer is
    # held too. Its settling event joins the list after the take's snapshot.
    second = asyncio.ensure_future(gateway.interrupt_session(session["id"]))
    await asyncio.sleep(0.2)
    # The first answer lands nothing_running and defers; the weigh that
    # follows it takes that deferral back — and the list is re-snapshotted,
    # because the second answer is still in flight.
    first_answers.set()
    await first
    await asyncio.sleep(0.2)
    # The second answer lands nothing_running and defers as well; the
    # re-weigh takes it back with the first.
    second_answers.set()
    await second

    # Both requests were taken back: the drop reads as the drop it is, and
    # no request or deferral stands for a later turn to trip over.
    events = await asyncio.wait_for(turn, 5)
    assert events == [PARTIAL]
    assert gateway._interrupts_asked.get(session["id"]) is None
    assert gateway._interrupts_unconfirmed.get(session["id"]) is None


async def test_a_stop_that_never_settled_discards_its_deferral_count_with_it(gateway):
    session = await _session(gateway)
    sid = session["id"]
    # PR 501 Minor 1: once asked is discarded wholesale at the settle
    # timeout, the deferrals are stale by definition. A count left standing
    # would take back a request the next pass never deferred: a stop the
    # mind carried out, standing alone, would be withdrawn by a later drop.
    # The mind never answered: the settling event never fires, and the wait
    # runs out — the transport edge the timeout exists for.
    stuck = asyncio.Event()
    gateway._interrupts_asked[sid] = 1
    gateway._interrupts_unconfirmed[sid] = 1
    gateway._interrupts_settling[sid] = [stuck]

    assert await asyncio.wait_for(
        gateway._take_interrupt_request(sid, on_drop=True), 10) is False
    # Once asked is discarded wholesale, the deferral count goes with it.
    assert gateway._interrupts_asked.get(sid) is None
    assert gateway._interrupts_unconfirmed.get(sid) is None

    # The late answer's own bookkeeping has since completed. A stop asked
    # and carried out ("interrupted", no deferral) stands alone: the drop
    # that follows reads as the stop it was — a count the timeout left
    # standing would have taken it back.
    gateway._interrupts_settling.pop(sid, None)
    gateway._interrupts_asked[sid] = 1
    assert await gateway._take_interrupt_request(sid, on_drop=True) is True


async def test_a_stop_deferred_on_a_later_pass_is_taken_back_when_that_pass_drops(
        gateway, mind, monkeypatch):
    session = await _session(gateway)
    # PR 501 Minor 1: each pass's stream opens with this pass's ending
    # unread. A flag a previous pass left would keep a later pass's stop
    # standing unconfirmed-free: a nothing_running answer on the re-send
    # pass would be kept for the boundary instead of deferred, and the
    # re-send's drop would read as the stop it was not.
    mind.first_pass_result = {
        "type": "result", "is_error": True, "error_code": "CONTEXT_WINDOW_EXCEEDED"}
    mind.ends_on_interrupt = False
    mind.interrupt_answer = {"ok": True, "message": "nothing_running"}

    async def replaced(replacement, content, images):
        return {"next": {"content": content, "images": images, "resend": True}}

    monkeypatch.setattr(gateway, "_settle_replacing_ending", replaced)

    turn = asyncio.ensure_future(_turn(gateway, session["id"]))
    await asyncio.wait_for(mind.entered.setdefault(session["id"], asyncio.Event()).wait(), 5)
    # Pass one runs to its overflow and its result is read off the stream:
    # the flag stands.
    mind.released.setdefault(session["id"], asyncio.Event()).set()
    # The re-send pass opens; its stream opens with this pass's ending unread.
    for _ in range(100):
        if mind.calls > 1:
            break
        await asyncio.sleep(0.05)
    assert mind.calls == 2
    # The stop is asked on the re-send pass, before its ending: the mind's
    # process is gone — an honest nothing_running — and the request defers
    # until this pass's stream says which ending it is.
    await gateway.interrupt_session(session["id"])
    # The re-send's stream ends with no result: the deferred request is
    # taken back and the drop reads as the drop it is.
    mind.released.setdefault(session["id"], asyncio.Event()).set()

    events = await asyncio.wait_for(turn, 5)
    assert events == [PARTIAL, PARTIAL]


async def test_a_rotation_re_send_that_answers_under_a_stop_keeps_its_valid_thread(
        gateway, mind, monkeypatch):
    session = await _session(gateway)
    # PR 501 Minor 1: the physical ending is captured before any relabelling.
    # A rotation's re-send that answers under a stop is reported as stopped,
    # but the turn ran on its thread to completion and the thread is valid.
    # Recomputed after the relabel, the reported stop would read as a turn
    # that did not finish and clear the row's thread.
    await sessions_module._update_session(session["id"],
                                          harness_sid="thread-kept")
    mind.first_pass_result = {
        "type": "result", "is_error": True, "error_code": "CONTEXT_WINDOW_EXCEEDED"}
    answer = {"type": "result", "is_error": False, "result": "the whole answer"}
    mind.final_event = answer

    async def replaced(replacement, content, images):
        await sessions_module._update_session(
            session["id"], resend_content=content, resend_dispatched_at=None)
        return {"next": {"content": content, "images": images, "resend": True}}

    monkeypatch.setattr(gateway, "_settle_replacing_ending", replaced)

    turn = asyncio.ensure_future(_turn(gateway, session["id"]))
    await asyncio.wait_for(mind.entered.setdefault(session["id"], asyncio.Event()).wait(), 5)
    mind.released.setdefault(session["id"], asyncio.Event()).set()
    for _ in range(100):
        if mind.calls > 1:
            break
        await asyncio.sleep(0.05)
    assert mind.calls == 2
    # The stop is asked while the re-send is streaming, before its answer:
    # the mind kills the re-send and answers interrupted, and the answer
    # written for it still races in behind the stop.
    await gateway.interrupt_session(session["id"])
    events = await asyncio.wait_for(turn, 5)
    assert events[-1].get("stopped_on_request") is True
    assert answer not in events
    # The turn ran on its thread to completion: the row keeps the thread.
    row = await gateway._get_row(session["id"])
    assert row["harness_sid"] == "thread-kept"


async def test_a_stop_asked_while_a_rotation_is_running_stops_the_turn_and_the_re_send_never_begins(
        gateway, mind, monkeypatch):
    session = await _session(gateway)
    # Pass one ends on an overflow, which would send the turn again on a
    # fresh conversation. A rotation is one turn seen from the outside
    # (story 1067), so a stop asked at any moment of it stops the turn. The
    # replacement itself reaches the mind and is not what is under test, so
    # it is answered here.
    mind.first_pass_result = {
        "type": "result", "is_error": True, "error_code": "CONTEXT_WINDOW_EXCEEDED"}

    async def replaced(replacement, content, images):
        return {"next": {"content": content, "images": images, "resend": False}}

    monkeypatch.setattr(gateway, "_settle_replacing_ending", replaced)

    turn = asyncio.ensure_future(_turn(gateway, session["id"]))
    await asyncio.wait_for(mind.entered.setdefault(session["id"], asyncio.Event()).wait(), 5)
    await gateway.interrupt_session(session["id"])
    # Were the stop lost, the second pass would open; give it room to, so
    # the turn ends on its own either way.
    for _ in range(100):
        if mind.calls > 1:
            break
        await asyncio.sleep(0.05)
    mind.released.setdefault(session["id"], asyncio.Event()).set()

    events = await asyncio.wait_for(turn, 5)
    assert events[-1]["type"] == "result"
    assert events[-1]["stopped_on_request"] is True and events[-1]["is_error"] is False
    assert events.count(PARTIAL) == 1


async def test_a_stop_asked_while_the_conversation_is_being_replaced_stops_the_turn_and_clears_the_re_send_it_owed(
        gateway, mind, monkeypatch):
    session = await _session(gateway)
    mind.first_pass_result = {
        "type": "result", "is_error": True, "error_code": "CONTEXT_WINDOW_EXCEEDED"}

    settling = asyncio.Event()
    release = asyncio.Event()

    async def replaced(replacement, content, images):
        # The overflow wrote the re-send it owes before the stop was asked,
        # undispatched, the way the real replacement leaves it on the row.
        await sessions_module._update_session(
            session["id"], resend_content=content, resend_dispatched_at=None)
        settling.set()
        await release.wait()
        return {"next": {"content": content, "images": images, "resend": False}}

    monkeypatch.setattr(gateway, "_settle_replacing_ending", replaced)

    turn = asyncio.ensure_future(_turn(gateway, session["id"]))
    await asyncio.wait_for(mind.entered.setdefault(session["id"], asyncio.Event()).wait(), 5)
    mind.released.setdefault(session["id"], asyncio.Event()).set()
    await asyncio.wait_for(settling.wait(), 5)
    # The stop is asked while the conversation is being replaced: no stream
    # is running to hear it, and the pass boundary must not lose it.
    await gateway.interrupt_session(session["id"])
    release.set()
    # Were the stop lost, the second pass would open; give it room to, so
    # the turn ends on its own either way.
    for _ in range(100):
        if mind.calls > 1:
            break
        await asyncio.sleep(0.05)
    mind.released.setdefault(session["id"], asyncio.Event()).set()

    events = await asyncio.wait_for(turn, 5)
    assert events[-1]["type"] == "result"
    assert events[-1]["stopped_on_request"] is True and events[-1]["is_error"] is False
    # Nothing is owed a re-send: a gateway restarted here must not send the
    # message the operator stopped.
    row = await gateway._get_row(session["id"])
    assert row["resend_content"] is None


async def test_a_stop_asked_while_the_re_send_streams_stops_the_turn_even_when_its_answer_races_in(
        gateway, mind, monkeypatch):
    session = await _session(gateway)
    # Pass one ends on an overflow, which would send the turn again on a
    # fresh conversation. The stop below is asked after the pass boundary has
    # been checked and passed, while the re-send is already streaming, and the
    # re-send's answer arrives behind it: a rotation is one turn seen from the
    # outside (story 1067), so the turn ends stopped on request, not on the
    # answer — and nothing is left owed a re-send.
    mind.first_pass_result = {
        "type": "result", "is_error": True, "error_code": "CONTEXT_WINDOW_EXCEEDED"}
    answer = {"type": "result", "is_error": False, "result": "the whole answer"}
    mind.final_event = answer

    async def replaced(replacement, content, images):
        # The overflow wrote the re-send it owes, undispatched, the way the
        # real replacement leaves it on the row.
        await sessions_module._update_session(
            session["id"], resend_content=content, resend_dispatched_at=None)
        return {"next": {"content": content, "images": images, "resend": True}}

    monkeypatch.setattr(gateway, "_settle_replacing_ending", replaced)

    turn = asyncio.ensure_future(_turn(gateway, session["id"]))
    await asyncio.wait_for(mind.entered.setdefault(session["id"], asyncio.Event()).wait(), 5)
    # Pass one runs to its overflow, so the replacement is owed and the
    # re-send is next.
    mind.released.setdefault(session["id"], asyncio.Event()).set()
    # Were the stop lost, the re-send would stream to its answer; wait for the
    # re-send to open before the stop is asked, so the stop lands after the
    # pass boundary and while the re-send is running.
    for _ in range(100):
        if mind.calls > 1:
            break
        await asyncio.sleep(0.05)
    assert mind.calls == 2
    # The stop is asked while the re-send is streaming, before its answer:
    # the mind kills the re-send and answers interrupted, and the answer
    # written for it still races in behind the stop.
    await gateway.interrupt_session(session["id"])
    # The interrupt released the re-send's stream, so the turn ends on its
    # own either way: on the stopped ending with the fix, on the raced-in
    # answer without it.
    events = await asyncio.wait_for(turn, 5)
    assert events[-1].get("stopped_on_request") is True and events[-1].get("is_error") is False
    # The answer the mind raced in with is not the ending the surface is shown.
    assert answer not in events
    # Nothing is owed a re-send: a gateway restarted here must not send the
    # message the operator stopped.
    row = await gateway._get_row(session["id"])
    assert row["resend_content"] is None


async def test_a_stop_asked_in_the_replacement_gap_stops_the_turn_before_the_re_send_begins(
        gateway, mind, monkeypatch):
    session = await _session(gateway)
    # The replacement kills the old process before it spawns the new one, so
    # for the width of the gap no process is registered and a stop finds
    # nothing running — but the turn holds the lock, and the stop is of that
    # turn (story 1067): it must be recorded, and the pass boundary must read
    # it, so the re-send never begins.
    mind.first_pass_result = {
        "type": "result", "is_error": True, "error_code": "CONTEXT_WINDOW_EXCEEDED"}

    settling = asyncio.Event()
    release = asyncio.Event()

    async def replaced(replacement, content, images):
        # The overflow wrote the re-send it owes before the stop was asked,
        # undispatched, the way the real replacement leaves it on the row.
        await sessions_module._update_session(
            session["id"], resend_content=content, resend_dispatched_at=None)
        # The gap: the old process is gone, the new one not yet spawned.
        gateway._procs.pop(session["id"], None)
        settling.set()
        await release.wait()
        # The new process the replacement spawned, as the real one is.
        gateway._procs[session["id"]] = {
            "_mind_url": str(mind.server.make_url("")).rstrip("/")}
        return {"next": {"content": content, "images": images, "resend": False}}

    monkeypatch.setattr(gateway, "_settle_replacing_ending", replaced)

    turn = asyncio.ensure_future(_turn(gateway, session["id"]))
    await asyncio.wait_for(mind.entered.setdefault(session["id"], asyncio.Event()).wait(), 5)
    mind.released.setdefault(session["id"], asyncio.Event()).set()
    await asyncio.wait_for(settling.wait(), 5)
    # The stop is asked in the gap: the honest answer is nothing_running,
    # because there is no process for a mind to have stopped.
    answer = await gateway.interrupt_session(session["id"])
    assert answer["message"] == "nothing_running"
    release.set()
    # Were the stop lost, the re-send would open and wait on its stream;
    # give it room to, so the turn ends on its own either way. With the fix
    # the turn has already ended at the boundary, so this returns at once.
    for _ in range(100):
        if mind.calls > 1 or turn.done():
            break
        await asyncio.sleep(0.05)
    mind.released.setdefault(session["id"], asyncio.Event()).set()

    events = await asyncio.wait_for(turn, 5)
    assert events[-1].get("stopped_on_request") is True and events[-1].get("is_error") is False
    # The re-send never began: the boundary read the stop the gap had almost
    # lost.
    assert mind.calls == 1
    # Nothing is owed a re-send: a gateway restarted here must not send the
    # message the operator stopped.
    row = await gateway._get_row(session["id"])
    assert row["resend_content"] is None


async def test_a_stop_asked_of_a_re_send_a_restart_resumed_stops_the_turn_even_when_its_answer_races_in(
        gateway, mind):
    session = await _session(gateway)
    # A gateway restarted between the overflow and the re-send finds the
    # debt owed and resumes it as this turn's first pass (story 1067): the
    # re-send is still a rotation's re-send, so a stop asked at any moment
    # of it stops the turn — even when the re-send's answer races in behind
    # it, the way it did in the pass this restart never saw.
    await sessions_module._update_session(
        session["id"], resend_content="the message", resend_dispatched_at=None)
    answer = {"type": "result", "is_error": False, "result": "the whole answer"}
    mind.final_event = answer

    turn = asyncio.ensure_future(_resumed_turn(gateway, session["id"], "the message"))
    await asyncio.wait_for(mind.entered.setdefault(session["id"], asyncio.Event()).wait(), 5)
    # The re-send is streaming, before its answer: the stop is asked of it.
    await gateway.interrupt_session(session["id"])
    # The interrupt released the re-send's stream, so the turn ends on its
    # own either way: on the stopped ending with the fix, on the raced-in
    # answer without it.
    events = await asyncio.wait_for(turn, 5)
    assert events[-1].get("stopped_on_request") is True and events[-1].get("is_error") is False
    # The answer the mind raced in with is not the ending the surface is shown.
    assert answer not in events
    # Nothing is owed a re-send: the restarted gateway sent it and the
    # operator stopped it; a second restart must not send it again.
    row = await gateway._get_row(session["id"])
    assert row["resend_content"] is None


async def test_a_rotation_re_send_that_fails_under_a_stop_reports_the_error_and_keeps_the_handover(
        gateway, mind, monkeypatch):
    session = await _session(gateway)
    # PR 501 Major 2: a rotation's re-send fails on the fresh conversation
    # while a stop is asked. The error is the ending and is reported as it
    # came — never relabelled "stopped on request", which would drop its code
    # and message and read as a turn that completed without error, spending a
    # handover that never landed.
    mind.first_pass_result = {
        "type": "result", "is_error": True, "error_code": "CONTEXT_WINDOW_EXCEEDED"}
    failure = {
        "type": "result", "is_error": True, "stop_reason": "error",
        "error_code": "TURN_FAILED", "error": "the handover choked the model"}
    mind.final_event = failure

    settling = asyncio.Event()

    async def replaced(replacement, content, images):
        # The overflow wrote the re-send it owes, and the replacement wrote
        # the handover it owes — both undispatched, the way the real
        # replacement leaves them on the row.
        await sessions_module._update_session(
            session["id"], resend_content=content, resend_dispatched_at=None,
            carry_forward="the handover that never landed",
            carry_forward_sid=session["conversation_id"],
            carry_forward_at=time.time(),
        )
        settling.set()
        return {"next": {"content": content, "images": images, "resend": True}}

    monkeypatch.setattr(gateway, "_settle_replacing_ending", replaced)

    turn = asyncio.ensure_future(_turn(gateway, session["id"]))
    await asyncio.wait_for(mind.entered.setdefault(session["id"], asyncio.Event()).wait(), 5)
    mind.released.setdefault(session["id"], asyncio.Event()).set()
    await asyncio.wait_for(settling.wait(), 5)
    # The re-send pass is open and streaming when the stop is asked; it then
    # ends on the failure, the interrupt having released its stream.
    for _ in range(100):
        if mind.calls > 1:
            break
        await asyncio.sleep(0.05)
    assert mind.calls == 2
    await gateway.interrupt_session(session["id"])

    events = await asyncio.wait_for(turn, 5)
    assert events[-1]["type"] == "result"
    assert events[-1]["is_error"] is True
    assert events[-1].get("stopped_on_request") is not True
    assert events[-1].get("error_code") == "TURN_FAILED"
    assert events[-1].get("error") == "the handover choked the model"
    # The handover that never landed is not spent: the next spawn carries it.
    row = await gateway._get_row(session["id"])
    assert row["carry_forward"] == "the handover that never landed"


async def test_a_stop_whose_re_send_clear_fails_is_not_spent(gateway, mind, monkeypatch):
    session = await _session(gateway)
    # PR 501 Minor 2: the owed re-send is cleared before the stop request is
    # spent, because the clear is the write that makes the stop true on the
    # row. When that one write fails, the request stands unspent — the stop
    # is not consumed by a turn whose clear failed — and the failure
    # propagates: the turn ends as the failure it is, not as a stop.
    mind.first_pass_result = {
        "type": "result", "is_error": True, "error_code": "CONTEXT_WINDOW_EXCEEDED"}

    settling = asyncio.Event()
    release = asyncio.Event()

    async def replaced(replacement, content, images):
        # The overflow wrote the re-send it owes, undispatched, the way the
        # real replacement leaves it on the row.
        await sessions_module._update_session(
            session["id"], resend_content=content, resend_dispatched_at=None)
        settling.set()
        # The boundary holds here: it runs the moment this returns, in the
        # same task step, before the coroutine below is ever scheduled — the
        # stop and the failing clear are set up before the hold lifts.
        await release.wait()
        return {"next": {"content": content, "images": images, "resend": False}}

    monkeypatch.setattr(gateway, "_settle_replacing_ending", replaced)

    turn = asyncio.ensure_future(_turn(gateway, session["id"]))
    await asyncio.wait_for(mind.entered.setdefault(session["id"], asyncio.Event()).wait(), 5)
    mind.released.setdefault(session["id"], asyncio.Event()).set()
    await asyncio.wait_for(settling.wait(), 5)
    # The stop is asked while the conversation is being replaced; the mind
    # answers nothing_running, as a real per-turn harness does, and the
    # request is kept for the pass boundary (PR 501 Major 1).
    await gateway.interrupt_session(session["id"])

    async def failing_clear(*args, **kwargs):
        raise RuntimeError("the database refused the write")

    monkeypatch.setattr(gateway, "_clear_resend", failing_clear)
    release.set()

    with pytest.raises(RuntimeError):
        await asyncio.wait_for(turn, 5)

    # The request stands unspent: the stop was not consumed by a turn whose
    # clear failed.
    assert gateway._interrupts_asked.get(session["id"], 0) == 1
    # The debt is still on the row — the clear never landed.
    row = await gateway._get_row(session["id"])
    assert row["resend_content"] is not None


async def test_a_stop_that_does_not_stand_puts_the_owed_re_send_back_on_the_row(
        gateway, mind, monkeypatch):
    session = await _session(gateway)
    # PR 501 Minor 2: the boundary clears the owed re-send before the stop
    # is weighed, because the clear is the write that makes the stop true on
    # the row. When the mind refuses the credential and the stop does not
    # stand, the turn goes on as the re-send it was — and the debt must be
    # back on the row before that re-send runs, or a gateway restarted during
    # it sends nothing on resume and the message is never answered, with
    # nothing said.
    mind.first_pass_result = {
        "type": "result", "is_error": True, "error_code": "CONTEXT_WINDOW_EXCEEDED"}
    mind.ends_on_interrupt = False
    mind.interrupt_status = 401
    refuse = asyncio.Event()
    mind.scripted = [(refuse, {"error": "unauthorized"})]
    answer = {"type": "result", "is_error": False, "result": "the whole answer"}
    mind.final_event = answer

    settling = asyncio.Event()
    release = asyncio.Event()

    async def replaced(replacement, content, images):
        # The overflow wrote the re-send it owes, undispatched, the way the
        # real replacement leaves it on the row.
        await sessions_module._update_session(
            session["id"], resend_content=content, resend_dispatched_at=None)
        settling.set()
        await release.wait()
        return {"next": {"content": content, "images": images, "resend": True}}

    monkeypatch.setattr(gateway, "_settle_replacing_ending", replaced)

    turn = asyncio.ensure_future(_turn(gateway, session["id"]))
    await asyncio.wait_for(mind.entered.setdefault(session["id"], asyncio.Event()).wait(), 5)
    # Pass one runs to its overflow; the replacement holds with the debt owed.
    mind.released.setdefault(session["id"], asyncio.Event()).set()
    await asyncio.wait_for(settling.wait(), 5)
    # The stop is asked while the conversation is being replaced: the
    # replacement runs under the turn's lock, so the stop is of the turn and
    # is recorded, and the mind's answer is held here — in flight.
    stop = asyncio.ensure_future(gateway.interrupt_session(session["id"]))
    await asyncio.sleep(0.2)
    release.set()
    # The boundary runs: it clears the debt, then waits for the stop's answer.
    row = {}
    for _ in range(100):
        row = await gateway._get_row(session["id"])
        if row["resend_content"] is None:
            break
        await asyncio.sleep(0.05)
    assert row["resend_content"] is None
    # The mind refuses the credential: the request is withdrawn, the stop did
    # not stand, and the turn goes on as the re-send it was.
    refuse.set()
    with pytest.raises(sessions_module.MindRefusedCredential):
        await asyncio.wait_for(stop, 5)
    # The re-send opens, and the debt is back on the row while it runs.
    for _ in range(100):
        if mind.calls > 1:
            break
        await asyncio.sleep(0.05)
    assert mind.calls == 2
    row = await gateway._get_row(session["id"])
    assert row["resend_content"] is not None
    mind.released.setdefault(session["id"], asyncio.Event()).set()
    events = await asyncio.wait_for(turn, 5)
    assert events[-1] == answer
    assert not events[-1].get("stopped_on_request")
    # The re-send got its answer: the debt is settled, as any re-send's is.
    row = await gateway._get_row(session["id"])
    assert row["resend_content"] is None


async def test_a_stop_asked_before_the_overflow_result_is_read_stops_the_turn_at_the_boundary(
        gateway, mind, monkeypatch):
    session = await _session(gateway)
    # PR 501 Major 1's codex window: the mind's process is gone — its
    # adapter is running its turn-end, the rotation check, before the result
    # leaves it — and a stop asked there answers an honest nothing_running
    # with the pass's ending not yet read off the stream. The request stands
    # unconfirmed; the overflow result then arrives and the boundary reads
    # the stop: the re-send never begins.
    mind.first_pass_result = {
        "type": "result", "is_error": True, "error_code": "CONTEXT_WINDOW_EXCEEDED"}
    mind.scripted = [(None, {"ok": True, "message": "nothing_running"})]
    mind.ends_on_interrupt = False

    settling = asyncio.Event()
    release = asyncio.Event()

    async def replaced(replacement, content, images):
        await sessions_module._update_session(
            session["id"], resend_content=content, resend_dispatched_at=None)
        settling.set()
        await release.wait()
        return {"next": {"content": content, "images": images, "resend": False}}

    monkeypatch.setattr(gateway, "_settle_replacing_ending", replaced)

    turn = asyncio.ensure_future(_turn(gateway, session["id"]))
    await asyncio.wait_for(mind.entered.setdefault(session["id"], asyncio.Event()).wait(), 5)
    # The stream is open and the pass's ending not yet read: the stop is
    # asked, and the mind — its process already gone — answers nothing.
    await gateway.interrupt_session(session["id"])
    # The pass then ends on the overflow: the result the stop was asked
    # before was read.
    mind.released.setdefault(session["id"], asyncio.Event()).set()
    await asyncio.wait_for(settling.wait(), 5)
    release.set()

    events = await asyncio.wait_for(turn, 5)
    assert events[-1]["type"] == "result"
    assert events[-1].get("stopped_on_request") is True
    assert events[-1]["is_error"] is False
    # The re-send never began.
    assert mind.calls == 1
    row = await gateway._get_row(session["id"])
    assert row["resend_content"] is None
