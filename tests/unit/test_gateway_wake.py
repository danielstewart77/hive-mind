"""The gateway wakes the conversation that briefed a session when it stops.

Driven against the real session manager and a real Postgres of its own. Only
the process that stops being ours is faked: the mind's HTTP endpoint, which
streams whatever events a test scripts, and can be held open mid-turn.
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
import uuid

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

NS = os.path.join(os.path.dirname(__file__), "..", "..", "nervous-system")
sys.path.insert(0, os.path.abspath(NS))

import hive_data  # noqa: E402
from hive_data import core, watches  # noqa: E402

from comms import sessions as sessions_module  # noqa: E402
from comms_broker_pg import broker_store, fetch, put_mind  # noqa: E402,F401

MIND = "wake-mind-1"
OTHER = "wake-mind-2"
DSH = "wake-mind-dsh"


class FakeMind:
    """A mind's HTTP endpoint: records each turn it is handed and answers it."""

    def __init__(self) -> None:
        self.received: list[tuple[str, str]] = []
        #: session id -> events to stream for its next turn.
        self.script: dict[str, list[dict]] = {}
        #: session id -> an event the turn waits on before it answers.
        self.hold: dict[str, asyncio.Event] = {}
        self.status: dict[str, int] = {}
        self.entered: dict[str, asyncio.Event] = {}
        #: sessions whose turn is answered 200 and then cut off.
        self.cut: set[str] = set()
        self.app = web.Application()
        self.app.router.add_post("/sessions/{sid}/message", self._message)
        self.app.router.add_post("/sessions/{sid}/interrupt", self._interrupt)
        #: what the gateway handed this mind for its surface to deliver.
        self.handed: list[dict] = []
        self.app.router.add_post("/sessions/{sid}/proactive", self._proactive)
        self.server = TestServer(self.app)

    async def _proactive(self, request: web.Request) -> web.Response:
        self.handed.append({"sid": request.match_info["sid"], **await request.json()})
        return web.json_response({"queued": True})

    async def _interrupt(self, request: web.Request) -> web.Response:
        # The stop reaped the turn's process: a held turn goes on to its
        # scripted end, as a mind really killed by an interrupt does.
        gate = self.hold.get(request.match_info["sid"])
        if gate is not None:
            gate.set()
        return web.json_response({"ok": True, "message": "interrupted"})

    async def _message(self, request: web.Request) -> web.StreamResponse:
        sid = request.match_info["sid"]
        body = await request.json()
        self.received.append((sid, body["content"]))
        self.entered.setdefault(sid, asyncio.Event()).set()
        if sid in self.status:
            return web.json_response({"error": "broken"}, status=self.status.pop(sid))
        gate = self.hold.get(sid)
        if gate is not None:
            await gate.wait()
        events = self.script.pop(sid, None) or [
            {"type": "assistant", "message": {"content": [{"type": "text", "text": f"answer to {len(self.received)}"}]}},
            {"type": "result", "result": "ok"},
        ]
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        if sid in self.cut:
            request.transport.abort()
            return response
        for event in events:
            await response.write(f"data: {__import__('json').dumps(event)}\n\n".encode())
        await response.write_eof()
        return response


@pytest.fixture
async def mind():
    fake = FakeMind()
    await fake.server.start_server()
    yield fake
    await fake.server.close()


@pytest.fixture
async def gateway(broker_store, mind, monkeypatch):
    manager = sessions_module.SessionManager()
    # The idle moment a wake waits for is the turn lock itself; the pane
    # recheck is not under test here.
    monkeypatch.setattr(manager, "TERMINAL_RECHECK_SECONDS", 0.05)
    url = str(mind.server.make_url("")).rstrip("/")
    for mind_id in (MIND, OTHER):
        await put_mind(mind_id, mind_id, owner="daniel", gateway_url=url)
    await put_mind(DSH, DSH, owner="daniel", gateway_url=url, harness="dsh_cli")
    manager.test_mind = mind
    yield manager
    for task in list(manager._wake_tasks):
        task.cancel()
    await asyncio.gather(*manager._wake_tasks, return_exceptions=True)


async def _session(manager, mind_id=MIND, mind_server=None) -> dict:
    session_id = f"s-{uuid.uuid4().hex[:8]}"
    now = time.time()
    await core.create_session(
        id=session_id, surface="broker", surface_id="x", mind_id=mind_id,
        created_at=now, last_active=now, status="idle",
        conversation_id=str(uuid.uuid4()), model="m", opening_line="opened")
    url = str((manager.test_mind or mind_server).server.make_url("")).rstrip("/")
    manager._procs[session_id] = {"_mind_url": url}
    manager._mind_ids[session_id] = mind_id
    return await manager._get_row(session_id)


