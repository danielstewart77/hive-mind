"""A dsh mind's generated hooks: the file the mind server checks, and the
scripts it names, run from where the generator put them."""

from __future__ import annotations

import importlib
import json
import os
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from minds import failed_turn
from minds.harness import dsh_hooks

_SCRIPT_MODULES = ("hive_mind_env", "dsh_transcript", "auto_remember", "rotation_check",
                   "rotation_fire", "contextual_retrieval")


@pytest.fixture
def mind(tmp_path, monkeypatch):
    """A generated mind folder, its hook scripts importable as the copies they are."""
    report = dsh_hooks.write_hooks(
        "probe", tmp_path / "minds", container_minds_dir=str(tmp_path / "minds"),
        python=sys.executable,
    )
    hooks_dir = report["hooks_dir"]
    for name in _SCRIPT_MODULES:
        sys.modules.pop(name, None)
    monkeypatch.syspath_prepend(hooks_dir)
    for name in ("AUTO_REMEMBER_LOG_DIR", "HIVE_GOAL_RUN", "SPECS_DIR"):
        monkeypatch.delenv(name, raising=False)
    yield Path(hooks_dir).parent  # the mind's dsh home, minds/probe/.dsh
    for name in _SCRIPT_MODULES:
        sys.modules.pop(name, None)


