"""A Codex stream abandoned mid-turn drops its thread and reports the drop (story 1072).

Codex runs each turn as a process of its own. Only that process is faked: a
`codex` on the path that prints a half answer and then waits, as a turn
mid-answering does. The harness's own send, its streaming and its cleanup on
cancellation run for real; only the gateway's endpoint is faked.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import stat
import threading

import pytest

SCRIPT = """#!/bin/sh
cat > /dev/null
echo '{"type":"thread.started","thread_id":"thread-under-test"}'
echo '{"type":"item.completed","item":{"type":"agent_message","text":"Half an answ"}}'
sleep 60
"""


@pytest.fixture()
def codex(monkeypatch, tmp_path):
    monkeypatch.setenv("MIND_NAME", "example")
    module = importlib.import_module("minds.harness.codex_cli")
    fake = tmp_path / "codex"
    fake.write_text(SCRIPT)
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(module, "_role_guard", lambda env, timeout=10.0: ([], {}))
    monkeypatch.setattr(module, "mirror_turn", lambda *a, **k: None)
    monkeypatch.setitem(module.SESSIONS, "s1", {
        "system_prompt": "p", "thread_id": None, "model": "m", "effort": None,
        "client_ref": "", "surface": "", "surface_id": "", "surface_label": "",
        "opening_turn": "", "conversation_env": {},
    })
    yield module
    module.SESSIONS.pop("s1", None)
    module.THREADS.pop("s1", None)


async def test_an_abandoned_codex_stream_drops_its_thread_and_reports_the_drop(
    codex, monkeypatch,
):
    """Story 1072: a stream cancelled mid-turn — a client disconnect, a
    gateway that died — leaves the turn unfinished in its thread exactly as
    a stop does. The thread is dropped and the gateway's durable copy
    cleared with it, or a respawn is handed the dropped thread, resumes the
    unfinished turn, and the next message is not answered as itself. Two
    events are consumed so the thread has been minted before the stream is
    abandoned; only the `codex` process and the gateway's endpoint are
    faked — the send, the streaming and the cleanup all run."""
    monkeypatch.setenv("COMMS_URL", "http://hive-comms:8424")
    sent = []

    class _Answer:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def _urlopen(request, timeout=None):
        sent.append((request.full_url, json.loads(request.data.decode())))
        return _Answer()

    monkeypatch.setattr(codex.urllib.request, "urlopen", _urlopen)

    response = await codex.send("s1", {"content": "go"})
    body = response.body_iterator
    first = await body.__anext__()
    second = await body.__anext__()
    assert first.startswith("data: ") and second.startswith("data: ")
    assert codex.THREADS.get("s1") == "thread-under-test"
    # The client goes away mid-turn: the stream is closed and its cleanup,
    # which is the code under test, runs.
    await body.aclose()

    assert sent == [("http://hive-comms:8424/sessions/s1/harness-state",
                     {"harness_sid": "", "expected_thread": "thread-under-test"})]
    assert codex.THREADS.get("s1") is None
    assert codex.SESSIONS["s1"]["thread_id"] is None
    assert codex.SESSIONS["s1"]["in_flight"] is False


COMPLETED_SCRIPT = """#!/bin/sh
cat > /dev/null
echo '{"type":"thread.started","thread_id":"thread-under-test"}'
echo '{"type":"turn.completed"}'
"""


async def test_a_stream_abandoned_after_the_turn_completed_keeps_its_thread(
    codex, monkeypatch, tmp_path,
):
    """Story 1072, the edges' other half: a cancellation landing while a
    completed turn's ending is still travelling must not drop the thread —
    the turn answered, and the next message answers on this thread. The fake
    answers and completes without an agent message, so the turn sits in its
    completed branch when the stream is abandoned; only the `codex` process
    and the gateway's endpoint are faked."""
    (tmp_path / "codex").write_text(COMPLETED_SCRIPT)
    monkeypatch.setenv("COMMS_URL", "http://hive-comms:8424")
    sent = []

    class _Answer:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def _urlopen(request, timeout=None):
        sent.append((request.full_url, json.loads(request.data.decode())))
        return _Answer()

    monkeypatch.setattr(codex.urllib.request, "urlopen", _urlopen)

    response = await codex.send("s1", {"content": "go"})
    body = response.body_iterator
    # Two events: the thread mint, then the completed turn's empty frame —
    # by the second chunk the turn has completed and the generator sits in
    # its completed branch with the result still to come.
    first = await body.__anext__()
    second = await body.__anext__()
    assert first.startswith("data: ") and second.startswith("data: ")
    assert codex.THREADS.get("s1") == "thread-under-test"
    # The client goes away now: the cleanup runs, and the thread stays.
    await body.aclose()

    assert sent == []
    assert codex.THREADS.get("s1") == "thread-under-test"
    assert codex.SESSIONS["s1"]["thread_id"] == "thread-under-test"
    assert codex.SESSIONS["s1"]["in_flight"] is False