async def _settle(manager) -> None:
    """Let every wake delivery in flight finish."""
    for _ in range(50):
        await asyncio.sleep(0.02)
        pending = [t for t in manager._wake_tasks if not t.done()]
        if not pending:
            return
        await asyncio.gather(*pending, return_exceptions=True)


async def _turn(manager, session_id: str, text: str = "go", **kw) -> list[dict]:
    return [event async for event in manager.send_message(session_id, text, **kw)]


def _wakes_to(mind: FakeMind, sender: dict) -> list[str]:
    return [text for sid, text in mind.received if sid == sender["id"] and "[wake]" in text]


async def _watch(manager, worker, sender, task="the task"):
    watch = await manager.ask_watch(worker, sender, task, armed_after=0)
    return watch["capability"]


# --- protected behaviour 1 ---------------------------------------------------

async def test_a_stop_of_the_briefed_session_wakes_the_sender_and_no_other_conversation(
        gateway, mind):
    worker = await _session(gateway, OTHER)
    sender = await _session(gateway)
    bystander = await _session(gateway)
    await _watch(gateway, worker, sender, "build the thing")

    await _turn(gateway, worker["id"])
    await _settle(gateway)

    woken = _wakes_to(mind, sender)
    assert len(woken) == 1
    assert worker["id"] in woken[0] and "build the thing" in woken[0]
    assert "ended its turn" in woken[0]
    assert _wakes_to(mind, bystander) == []
    assert [sid for sid, _ in mind.received if sid == worker["id"]] == [worker["id"]]


async def test_a_turn_that_dies_wakes_the_sender_and_says_it_died(gateway, mind):
    worker = await _session(gateway, OTHER)
    sender = await _session(gateway)
    await _watch(gateway, worker, sender)
    mind.script[worker["id"]] = [{"type": "result", "is_error": True, "result": "boom"}]

    await _turn(gateway, worker["id"])
    await _settle(gateway)

    woken = _wakes_to(mind, sender)
    assert len(woken) == 1 and "died" in woken[0]


async def test_a_mind_waiting_on_a_turn_stopped_on_request_is_told_it_was_stopped_on_request(
        gateway, mind):
    """Story 1068: a mind waiting on a stopped turn, on any harness, is told
    in plain words that it was stopped on request — never that the turn
    ended or that the mind died."""
    worker = await _session(gateway, OTHER)
    sender = await _session(gateway)
    await _watch(gateway, worker, sender, "build the thing")
    mind.hold[worker["id"]] = asyncio.Event()
    mind.script[worker["id"]] = [
        {"type": "assistant",
         "message": {"content": [{"type": "text", "text": "Half an answ"}]}},
        {"type": "result", "stop_reason": "stopped", "is_error": False},
    ]

    turn = asyncio.ensure_future(_turn(gateway, worker["id"]))
    await asyncio.wait_for(
        mind.entered.setdefault(worker["id"], asyncio.Event()).wait(), 5)
    await gateway.interrupt_session(worker["id"])
    events = await asyncio.wait_for(turn, 5)
    await _settle(gateway)

    assert any(event.get("type") == "result"
               and event.get("stopped_on_request") for event in events)
    woken = _wakes_to(mind, sender)
    assert len(woken) == 1
    assert "was stopped on request" in woken[0]
    answer = await gateway.latest_answer(worker["id"])
    assert answer["outcome"] == "stopped" and answer["answer"] is None


async def test_a_brief_accepted_but_never_started_wakes_its_sender_that_it_died(
        gateway, mind):
    """Blocker one of the first review: an accepted brief whose spawn fails
    used to leave the watch silent for ever."""
    worker = await _session(gateway, OTHER)
    sender = await _session(gateway)
    await gateway.ask_watch(worker, sender, "the brief")
    gateway._procs.pop(worker["id"])
    gateway._procs[worker["id"]] = {}          # no container to reach

    with pytest.raises(ValueError):
        await _turn(gateway, worker["id"], brief_from=sender["id"])
    await _settle(gateway)

    woken = _wakes_to(mind, sender)
    assert len(woken) == 1 and "died" in woken[0]