@pytest.fixture
def service(monkeypatch):
    """One HTTP server standing in for every hive service; records each request."""
    seen: list[dict] = []
    replies: dict[str, dict] = {}

    class Handler(BaseHTTPRequestHandler):
        def _answer(self):
            length = int(self.headers.get("content-length") or 0)
            seen.append({"method": self.command, "path": self.path.split("?")[0],
                         "auth": self.headers.get("authorization"),
                         "body": json.loads(self.rfile.read(length)) if length else None})
            out = json.dumps(replies.get(self.path.split("?")[0], {})).encode()
            self.send_response(200)
            self.send_header("content-length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        do_GET = do_POST = _answer

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    for name, value in (("COMMS_URL", url), ("COMMS_BEARER_TOKEN", "comms-key"),
                        ("LUCENT_URL_SELF", url), ("LUCENT_BEARER_TOKEN", "lucent-key"),
                        ("INFERENCE_PROXY_URL", url), ("MIND_PROXY_KEY", "proxy-key"),
                        ("HIVE_CLASSIFIER_MODEL", "classifier-of-record"),
                        ("MIND_ID", "mind-uuid"), ("SURFACE", "telegram"),
                        ("CLIENT_REF", "chat-1")):
        monkeypatch.setenv(name, value)
    # A hive without the tools service: the capture must not need it.
    for name in ("HIVE_TOOLS_URL", "HIVE_TOOLS_TOKEN", "DSH_PROXY_BASE_URL", "DSH_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    yield seen, replies
    server.shutdown()


def _transcript(path: Path, entries: list[dict]) -> Path:
    path.write_text("".join(json.dumps(e) + "\n" for e in entries))
    return path


def _save_rotation_policy(mind: Path, percentage: int) -> Path:
    runtime_path = mind.parent / "runtime.yaml"
    runtime_path.write_text(
        f"name: probe\nrotation_threshold_percent: {percentage}\n"
    )
    return runtime_path


# --- the generator ---------------------------------------------------------


def test_generated_hook_file_passes_the_mind_servers_hook_check(mind, monkeypatch):
    from minds import mind_server

    monkeypatch.setattr(mind_server.ADAPTERS["dsh"], "hooks_config",
                        lambda: str(mind / "hooks.json"))

    assert mind_server._hooks_check("dsh") is None


def test_failed_turn_path_finds_the_generated_rotation_check_in_the_container():
    config = dsh_hooks.hooks_config("/usr/src/app/minds/probe/.dsh/hooks")

    assert failed_turn.rotation_check_command(
        config["hooks"]["Stop"],
        copied_scripts=("/usr/src/app/minds/probe/.dsh/hooks/rotation_check.py",),
    ) == [
        "/opt/venv/bin/python", "/usr/src/app/minds/probe/.dsh/hooks/rotation_check.py",
    ]


def test_second_run_rewrites_scripts_and_merges_only_managed_rotation_hooks(tmp_path):
    dsh_hooks.write_hooks("probe", tmp_path)
    home = tmp_path / "probe/.dsh"
    custom = {"custom": {"keep": True}, "hooks": {
        "Stop": [{"hooks": [{"type": "command", "command": "custom-stop"}]}],
        "UserPromptSubmit": [{"hooks": [{"type": "command", "command":
            "python3 /usr/src/app/minds/probe/.dsh/hooks/contextual_retrieval.py"}]}],
    }}
    (home / "hooks.json").write_text(json.dumps(custom) + "\n")
    (home / "hooks/rotation_check.py").write_text("stale\n")

    report = dsh_hooks.write_hooks("probe", tmp_path)

    installed = json.loads((home / "hooks.json").read_text())
    assert installed["custom"] == {"keep": True}
    stop_commands = [hook["command"] for group in installed["hooks"]["Stop"]
                     for hook in group.get("hooks", [])]
    assert "custom-stop" in stop_commands
    assert sum("rotation_check.py" in command for command in stop_commands) == 1
    assert (home / "hooks/rotation_check.py").read_text() == (
        dsh_hooks.SCRIPTS_DIR / "rotation_check.py").read_text()
    assert report["hooks_config_written"] is True


# --- rotation_check --------------------------------------------------------


def test_a_turn_over_the_threshold_is_reported_and_armed(mind, service, monkeypatch):
    seen, replies = service
    replies["/sessions/arm-rotation"] = {"ok": True, "session_id": "row-1"}
    monkeypatch.setenv("HIVE_ROTATION_THRESHOLD_TOKENS", "100")
    _save_rotation_policy(mind, 10)
    rotation_check = importlib.import_module("rotation_check")
    event = {"session_id": "conv-1",
             "context": {"tokens": 150, "kind": "usage", "model": "m", "window": 1000}}

    assessed = rotation_check.assess(event)
    rotation_check.arm(assessed)

    report, arm = seen
    assert (report["path"], report["auth"]) == ("/sessions/context", "Bearer comms-key")
    assert report["body"]["tokens"] == 150 and report["body"]["threshold"] == 100
    assert arm["path"] == "/sessions/arm-rotation"
    assert arm["body"]["conversation_id"] == "conv-1"
    assert arm["body"]["client_ref"] == "chat-1"


def test_generated_dsh_goal_check_uses_the_latest_saved_percentage(
    mind, service, monkeypatch, tmp_path,
):
    """A long-lived harness env cannot pin the percentage saved at spawn."""
    from minds import failed_turn

    runtime_path = _save_rotation_policy(mind, 40)
    monkeypatch.setenv("HIVE_RUNTIME_PATH", str(runtime_path))
    monkeypatch.setenv("HIVE_HARNESS", "dsh")
    monkeypatch.setenv("HIVE_MODEL", "model-a")
    monkeypatch.setenv("HIVE_MODEL_CONTEXT_WINDOW", "100000")
    monkeypatch.setenv("HIVE_ROTATION_THRESHOLD_TOKENS", "75000")
    monkeypatch.setenv("HIVE_GOAL_RUN", "1")
    monkeypatch.setenv(
        "HIVE_MIND_APP_ROOT", str(Path(__file__).resolve().parents[2])
    )
    config = json.loads((mind / "hooks.json").read_text())
    command = failed_turn.rotation_check_command(
        config["hooks"]["Stop"],
        copied_scripts=(mind / "hooks/rotation_check.py",),
    )
    assert command is not None
    command[0] = sys.executable
    result = subprocess.run(
        command,
        input=json.dumps({"session_id": "conv-live", "goal": True,
                          "context": {"tokens": 60_000, "kind": "usage",
                                      "model": "model-a", "window": 100_000}}),
        check=False, text=True, capture_output=True, env=os.environ.copy(), timeout=15,
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"rotate": True}


def test_a_turn_refused_for_size_is_reported_and_never_armed(mind, service, monkeypatch):
    seen, _ = service
    monkeypatch.setenv("HIVE_ROTATION_THRESHOLD_TOKENS", "100")
    _save_rotation_policy(mind, 10)
    rotation_check = importlib.import_module("rotation_check")

    assessed = rotation_check.assess({
        "session_id": "conv-1", "stop_reason": "error",
        "error_code": "CONTEXT_WINDOW_EXCEEDED",
        "context": {"tokens": 900, "kind": "usage", "model": "m"}})

    assert assessed["rotate"] is False
    assert [r["path"] for r in seen if r["path"] == "/sessions/context"] == [
        "/sessions/context"
    ]
    assert not [r for r in seen if r["path"] == "/sessions/arm-rotation"]


def test_a_failed_turn_is_sized_from_the_last_count_plus_what_it_added(mind, tmp_path):
    rotation_check = importlib.import_module("rotation_check")
    added = {"type": "user", "message": {"content": "x" * 400}}
    entries = [{"type": "context", "context": {"tokens": 1000, "kind": "usage"}},
               {"type": "turn_start"}, added]

    measured = rotation_check.measure({"stop_reason": "error"}, entries)

    assert measured["kind"] == "estimated"
    assert measured["tokens"] == 1000 + len(json.dumps(added["message"]["content"])) // 4


def test_a_terminal_arm_is_staged_where_the_gateway_drops_it(mind, service, monkeypatch):
    from minds import rotation_marker_api

    _, replies = service
    replies["/sessions/arm-rotation"] = {"ok": True}
    monkeypatch.setenv("HIVE_ROTATION_THRESHOLD_TOKENS", "100")
    _save_rotation_policy(mind, 10)
    monkeypatch.setenv("HIVE_SURFACE", "terminal")
    rotation_check = importlib.import_module("rotation_check")
    rotation_check.arm(rotation_check.assess(
        {"session_id": "conv-1", "context": {"tokens": 150, "kind": "usage"}}))
    staged = mind.parent / "data/auto-remember/rotation-staged-conv-1.json"
    assert json.loads(staged.read_text())["state"] == "ready"

    rotation_marker_api.drop_markers(mind.parent, "conv-1")

    assert not staged.exists()


def test_a_terminal_turn_that_died_tells_the_gateway_and_an_overflow_does_not(
        mind, service, monkeypatch):
    seen, _ = service
    monkeypatch.setenv("HIVE_SURFACE", "terminal")
    rotation_check = importlib.import_module("rotation_check")

    rotation_check.report_death(
        {"session_id": "conv-9", "stop_reason": "error"}, None)
    rotation_check.report_death(
        {"session_id": "conv-9", "stop_reason": "error",
         "error_code": "CONTEXT_WINDOW_EXCEEDED"}, None)
    rotation_check.report_death({"session_id": "conv-9"}, None)

    posts = [r for r in seen if r["path"] == "/sessions/record-turn"]
    assert len(posts) == 1
    assert posts[0]["body"]["died"] is True
    assert posts[0]["body"]["client_ref"] == "chat-1"
    assert posts[0]["auth"] == "Bearer comms-key"


def test_a_chat_turn_that_failed_is_not_reported_by_the_hook(mind, service, monkeypatch):
    seen, _ = service
    monkeypatch.setenv("HIVE_SURFACE", "telegram")
    rotation_check = importlib.import_module("rotation_check")

    rotation_check.report_death({"session_id": "c", "stop_reason": "error"}, None)

    assert [r for r in seen if r["path"] == "/sessions/record-turn"] == []


# --- rotation_fire ---------------------------------------------------------


def test_a_typed_prompt_fires_the_staged_rotation_with_that_prompt(mind, service):
    seen, replies = service
    replies["/sessions/fire-rotation"] = {"ok": True, "rotated": True}
    env = importlib.import_module("hive_mind_env")
    rotation_fire = importlib.import_module("rotation_fire")
    env.write_marker("conv-1", state="ready", staged_at=__import__("time").time(),
                     client_type="terminal", client_ref="pane-1")

    marker = rotation_fire.claim("conv-1")
    rotation_fire.fire(marker, "conv-1", "carry on")

    assert seen[-1]["path"] == "/sessions/fire-rotation"
    assert seen[-1]["body"] == {"client_type": "terminal", "client_ref": "pane-1",
                                "conversation_id": "conv-1", "prompt": "carry on"}
    assert env.read_marker("conv-1") is None


def test_a_claimed_rotation_cannot_be_claimed_by_a_second_prompt(mind):
    env = importlib.import_module("hive_mind_env")
    rotation_fire = importlib.import_module("rotation_fire")
    env.write_marker("conv-1", state="ready", staged_at=__import__("time").time())

    assert rotation_fire.claim("conv-1") is not None
    assert rotation_fire.claim("conv-1") is None


def test_a_prompt_the_harness_submitted_does_not_fire(mind):
    rotation_fire = importlib.import_module("rotation_fire")

    assert rotation_fire.typed({"prompt": "hi", "prompt_sources": ["user"]}) is True
    assert rotation_fire.typed({"prompt": "hi", "prompt_sources": ["user", "hook"]}) is False


# --- auto_remember ---------------------------------------------------------


def test_a_turn_is_classified_by_the_proxy_with_the_one_key_and_stored_as_this_minds_memory(
        mind, service, tmp_path):
    seen, replies = service
    verdict = {
        "feedback": {"present": True, "content": "Answer tersely.", "reason": ""},
        "person": {"present": False}, "tech": {"present": True, "data_class": "future-state",
                                               "prose": "The hive moves to v2.",
                                               "fits_schema": False},
        "self": {"present": True}}
    replies["/v1/chat/completions"] = {
        "choices": [{"message": {"role": "assistant", "content": json.dumps(verdict)}}]}
    replies["/memory/store"] = {"id": "mem-1"}
    auto_remember = importlib.import_module("auto_remember")
    transcript = _transcript(tmp_path / "t.jsonl", [
        {"type": "user", "message": {"content": [{"type": "text", "text": "be terse"}]}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "ok"}]}}])

    stored = auto_remember.capture({"session_id": "conv-1", "transcript_path": str(transcript)})

    asked = [r for r in seen if r["path"] == "/v1/chat/completions"]
    assert len(asked) == 1
    assert asked[0]["auth"] == "Bearer proxy-key"
    assert asked[0]["body"]["model"] == "classifier-of-record"
    assert asked[0]["body"]["response_format"]["type"] == "json_schema"
    assert not [r for r in seen if r["path"].startswith("/ollama")]
    writes = [r["body"] for r in seen if r["path"] == "/memory/store"]
    assert stored == ["mem-1", "mem-1"]
    assert [(w["data_class"], w["content"]) for w in writes] == [
        ("feedback", "Answer tersely."), ("future-state", "The hive moves to v2.")]
    assert all(w["mind_id"] == "mind-uuid" and w["tier"] == "contextual" for w in writes)


