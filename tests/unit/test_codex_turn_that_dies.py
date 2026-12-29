"""A Codex turn whose process dies before finishing is shown as a fault (story 1071).

Codex runs each turn as a process of its own. Only that process is faked: a
`codex` on the path that prints one line of a half answer and then ends, as a
process that dies mid-turn does. The harness's own turn loop runs for real.
"""

from __future__ import annotations

import importlib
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