async def test_a_turn_already_running_does_not_wake_a_watch_whose_brief_has_not_started(
        gateway, mind):
    """Blocker two: the stop of a turn that was already running when the ask
    arrived must not wake a watch whose own brief had not yet begun."""
    worker = await _session(gateway, OTHER)
    sender = await _session(gateway)
    mind.hold[worker["id"]] = asyncio.Event()
    running = asyncio.create_task(_turn(gateway, worker["id"], "someone else's turn"))
    await mind.entered.setdefault(worker["id"], asyncio.Event()).wait()

    await gateway.ask_watch(worker, sender, "my brief")      # asked, brief not started
    mind.hold[worker["id"]].set()
    await running
    await _settle(gateway)

    assert _wakes_to(mind, sender) == []
    mind.hold.pop(worker["id"])
    await _turn(gateway, worker["id"], "my brief", brief_from=sender["id"])
    await _settle(gateway)
    assert len(_wakes_to(mind, sender)) == 1


# --- protected behaviour 2 ---------------------------------------------------

async def test_a_sender_mid_turn_gets_its_waiting_wakes_as_one_message_after_the_turn(
        gateway, mind):
    sender = await _session(gateway)
    workers = [await _session(gateway, OTHER) for _ in range(3)]
    for index, worker in enumerate(workers):
        await _watch(gateway, worker, sender, f"task {index}")
    mind.hold[sender["id"]] = asyncio.Event()
    busy = asyncio.create_task(_turn(gateway, sender["id"], "daniel is talking"))
    await mind.entered.setdefault(sender["id"], asyncio.Event()).wait()

    for worker in workers:
        await _turn(gateway, worker["id"])
    await _settle(gateway)
    during = _wakes_to(mind, sender)
    mind.hold.pop(sender["id"]).set()
    await busy
    await _settle(gateway)

    after = _wakes_to(mind, sender)
    assert during == []
    assert len(after) == 1
    assert all(w["id"] in after[0] for w in workers)
    assert all(f"task {i}" in after[0] for i in range(3))


# --- protected behaviour 3 ---------------------------------------------------

async def test_the_same_stop_never_wakes_a_sender_twice_even_when_the_slow_check_runs(
        gateway, mind):
    worker = await _session(gateway, OTHER)
    sender = await _session(gateway)
    await _watch(gateway, worker, sender)

    await _turn(gateway, worker["id"])
    await _settle(gateway)
    for _ in range(3):
        await gateway.wake_sweep()
        await _settle(gateway)

    assert len(_wakes_to(mind, sender)) == 1


async def test_a_wake_that_failed_to_deliver_arrives_at_the_next_check_and_only_once(
        gateway, mind):
    worker = await _session(gateway, OTHER)
    sender = await _session(gateway)
    await _watch(gateway, worker, sender)
    mind.status[sender["id"]] = 500                 # the sender's mind is down

    await _turn(gateway, worker["id"])
    await _settle(gateway)
    first = _wakes_to(mind, sender)
    await gateway.wake_sweep()
    await _settle(gateway)
    await gateway.wake_sweep()
    await _settle(gateway)

    assert len(first) == 1                           # the failed attempt
    assert len(_wakes_to(mind, sender)) == 2         # plus exactly one retry
    states = await fetch("SELECT state FROM core.session_wakes")
    assert [r["state"] for r in states] == ["delivered"]


# --- protected behaviour 4 ---------------------------------------------------

async def test_once_the_sender_marks_the_task_finished_later_stops_wake_nobody(
        gateway, mind):
    worker = await _session(gateway, OTHER)
    sender = await _session(gateway)
    capability = await _watch(gateway, worker, sender)

    for _ in range(3):
        await _turn(gateway, worker["id"])
        await _settle(gateway)
    before = len(_wakes_to(mind, sender))
    assert await gateway.finish_watch(worker["id"], sender["id"], "not the capability") == "refused"
    assert await gateway.finish_watch(worker["id"], sender["id"], capability) == "finished"
    assert await gateway.finish_watch(worker["id"], sender["id"], capability) == "absent"
    await _turn(gateway, worker["id"])
    await _settle(gateway)

    assert before == 3
    assert len(_wakes_to(mind, sender)) == 3


# --- protected behaviour 5 ---------------------------------------------------

async def test_the_end_of_a_turn_that_was_itself_a_wake_wakes_nobody(gateway, mind):
    """A watches B and B watches A. B stopping wakes A; the wake is a turn of
    A, and A stopping must not wake B, or the two ping for ever."""
    a = await _session(gateway, MIND)
    b = await _session(gateway, OTHER)
    await _watch(gateway, b, a, "b's work")
    await _watch(gateway, a, b, "a's work")

    await _turn(gateway, b["id"], "a real brief")
    await _settle(gateway)
    for _ in range(2):
        await gateway.wake_sweep()
        await _settle(gateway)

    assert len(_wakes_to(mind, a)) == 1
    assert _wakes_to(mind, b) == []
    assert len([1 for sid, _ in mind.received if sid == b["id"]]) == 1


