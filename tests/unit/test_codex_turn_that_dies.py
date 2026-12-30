"""A Codex turn whose process dies before finishing is shown as a fault (story 1071).

Codex runs each turn as a process of its own. Only that process is faked: a
`codex` on the path that prints one line of a half answer and then ends, as a
process that dies mid-turn does. The harness's own turn loop runs for real.
"""

from __future__ import annotations

import importlib
import json
import os
import stat

import pytest

SCRIPT = """#!/bin/sh
cat > /dev/null
echo '{"type":"item.completed","item":{"type":"agent_message","text":"Half an answ"}}'
exit 7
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


async def test_a_codex_turn_whose_process_dies_before_finishing_ends_on_a_fault_with_its_reason(codex):
    """Story 1071: a process that dies mid-turn must not read as a finished
    answer. The turn ends on a fault that carries its reason."""
    events = [event async for event in codex._run_codex_turn("s1", "go", None)]

    result = events[-1]
    assert result["type"] == "result"
    assert result["is_error"] is True
    assert result["stop_reason"] == "error"
    assert result["error"]


async def test_a_codex_turn_whose_process_died_reports_its_dropped_thread_to_the_gateway(
    codex, monkeypatch, tmp_path,
):
    """Story 1072: a turn that died mid-turn leaves the unfinished turn in
    its thread, and the gateway's row is the durable copy every respawn is
    handed — so the drop is reported there too, or the respawn resumes the
    dead thread and the next message is not answered as itself. The fake has
    minted a thread before it dies, so there is a thread to drop; only the
    `codex` process and the gateway's endpoint are faked."""
    thread_then_dies = """#!/bin/sh
cat > /dev/null
echo '{"type":"thread.started","thread_id":"thread-under-test"}'
echo '{"type":"item.completed","item":{"type":"agent_message","text":"Half an answ"}}'
exit 7
"""
    (tmp_path / "codex").write_text(thread_then_dies)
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

    events = [event async for event in codex._run_codex_turn("s1", "go", None)]

    # The story 1071 ending still holds — the fault is what tells us the
    # turn died on the branch this guards.
    assert events[-1]["type"] == "result"
    assert events[-1]["is_error"] is True
    assert sent == [("http://hive-comms:8424/sessions/s1/harness-state",
                     {"harness_sid": "", "expected_thread": "thread-under-test"})]


async def test_a_codex_turn_that_failed_reports_its_dropped_thread_to_the_gateway(
    codex, monkeypatch, tmp_path,
):
    """Story 1072: a turn Codex failed itself leaves an unanswered turn
    sitting in its thread — the adapter's own comment names the one-turn-behind
    consequence of resuming it — so the turn.failed branch drops the thread
    and reports the drop to the gateway, where the row is the durable copy
    every respawn is handed. Without the report the respawn resumes the
    thread the failed turn left behind and the next message is not answered
    as itself. The fake mints a thread and then fails the turn; only the
    `codex` process and the gateway's endpoint are faked."""
    thread_then_fails = """#!/bin/sh
cat > /dev/null
echo '{"type":"thread.started","thread_id":"thread-under-test"}'
echo '{"type":"turn.failed","error":{"message":"the stream broke"}}'
exit 3
"""
    (tmp_path / "codex").write_text(thread_then_fails)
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

    events = [event async for event in codex._run_codex_turn("s1", "go", None)]

    assert events[-1]["type"] == "result"
    assert events[-1]["stop_reason"] == "error"
    assert events[-1]["is_error"] is True
    assert sent == [("http://hive-comms:8424/sessions/s1/harness-state",
                     {"harness_sid": "", "expected_thread": "thread-under-test"})]


async def test_a_codex_death_reason_carries_the_exit_status_and_what_stderr_said(
    codex, tmp_path,
):
    """PR 501 Minor 4: the reason a dead Codex turn ends on carries the exit
    status — known once the process is reaped — and what stderr said. A
    SIGKILL from the out-of-memory killer reads nothing alike from exit 7,
    and someone reading the fault has to be able to tell them apart; a
    made-up reason cannot pass this."""
    dies_with_a_word = """#!/bin/sh
cat > /dev/null
echo '{"type":"item.completed","item":{"type":"agent_message","text":"Half an answ"}}'
echo "the rust child was killed" >&2
exit 7
"""
    (tmp_path / "codex").write_text(dies_with_a_word)

    events = [event async for event in codex._run_codex_turn("s1", "go", None)]

    assert events[-1]["type"] == "result"
    assert events[-1]["is_error"] is True
    reason = events[-1]["error"]
    assert "exit status 7" in reason
    assert "the rust child was killed" in reason


async def test_a_death_whose_stderr_merely_mentions_the_window_is_not_classified_as_overflow(
    codex, tmp_path,
):
    """PR 501 edges: the death code is classified on what codex said, not on
    the display message. A death whose stderr tail merely contains an
    overflow phrase — codex itself said nothing — is the death it is: a
    fault shown as it came, never a rotation and a re-send of a message
    that only died. The stderr tail still rides in the reason."""
    stderr_mentions_the_window = """#!/bin/sh
cat > /dev/null
echo "maximum context window reached, giving up" >&2
exit 7
"""
    (tmp_path / "codex").write_text(stderr_mentions_the_window)

    events = [event async for event in codex._run_codex_turn("s1", "go", None)]

    assert events[-1]["type"] == "result"
    assert events[-1]["is_error"] is True
    assert events[-1]["error_code"] == "TURN_FAILED"
    assert "maximum context window reached" in events[-1]["error"]