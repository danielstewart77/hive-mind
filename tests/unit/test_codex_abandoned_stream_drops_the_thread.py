"""A Codex stream abandoned mid-turn drops its thread and reports the drop (story 1072).

Codex runs each turn as a process of its own. Only that process is faked: a
`codex` on the path that prints a half answer and then waits, as a turn
mid-answering does. The harness's own send, its streaming and its cleanup on
cancellation run for real; only the gateway's endpoint is faked.
"""

from __future__ import annotations

import importlib
import json
import os
import stat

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
                     {"harness_sid": ""})]
    assert codex.THREADS.get("s1") is None
    assert codex.SESSIONS["s1"]["thread_id"] is None
    assert codex.SESSIONS["s1"]["in_flight"] is False