# --- who is never woken ------------------------------------------------------


async def test_a_sender_that_rotated_still_receives_the_wake_on_the_same_row(gateway, mind):
    worker = await _session(gateway, OTHER)
    sender = await _session(gateway)
    await _watch(gateway, worker, sender)
    await core.update_session(sender["id"], conversation_id=str(uuid.uuid4()))

    await _turn(gateway, worker["id"])
    await _settle(gateway)

    assert len(_wakes_to(mind, sender)) == 1


async def test_a_gateway_that_died_mid_brief_reports_that_turn_as_died_to_the_watcher(
        gateway, mind):
    """A turn cut off by a restart leaves a user row and nothing after it. The
    slow check reads that as a turn that died, once."""
    worker = await _session(gateway, OTHER)
    sender = await _session(gateway)
    await _watch(gateway, worker, sender)
    await core.record_turn(session_id=worker["id"], role="user", content="x",
                           created_at=time.time() - 100)
    gateway._started_at = time.time()                # this process began after it

    await gateway.wake_sweep()
    await _settle(gateway)
    await gateway.wake_sweep()
    await _settle(gateway)

    woken = _wakes_to(mind, sender)
    assert len(woken) == 1 and "died" in woken[0]


async def test_a_terminal_turn_wakes_once_for_the_assistant_post_and_a_death_says_so(
        gateway, mind):
    worker = await _session(gateway, OTHER)
    sender = await _session(gateway)
    await _watch(gateway, worker, sender)
    await core.bind_surface(client_type="terminal", client_ref="tile-1",
                            session_id=worker["id"])

    await gateway.record_turn("terminal", "tile-1", "user", "typed")
    await _settle(gateway)
    none_yet = _wakes_to(mind, sender)
    await gateway.record_turn("terminal", "tile-1", "assistant", "done it")
    await _settle(gateway)
    one = _wakes_to(mind, sender)
    await gateway.record_turn("terminal", "tile-1", "", "", died=True)
    await _settle(gateway)

    assert none_yet == []
    assert len(one) == 1 and "ended its turn" in one[0]
    both = _wakes_to(mind, sender)
    assert len(both) == 2 and "died" in both[1]


# --- the slow check never announces a stop a second time --------------------

async def test_a_terminal_that_dies_twice_with_nothing_recorded_between_wakes_the_sender_twice(
        gateway, mind):
    """The Stop hook ledgers nothing for a turn that failed, so two deaths
    in a row have no row between them."""
    worker = await _session(gateway, OTHER)
    sender = await _session(gateway)
    await _watch(gateway, worker, sender)
    await core.bind_surface(client_type="terminal", client_ref="tile-3",
                            session_id=worker["id"])
    await gateway.record_turn("terminal", "tile-3", "user", "typed")
    await gateway.record_turn("terminal", "tile-3", "assistant", "done it")
    await _settle(gateway)

    await gateway.record_turn("terminal", "tile-3", "", "", died=True)
    await _settle(gateway)
    await gateway.record_turn("terminal", "tile-3", "", "", died=True)
    await _settle(gateway)

    woken = _wakes_to(mind, sender)
    assert [("died" in w) for w in woken] == [False, True, True]


async def test_the_first_death_after_a_watch_asked_for_after_the_fact_wakes_the_sender(
        gateway, mind):
    worker = await _session(gateway, OTHER)
    sender = await _session(gateway)
    await core.bind_surface(client_type="terminal", client_ref="tile-4",
                            session_id=worker["id"])
    await gateway.record_turn("terminal", "tile-4", "user", "typed")
    await gateway.record_turn("terminal", "tile-4", "assistant", "an old answer")
    await _settle(gateway)
    await gateway.ask_watch(
        worker, sender, "briefed before", armed_after=await gateway.armed_after_now(worker["id"]))

    await gateway.record_turn("terminal", "tile-4", "", "", died=True)
    await _settle(gateway)

    woken = _wakes_to(mind, sender)
    assert len(woken) == 1 and "died" in woken[0]