def test_a_person_is_remembered_only_when_the_name_resolves(mind):
    auto_remember = importlib.import_module("auto_remember")
    verdict = {"person": {"present": True, "name": "Gary", "prose": "Gary carves wood.",
                          "fits_schema": False}}

    assert auto_remember.chunks(verdict, lambda name: True) == [
        ("person", "current-state", "[About Gary] Gary carves wood.")]
    assert auto_remember.chunks(verdict, lambda name: False) == []


# --- contextual_retrieval --------------------------------------------------


def test_standing_rules_come_from_the_minds_own_memory_service(mind, service):
    seen, replies = service
    replies["/memory/list"] = {"entries": [{"content": "Never guess.", "mind_id": "mind-uuid"},
                                           {"content": "Not mine.", "mind_id": "other"}]}
    contextual_retrieval = importlib.import_module("contextual_retrieval")

    injection = contextual_retrieval.format_injection("what now?")

    assert "<standing-rules>\n- Never guess.\n</standing-rules>" in injection
    assert "Not mine." not in injection
    assert seen[0]["auth"] == "Bearer lucent-key"


# --- a delegate's turn never rotates the mind ------------------------------


def _log(path: Path, header: dict) -> str:
    """A plain session log: the header the harness writes, then one turn."""
    _transcript(path, [{"type": "session", "id": path.stem, **header},
                       {"type": "turn_start"}])
    return str(path)


