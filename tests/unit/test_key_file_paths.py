"""A mind that reads its key from a file (story 954): the rules, the saves and the
reports still work, and a key file that cannot be used is told to the mind.

The programs under test are the real tracked files, run as processes. The only
stand-in is a local HTTP server for the memory store and the judging model, the
one place the process stops being ours; it answers 403 to any key but the one the
test put in the file, so a program that ignored the file would fail visibly.
Every test clears the key variables first and none prints one.
"""
from __future__ import annotations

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
PER_MESSAGE = HARNESS / "prompt_hook_scripts" / "contextual_retrieval.py"
SAVE_NOTES = HARNESS / "prompt_hook_scripts" / "save_notes.py"
SHELL = HARNESS / "stop_hook_scripts" / "auto_remember.sh"
FILE_KEY = "key-held-in-the-file-1234"
ENV_KEY = "key-held-in-the-environment-5678"
KEY_VARIABLES = ("MIND_KEY", "MIND_KEY_FILE", "LUCENT_BEARER_TOKEN", "COMMS_BEARER_TOKEN",
                 "HIVE_TOOLS_TOKEN", "MIND_PROXY_KEY", "DSH_API_KEY")

NO_SAVE = {"feedback": {"present": False, "content": "", "reason": "routine"},
           "person": {"present": False, "name": "", "prose": "", "fits_schema": False, "reason": ""},
           "tech": {"present": False, "data_class": "", "prose": "", "fits_schema": False, "reason": ""},
           "self": {"present": False, "reason": ""}}
SAVE_TECH = {**NO_SAVE, "tech": {"present": True, "data_class": "current-state",
                                 "prose": "the hive runs on one host", "fits_schema": False,
                                 "reason": ""}}
WORKING = {
    "/memory/list": (200, {"entries": [{"content": "Never guess.", "mind_id": "m1"}]}),
    "/memory/retrieve": (200, {"memories": []}),
    "/graph/query": (200, {"results": [{"entity": "Ada", "found": False, "count": 0, "matches": []}]}),
    "/graph/schema": (200, {"types": [], "edges": []}),
}


