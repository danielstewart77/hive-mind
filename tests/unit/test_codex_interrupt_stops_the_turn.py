"""A stop asked of a Codex turn ends the turn on a result that says it was stopped (story 1058).

Codex runs each turn as a process of its own. Only that process is faked: a
`codex` on the path that prints one line of a half answer and then waits, as a
turn in the middle of answering does. The harness's own turn and interrupt run.
"""

from __future__ import annotations

import asyncio
import importlib
import os
import stat

import pytest

SCRIPT = """#!/bin/sh
cat > /dev/null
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


async def _stopped_turn(codex) -> list[dict]:
    events: list[dict] = []

    async def run() -> None:
        async for event in codex._run_codex_turn("s1", "go", None):
            events.append(event)

    turn = asyncio.ensure_future(run())
    for _ in range(100):
        if any(e.get("type") == "assistant" for e in events):
            break
        await asyncio.sleep(0.05)
    answer = await codex.interrupt_session("s1")
    await asyncio.wait_for(turn, 10)
    return [answer, *events]


async def test_a_codex_turn_that_is_interrupted_ends_on_a_result_that_says_it_was_stopped(codex):
    answer, *events = await _stopped_turn(codex)

    assert answer["message"] == "interrupted"
    assert events[-1]["type"] == "result"
    assert events[-1]["stop_reason"] == "stopped" and events[-1]["is_error"] is False


async def test_a_codex_interrupt_with_no_turn_running_says_nothing_was_running(codex):
    answer = await codex.interrupt_session("s1")

    assert answer["message"] == "nothing_running"


async def test_a_stopped_codex_turn_still_runs_the_rotation_check_as_killed(codex, monkeypatch):
    calls: list[str] = []

    async def hook_process(*args, **kwargs):
        calls.append(kwargs["error_code"])

    # The hook is a process of its own: the place where it stops being ours.
    monkeypatch.setattr(codex.failed_turn, "run", hook_process)

    await _stopped_turn(codex)

    assert calls == ["TURN_KILLED"]