_DELEGATE = {"origin": "subagent", "parentSession": "conv-parent", "delegationDepth": 1}
_OVER = {"tokens": 150, "kind": "usage", "model": "m", "window": 1000}


@pytest.mark.parametrize("header", [
    _DELEGATE, {"origin": "subagent"}, {"parentSession": "conv-parent"}],
    ids=["both", "origin-only", "parent-only"])
def test_a_delegates_turn_over_the_threshold_reports_and_arms_nothing(
        mind, service, monkeypatch, tmp_path, header):
    seen, replies = service
    replies["/sessions/arm-rotation"] = {"ok": True}
    monkeypatch.setenv("HIVE_ROTATION_THRESHOLD_TOKENS", "100")
    rotation_check = importlib.import_module("rotation_check")

    assessed = rotation_check.assess({
        "session_id": "child-1", "context": _OVER,
        "transcript_path": _log(tmp_path / "child-1.jsonl", header)})

    assert assessed is None
    assert seen == []


def test_the_minds_own_turn_over_the_threshold_is_still_reported_and_armed(
        mind, service, monkeypatch, tmp_path):
    seen, replies = service
    replies["/sessions/arm-rotation"] = {"ok": True}
    monkeypatch.setenv("HIVE_ROTATION_THRESHOLD_TOKENS", "100")
    rotation_check = importlib.import_module("rotation_check")

    assessed = rotation_check.assess({
        "session_id": "conv-1", "context": _OVER,
        "transcript_path": _log(tmp_path / "conv-1.jsonl", {"delegationDepth": 0})})
    rotation_check.arm(assessed)

    assert [r["path"] for r in seen] == ["/sessions/context", "/sessions/arm-rotation"]