class _Store:
    """Answers each route, but only to the one key it was started with."""

    def __init__(self, routes, accepts=FILE_KEY):
        self.routes, self.accepts, self.seen = routes, accepts, []
        outer = self

        class H(BaseHTTPRequestHandler):
            def _go(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                path = self.path.split("?")[0]
                if self.headers.get("Authorization") != f"Bearer {outer.accepts}":
                    status, body = 403, {"detail": "Invalid token"}
                else:
                    outer.seen.append(path)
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


def _clean_env(tmp_path, store):
    env = {k: v for k, v in os.environ.items()
           if k not in KEY_VARIABLES + ("MIND_ID", "MIND_NAME", "ROTATION_SPAWN",
                                        "HIVEMIND_SCHEDULED_TASK", "HIVEMIND_GROUP_SESSION",
                                        "HIVE_SESSION_ID", "SESSION")}
    env.update({"MIND_ID": "m1", "MIND_NAME": "ada", "MIND_ROOT": str(tmp_path / "mind"),
                "LUCENT_URL": store.url, "LUCENT_URL_SELF": store.url,
                "HIVE_TOOLS_URL": store.url, "STANDING_STATE_DIR": str(tmp_path / "state"),
                "AUTO_REMEMBER_LOG_DIR": str(tmp_path / "log"), "HIVE_SESSION_ID": "conv1",
                "SPECS_DIR": str(tmp_path / "specs"), "HIVE_CLASSIFIER_MODEL": "judge"})
    (tmp_path / "mind").mkdir(exist_ok=True)
    (tmp_path / "specs").mkdir(exist_ok=True)
    (tmp_path / "specs" / "feedback.md").write_text("spec")
    return env


def _key_file(tmp_path, content):
    path = tmp_path / "mind.key"
    path.write_text(content)
    return str(path)


def _message(tmp_path, store, **env_extra):
    env = _clean_env(tmp_path, store)
    env.update(env_extra)
    done = subprocess.run([sys.executable, str(PER_MESSAGE)],
                          input=json.dumps({"prompt": "what is Maurice doing?",
                                            "session_id": "s-2"}),
                          capture_output=True, text=True, env=env, timeout=30)
    assert done.returncode == 0
    if not done.stdout:
        return ""
    return json.loads(done.stdout)["hookSpecificOutput"]["additionalContext"]


def _save(tmp_path, store, log_reader=False, log_bytes=None, log_name="t.jsonl.zstd", **env_extra):
    hooks = tmp_path / "hooks"
    hooks.mkdir(exist_ok=True)
    shutil.copy(SHELL, hooks / "auto_remember.sh")
    shutil.copy(SAVE_NOTES, hooks / "save_notes.py")
    if log_reader:
        shutil.copy(HARNESS / "dsh_hook_scripts" / "dsh_transcript.py", hooks / "dsh_transcript.py")
    transcript = tmp_path / (log_name if log_bytes is not None else "t.jsonl")
    if log_bytes is not None:
        transcript.write_bytes(log_bytes)
    else:
        transcript.write_text(
            json.dumps({"type": "user", "message": {"content": "my words about gardens"}}) + "\n" +
            json.dumps({"type": "assistant", "message": {"content": [
                {"type": "text", "text": "an answer"}]}}) + "\n")
    env = _clean_env(tmp_path, store)
    env.update(env_extra)
    subprocess.run(["bash", str(hooks / "auto_remember.sh")],
                   input=json.dumps({"session_id": "s-1", "transcript_path": str(transcript)}),
                   text=True, env=env, timeout=30, capture_output=True)
    end = time.time() + 10
    while time.time() < end and "/memory/store" not in store.seen and not _notes(tmp_path):
        time.sleep(0.1)
    time.sleep(0.5)


def _notes(tmp_path):
    folder = tmp_path / "log" / "save-notes"
    return [json.loads(p.read_text()) for p in sorted(folder.glob("conv1.*.json"))] \
        if folder.is_dir() else []


# Behaviour 2: fetches that work add no error text, with the key from a file.
def test_a_mind_whose_key_is_in_a_file_gets_its_rules_and_no_error_text(tmp_path):
    with _Store(WORKING) as store:
        context = _message(tmp_path, store, MIND_KEY_FILE=_key_file(tmp_path, FILE_KEY + "\n"),
                           MIND_KEY=ENV_KEY)

    assert "Never guess." in context
    assert "memory-read-failure" not in context
    leaked = FILE_KEY in context or ENV_KEY in context
    assert not leaked


# Behaviour 2: an honest empty store is not a failure, with the key from a file.
def test_a_store_that_honestly_has_nothing_is_not_a_failure_for_a_key_file_mind(tmp_path):
    empty = {"/memory/list": (200, {"entries": []}), "/memory/retrieve": (200, {"memories": []}),
             "/graph/query": (200, {"results": []})}
    with _Store(empty) as store:
        context = _message(tmp_path, store, MIND_KEY_FILE=_key_file(tmp_path, FILE_KEY))

    assert context == ""


# Behaviour 1: a rules fetch the store refuses is named, and a key replaced in the file
# is the key at the next message with no restart.
def test_a_key_replaced_in_the_file_is_used_at_the_next_message_and_a_refused_one_is_named(tmp_path):
    with _Store(WORKING) as store:
        path = _key_file(tmp_path, "an-old-key-that-the-store-refuses")
        refused = _message(tmp_path, store, MIND_KEY_FILE=path)
        Path(path).write_text(FILE_KEY)
        accepted = _message(tmp_path, store, MIND_KEY_FILE=path)

    assert "your behaviour rules" in refused and "refused this mind's key" in refused
    assert "an-old-key-that-the-store-refuses" not in refused
    assert "memory-read-failure" not in accepted and "Never guess." in accepted


# Behaviour 1: a key file named and unreadable is told to the mind in that message,
# whether or not another key lets the message through.
@pytest.mark.parametrize("env_key", [FILE_KEY, ""], ids=["another key works", "no other key"])
def test_a_key_file_that_cannot_be_read_is_named_in_that_messages_context(tmp_path, env_key):
    extra = {"MIND_KEY": env_key} if env_key else {}
    with _Store(WORKING) as store:
        context = _message(tmp_path, store, MIND_KEY_FILE=str(tmp_path / "no-such.key"), **extra)

    assert "the file that holds this mind's key" in context
    assert "could not be read" in context and "Say so to the user" in context
    assert ("Never guess." in context) == bool(env_key)
    assert "Error" not in context            # no name of an error class
    # what the notice says is true whether or not another key worked
    assert ("environment was used instead" in context) == bool(env_key)
    if env_key:
        assert "Nothing is added" not in context


# Behaviour 1: a key file that holds no key is told to the mind in that message.
def test_a_key_file_that_holds_no_key_is_named_in_that_messages_context(tmp_path):
    with _Store(WORKING) as store:
        context = _message(tmp_path, store, MIND_KEY=FILE_KEY,
                           MIND_KEY_FILE=_key_file(tmp_path, "this is not a key, it has spaces\n"))

    assert "the file that holds this mind's key" in context and "does not hold a key" in context
    assert "this is not a key" not in context


# Behaviour 3: a save made with a key from a file reaches the store and leaves no note.
def test_a_save_made_with_a_key_from_a_file_reaches_the_store_and_leaves_no_note(tmp_path):
    routes = {**WORKING, "/ollama/structured": (200, SAVE_TECH),
              "/memory/store": (200, {"id": "e1"})}
    with _Store(routes) as store:
        _save(tmp_path, store, MIND_KEY_FILE=_key_file(tmp_path, FILE_KEY), MIND_KEY=ENV_KEY)

    assert "/memory/store" in store.seen
    assert _notes(tmp_path) == []


# Behaviour 3: a save the store refuses is a failure note, not nothing worth saving.
def test_a_save_the_store_refuses_to_a_key_file_mind_is_a_note_not_nothing_worth_saving(tmp_path):
    routes = {**WORKING, "/ollama/structured": (200, SAVE_TECH),
              "/memory/store": (403, {"detail": "no"})}
    with _Store(routes) as store:
        _save(tmp_path, store, MIND_KEY_FILE=_key_file(tmp_path, FILE_KEY))

    assert any("refused" in n["reason"] for n in _notes(tmp_path))
    assert '"status":"discard"' not in (tmp_path / "log" / "runs.jsonl").read_text()


# Behaviour 3: a key file that cannot be used is a note on the mind's next message.
@pytest.mark.parametrize("env_key", [FILE_KEY, ""], ids=["another key works", "no other key"])
def test_a_key_file_the_save_cannot_use_is_told_to_the_mind_on_its_next_message(tmp_path, env_key):
    routes = {**WORKING, "/ollama/structured": (200, NO_SAVE)}
    extra = {"MIND_KEY": env_key} if env_key else {}
    with _Store(routes) as store:
        _save(tmp_path, store, MIND_KEY_FILE=str(tmp_path / "no-such.key"), **extra)

    notes = _notes(tmp_path)
    assert any("holds this mind's key" in n["kind"] for n in notes)
    leaked = FILE_KEY in json.dumps(notes)
    assert not leaked


# Behaviour 5: a soul that could not be read is never written over, for a key file mind.
def test_a_soul_that_could_not_be_read_is_not_written_over_for_a_key_file_mind(tmp_path):
    soul = {**NO_SAVE, "self": {"present": True, "reason": "x"}}
    routes = {**WORKING, "/graph/query": (500, {"detail": "down"}),
              "/ollama/structured": (200, {**soul, "update": True, "reason": "x",
                                           "additions": ["I am new"]}),
              "/graph/properties/merge": (200, {"ok": True})}
    with _Store(routes) as store:
        _save(tmp_path, store, MIND_KEY_FILE=_key_file(tmp_path, FILE_KEY))
        time.sleep(1.0)

    assert "/graph/properties/merge" not in store.seen
    assert any("soul" in n["kind"] and "could not be read" in n["reason"] for n in _notes(tmp_path))


# Behaviour 3: a turn log the saver cannot read is a failed save told to the mind, not
# "no content" and not nothing worth saving.
def test_a_turn_log_the_saver_cannot_read_is_a_note_and_not_no_content(tmp_path):
    with _Store({**WORKING, "/ollama/structured": (200, NO_SAVE)}) as store:
        _save(tmp_path, store, log_reader=True, log_bytes=b"\x28\xb5\x2f\xfd not a readable log",
              MIND_KEY=FILE_KEY)

    assert any(n["kind"] == "the memory of the last turn" and "could not be read" in n["reason"]
               for n in _notes(tmp_path))
    runs = (tmp_path / "log" / "runs.jsonl").read_text()
    assert "unreadable-transcript" in runs and "no-content" not in runs and "discard" not in runs


# Behaviour 3: a log of bytes that hold no entry at all is unreadable even for a mind
# with no log reader; a log that really holds nothing worth saving is not a failure.
def test_a_log_of_bytes_that_hold_no_entry_is_a_note_for_a_mind_with_no_log_reader(tmp_path):
    with _Store({**WORKING, "/ollama/structured": (200, NO_SAVE)}) as store:
        _save(tmp_path, store, log_bytes=b"\x28\xb5\x2f\xfd binary, not json lines", MIND_KEY=FILE_KEY)

    assert any("could not be read" in n["reason"] for n in _notes(tmp_path))


def _dsh_log(delegate):
    header = {"type": "session", "id": "s", "time": 1}
    if delegate:
        header.update(origin="subagent", parentSession="p")
    events = [header,
              {"type": "user/message", "time": 2, "data": {"content": [{"type": "text", "text": "my words about gardens"}]}},
              {"type": "assistant/message", "time": 3, "data": {"message": {"content": [{"type": "text", "text": "an answer"}]}}}]
    text = "\n".join(json.dumps(e) for e in events) + "\n"
    done = subprocess.run(
        ["node", "-e", "process.stdout.write(require('zlib').zstdCompressSync(require('fs').readFileSync(0)))"],
        input=text.encode(), capture_output=True, timeout=30)
    assert done.returncode == 0, "node cannot make a compressed log here"
    return done.stdout


# Behaviour 3: the turn log of a dsh mind is read by the log reader and saved, and a
# delegate's turn is left alone (neither saved nor reported as a failure).
@pytest.mark.parametrize("delegate", [False, True], ids=["the mind's own turn", "a delegate's turn"])
@pytest.mark.skipif(shutil.which("node") is None or not Path(
    "/opt/dsh/packages/session/session-persistence-jsonl/lib/read-log-cli.js").is_file(),
    reason="the harness's own log reader is not on this machine")
def test_a_dsh_mind_turn_is_saved_and_a_delegate_turn_is_left_alone(tmp_path, delegate):
    routes = {**WORKING, "/ollama/structured": (200, SAVE_TECH), "/memory/store": (200, {"id": "e1"})}
    with _Store(routes) as store:
        _save(tmp_path, store, log_reader=True, log_bytes=_dsh_log(delegate),
              MIND_KEY=FILE_KEY)

    assert ("/memory/store" in store.seen) == (not delegate)
    assert _notes(tmp_path) == []