async def test_an_abandoned_stream_does_not_clear_the_process_a_retry_already_spawned(
    codex, monkeypatch,
):
    """PR 501 Minor 1: the abandoned stream's cleanup clears only this turn's
    process. A retry that has already spawned owns sess["proc"] now — its
    thread and the gateway's row are its own — so the cleanup clearing the
    slot unconditionally would erase the live turn's process: the session's
    next interrupt would answer nothing_running at a turn that is running,
    and the live turn's own cleanup would find no process to reap. Only the
    `codex` process and the gateway's endpoint are faked; the send, the
    streaming and both cleanups run for real. The report the abandoned turn
    makes travels a second connection and is held here until the test lifts
    it — the window a retry spawns in, held open rather than raced, so the
    overlap is proved and not hoped for."""
    monkeypatch.setenv("COMMS_URL", "http://hive-comms:8424")
    sent = []
    report_hold = threading.Event()
    reported = threading.Event()

    class _Answer:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def _held_urlopen(request, timeout=None):
        sent.append(request.full_url)
        reported.set()
        report_hold.wait(10)
        return _Answer()

    monkeypatch.setattr(codex.urllib.request, "urlopen", _held_urlopen)

    response = await codex.send("s1", {"content": "go"})
    body = response.body_iterator
    first = await body.__anext__()
    second = await body.__anext__()
    assert first.startswith("data: ") and second.startswith("data: ")
    assert codex.THREADS.get("s1") == "thread-under-test"

    # The client goes away mid-turn: the cleanup starts and is held at its
    # report — provably before the reap and before the slot is cleared.
    close1 = asyncio.ensure_future(body.aclose())
    for _ in range(200):
        if reported.is_set():
            break
        await asyncio.sleep(0.05)
    assert reported.is_set()

    # The retry runs now, inside the held window: it spawns its own process
    # and owns sess["proc"] while the abandoned turn's cleanup waits.
    captured = {}

    async def retry():
        resp2 = await codex.send("s1", {"content": "again"})
        body2 = resp2.body_iterator
        await body2.__anext__()
        captured["proc"] = codex.SESSIONS["s1"].get("proc")
        captured["body"] = body2

    retry_task = asyncio.ensure_future(retry())
    await asyncio.wait_for(retry_task, 15)
    assert captured["proc"] is not None
    # The window lifts: the cleanup finishes — the reap and the slot decision.
    report_hold.set()
    await asyncio.wait_for(close1, 15)

    try:
        # The abandoned turn's process is reaped; the retry's process stands.
        assert codex.SESSIONS["s1"].get("proc") is captured["proc"]
    finally:
        body2 = captured.get("body")
        if body2 is not None:
            await body2.aclose()
        # Under a mutation that erases the slot, the live process would have
        # been orphaned here: reap it whatever the cleanup left behind.
        await codex._reap_proc(captured.get("proc"))