@pytest.mark.parametrize("where", ["gone.jsonl", "", "nul\x00.jsonl"],
                         ids=["missing", "no-path", "unusable-path"])
def test_a_turn_whose_log_cannot_be_read_is_judged_as_the_minds(
        mind, service, monkeypatch, tmp_path, where):
    seen, _ = service
    _save_rotation_policy(mind, 10)
    rotation_check = importlib.import_module("rotation_check")

    assessed = rotation_check.assess({
        "session_id": "conv-1", "context": _OVER,
        "transcript_path": str(tmp_path / where) if where else ""})

    assert assessed["rotate"] is True
    assert [r["path"] for r in seen] == ["/sessions/context"]


@pytest.mark.parametrize("header,answers", [(_DELEGATE, ""), ({}, '{"rotate": true}')])
def test_a_goal_round_rotates_only_for_the_minds_own_turn(
        mind, service, monkeypatch, tmp_path, capsys, header, answers):
    import io
    _save_rotation_policy(mind, 10)
    monkeypatch.setenv("HIVE_GOAL_RUN", "1")
    rotation_check = importlib.import_module("rotation_check")
    event = {"session_id": "s-1", "context": _OVER,
             "transcript_path": _log(tmp_path / "s-1.jsonl", header)}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(event)))

    rotation_check.main()

    assert capsys.readouterr().out.strip() == answers


def test_a_harvester_still_takes_an_unreadable_log_as_not_the_minds(mind, tmp_path):
    dsh_transcript = importlib.import_module("dsh_transcript")

    assert dsh_transcript.is_delegate_log(tmp_path / "gone.jsonl") is True
    assert dsh_transcript.is_delegate_log(
        Path(_log(tmp_path / "own.jsonl", {"delegationDepth": 0}))) is False


# --- a delegate's turn is never harvested as the mind's ---------------------
#
# The installed training_capture and skill_telemetry wrappers hand the
# consumers the log as dsh_transcript translates it. What keeps a delegate's
# turns out of the mind's training data and skill counts is the translation
# marking them sidechain and both consumers skipping sidechain entries.