async def test_the_slow_check_does_not_wake_again_for_stops_whose_records_were_pruned(
        gateway, mind):
    """Only the newest few stops are kept. The check once read every older
    reply as an unannounced stop and woke the sender again for each."""
    worker = await _session(gateway, OTHER)
    sender = await _session(gateway)
    await _watch(gateway, worker, sender)
    for _ in range(watches.STOPS_KEPT + 2):
        await _turn(gateway, worker["id"])
        await _settle(gateway)
    delivered = len(_wakes_to(mind, sender))

    await gateway.wake_sweep()
    await _settle(gateway)

    assert delivered == watches.STOPS_KEPT + 2
    assert len(_wakes_to(mind, sender)) == delivered


async def test_a_turn_that_died_after_saying_something_wakes_the_sender_once(
        gateway, mind):
    worker = await _session(gateway, OTHER)
    sender = await _session(gateway)
    await _watch(gateway, worker, sender)
    mind.script[worker["id"]] = [
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "half an answer"}]}},
        {"type": "result", "is_error": True, "result": "boom"}]

    await _turn(gateway, worker["id"])
    await _settle(gateway)
    await gateway.wake_sweep()
    await _settle(gateway)

    woken = _wakes_to(mind, sender)
    assert len(woken) == 1 and "died" in woken[0]


async def test_a_wake_turn_that_ends_in_a_terminal_pane_wakes_nobody(gateway, mind):
    """A wake delivered to a conversation held in a browser terminal ends
    through the Stop hook's report, not through the code that sent it."""
    watcher = await _session(gateway, MIND)
    pane = await _session(gateway, OTHER)
    worker = await _session(gateway, OTHER)
    await _watch(gateway, pane, watcher, "the pane's work")
    await _watch(gateway, worker, pane, "the worker")
    await core.bind_surface(client_type="terminal", client_ref="tile-2",
                            session_id=pane["id"])
    await watches.record_stop(worker["id"], "t1", "ended", turn_id=1)
    claimed = await watches.claim_pending(pane["id"])
    await watches.mark_delivered([row["id"] for row in claimed])

    await gateway.record_turn("terminal", "tile-2", "user", "the wake text")
    await gateway.record_turn("terminal", "tile-2", "assistant", "read it")
    await _settle(gateway)

    assert _wakes_to(mind, watcher) == []


async def test_a_sender_that_lost_its_capability_is_handed_it_again_in_its_next_wake(
        gateway, mind):
    worker = await _session(gateway, OTHER)
    sender = await _session(gateway)
    capability = await _watch(gateway, worker, sender)

    await _turn(gateway, worker["id"])
    await _settle(gateway)

    (woken,) = _wakes_to(mind, sender)
    assert capability in woken
    assert await gateway.finish_watch(worker["id"], sender["id"], capability) == "finished"


async def test_a_gateway_restart_does_not_report_a_running_terminal_turn_as_died(
        gateway, mind):
    worker = await _session(gateway, OTHER)
    sender = await _session(gateway)
    await _watch(gateway, worker, sender)
    await core.update_session(worker["id"], terminal_held=True)
    await core.record_turn(session_id=worker["id"], role="user", content="typed",
                           created_at=time.time() - 100)
    gateway._started_at = time.time()

    await gateway.wake_sweep()
    await _settle(gateway)

    assert _wakes_to(mind, sender) == []


async def test_a_brief_that_failed_before_it_started_leaves_the_watch_armed_for_later_stops(
        gateway, mind):
    worker = await _session(gateway, OTHER)
    sender = await _session(gateway)
    await gateway.ask_watch(worker, sender, "the brief")
    await core.update_session(worker["id"], status="suspended")   # refused before its turn is written
    with pytest.raises(ValueError):
        await _turn(gateway, worker["id"], brief_from=sender["id"])
    await _settle(gateway)
    await core.update_session(worker["id"], status="idle")

    await _turn(gateway, worker["id"], "try again")
    await _settle(gateway)

    woken = _wakes_to(mind, sender)
    assert [("died" in w) for w in woken] == [True, False]


async def test_a_wake_whose_connection_dropped_after_the_mind_accepted_it_is_sent_once(
        gateway, mind):
    worker = await _session(gateway, OTHER)
    sender = await _session(gateway)
    await _watch(gateway, worker, sender)
    mind.cut.add(sender["id"])

    await _turn(gateway, worker["id"])
    await _settle(gateway)
    await gateway.wake_sweep()
    await _settle(gateway)

    assert len(_wakes_to(mind, sender)) == 1
    assert (await watches.wake_state(MIND))["owed"] == 0


