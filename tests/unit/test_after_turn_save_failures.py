"""A memory save that fails after a turn is told to the mind on its next message,
and is never recorded as nothing worth saving (story 951).

Every program under test is the real tracked file, run for real: the after-turn
save (the shell program, and the dsh Python one) against a local HTTP server
standing in for the memory store and the judging model, the one place the
process stops being ours; and the per-message programs, run as processes, whose
output is what the mind receives.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
HARNESS = ROOT / "minds" / "harness"
CLAUDE_DIR = HARNESS / "prompt_hook_scripts"
DSH_DIR = HARNESS / "dsh_hook_scripts"
SHELL = HARNESS / "stop_hook_scripts" / "auto_remember.sh"
KEY = "a-key-that-must-never-appear"

NO_SAVE = {"feedback": {"present": False, "content": "", "reason": "routine"},
           "person": {"present": False, "name": "", "prose": "", "fits_schema": False, "reason": ""},
           "tech": {"present": False, "data_class": "", "prose": "", "fits_schema": False, "reason": ""},
           "self": {"present": False, "reason": ""}}
SAVE_TECH = {**NO_SAVE, "tech": {"present": True, "data_class": "current-state",
                                 "prose": "the hive runs on one host", "fits_schema": False, "reason": ""}}


class _Server:
    """Routes answer ``(status, body)``; every path asked is recorded."""

    def __init__(self, routes):
        self.routes, self.seen, self.bodies, self.auths = routes, [], {}, {}
        outer = self

        class H(BaseHTTPRequestHandler):
            def _go(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                path = self.path.split("?")[0]
                outer.seen.append(path)
                outer.bodies.setdefault(path, []).append(raw.decode("utf-8", "replace"))
                outer.auths.setdefault(path, []).append(self.headers.get("Authorization"))
                status, body = outer.routes.get(path, (200, {}))
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            do_GET = do_POST = _go

            def log_message(self, *a):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def __enter__(self):
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *a):
        self.server.shutdown()
        self.server.server_close()


def _verdict_route(verdict):
    return (200, verdict)


def _chat(verdict):
    return (200, {"choices": [{"message": {"content": json.dumps(verdict)}}]})


def _transcript(tmp_path: Path) -> Path:
    path = tmp_path / "t.jsonl"
    path.write_text(
        json.dumps({"type": "user", "message": {"content": "my secret words about gardens"}}) + "\n" +
        json.dumps({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "an answer"}]}}) + "\n")
    return path


def _env(tmp_path, server, **extra):
    env = {k: v for k, v in os.environ.items()
           if k not in ("MIND_KEY", "LUCENT_BEARER_TOKEN", "HIVE_TOOLS_TOKEN", "MIND_ID",
                        "MIND_NAME", "HIVE_SESSION_ID", "ROTATION_SPAWN",
                        "HIVEMIND_SCHEDULED_TASK", "MIND_PROXY_KEY", "DSH_API_KEY",
                        "MIND_KEY_FILE")}
    env.update({"MIND_ID": "m1", "MIND_NAME": "ada", "MIND_ROOT": str(tmp_path / "mind"),
                "HIVE_SESSION_ID": "conv1", "AUTO_REMEMBER_LOG_DIR": str(tmp_path / "log"),
                "LUCENT_URL": server.url, "LUCENT_URL_SELF": server.url,
                "LUCENT_BEARER_TOKEN": KEY, "HIVE_TOOLS_URL": server.url,
                "HIVE_TOOLS_TOKEN": KEY, "SPECS_DIR": str(tmp_path / "specs"),
                "INFERENCE_PROXY_URL": server.url, "MIND_PROXY_KEY": KEY,
                "HIVE_CLASSIFIER_MODEL": "judge"})
    env.update(extra)
    (tmp_path / "mind").mkdir(exist_ok=True)
    (tmp_path / "specs").mkdir(exist_ok=True)
    (tmp_path / "specs" / "feedback.md").write_text("spec")
    return env


def _notes(tmp_path):
    folder = tmp_path / "log" / "save-notes"
    return sorted(p for p in folder.glob("conv1.*.json")) if folder.is_dir() else []


def _run_shell(tmp_path, server, wait_for_note=True, transcript=None, hook_files=(), **extra):
    hooks = tmp_path / "hooks"
    hooks.mkdir(exist_ok=True)
    shutil.copy(SHELL, hooks / "auto_remember.sh")
    shutil.copy(CLAUDE_DIR / "save_notes.py", hooks / "save_notes.py")
    env = _env(tmp_path, server, **extra)
    for name, text in hook_files:
        (hooks / name).write_text(text)
    event = json.dumps({"session_id": "s-1",
                        "transcript_path": str(transcript or _transcript(tmp_path))})
    subprocess.run(["bash", str(hooks / "auto_remember.sh")], input=event, text=True,
                   env=env, timeout=30, capture_output=True)
    end = time.time() + 15
    while time.time() < end:
        if _notes(tmp_path) or not wait_for_note:
            break
        time.sleep(0.1)
    time.sleep(0.5 if not wait_for_note else 0.2)


def _per_message(copy_dir, args, tmp_path, server, event=None, **extra):
    env = _env(tmp_path, server, **extra)
    env["STANDING_STATE_DIR"] = str(tmp_path / "state")
    proc = subprocess.run([sys.executable, str(copy_dir / "contextual_retrieval.py"), *args],
                          input=json.dumps(event or {"prompt": "hello there", "session_id": "s-2"}),
                          capture_output=True, text=True, env=env, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"] if proc.stdout else ""


WORKING = {"/memory/list": (200, {"entries": []}), "/memory/retrieve": (200, {"memories": []}),
           "/graph/query": (200, {"results": [{"entity": "Ada", "found": False, "count": 0,
                                               "matches": []}]}),
           "/graph/schema": (200, {"types": [], "edges": []})}


def _save_note_module():
    spec = importlib.util.spec_from_file_location("_sn", CLAUDE_DIR / "save_notes.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --- the after-turn program: a failed save leaves a note -------------------------

def test_a_refused_memory_save_leaves_a_note_naming_what_and_why_not_the_turns_words(tmp_path):
    routes = {**WORKING, "/ollama/structured": _verdict_route(SAVE_TECH),
              "/memory/store": (403, {"detail": "no"})}
    with _Server(routes) as server:
        _run_shell(tmp_path, server)

    notes = [json.loads(p.read_text()) for p in _notes(tmp_path)]
    assert len(notes) == 1
    assert "about the system" in notes[0]["kind"] and "refused" in notes[0]["reason"]
    assert notes[0]["at"].endswith("Z")
    shown = json.dumps(notes)
    leaked = KEY in shown
    assert "gardens" not in shown and not leaked


def test_a_judging_model_that_errors_is_a_failure_note_never_nothing_worth_saving(tmp_path):
    routes = {**WORKING, "/ollama/structured": (500, {"detail": "boom"})}
    with _Server(routes) as server:
        _run_shell(tmp_path, server)

    notes = [json.loads(p.read_text()) for p in _notes(tmp_path)]
    assert notes and "judges what is worth saving" in notes[0]["reason"]
    runs = (tmp_path / "log" / "runs.jsonl").read_text()
    assert '"status":"fail"' in runs and '"status":"discard"' not in runs


def _long_transcript(tmp_path: Path, words: str) -> Path:
    path = tmp_path / "long.jsonl"
    path.write_text(
        json.dumps({"type": "user", "message": {"content": words}}) + "\n" +
        json.dumps({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "an answer"}]}}) + "\n")
    return path


def test_a_turn_larger_than_one_command_argument_reaches_the_judge_whole_and_is_saved(tmp_path):
    """Linux refuses any single argument over 131,072 bytes. On 2026-12-07 the
    first turn after a rotation carried a handover larger than that, the request
    never left the machine, and the turn's memory was lost."""
    words = "the opening words " + "handover " * (150_000 // 9) + " the closing words"
    assert len(words.encode()) > 131_072
    routes = {**WORKING, "/ollama/structured": _verdict_route(SAVE_TECH),
              "/memory/store": (200, {"id": 7})}
    with _Server(routes) as server:
        _run_shell(tmp_path, server, wait_for_note=False,
                   transcript=_long_transcript(tmp_path, words))
        end = time.time() + 20
        while time.time() < end and "/memory/store" not in server.seen:
            time.sleep(0.1)

    asked = json.loads(server.bodies["/ollama/structured"][0])
    assert words in asked["prompt"]
    stored = json.loads(server.bodies["/memory/store"][0])
    assert stored["content"] == SAVE_TECH["tech"]["prose"]
    assert not _notes(tmp_path)


def test_a_memory_the_model_wrote_longer_than_one_command_argument_is_stored_whole(tmp_path):
    """What the model writes is as long as the model chose to make it, and it
    goes to the store the way the turn goes to the model."""
    prose = "the hive " + "runs on one host and " * (150_000 // 21) + "nothing else"
    assert len(prose.encode()) > 131_072
    verdict = {**NO_SAVE, "tech": {**SAVE_TECH["tech"], "prose": prose}}
    routes = {**WORKING, "/ollama/structured": _verdict_route(verdict),
              "/memory/store": (200, {"id": 7})}
    with _Server(routes) as server:
        _run_shell(tmp_path, server, wait_for_note=False)
        end = time.time() + 20
        while time.time() < end and "/memory/store" not in server.seen:
            time.sleep(0.1)

    assert json.loads(server.bodies["/memory/store"][0])["content"] == prose
    assert not _notes(tmp_path)


# A handover holds earlier turns, and an earlier first message in it has the
# same join the real one has. The last join is where the handover ends.
HANDOVER = ("The conversation so far, carried over from the claude harness.\n\n[summary]\n"
            + "an earlier turn, judged when it happened\n\n---\nnot the join\n\n" * 3000
            + "\n\n---\n\n[Saturday, December 5, 2026 at 10:11 AM CST]\nan earlier first message\n")
FIRST_MESSAGE = (HANDOVER + "\n\n---\n\n[Monday, December 7, 2026 at 10:45 AM CST]\n"
                 "what the person said after the rotation")
SEEDED_FIRST_MESSAGE = (
    HANDOVER + "\n\n---\n\n<context from memory>\n- a recalled thing\n</context from memory>\n\n"
    "[Monday, December 7, 2026 at 10:45 AM CST]\nwhat the person said after the rotation")
NO_HANDOVER = ("<recent-memory>\n- a thing\n</recent-memory>\n\n"
               "[Monday, December 7, 2026 at 10:45 AM CST]\nhello")


@pytest.mark.parametrize("first", [FIRST_MESSAGE, SEEDED_FIRST_MESSAGE],
                         ids=["dated-line-after-the-rule", "recalled-memory-between"])
def test_the_first_turn_after_a_rotation_is_judged_without_the_handover(tmp_path, first):
    """Daniel, 2026-12-07: "Yes, leave the handover out". Every turn in a
    handover was judged when it happened, and the judging model answered
    nothing at all to a turn that carried one."""
    routes = {**WORKING, "/ollama/structured": _verdict_route(SAVE_TECH),
              "/memory/store": (200, {"id": 7})}
    with _Server(routes) as server:
        _run_shell(tmp_path, server, wait_for_note=False,
                   transcript=_long_transcript(tmp_path, first))
        end = time.time() + 20
        while time.time() < end and "/memory/store" not in server.seen:
            time.sleep(0.1)

    prompt = json.loads(server.bodies["/ollama/structured"][0])["prompt"]
    judged = prompt[prompt.rindex("## User\n"):]
    assert judged.startswith(
        "## User\nwhat the person said after the rotation\n\n## Assistant\nan answer")


def test_a_message_with_no_handover_is_judged_whole_dated_line_and_all(tmp_path):
    """Only the join a handover leaves is cut. A message the gateway dated,
    with recalled memory ahead of it, is judged as it always was."""
    words = NO_HANDOVER
    routes = {**WORKING, "/ollama/structured": _verdict_route(NO_SAVE)}
    with _Server(routes) as server:
        _run_shell(tmp_path, server, wait_for_note=False,
                   transcript=_long_transcript(tmp_path, words))
        end = time.time() + 20
        while time.time() < end and "/ollama/structured" not in server.seen:
            time.sleep(0.1)

    prompt = json.loads(server.bodies["/ollama/structured"][0])["prompt"]
    assert "## User\n" + words + "\n\n## Assistant\nan answer" in prompt


@pytest.mark.parametrize("first,said", [
    (FIRST_MESSAGE, "what the person said after the rotation"),
    (SEEDED_FIRST_MESSAGE, "what the person said after the rotation"),
    (NO_HANDOVER, NO_HANDOVER),
], ids=["dated-line-after-the-rule", "recalled-memory-between", "no-handover-is-whole"])
def test_the_dsh_program_leaves_the_handover_out_of_what_the_person_said(first, said):
    spec = importlib.util.spec_from_file_location("_ar_handover", DSH_DIR / "auto_remember.py")
    sys.path.insert(0, str(DSH_DIR))
    try:
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        sys.path.remove(str(DSH_DIR))
    entries = [{"type": "user", "message": {"content": first}},
               {"type": "assistant", "message": {"content": [{"type": "text", "text": "an answer"}]}}]

    assert mod.last_exchange(entries) == (said, "an answer")


def _curl_that_cannot_start_the_judging_call(tmp_path: Path) -> Path:
    """Every other call goes to the real curl. The judging call ends the way a
    program the system refuses to start ends, which is where the process stops
    being ours."""
    folder = tmp_path / "bin"
    folder.mkdir()
    real = shutil.which("curl")
    (folder / "curl").write_text(
        "#!/bin/bash\n"
        'case "$*" in *"/ollama/structured"*) echo "curl: Argument list too long" >&2; exit 126;; esac\n'
        f'exec {real} "$@"\n')
    (folder / "curl").chmod(0o755)
    return folder


def test_a_request_that_never_left_the_machine_says_so_and_does_not_blame_the_model(tmp_path):
    routes = {**WORKING, "/ollama/structured": _verdict_route(SAVE_TECH)}
    path = f"{_curl_that_cannot_start_the_judging_call(tmp_path)}:{os.environ['PATH']}"
    with _Server(routes) as server:
        _run_shell(tmp_path, server, PATH=path)

    notes = [json.loads(p.read_text()) for p in _notes(tmp_path)]
    assert len(notes) == 1
    assert "could not be sent from this machine (Argument list too long)" in notes[0]["reason"]
    assert '"cause":"not-sent"' in (tmp_path / "log" / "runs.jsonl").read_text()


def test_a_judging_service_that_is_not_there_is_named_as_not_reached(tmp_path):
    with _Server(dict(WORKING)) as server:
        _run_shell(tmp_path, server, HIVE_TOOLS_URL="http://127.0.0.1:1")

    notes = [json.loads(p.read_text()) for p in _notes(tmp_path)]
    assert len(notes) == 1
    assert "could not be reached, so the turn was never judged" in notes[0]["reason"]
    assert '"cause":"unreachable"' in (tmp_path / "log" / "runs.jsonl").read_text()


def test_a_judging_service_that_answers_an_error_is_named_with_the_status_it_gave(tmp_path):
    routes = {**WORKING, "/ollama/structured": (502, {"detail": "inference proxy answered 500"})}
    with _Server(routes) as server:
        _run_shell(tmp_path, server)

    notes = [json.loads(p.read_text()) for p in _notes(tmp_path)]
    assert len(notes) == 1
    assert "answered with an error (HTTP 502)" in notes[0]["reason"]
    assert '"cause":"answered-error"' in (tmp_path / "log" / "runs.jsonl").read_text()


def test_a_model_that_was_reached_and_answered_nothing_usable_is_the_one_blamed(tmp_path):
    routes = {**WORKING, "/ollama/structured": (200, {"_raw": "", "_error": "non-json response"})}
    with _Server(routes) as server:
        _run_shell(tmp_path, server)

    notes = [json.loads(p.read_text()) for p in _notes(tmp_path)]
    assert len(notes) == 1
    assert "was reached and gave no usable answer" in notes[0]["reason"]


def test_an_answer_that_is_not_a_verdict_is_a_failure_not_nothing_worth_saving(tmp_path):
    routes = {**WORKING, "/ollama/structured": (200, {"error": "model overloaded"})}
    with _Server(routes) as server:
        _run_shell(tmp_path, server)

    assert _notes(tmp_path)
    assert '"status":"discard"' not in (tmp_path / "log" / "runs.jsonl").read_text()


def test_a_store_that_says_saved_but_names_nothing_is_a_failure(tmp_path):
    routes = {**WORKING, "/ollama/structured": _verdict_route(SAVE_TECH),
              "/memory/store": (200, {})}
    with _Server(routes) as server:
        _run_shell(tmp_path, server)

    notes = [json.loads(p.read_text()) for p in _notes(tmp_path)]
    assert notes and "named nothing" in notes[0]["reason"]


def _run_shell_group_ended(tmp_path, server, transcript=None):
    """Run the hook as the harness of a mind of the dsh kind does: in a process
    group of its own, ended the moment the hook returns."""
    import signal
    hooks = tmp_path / "hooks"
    hooks.mkdir(exist_ok=True)
    shutil.copy(SHELL, hooks / "auto_remember.sh")
    shutil.copy(CLAUDE_DIR / "save_notes.py", hooks / "save_notes.py")
    env = _env(tmp_path, server)
    path = transcript if transcript is not None else _transcript(tmp_path)
    event = json.dumps({"session_id": "s-1", "transcript_path": str(path)})
    proc = subprocess.Popen(["bash", str(hooks / "auto_remember.sh")], stdin=subprocess.PIPE,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env,
                            text=True, start_new_session=True)
    proc.stdin.write(event)
    proc.stdin.close()
    proc.wait(timeout=30)
    try:
        os.killpg(proc.pid, signal.SIGKILL)   # only the group this run made
    except ProcessLookupError:
        pass
    log = tmp_path / "log" / "runs.jsonl"
    end = time.time() + 20
    while time.time() < end and not (log.exists() and log.read_text().strip()):
        time.sleep(0.1)
    time.sleep(0.3)
    return log


def test_a_save_survives_the_harness_ending_the_hooks_process_group_when_the_hook_returns(tmp_path):
    routes = {**WORKING, "/ollama/structured": _verdict_route(SAVE_TECH),
              "/memory/store": (200, {"id": "e1", "stored": True, "entry_id": "e1"})}
    with _Server(routes) as server:
        log = _run_shell_group_ended(tmp_path, server)
        stored = "/memory/store" in server.seen

    lines = [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []
    assert stored and any(x.get("status") == "pass" for x in lines)


def _hook_then_group_ended_at_once(tmp_path, server, hooks_dir):
    """The hook, then the group ended by the very next command in the same shell:
    no pause between the hook returning and the group going."""
    env = _env(tmp_path, server)
    event = json.dumps({"session_id": "s-1", "transcript_path": str(_transcript(tmp_path))})
    proc = subprocess.Popen(["bash", "-c", 'bash "$0"; kill -KILL 0', str(hooks_dir / "auto_remember.sh")],
                            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            env=env, text=True, start_new_session=True)
    proc.stdin.write(event)
    proc.stdin.close()
    proc.wait(timeout=30)


def test_a_save_survives_a_group_ended_the_instant_the_hook_returns_every_time(tmp_path):
    routes = {**WORKING, "/ollama/structured": _verdict_route(SAVE_TECH),
              "/memory/store": (200, {"id": "e1"})}
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    shutil.copy(SHELL, hooks / "auto_remember.sh")
    shutil.copy(CLAUDE_DIR / "save_notes.py", hooks / "save_notes.py")
    passes = 0
    with _Server(routes) as server:
        for _ in range(10):
            log = tmp_path / "log" / "runs.jsonl"
            before = len(log.read_text().splitlines()) if log.exists() else 0
            _hook_then_group_ended_at_once(tmp_path, server, hooks)
            end = time.time() + 6
            while time.time() < end and not (log.exists() and len(log.read_text().splitlines()) > before):
                time.sleep(0.05)
            lines = [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []
            if not (len(lines) > before and lines[-1].get("status") == "pass"):
                break
            passes += 1

    assert passes == 10


@pytest.mark.parametrize("how", ["missing", "unopenable"])
def test_a_turn_log_that_is_missing_or_cannot_be_opened_is_a_logged_failure_and_a_note(tmp_path, how):
    target = tmp_path / "gone.jsonl"
    if how == "unopenable":
        target = tmp_path / "t.jsonl"
        target.write_text("{}\n")
        target.chmod(0)
        if os.access(target, os.R_OK):
            pytest.skip("this account reads files whatever their mode")
    with _Server({**WORKING, "/ollama/structured": _verdict_route(NO_SAVE)}) as server:
        _run_shell_group_ended(tmp_path, server, transcript=target)
        end = time.time() + 10
        while time.time() < end and not _notes(tmp_path):
            time.sleep(0.1)

    lines = [json.loads(x) for x in (tmp_path / "log" / "runs.jsonl").read_text().splitlines()]
    notes = [json.loads(p.read_text()) for p in _notes(tmp_path)]
    assert lines and lines[0]["status"] == "fail" and notes and "could not be opened" in notes[0]["reason"]


def test_a_mind_with_no_identity_leaves_a_note_instead_of_dying_unseen(tmp_path):
    with _Server({**WORKING, "/ollama/structured": _verdict_route(NO_SAVE)}) as server:
        _run_shell(tmp_path, server, MIND_ID="")

    notes = [json.loads(p.read_text()) for p in _notes(tmp_path)]
    assert notes and "no identity" in notes[0]["reason"]


def test_a_failed_save_keeps_its_evidence_and_a_good_one_does_not(tmp_path):
    routes = {**WORKING, "/ollama/structured": _verdict_route(SAVE_TECH),
              "/memory/store": (500, {})}
    with _Server(routes) as server:
        _run_shell(tmp_path, server)
    assert list((tmp_path / "log" / "runs").glob("*"))

    good = tmp_path / "good"
    good.mkdir()
    routes = {**WORKING, "/ollama/structured": _verdict_route(SAVE_TECH),
              "/memory/store": (200, {"id": "e1"})}
    with _Server(routes) as server:
        _run_shell(good, server, wait_for_note=False)
    assert not _notes(good)
    assert not list((good / "log" / "runs").glob("*"))


def test_the_dsh_program_notes_a_judge_error_and_a_failed_write_too(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("_ar", DSH_DIR / "auto_remember.py")
    sys.path.insert(0, str(DSH_DIR))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    routes = {**WORKING, "/v1/chat/completions": (500, {}), "/memory/store": (500, {})}
    with _Server(routes) as server:
        env = _env(tmp_path, server)
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        mod.capture({"session_id": "s-1", "transcript_path": str(_transcript(tmp_path))})
        judge_notes = [json.loads(p.read_text()) for p in _notes(tmp_path)]
        server.routes["/v1/chat/completions"] = _chat(SAVE_TECH)
        mod.capture({"session_id": "s-1", "transcript_path": str(_transcript(tmp_path))})

    notes = [json.loads(p.read_text()) for p in _notes(tmp_path)]
    assert any("judges" in n["reason"] for n in judge_notes)
    assert len(notes) == 2 and "about the system" in notes[1]["kind"]
    assert '"status": "discard"' not in (tmp_path / "log" / "runs.jsonl").read_text()


# --- the per-message programs show the note --------------------------------------

@pytest.mark.parametrize("copy_dir", [CLAUDE_DIR, DSH_DIR], ids=["claude-codex", "dsh"])
def test_a_note_is_in_the_context_of_the_next_message_and_only_the_notes_of_that_conversation(
        tmp_path, copy_dir):
    save_notes = _save_note_module()
    folder = tmp_path / "log" / "save-notes"
    save_notes.write_note(folder, "conv1", "a memory about the system",
                          "the memory store could not be reached")
    save_notes.write_note(folder, "another", "a memory about a person", "OTHER-CONVERSATION")
    with _Server(WORKING) as server:
        context = _per_message(copy_dir, ["--memory"] if copy_dir == CLAUDE_DIR else [],
                               tmp_path, server)

    assert context.startswith("<memory-save-failure>")
    assert "a memory about the system" in context and "could not be reached" in context
    assert "Say so to the user" in context
    assert "OTHER-CONVERSATION" not in context


@pytest.mark.parametrize("copy_dir", [CLAUDE_DIR, DSH_DIR], ids=["claude-codex", "dsh"])
def test_when_saves_work_nothing_is_added_to_the_context(tmp_path, copy_dir):
    with _Server(WORKING) as server:
        context = _per_message(copy_dir, ["--memory"] if copy_dir == CLAUDE_DIR else [],
                               tmp_path, server)

    assert "memory-save-failure" not in context


@pytest.mark.parametrize("flag", ["ROTATION_SPAWN", "HIVEMIND_SCHEDULED_TASK"])
def test_a_run_the_machinery_starts_for_itself_neither_shows_nor_writes_a_note(tmp_path, flag):
    save_notes = _save_note_module()
    folder = tmp_path / "log" / "save-notes"
    save_notes.write_note(folder, "conv1", "a memory about the system", "down")
    with _Server(WORKING) as server:
        context = _per_message(CLAUDE_DIR, ["--memory"], tmp_path, server, **{flag: "1"})
    assert "memory-save-failure" not in context
    assert len(list(folder.glob("conv1.*.json"))) == 1       # not spent

    routes = {**WORKING, "/ollama/structured": (500, {})}
    other = tmp_path / "second"
    other.mkdir()
    with _Server(routes) as server:
        _run_shell(other, server, wait_for_note=False, **{flag: "1"})
    assert not _notes(other)


def test_many_waiting_notes_are_given_as_a_count_with_the_earliest_time_and_latest_reason(tmp_path):
    save_notes = _save_note_module()
    folder = tmp_path / "log" / "save-notes"
    for i in range(8):
        save_notes.write_note(folder, "conv1", "a memory about the system", f"reason number {i}",
                              when=f"2026-11-29T1{i}:00:00Z")
    with _Server(WORKING) as server:
        context = _per_message(CLAUDE_DIR, ["--memory"], tmp_path, server)

    assert "8 memory saves" in context
    assert "the earliest at 10:00 UTC on 2026-11-29" in context
    assert "reason number 7" in context and "reason number 0" not in context


def test_a_note_survives_until_the_turn_that_showed_it_ended_then_goes(tmp_path):
    """Shown in one message; the after-turn program of that same session clears it.
    A rotation gives a new session: the note is shown again, not lost."""
    save_notes = _save_note_module()
    folder = tmp_path / "log" / "save-notes"
    save_notes.write_note(folder, "conv1", "a memory about the system", "down")

    first = save_notes.collect(folder, "conv1", "session-A")
    again = save_notes.collect(folder, "conv1", "session-A")     # turn never ended: still there
    assert first and again

    assert save_notes.clear_shown(folder, "conv1", "session-B") == ""    # another session
    assert save_notes.collect(folder, "conv1", "session-B")              # shown again there

    assert save_notes.clear_shown(folder, "conv1", "session-B") == ""
    assert save_notes.collect(folder, "conv1", "session-B") == ""


def test_a_note_that_cannot_be_read_is_reported_once_and_set_aside(tmp_path):
    save_notes = _save_note_module()
    folder = tmp_path / "log" / "save-notes"
    folder.mkdir(parents=True)
    (folder / "conv1.00000000000000000001.aaaa.json").write_text("{ broken")

    said = save_notes.collect(folder, "conv1", "s")
    after = save_notes.collect(folder, "conv1", "s")

    assert "could not be read and was set aside" in said
    assert after == ""


def test_a_key_in_a_reason_never_reaches_a_note(tmp_path, monkeypatch):
    save_notes = _save_note_module()
    monkeypatch.setenv("MIND_KEY", KEY)
    folder = tmp_path / "log" / "save-notes"

    path = save_notes.write_note(folder, "conv1", "a memory", f"it failed with {KEY} inside")

    leaked = KEY in path.read_text()
    assert not leaked


def test_the_install_command_puts_the_save_program_and_its_notes_beside_the_per_message_one(tmp_path):
    from minds.harness import prompt_hooks

    mind = tmp_path / "bob"
    prompt_hooks.install(mind, "claude")
    folder = mind / ".claude" / "hooks"

    assert {p.name for p in folder.iterdir()} >= {
        "contextual_retrieval.py", "save_notes.py", "auto_remember.sh"}
    (folder / "auto_remember.sh").write_text("# older\n")
    assert prompt_hooks.drifted(tmp_path) == ["bob/claude"]


# --- review fixes ----------------------------------------------------------------

def test_the_dsh_program_treats_a_refused_name_as_a_failure_not_as_no_such_person(
        tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("_ar2", DSH_DIR / "auto_remember.py")
    sys.path.insert(0, str(DSH_DIR))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    person = {**NO_SAVE, "person": {"present": True, "name": "Dana", "prose": "likes tea",
                                    "fits_schema": False, "reason": ""}}
    refused = {"results": [{"entity": "Dana", "count": 0, "matches": [], "error": "refused"}]}
    routes = {**WORKING, "/graph/query": (200, refused), "/v1/chat/completions": _chat(person),
              "/memory/store": (200, {"id": "e1"})}
    with _Server(routes) as server:
        for k, v in _env(tmp_path, server).items():
            monkeypatch.setenv(k, v)
        mod.capture({"session_id": "s-1", "transcript_path": str(_transcript(tmp_path))})

    notes = [json.loads(p.read_text()) for p in _notes(tmp_path)]
    assert any("who the person is" in n["reason"] for n in notes)


def test_the_shell_program_clears_the_notes_the_last_message_showed(tmp_path):
    save_notes = _save_note_module()
    folder = tmp_path / "log" / "save-notes"
    save_notes.write_note(folder, "conv1", "a memory about the system", "down")
    assert save_notes.collect(folder, "conv1", "s-1")        # shown in session s-1
    assert _notes(tmp_path)

    with _Server({**WORKING, "/ollama/structured": _verdict_route(NO_SAVE)}) as server:
        _run_shell(tmp_path, server, wait_for_note=False)    # a normal turn end of s-1

    assert _notes(tmp_path) == []


def test_a_message_with_no_session_id_still_has_its_shown_notes_cleared(tmp_path):
    save_notes = _save_note_module()
    folder = tmp_path / "log" / "save-notes"
    save_notes.write_note(folder, "conv1", "a memory about the system", "down")
    assert save_notes.collect(folder, "conv1", "")
    assert save_notes.clear_shown(folder, "conv1", "") == ""
    assert save_notes.collect(folder, "conv1", "") == ""


def test_a_session_id_that_is_not_plain_letters_digits_hyphen_underscore_cannot_leave_the_notes_folder(
        tmp_path):
    save_notes = _save_note_module()
    forged = "../../escaped"
    assert save_notes.conversation_key({"HIVE_SESSION_ID": forged, "MIND_ID": "m1"}) is None
    assert save_notes.conversation_key({"HIVE_SESSION_ID": "ok-id_1"}) == "ok-id_1"

    env = {**os.environ, "HIVE_SESSION_ID": forged, "MIND_ID": "m1",
           "AUTO_REMEMBER_LOG_DIR": str(tmp_path / "log")}
    for var in ("ROTATION_SPAWN", "HIVEMIND_SCHEDULED_TASK"):
        env.pop(var, None)
    subprocess.run([sys.executable, str(CLAUDE_DIR / "save_notes.py"), "write", "kind", "why"],
                   env=env, check=True, timeout=20)

    assert not (tmp_path / "escaped").exists()
    assert not list(tmp_path.glob("**/escaped*"))
    assert not (tmp_path / "log" / "save-notes").exists()


def test_a_run_started_by_a_rotation_does_not_reach_the_store_at_all(tmp_path):
    with _Server({**WORKING, "/ollama/structured": (500, {})}) as server:
        _run_shell(tmp_path, server, wait_for_note=False, ROTATION_SPAWN="1")
    assert server.seen == []


def test_a_mind_with_no_identity_still_gets_the_no_identity_note_in_its_own_conversation(tmp_path):
    with _Server({**WORKING}) as server:
        _run_shell(tmp_path, server, MIND_ID="")
    notes = [json.loads(p.read_text()) for p in _notes(tmp_path)]
    assert notes and "no identity" in notes[0]["reason"]


def test_a_run_without_the_gateways_conversation_id_neither_writes_nor_clears_notes(tmp_path):
    """A person's own interactive session has no HIVE_SESSION_ID."""
    save_notes = _save_note_module()
    folder = tmp_path / "log" / "save-notes"
    save_notes.write_note(folder, "conv1", "a memory about the system", "down")
    assert save_notes.collect(folder, "conv1", "s-1")        # shown to a mind's message

    routes = {**WORKING, "/ollama/structured": (500, {})}    # a failing save as well
    with _Server(routes) as server:
        _run_shell(tmp_path, server, wait_for_note=False, HIVE_SESSION_ID="")
    assert [p.name.split(".")[0] for p in _notes(tmp_path)] == ["conv1"]    # kept, none added
    assert not list(folder.glob("install.*"))



def test_the_two_notes_modules_here_are_one_and_the_edge_repositorys_copy_is_the_pinned_one():
    """The notes module is kept in three places: here twice, and in the edge
    repository (staged-hooks/shared/save_notes.py). The edge repository's test
    pins the same digest. Changing this module means changing the digest in both
    tests, in both repositories, together."""
    import hashlib
    a = (HARNESS / "prompt_hook_scripts" / "save_notes.py").read_bytes()
    b = (HARNESS / "dsh_hook_scripts" / "save_notes.py").read_bytes()
    assert a == b
    assert hashlib.sha256(a).hexdigest() == "edb577b72e47366f24ba9df9df1d9bcfc8e3c23994040ef5305792a6fb7b8e3d", (
        "the notes module changed: update PINNED in hive-edge-minds "
        "tests/test_staged_rotation_save_failures.py and its staged-hooks/shared copy")


@pytest.mark.parametrize("entry", ["a string", ["a", "list"], {}], ids=["string", "list", "empty-object"])
def test_the_dsh_program_refuses_a_malformed_person_entry_and_says_so(tmp_path, monkeypatch, entry):
    spec = importlib.util.spec_from_file_location("_ar3", DSH_DIR / "auto_remember.py")
    sys.path.insert(0, str(DSH_DIR))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    person = {**NO_SAVE, "person": {"present": True, "name": "Dana", "prose": "likes tea",
                                    "fits_schema": False, "reason": ""}}
    routes = {**WORKING, "/graph/query": (200, {"results": [entry]}),
              "/v1/chat/completions": _chat(person), "/memory/store": (200, {"id": "e1"})}
    with _Server(routes) as server:
        for k, v in _env(tmp_path, server).items():
            monkeypatch.setenv(k, v)
        mod.capture({"session_id": "s-1", "transcript_path": str(_transcript(tmp_path))})
    notes = [json.loads(p.read_text()) for p in _notes(tmp_path)]
    assert any("who the person is" in n["reason"] for n in notes)


# --- a codex turn log, and a log that cannot be made sense of ----------------------

def _codex_log(tmp_path: Path) -> Path:
    """A codex rollout of one turn: what codex injects, then the per-message
    program's soul and memory block ahead of the words, then the answer."""
    def msg(role, kind, text):
        return json.dumps({"type": "response_item", "payload": {
            "type": "message", "role": role, "content": [{"type": kind, "text": text}]}})
    path = tmp_path / "rollout.jsonl"
    path.write_text("\n".join([
        json.dumps({"type": "session_meta", "payload": {"id": "x"}}),
        msg("developer", "input_text", "<skills_instructions>harness only</skills_instructions>"),
        msg("user", "input_text", "<environment_context>\n<cwd>/x</cwd>\n</environment_context>"),
        msg("user", "input_text", "<soul>\nI am a soul line\n</soul>\n\n<recent-memory>\n- an old memory\n"
                                  "</recent-memory>\n\n---\n\n[Saturday, December 5, 2026]\n"
                                  "my codex question about orchids"),
        msg("assistant", "output_text", "my codex answer about orchids"),
    ]) + "\n")
    return path


def test_a_turn_of_a_mind_on_the_codex_harness_is_judged_and_saved_not_skipped_as_empty(tmp_path):
    routes = {**WORKING, "/ollama/structured": _verdict_route(SAVE_TECH),
              "/memory/store": (200, {"id": "42"})}
    with _Server(routes) as server:
        _run_shell(tmp_path, server, wait_for_note=False, transcript=_codex_log(tmp_path))

    runs = (tmp_path / "log" / "runs.jsonl").read_text()
    assert '"status":"pass"' in runs and "no-content" not in runs
    assert "/memory/store" in server.seen


def test_a_turn_log_that_is_in_no_shape_the_saver_knows_is_a_failed_save_told_to_the_mind(tmp_path):
    odd = tmp_path / "odd.jsonl"
    odd.write_text(json.dumps({"event": "something else entirely"}) + "\n")
    with _Server({**WORKING}) as server:
        _run_shell(tmp_path, server, transcript=odd)

    notes = [json.loads(p.read_text()) for p in _notes(tmp_path)]
    assert notes and "could not be read" in notes[0]["reason"]
    runs = (tmp_path / "log" / "runs.jsonl").read_text()
    assert "unreadable-transcript" in runs and "no-content" not in runs


def test_a_named_mind_folder_that_is_missing_is_a_failed_save_told_to_the_mind(tmp_path):
    with _Server({**WORKING}) as server:
        _run_shell(tmp_path, server, MIND_ROOT="",
                   hook_files=[("mind-root", str(tmp_path / "no-such-folder") + "\n")])

    notes = [json.loads(p.read_text()) for p in _notes(tmp_path)]
    assert notes and "mind-root" in notes[0]["reason"]
    assert "mind-root-unusable" in (tmp_path / "log" / "runs.jsonl").read_text()


# --- what the judging model is handed from a codex turn ----------------------------

DATED = "[Saturday, December 5, 2026 at 4:31 PM CST]"
SOUL = "<soul>\nI am a soul line\n</soul>"
MEMORY = "<recent-memory>\n- an old memory about kestrel\n</recent-memory>"
HANDOVER = "the earlier conversation said: handed-on-record-text"


def _codex_log_with_first_message(tmp_path: Path, first: str) -> Path:
    def msg(role, kind, text):
        return json.dumps({"type": "response_item", "payload": {
            "type": "message", "role": role, "content": [{"type": kind, "text": text}]}})
    path = tmp_path / "rollout-case.jsonl"
    path.write_text("\n".join([
        json.dumps({"type": "session_meta", "payload": {"id": "x"}}),
        msg("user", "input_text", "<environment_context>\n<cwd>/x</cwd>\n</environment_context>"),
        msg("user", "input_text", first),
        msg("assistant", "output_text", "my codex answer about orchids"),
    ]) + "\n")
    return path


def _what_the_judge_was_handed(tmp_path: Path, first: str) -> str:
    routes = {**WORKING, "/ollama/structured": _verdict_route(NO_SAVE)}
    with _Server(routes) as server:
        _run_shell(tmp_path, server, wait_for_note=False,
                   transcript=_codex_log_with_first_message(tmp_path, first))
        sent = server.bodies.get("/ollama/structured", [])
    assert sent, "the judging model was never asked"
    return sent[-1]


@pytest.mark.parametrize("first", [
    f"{SOUL}\n\n{MEMORY}\n\n---\n\n{DATED}\nmy codex question about orchids",
    f"{MEMORY}\n\n---\n\n{DATED}\nmy codex question about orchids",
    f"{HANDOVER}\n\n---\n\n{DATED}\nmy codex question about orchids",
    f"{SOUL}\n\n{HANDOVER}\n\n---\n\n{DATED}\nmy codex question about orchids",
    f"<context from memory>\n- seeded kestrel fact\n</context from memory>\n\n{DATED}\nmy codex question about orchids",
], ids=["soul-and-memory", "no-soul-read", "resumed-with-handover", "fresh-with-handover", "seeded-memory"])
def test_the_judging_model_is_handed_only_the_persons_words_and_the_answer_from_a_codex_turn(tmp_path, first):
    handed = _what_the_judge_was_handed(tmp_path, first)

    assert "my codex question about orchids" in handed and "my codex answer about orchids" in handed
    for never in ("soul line", "kestrel", "handed-on-record-text", "recent-memory"):
        assert never not in handed


def _other_mind_folder(tmp_path: Path) -> Path:
    other = tmp_path / "other-mind"
    other.mkdir()
    (other / ".env").write_text("MIND_NAME=bob\nMIND_ID=other-id\n")
    return other


def test_a_named_folder_that_is_another_minds_is_a_failed_save_and_never_saves_as_that_mind(tmp_path):
    other = _other_mind_folder(tmp_path)
    routes = {**WORKING, "/ollama/structured": _verdict_route(SAVE_TECH),
              "/memory/store": (200, {"id": "1", "stored": True, "entry_id": "1"})}
    with _Server(routes) as server:
        _run_shell(tmp_path, server, MIND_ROOT="",
                   hook_files=[("mind-root", f"{other}\n")])
        stored = "/memory/store" in server.seen

    assert not stored
    notes = [json.loads(p.read_text()) for p in _notes(tmp_path)]
    assert notes and "bob" in notes[0]["reason"] and "mind-root" in notes[0]["reason"]
    assert "mind-root-unusable" in (tmp_path / "log" / "runs.jsonl").read_text()


@pytest.mark.parametrize("how", ["relative", "top", "link", "link-to-its-own-folder"])
def test_a_mind_root_that_is_not_a_whole_path_the_top_of_the_machine_or_a_link_is_a_failed_save(tmp_path, how):
    real = _other_mind_folder(tmp_path)
    own = tmp_path / "own-mind"
    own.mkdir()
    (own / ".env").write_text("MIND_NAME=ada\nMIND_ID=m1\n")
    named = {"relative": "some/folder", "top": "/", "link": str(tmp_path / "link-to-mind"),
             "link-to-its-own-folder": str(tmp_path / "link-to-own")}[how]
    if how == "link":
        os.symlink(real, named)
    if how == "link-to-its-own-folder":
        os.symlink(own, named)
    said = {"relative": "not a whole path", "top": "top of the machine", "link": "link",
            "link-to-its-own-folder": "link"}[how]
    routes = {**WORKING, "/ollama/structured": _verdict_route(SAVE_TECH),
              "/memory/store": (200, {"id": "1"})}
    with _Server(routes) as server:
        _run_shell(tmp_path, server, MIND_ROOT="", hook_files=[("mind-root", named + "\n")])
        stored = "/memory/store" in server.seen

    notes = [json.loads(p.read_text()) for p in _notes(tmp_path)]
    assert notes and "mind-root" in notes[0]["reason"] and said in notes[0]["reason"]
    assert "mind-root-unusable" in (tmp_path / "log" / "runs.jsonl").read_text()
    assert not stored


def test_the_install_and_its_check_cover_a_dsh_minds_shell_saver_and_leave_its_other_files_alone(tmp_path):
    from minds.harness import prompt_hooks

    hooks = tmp_path / "bob" / ".dsh" / "hooks"
    hooks.mkdir(parents=True)
    (hooks / "auto_remember.sh").write_text("# the older saver\n")
    (hooks / "contextual_retrieval.py").write_text("# its own per-message program\n")
    (tmp_path / "bob" / ".dsh" / "hooks.json").write_text(json.dumps({"hooks": {"Stop": [{"hooks": [
        {"type": "command", "command": "bash /usr/src/app/minds/bob/.dsh/hooks/auto_remember.sh"}]}]}}))

    assert prompt_hooks.drifted(tmp_path) == [f"bob/saver in {hooks}"]
    assert prompt_hooks.main(["--minds-dir", str(tmp_path), "--install"]) == 0

    assert prompt_hooks.drifted(tmp_path) == []
    assert (hooks / "auto_remember.sh").read_text() == SHELL.read_text()
    assert (hooks / "contextual_retrieval.py").read_text() == "# its own per-message program\n"


def _mind_folder_with_unreachable_addresses(tmp_path: Path) -> Path:
    mind = tmp_path / "mind-with-file"
    mind.mkdir()
    (mind / ".env").write_text("MIND_NAME=ada\nMIND_ID=m1\nMIND_KEY=file-key-never-handed\n"
                               "LUCENT_URL_SELF=http://127.0.0.1:9\nHIVE_TOOLS_URL=http://127.0.0.1:9\n")
    return mind


def test_addresses_the_service_handed_are_never_replaced_by_the_minds_settings_file(tmp_path):
    mind = _mind_folder_with_unreachable_addresses(tmp_path)
    routes = {**WORKING, "/ollama/structured": _verdict_route(SAVE_TECH),
              "/memory/store": (200, {"id": "e1"})}
    with _Server(routes) as server:
        _run_shell(tmp_path, server, wait_for_note=False, MIND_ROOT="",
                   hook_files=[("mind-root", f"{mind}\n")],
                   LUCENT_URL="", LUCENT_URL_SELF=server.url, HIVE_TOOLS_URL=server.url)
        stored = "/memory/store" in server.seen

    runs = (tmp_path / "log" / "runs.jsonl").read_text()
    assert stored and '"status":"pass"' in runs
    assert not _notes(tmp_path)


def test_a_session_started_by_hand_with_nothing_handed_takes_its_addresses_from_the_settings_file(tmp_path):
    routes = {**WORKING, "/ollama/structured": _verdict_route(SAVE_TECH),
              "/memory/store": (200, {"id": "e1"})}
    with _Server(routes) as server:
        mind = tmp_path / "mind-with-file"
        mind.mkdir()
        (mind / ".env").write_text(f"MIND_NAME=ada\nMIND_ID=m1\nMIND_KEY=file-key-1234\n"
                                   f"LUCENT_URL_SELF={server.url}\nHIVE_TOOLS_URL={server.url}\n")
        env_gone = dict.fromkeys(["MIND_NAME", "MIND_ID", "MIND_KEY", "LUCENT_BEARER_TOKEN",
                                  "HIVE_TOOLS_TOKEN", "LUCENT_URL", "LUCENT_URL_SELF", "HIVE_TOOLS_URL"], "")
        _run_shell(tmp_path, server, wait_for_note=False, MIND_ROOT="",
                   hook_files=[("mind-root", f"{mind}\n")], **env_gone)
        stored = "/memory/store" in server.seen

    assert stored and '"status":"pass"' in (tmp_path / "log" / "runs.jsonl").read_text()


# --- a save that may be lost is told to the mind, whatever the fallback ----------

def _bin_without(tmp_path: Path, name: str) -> Path:
    """A folder of links to every program on this machine except `name`."""
    folder = tmp_path / "bin"
    folder.mkdir(exist_ok=True)
    for source in Path("/usr/bin").iterdir():
        if source.name != name:
            (folder / source.name).symlink_to(source)
    return folder


def _fake_setsid(tmp_path: Path, body: str) -> Path:
    folder = tmp_path / "fake-bin"
    folder.mkdir(exist_ok=True)
    (folder / "setsid").write_text("#!/bin/bash\n" + body + "\n")
    (folder / "setsid").chmod(0o755)
    return folder


def _run_with_group_ended_at_once(tmp_path, server, path_dir: Path, wait: float):
    hooks = tmp_path / "hooks"
    hooks.mkdir(exist_ok=True)
    shutil.copy(SHELL, hooks / "auto_remember.sh")
    shutil.copy(CLAUDE_DIR / "save_notes.py", hooks / "save_notes.py")
    env = _env(tmp_path, server)
    env["PATH"] = f"{path_dir}:{env['PATH']}" if path_dir.name == "fake-bin" else str(path_dir)
    event = json.dumps({"session_id": "s-1", "transcript_path": str(_transcript(tmp_path))})
    proc = subprocess.Popen(["bash", "-c", 'bash "$0"; kill -KILL 0', str(hooks / "auto_remember.sh")],
                            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            env=env, text=True, start_new_session=True)
    proc.stdin.write(event)
    proc.stdin.close()
    proc.wait(timeout=30)
    time.sleep(wait)


@pytest.mark.parametrize("how", ["setsid-exits-1", "no-setsid"])
def test_a_save_that_could_only_run_in_the_hooks_own_group_leaves_a_note_before_the_group_ends(tmp_path, how):
    routes = {**WORKING, "/ollama/structured": _verdict_route(SAVE_TECH),
              "/memory/store": (200, {"id": "e1"})}
    path_dir = (_fake_setsid(tmp_path, "exit 1") if how == "setsid-exits-1"
                else _bin_without(tmp_path, "setsid"))
    with _Server(routes) as server:
        _run_with_group_ended_at_once(tmp_path, server, path_dir, wait=1.0)

    notes = [json.loads(p.read_text()) for p in _notes(tmp_path)]
    assert notes and "may not have been saved" in notes[0]["reason"]
    assert "gardens" not in json.dumps(notes)


def test_a_save_whose_launcher_is_too_slow_to_confirm_leaves_a_note_the_mind_will_see(tmp_path):
    real = shutil.which("setsid")
    routes = {**WORKING, "/ollama/structured": _verdict_route(SAVE_TECH),
              "/memory/store": (200, {"id": "e1"})}
    path_dir = _fake_setsid(tmp_path, f'sleep 7\nexec {real} "$@"')
    with _Server(routes) as server:
        _run_with_group_ended_at_once(tmp_path, server, path_dir, wait=0.5)

    notes = [json.loads(p.read_text()) for p in _notes(tmp_path)]
    assert notes and "may not have been saved" in notes[0]["reason"]


# --- the three groups of settings, each held whole -------------------------------

def test_a_key_the_service_handed_is_never_replaced_by_the_key_in_the_minds_settings_file(tmp_path):
    mind = _mind_folder_with_unreachable_addresses(tmp_path)
    routes = {**WORKING, "/ollama/structured": _verdict_route(SAVE_TECH),
              "/memory/store": (200, {"id": "e1"})}
    with _Server(routes) as server:
        _run_shell(tmp_path, server, wait_for_note=False, MIND_ROOT="",
                   hook_files=[("mind-root", f"{mind}\n")])
        sent = server.auths.get("/memory/store", [])

    handed_key_was_used = sent == [f"Bearer {KEY}"]
    assert handed_key_was_used


def test_the_settings_file_gives_none_of_the_addresses_when_the_service_handed_any_of_them(tmp_path):
    mind = tmp_path / "mind-with-file"
    mind.mkdir()
    routes = {**WORKING, "/ollama/structured": _verdict_route(SAVE_TECH),
              "/memory/store": (200, {"id": "e1"})}
    with _Server(routes) as handed, _Server({}) as filed:
        (mind / ".env").write_text(f"MIND_NAME=ada\nMIND_ID=m1\nLUCENT_URL={filed.url}\n")
        _run_shell(tmp_path, handed, wait_for_note=False, MIND_ROOT="",
                   hook_files=[("mind-root", f"{mind}\n")], LUCENT_URL="")
        stored_where_handed = "/memory/store" in handed.seen
        stored_where_filed = "/memory/store" in filed.seen

    assert stored_where_handed and not stored_where_filed


def test_a_save_handed_a_key_and_addresses_but_no_name_is_not_made_as_the_mind_a_folder_names(tmp_path):
    other = _other_mind_folder(tmp_path)
    routes = {**WORKING, "/ollama/structured": _verdict_route(SAVE_TECH),
              "/memory/store": (200, {"id": "1"})}
    with _Server(routes) as server:
        _run_shell(tmp_path, server, MIND_ROOT="", MIND_NAME="", MIND_ID="",
                   hook_files=[("mind-root", f"{other}\n")])
        stored = "/memory/store" in server.seen

    assert not stored
    assert "mind-root-unusable" in (tmp_path / "log" / "runs.jsonl").read_text()
    assert _notes(tmp_path)