def _dsh_log(path: Path, header: dict) -> Path:
    """A plain dsh log: the header, then one user turn and one reply."""
    return _transcript(path, [
        {"type": "session", "id": path.stem, **header},
        {"type": "user/message", "time": 1_794_781_568_850,
         "data": {"content": [{"type": "text", "text": "/backlog what is next"}]}},
        {"type": "assistant/message", "time": 1_794_781_570_000,
         "data": {"message": {"content": [{"type": "text", "text": "the board says"}],
                              "source": {"model": "m"}},
                  "usage": {}}},
    ])


@pytest.mark.parametrize("header,harvested", [
    ({"delegationDepth": 0}, True),
    (_DELEGATE, False),
    ({"origin": "subagent"}, False),
    ({"parentSession": "conv-parent"}, False),
], ids=["mind", "delegate", "origin-only", "parent-only"])
def test_only_the_minds_own_turn_becomes_a_training_row_and_a_skill_use(
        mind, tmp_path, monkeypatch, header, harvested):
    from core.skill_telemetry_detect import detect_claude_skills
    from core.training_capture_claude import capture_session
    dsh_transcript = importlib.import_module("dsh_transcript")
    # The wrappers' own path: resolve() on the payload's zstd log. Only the
    # decompression is stood in for, since it needs the harness's node reader.
    log = _dsh_log(tmp_path / "session.jsonl.zstd", header)
    monkeypatch.setattr(dsh_transcript, "read_log_lines",
                        lambda path: Path(path).read_text().splitlines())
    translated = dsh_transcript.resolve({"session_id": "s-1", "transcript_path": str(log)})

    wrote = capture_session(translated, session_id="s-1", mind_id="m-1",
                            db_path=tmp_path / "training.db")

    assert wrote is harvested
    assert detect_claude_skills(translated) == ({"backlog"} if harvested else set())


def _dsh_skill_log(path: Path, arguments: str) -> Path:
    """A dsh log whose one reply calls the skill tool as dsh writes it."""
    return _transcript(path, [
        {"type": "session", "id": path.stem, "delegationDepth": 0},
        {"type": "user/message",
         "data": {"content": [{"type": "text", "text": "what should I pick up"}]}},
        {"type": "assistant/message",
         "data": {"message": {"content": [
             {"type": "tool-call", "id": "call_1", "name": "skill", "arguments": arguments}],
             "source": {"model": "m"}}, "usage": {}}},
    ])


@pytest.mark.parametrize("arguments,counted", [
    ('{"name": "backlog"}', {"backlog"}),
    ('{"name": "hivemind:planka"}', set()),
    ('{"name": "Backlog"}', set()),
    ('{"name": ', set()),
    ('"backlog"', set()),
    ('[' * 100_000, set()),
    ('{"name": 5}', set()),
], ids=["bare", "namespaced-refused", "pattern-refused", "not-json",
        "not-an-object", "nested-too-deep", "name-not-text"])
def test_a_dsh_skill_call_counts_as_a_use_of_that_skill(
        mind, tmp_path, monkeypatch, arguments, counted):
    from core.skill_telemetry_detect import detect_claude_skills
    dsh_transcript = importlib.import_module("dsh_transcript")
    log = _dsh_skill_log(tmp_path / "session.jsonl.zstd", arguments)
    monkeypatch.setattr(dsh_transcript, "read_log_lines",
                        lambda path: Path(path).read_text().splitlines())
    translated = dsh_transcript.resolve({"session_id": "s-1", "transcript_path": str(log)})

    assert detect_claude_skills(translated) == counted


# --- the log reader finds dsh's log program on a mind's own machine --------------

def _dsh_tree(root: Path, marker: str) -> Path:
    """A dsh tree as the harness lays it out, whose log program prints one
    session header naming `marker`. Returns the launcher."""
    reader = root / "packages/session/session-persistence-jsonl/lib/read-log-cli.js"
    reader.parent.mkdir(parents=True)
    reader.write_text(
        'console.log(JSON.stringify({type: "session", id: "%s", delegationDepth: 0}));\n'
        'console.log(JSON.stringify({type: "user/message", data: {content: '
        '[{type: "text", text: "hello"}]}}));\n' % marker)
    launcher = root / "apps/cli/lib/bin.js"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("")
    launcher.chmod(0o755)
    return launcher