async def test_a_wake_waiting_for_a_suspended_conversation_does_not_hold_up_a_recreate(
        gateway, mind):
    worker = await _session(gateway, OTHER)
    sender = await _session(gateway)
    await _watch(gateway, worker, sender)
    await watches.record_stop(worker["id"], "t1", "ended", turn_id=1)

    live = await gateway.mind_idle_state(MIND)
    await core.update_session(sender["id"], status="suspended")
    suspended = await gateway.mind_idle_state(MIND)

    assert live["owed"] == 1
    assert suspended["owed"] == 0


async def test_no_conversation_can_read_the_finish_capability_from_the_record(
        gateway, mind):
    worker = await _session(gateway, OTHER)
    sender = await _session(gateway)
    capability = await _watch(gateway, worker, sender)

    await _turn(gateway, worker["id"])
    await _settle(gateway)

    (woken,) = _wakes_to(mind, sender)
    assert capability in woken                      # the owner is handed it
    history = await gateway.get_session_turns(sender["id"])
    assert history and all(capability not in turn["content"] for turn in history)
    assert any("[wake]" in turn["content"] for turn in history)
    assert await gateway.finish_watch(worker["id"], sender["id"], capability) == "finished"


async def test_a_wake_turn_a_restart_cut_off_does_not_wake_the_watchers_of_its_conversation(
        gateway, mind):
    pane = await _session(gateway, OTHER)
    watcher = await _session(gateway, MIND)
    await _watch(gateway, pane, watcher, "the second mind's work")
    await core.record_turn(session_id=pane["id"], role="user",
                           content="[wake] A session you are watching stopped.",
                           created_at=time.time() - 100)
    gateway._started_at = time.time()

    await gateway.wake_sweep()
    await _settle(gateway)

    assert _wakes_to(mind, watcher) == []


# --- a message the mind never took (feature 850, story 851) ------------------

def _history_of(history: list[dict], needle: str) -> list[str]:
    return [turn["content"] for turn in history if needle in turn["content"]]


async def test_a_chat_message_the_mind_never_took_is_still_in_the_history_afterwards(
        gateway, mind):
    session = await _session(gateway, OTHER)
    mind.status[session["id"]] = 503

    events = await _turn(gateway, session["id"], "are you there")

    assert events and events[-1].get("is_error")            # the error is shown at the time
    history = await gateway.get_session_turns(session["id"])
    assert _history_of(history, "are you there") == ["are you there"]
    assert all(turn["role"] != "assistant" for turn in history)   # and no error row is saved


async def test_a_wake_the_mind_never_took_leaves_no_line_and_is_delivered_once_later(
        gateway, mind):
    worker = await _session(gateway, OTHER)
    sender = await _session(gateway)
    await _watch(gateway, worker, sender)
    mind.status[sender["id"]] = 503

    await _turn(gateway, worker["id"])
    await _settle(gateway)
    failed = await gateway.get_session_turns(sender["id"])
    await gateway.wake_sweep()
    await _settle(gateway)
    await gateway.wake_sweep()
    await _settle(gateway)

    assert _history_of(failed, "[wake]") == []              # the failed attempt left no line
    delivered = await gateway.get_session_turns(sender["id"])
    assert len(_history_of(delivered, "[wake]")) == 1       # and it arrived once, later
    assert (await watches.wake_state(MIND))["owed"] == 0


async def test_a_wake_sent_again_after_a_restart_and_not_taken_leaves_no_line_and_is_owed_again(
        gateway, mind):
    worker = await _session(gateway, OTHER)
    sender = await _session(gateway)
    await _watch(gateway, worker, sender)
    await watches.record_stop(worker["id"], "t1", "ended", turn_id=1)
    claimed = await watches.claim_pending(sender["id"])
    await watches.mark_delivered([row["id"] for row in claimed])    # a wake turn was open at the restart
    mind.status[sender["id"]] = 503

    events = await _turn(gateway, sender["id"], "[wake] A session you are watching stopped.",
                         resend=True)

    assert events and events[-1].get("is_error")
    assert _history_of(await gateway.get_session_turns(sender["id"]), "[wake]") == []
    assert (await watches.wake_state(MIND))["owed"] == 1          # and it is tried again
    await gateway.wake_sweep()
    await _settle(gateway)
    assert len(_history_of(await gateway.get_session_turns(sender["id"]), "[wake]")) == 1
    assert (await watches.wake_state(MIND))["owed"] == 0


async def test_a_message_a_person_typed_beginning_with_wake_is_kept_when_the_mind_never_took_it(
        gateway, mind):
    session = await _session(gateway, OTHER)
    mind.status[session["id"]] = 503

    await _turn(gateway, session["id"], "[wake] is a word I typed", resend=True)

    assert _history_of(await gateway.get_session_turns(session["id"]), "I typed") == [
        "[wake] is a word I typed"]