def _node_only_dir(directory: Path) -> Path:
    """A folder holding nothing but a link to the node this machine has."""
    real = shutil.which("node")
    assert real, "these tests run a node script; there is no node on this machine's PATH"
    directory.mkdir()
    (directory / "node").symlink_to(real)
    return directory


@pytest.fixture
def node_dir(tmp_path):
    return _node_only_dir(tmp_path / "node-only")


@pytest.fixture
def machine(mind, tmp_path, monkeypatch, node_dir):
    """A mind on its own machine: dsh's tree is not at /opt/dsh, and nothing
    handed to the process names it."""
    dsh_transcript = importlib.import_module("dsh_transcript")
    monkeypatch.setattr(dsh_transcript, "DEFAULT_READ_LOG_CLI", str(tmp_path / "no-opt-dsh/read-log-cli.js"))
    for name in ("DSH_READ_LOG_CLI", "DSH_BIN"):
        monkeypatch.delenv(name, raising=False)
    # node wherever this machine keeps it, and nothing else on the PATH: the log
    # program is a node script, and a fixture naming /usr/bin would fail where node
    # is under a user's own folder.
    monkeypatch.setenv("PATH", str(node_dir))
    monkeypatch.setenv("AUTO_REMEMBER_LOG_DIR", str(tmp_path / "log"))
    monkeypatch.setenv("HIVE_SESSION_ID", "conv1")
    log = tmp_path / "session.jsonl.zstd"
    log.write_bytes(b"not read by the stand-in log program")
    return dsh_transcript, {"session_id": "s-1", "transcript_path": str(log)}


def _session_id_read(dsh_transcript, event) -> str:
    path = dsh_transcript.resolve(event)
    assert path is not None, dsh_transcript.LAST_PROBLEM
    return json.loads(path.read_text().splitlines()[0])["sessionId"]


def test_a_mind_on_its_own_machine_finds_dsh_log_program_from_the_launcher_it_runs(machine, tmp_path, monkeypatch):
    dsh_transcript, event = machine
    monkeypatch.setenv("DSH_BIN", str(_dsh_tree(tmp_path / "elsewhere", "from-launcher")))

    assert _session_id_read(dsh_transcript, event) == "from-launcher"


def test_a_mind_on_its_own_machine_finds_dsh_log_program_from_its_runtime_settings(machine, mind, tmp_path):
    dsh_transcript, event = machine
    launcher = _dsh_tree(tmp_path / "elsewhere", "from-runtime")
    (mind.parent / "runtime.yaml").write_text(f"name: probe\ndsh_bin: {launcher}  # where it is\n")

    assert _session_id_read(dsh_transcript, event) == "from-runtime"


def test_a_mind_on_its_own_machine_finds_dsh_log_program_from_the_dsh_on_its_path(machine, node_dir, tmp_path, monkeypatch):
    dsh_transcript, event = machine
    launcher = _dsh_tree(tmp_path / "elsewhere", "from-path")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "dsh").symlink_to(launcher)
    monkeypatch.setenv("PATH", f"{bin_dir}:{node_dir}")

    assert _session_id_read(dsh_transcript, event) == "from-path"


def test_a_handed_place_for_dsh_log_program_wins_over_the_launchers_tree(machine, tmp_path, monkeypatch):
    dsh_transcript, event = machine
    monkeypatch.setenv("DSH_BIN", str(_dsh_tree(tmp_path / "launchers", "from-launcher")))
    handed = _dsh_tree(tmp_path / "handed", "from-handed")
    monkeypatch.setenv("DSH_READ_LOG_CLI", str(handed.parents[3] / "packages/session/session-persistence-jsonl/lib/read-log-cli.js"))

    assert _session_id_read(dsh_transcript, event) == "from-handed"