async def test_a_session_whose_only_message_the_mind_never_took_counts_as_never_having_had_a_turn(
        gateway, mind):
    failed = await _session(gateway, OTHER)
    answered = await _session(gateway, OTHER)
    mind.status[failed["id"]] = 503

    await _turn(gateway, failed["id"], "first try")
    await _turn(gateway, answered["id"], "hello")
    await _settle(gateway)

    assert await gateway._had_turns(failed["id"]) is False
    assert await gateway._had_turns(answered["id"]) is True


async def test_a_brief_the_mind_never_took_stays_in_the_history_and_tells_its_sender_once(
        gateway, mind):
    worker = await _session(gateway, OTHER)
    sender = await _session(gateway)
    await gateway.ask_watch(worker, sender, "the brief")
    mind.status[worker["id"]] = 503

    await _turn(gateway, worker["id"], "please build it", brief_from=sender["id"])
    await _settle(gateway)
    gateway._started_at = time.time() + 1          # a gateway restart, then the slow check
    await gateway.wake_sweep()
    await _settle(gateway)
    await gateway.wake_sweep()
    await _settle(gateway)

    assert _history_of(await gateway.get_session_turns(worker["id"]), "please build it") == [
        "please build it"]
    woken = _wakes_to(mind, sender)
    assert len(woken) == 1 and "died" in woken[0]
    answer = await gateway.latest_answer(worker["id"])
    assert answer["outcome"] == "died" and answer["answer"] is None


# --- a dsh mind's answer is saved once (feature 850, story 852) --------------

def _said(text: str) -> dict:
    return {"type": "assistant", "message": {"role": "assistant",
                                              "content": [{"type": "text", "text": text}]}}


def _dsh_turn(*messages: str, report_text: str | None = None) -> list[dict]:
    """The frames the dsh adapter sends: each finished message as it happens,
    then the observer-only report, then the report's text again, then the result."""
    last = messages[-1] if messages else ""
    text = last if report_text is None else report_text
    return [*(_said(m) for m in messages),
            {"type": "dsh_report", "session_id": "x", "report": {"text": text, "outcome": "completed"},
             "_observer_only": True},
            _said(text or "No assistant text this turn (dsh stopped on: completed)."),
            {"type": "result", "stop_reason": "completed", "is_error": False}]


async def _saved_answers(gateway, session_id: str) -> list[str]:
    return [t["content"] for t in await gateway.get_session_turns(session_id)
            if t["role"] == "assistant"]


async def test_a_turn_in_which_a_dsh_mind_speaks_and_finishes_stores_its_answer_once(
        gateway, mind):
    session = await _session(gateway, DSH)
    mind.script[session["id"]] = _dsh_turn("5")

    await _turn(gateway, session["id"], "two and three?")

    assert await _saved_answers(gateway, session["id"]) == ["5"]


async def test_a_turn_in_which_a_dsh_mind_sends_several_finished_messages_stores_each_once_in_order(
        gateway, mind):
    session = await _session(gateway, DSH)
    mind.script[session["id"]] = _dsh_turn("first I looked", "then I built it", "done")

    await _turn(gateway, session["id"], "build it")

    assert await _saved_answers(gateway, session["id"]) == [
        "first I looked\n\nthen I built it\n\ndone"]


async def test_a_dsh_turn_with_no_text_still_saves_the_note_that_says_so_once(gateway, mind):
    session = await _session(gateway, DSH)
    mind.script[session["id"]] = _dsh_turn(report_text="")

    await _turn(gateway, session["id"], "hello")

    (saved,) = await _saved_answers(gateway, session["id"])
    assert saved.startswith("No assistant text this turn")


async def test_a_dsh_turn_from_an_older_runner_that_sends_no_message_frames_saves_its_report_once(
        gateway, mind):
    session = await _session(gateway, DSH)
    mind.script[session["id"]] = _dsh_turn(report_text="all of it")

    await _turn(gateway, session["id"], "hello")

    assert await _saved_answers(gateway, session["id"]) == ["all of it"]


async def test_a_dsh_turn_that_timed_out_after_sending_messages_saves_them_and_the_note_once(
        gateway, mind):
    session = await _session(gateway, DSH)
    mind.script[session["id"]] = [
        _said("half way"), _said("further on"),
        _said("The turn was still running after 600 seconds and was stopped."),
        {"type": "result", "stop_reason": "timeout", "is_error": True, "error_code": "TURN_TIMEOUT"}]

    await _turn(gateway, session["id"], "long job")

    assert await _saved_answers(gateway, session["id"]) == [
        "half way\n\nfurther on\n\nThe turn was still running after 600 seconds and was stopped."]


async def test_a_dsh_goal_run_that_ends_needing_a_new_conversation_saves_each_rounds_answer_once(
        gateway, mind):
    session = await _session(gateway, DSH)
    first = _dsh_turn("round one done")
    first[-1] = {"type": "result", "stop_reason": "rotation_needed", "is_error": False,
                 "goal": {"objective": "ship it", "roundsLeft": 2}}
    mind.script[session["id"]] = first

    await _turn(gateway, session["id"], "/goal ship it", goal_rounds=3)

    saved = await _saved_answers(gateway, session["id"])
    assert saved[0] == "round one done"
    assert saved.count("round one done") == 1 and "round one done\n\nround one done" not in "".join(saved)


async def test_a_note_sent_before_a_dsh_turn_is_saved_once_followed_by_the_answer_once(
        gateway, mind):
    session = await _session(gateway, DSH)
    note = "(1 attached image(s) did not reach the model: disk full.)"
    mind.script[session["id"]] = [_said(note), *_dsh_turn("looked at it")]

    await _turn(gateway, session["id"], "see attached")

    assert await _saved_answers(gateway, session["id"]) == [f"{note}\n\nlooked at it"]


async def test_a_claude_mind_saves_its_answer_as_it_always_did(gateway, mind):
    session = await _session(gateway, OTHER)
    mind.script[session["id"]] = [_said("one "), _said("two"),
                                  {"type": "result", "result": "ok"}]

    await _turn(gateway, session["id"], "hello")

    assert await _saved_answers(gateway, session["id"]) == ["one two"]


async def test_two_identical_real_messages_from_a_dsh_mind_are_both_kept_beside_a_matching_report(
        gateway, mind):
    session = await _session(gateway, DSH)
    mind.script[session["id"]] = _dsh_turn("ok", "ok")

    await _turn(gateway, session["id"], "say it twice")

    assert await _saved_answers(gateway, session["id"]) == ["ok\n\nok"]


async def test_a_session_whose_message_the_mind_took_and_died_on_with_no_answer_still_counts_as_having_had_a_turn(
        gateway, mind):
    session = await _session(gateway, OTHER)
    mind.script[session["id"]] = [{"type": "result", "is_error": True, "result": "crashed"}]

    await _turn(gateway, session["id"], "do the long job")
    await _settle(gateway)

    assert (await watches.latest_stop(session["id"]))["outcome"] == "died"
    assert await gateway._had_turns(session["id"]) is True


async def test_a_turn_the_mind_took_then_lost_the_connection_on_still_counts_as_having_had_a_turn(
        gateway, mind):
    session = await _session(gateway, OTHER)
    mind.cut.add(session["id"])

    await _turn(gateway, session["id"], "do the long job")
    await _settle(gateway)

    assert await gateway._had_turns(session["id"]) is True


def _says(text: str) -> list[dict]:
    return [
        {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}},
        {"type": "result", "result": "ok"},
    ]


async def test_what_a_mind_on_telegram_says_when_woken_is_handed_to_its_surface(
        gateway, mind):
    """Daniel, 2026-11-24: a planner's question reached the chief of staff
    in a wake turn and never reached Telegram. Nobody reads that turn."""
    worker = await _session(gateway, OTHER)
    sender = await _session(gateway)
    await core.update_session(sender["id"], surface=f"telegram:{MIND}",
                              surface_id="5550001")
    await _watch(gateway, worker, sender, "plan the thing")
    mind.script[sender["id"]] = _says("The planner asks: home, work, or both?")

    await _turn(gateway, worker["id"])
    await _settle(gateway)

    assert mind.handed == [{"sid": sender["id"], "chat_id": 5550001,
                            "text": "The planner asks: home, work, or both?"}]


async def test_what_a_mind_says_when_woken_on_a_surface_with_no_chat_is_handed_nowhere(
        gateway, mind):
    worker = await _session(gateway, OTHER)
    sender = await _session(gateway)
    await core.update_session(sender["id"], surface="discord:x",
                              surface_id="1556059743968039065")
    await _watch(gateway, worker, sender, "plan the thing")

    await _turn(gateway, worker["id"])
    await _settle(gateway)

    assert len(_wakes_to(mind, sender)) == 1
    assert mind.handed == []