def test_a_handed_place_that_is_wrong_is_named_and_never_swapped_for_a_guess(machine, tmp_path, monkeypatch):
    dsh_transcript, event = machine
    monkeypatch.setenv("DSH_BIN", str(_dsh_tree(tmp_path / "launchers", "from-launcher")))
    monkeypatch.setenv("DSH_READ_LOG_CLI", str(tmp_path / "nowhere/read-log-cli.js"))

    assert dsh_transcript.resolve(event) is None
    assert str(tmp_path / "nowhere/read-log-cli.js") in dsh_transcript.LAST_PROBLEM
    assert "DSH_READ_LOG_CLI" in dsh_transcript.LAST_PROBLEM


def test_when_dsh_log_program_is_nowhere_the_after_turn_save_tells_the_mind_where_it_looked(machine, mind, tmp_path, service):
    dsh_transcript, event = machine
    auto_remember = importlib.import_module("auto_remember")
    save_notes = importlib.import_module("save_notes")

    auto_remember.capture(event)

    reasons = [json.loads(p.read_text())["reason"]
               for p in save_notes.notes_dir().glob("*.json")]
    assert len(reasons) == 1
    assert "could not be read" in reasons[0]
    assert "tried DSH_READ_LOG_CLI, DSH_BIN" in reasons[0] and "set DSH_READ_LOG_CLI" in reasons[0]


def test_when_dsh_log_program_is_nowhere_the_size_check_tells_the_mind_it_measured_nothing(machine, mind, tmp_path, service):
    dsh_transcript, event = machine
    rotation_check = importlib.import_module("rotation_check")
    save_notes = importlib.import_module("save_notes")

    rotation_check.assess(event)

    reasons = [json.loads(p.read_text())["reason"]
               for p in save_notes.notes_dir().glob("*.json")]
    assert len(reasons) == 1
    # the whole cause and what to set, not cut at the 200 characters a note is held to
    assert reasons[0].startswith("size not measured, record unreadable:")
    assert "tried DSH_READ_LOG_CLI, DSH_BIN" in reasons[0] and reasons[0].endswith("set DSH_READ_LOG_CLI")


# Outside the five approved behaviours: Daniel's rule that errors are never silent, for a
# launcher whose tree has no log program (it was answered with /opt/dsh's reader in silence).
def test_a_launchers_tree_with_no_log_program_is_reported_not_answered_with_another_trees(machine, tmp_path, monkeypatch):
    dsh_transcript, event = machine
    launcher = _dsh_tree(tmp_path / "elsewhere", "from-launcher")
    (launcher.parents[3] / "packages/session/session-persistence-jsonl/lib/read-log-cli.js").unlink()
    other = _dsh_tree(tmp_path / "opt", "from-opt")
    monkeypatch.setattr(dsh_transcript, "DEFAULT_READ_LOG_CLI",
                        str(other.parents[3] / "packages/session/session-persistence-jsonl/lib/read-log-cli.js"))
    monkeypatch.setenv("DSH_BIN", str(launcher))

    assert dsh_transcript.resolve(event) is None
    assert "DSH_BIN names a launcher whose tree has no log program" in dsh_transcript.LAST_PROBLEM
    assert "set DSH_READ_LOG_CLI" in dsh_transcript.LAST_PROBLEM


def test_when_node_is_not_on_the_path_the_after_turn_save_tells_the_mind_what_is_missing_and_what_to_do(machine, mind, tmp_path, monkeypatch, service):
    dsh_transcript, event = machine
    monkeypatch.setenv("DSH_BIN", str(_dsh_tree(tmp_path / "elsewhere", "from-launcher")))
    monkeypatch.setenv("PATH", str(tmp_path / "no-node-here"))
    auto_remember = importlib.import_module("auto_remember")
    save_notes = importlib.import_module("save_notes")

    auto_remember.capture(event)

    reasons = [json.loads(p.read_text())["reason"]
               for p in save_notes.notes_dir().glob("*.json")]
    assert len(reasons) == 1
    assert "node was not found on the PATH" in reasons[0]
    assert "put the folder holding node on the PATH" in reasons[0]
    assert "No such file" not in reasons[0] and not reasons[0].endswith("…")
