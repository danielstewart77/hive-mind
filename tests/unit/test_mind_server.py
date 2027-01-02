"""One mind server running every harness, routing each session by its own.

Every test drives ``minds.mind_server`` over HTTP. The stubs sit where the
process stops being ours: ``asyncio.create_subprocess_exec`` for a chat turn,
each adapter's tmux server for a pane, aiohttp for the inference proxy, and a
temporary directory for every harness's home.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import pty
import shutil
import struct
import subprocess
import sys
import termios
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core import mind_key
from minds import mind_server, models_api, pty_attach, runtime_api
from minds.harness import claude_cli, codex_cli, dsh_cli, rotation_hooks

ADMIN_TOKEN = "test-admin-token"  # secret-guard: allow
# What the gateway shows a mind is made from the mind's one key (here MIND_KEY).
SESSION = {"Authorization": f"Bearer {mind_key.gateway_credential(ADMIN_TOKEN)}"}
ADMIN = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "transcripts"
CODEX_ROLLOUT = "rollout-2026-06-01T16-11-51-019e83f4-b0b3-7a61-b649-392094c6ef10.jsonl"
CODEX_THREAD = "019e83f4-b0b3-7a61-b649-392094c6ef10"

# A pid no process can hold, so a reaper that signals a fake process group
# signals nothing.
NO_SUCH_PID = 2_000_000_000


# ---------------------------------------------------------------------------
# The proxy, as the far end of an aiohttp session
# ---------------------------------------------------------------------------

class _Resp:
    def __init__(self, payload, status=200):
        self._payload, self.status = payload, status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self):
        return self._payload


class _Proxy:
    """Answers `/v1/models?harness=X` from a table, recording every URL."""

    def __init__(self, listings: dict[str, list[dict]]):
        self.listings = listings
        self.seen: list[str] = []

    def __call__(self, *args, headers=None, **kwargs):
        proxy = self

        class _Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def get(self, url, **kw):
                proxy.seen.append(url)
                harness = url.rsplit("harness=", 1)[-1] if "harness=" in url else ""
                return _Resp({"data": proxy.listings.get(harness, [])})

        return _Session()


#: The dsh models the tests run, each with the window the proxy declares for it.
#: A dsh conversation is sized by its model's window and runs on no other.
DSH_WINDOWS = {"dsh": [{"id": model, "context_window": 131_072}
                       for model in ("qwen", "qwen35-131k", "some-model")]}


@pytest.fixture
def proxy(monkeypatch, tmp_path):
    def install(listings: dict[str, list[dict]]) -> _Proxy:
        fake = _Proxy(listings)
        monkeypatch.setattr(models_api.aiohttp, "ClientSession", fake)
        return fake

    monkeypatch.setenv("INFERENCE_PROXY_URL", "http://proxy.test")
    monkeypatch.setenv("MIND_PROXY_KEY", "hmp-test")
    # Story 1172: the recorded-list channel — the hive's list written beside
    # the key, in the same folder the `homes` fixture uses, so a test stubbing
    # a proxy has the channel a real mind has and the inference check passes
    # here as it does on a hive that wrote the list.
    key_folder = tmp_path / "mind-key"
    key_folder.mkdir(parents=True, exist_ok=True)
    (key_folder / "key").write_text(ADMIN_TOKEN)
    (key_folder / mind_key.RECORDED_INFERENCE_FILE).write_text(
        json.dumps({"addresses": ["http://proxy.test"]}))
    monkeypatch.setenv("MIND_KEY", ADMIN_TOKEN)
    monkeypatch.setenv("MIND_KEY_FILE", str(key_folder / "key"))
    mind_server._WINDOWS.clear()
    return install


@pytest.fixture
def homes(monkeypatch, tmp_path):
    """Every harness's home in a temporary directory, and clean tables."""
    paths = {
        "claude": tmp_path / "claude", "codex": tmp_path / "codex", "dsh": tmp_path / "dsh",
        "work": tmp_path / "work",
    }
    for path in paths.values():
        path.mkdir()
    monkeypatch.setattr(claude_cli, "CONFIG_DIR", paths["claude"])
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(paths["claude"]))
    monkeypatch.setattr(codex_cli, "CODEX_HOME", paths["codex"])
    monkeypatch.setattr(dsh_cli, "DSH_HOME", paths["dsh"])
    monkeypatch.setattr(dsh_cli, "SPAWN_DIR", paths["work"])
    for adapter in (claude_cli, codex_cli, dsh_cli):
        adapter.SESSIONS.clear()
    codex_cli.THREADS.clear()
    mind_server.HARNESS_OF.clear()
    monkeypatch.setenv("MIND_KEY", ADMIN_TOKEN)
    # Story 1172, requirement 3: the recorded proxies are the hive's own list,
    # written beside the key in the folder mounted read-only into the mind. The
    # suite's proxy is one of them, so the mind's check passes here as it does
    # on a hive that has written the list.
    key_folder = tmp_path / "mind-key"
    key_folder.mkdir(parents=True, exist_ok=True)
    (key_folder / "key").write_text(ADMIN_TOKEN)
    (key_folder / mind_key.RECORDED_INFERENCE_FILE).write_text(
        json.dumps({"addresses": ["http://proxy.test"]}))
    monkeypatch.setenv("MIND_KEY_FILE", str(key_folder / "key"))
    # A harness process running this suite carries its own model's figures,
    # and a spawn inherits the environment it runs in.
    for var in ("HIVE_MODEL_CONTEXT_WINDOW", "HIVE_ROTATION_THRESHOLD_TOKENS"):
        monkeypatch.delenv(var, raising=False)
    yield paths
    for sid in list(pty_attach.PTYS):
        pty_attach.PTYS.pop(sid, None)


# ---------------------------------------------------------------------------
# A spawned harness process
# ---------------------------------------------------------------------------

class _Stdout:
    """Lines a harness writes, released only once it has been sent a turn.

    The release waits a beat longer than the claude adapter's idle drain
    polls for, so the drain backs off and the turn's own reader gets them.
    """

    def __init__(self, lines: list[bytes], gate: asyncio.Event | None,
                 holds_open: bool = False):
        self._lines, self._gate = list(lines), gate
        #: A resident process does not end its stdout when it has nothing to
        #: say: it is waiting for the next turn, and an EOF would be read as
        #: the conversation's process having died.
        self._holds_open = holds_open

    def feed(self, line: bytes) -> None:
        self._lines.append(line)

    async def readline(self) -> bytes:
        if self._gate is not None:
            await self._gate.wait()
            await asyncio.sleep(0.3)
        while self._holds_open and not self._lines:
            await asyncio.sleep(0.01)
        return self._lines.pop(0) if self._lines else b""

    def __aiter__(self):
        return self

    async def __anext__(self) -> bytes:
        line = await self.readline()
        if not line:
            raise StopAsyncIteration
        return line


class _Stdin:
    def __init__(self, proc):
        self._proc = proc

    def write(self, data: bytes) -> None:
        self._proc.stdin_bytes += data
        self._proc.answer(data)
        if self._proc.gate is not None:
            self._proc.gate.set()

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        return None


class _Stderr:
    async def read(self) -> bytes:
        return b""

    def __aiter__(self):
        return self

    async def __anext__(self):
        raise StopAsyncIteration


class _Proc:
    """One spawned harness process.

    ``resident`` is dsh: the process holds the conversation open, announces it
    on stdout before any turn, and answers each turn written to its stdin with
    that turn's id on the report — so the adapter can match a report to the
    request that asked for it.
    """

    def __init__(self, lines: list[bytes], gated: bool, resident: bool = False):
        self.gate = asyncio.Event() if gated else None
        self.stdin_bytes = b""
        self.stdin = _Stdin(self)
        self.script = list(lines)
        self.turns: list[dict] = []
        self.resident = resident
        self.stdout = _Stdout([_line(RESIDENT_READY)] if resident else lines,
                              self.gate, holds_open=resident)
        self.stderr = _Stderr()
        # A per-turn harness has exited by the time it is reaped, so a reaper
        # signals nothing; claude's process lives across turns.
        self.returncode = None if gated else 0
        self.pid = NO_SUCH_PID

    def answer(self, data: bytes) -> None:
        """Answer one turn request, as the resident runner answers it."""
        if not self.resident:
            return
        for raw in data.decode().splitlines():
            if not raw.strip():
                continue
            request = json.loads(raw)
            self.turns.append(request)
            for line in self.script:
                parsed = json.loads(line.decode())
                if "sessionId" in parsed or isinstance(parsed.get("message"), str):
                    parsed["id"] = request["id"]
                self.stdout.feed(_line(parsed))

    async def wait(self) -> int:
        return 0

    def send_signal(self, sig) -> None:
        return None


def _line(event: dict) -> bytes:
    return json.dumps(event).encode() + b"\n"


#: What a resident dsh process writes before it reads its first turn.
RESIDENT_READY = {"ready": {"sessionId": "conv-1", "mode": "create",
                            "model": "qwen35-131k"}}

#: What each harness writes for one finished turn.
TURN_OUTPUT = {
    "claude": [_line({"type": "assistant", "message": {"content": [
                   {"type": "text", "text": "hi"}]}}),
               _line({"type": "result", "session_id": "conv-1"})],
    "codex": [_line({"type": "thread.started", "thread_id": "thread-1"}),
              _line({"type": "item.completed",
                     "item": {"type": "agent_message", "text": "hi"}}),
              _line({"type": "turn.completed"})],
    "dsh": [_line({"sessionId": "conv-1", "outcome": "completed", "text": "hi",
                   "traffic": {}})],
}


class _Spawner:
    """``asyncio.create_subprocess_exec``, recording what each spawn was."""

    def __init__(self, harness: str, outputs: list[list[bytes]] | None = None):
        self.harness = harness
        self.outputs = list(outputs or [])
        self.calls: list[dict] = []

    async def __call__(self, *argv: str, **kwargs: Any) -> _Proc:
        call = {"argv": list(argv), "env": kwargs.get("env") or {}}
        if "--task-file" in argv:
            # A goal dispatch's task arrives in a file the adapter deletes.
            call["task"] = Path(argv[argv.index("--task-file") + 1]).read_text()
        lines = self.outputs.pop(0) if self.outputs else TURN_OUTPUT[self.harness]
        proc = _Proc(lines, gated=self.harness == "claude",
                     resident="--resident" in argv)
        call["proc"] = proc
        self.calls.append(call)
        return proc


def _delivered(harness: str, call: dict) -> str:
    """The user turn a harness was actually handed, by whichever channel."""
    if harness == "claude":
        message = json.loads(call["proc"].stdin_bytes.decode().splitlines()[-1])
        return message["message"]["content"][0]["text"]
    if harness == "codex":
        return call["proc"].stdin_bytes.decode()
    if call["proc"].resident:
        # dsh's turn is written to its resident process as a JSON line.
        return call["proc"].turns[-1]["turn"]
    return call["task"]


# ---------------------------------------------------------------------------
# 15. /models for a named harness relays that harness's listing
# ---------------------------------------------------------------------------

def test_models_for_a_named_harness_relays_that_harnesss_listing_dsh_included(homes, proxy):
    wire = proxy({
        "claude": [{"id": "claude-opus-5"}],
        "dsh": [{"id": "qwen35-131k", "context_window": 131072,
                 "effort_levels": ["low", "high"]}],
    })
    client = TestClient(mind_server.app)

    resp = client.get("/models?harness=dsh", headers=ADMIN)

    assert resp.status_code == 200
    assert wire.seen == ["http://proxy.test/v1/models?harness=dsh"]
    assert [(m["name"], m["context_window"], m["effort_levels"])
            for m in resp.json()["models"]] == [("qwen35-131k", 131072, ["low", "high"])]


# ---------------------------------------------------------------------------
# 16. A harness is offered only with its CLI, hooks and login present
# ---------------------------------------------------------------------------

def _executable(path: Path) -> None:
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)


def test_a_harness_is_offered_only_with_its_cli_hooks_and_login(homes, monkeypatch, tmp_path):
    for var in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
                "OPENAI_API_KEY", "DSH_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _executable(bin_dir / "claude")
    monkeypatch.setenv("PATH", str(bin_dir))
    hooks = {"hooks": {
        "Stop": [{"hooks": [{"type": "command", "command": "bash hooks/auto_remember.sh"},
                            {"type": "command", "command": "bash hooks/rotation_check.sh"}]}],
        "UserPromptSubmit": [{"hooks": [{"type": "command",
                                         "command": "bash hooks/surface_inject.sh"}]}],
    }}
    # claude: everything present.
    (homes["claude"] / "settings.json").write_text(json.dumps(hooks))
    (homes["claude"] / ".credentials.json").write_text("{}")
    # codex: logged in, but no CLI and no Stop hooks.
    (homes["codex"] / "auth.json").write_text("{}")
    (homes["codex"] / "config.toml").write_text(
        '[[hooks.UserPromptSubmit]]\n[[hooks.UserPromptSubmit.hooks]]\n'
        'type = "command"\ncommand = "bash time_inject.sh"\n')
    # dsh: launcher and hooks present, and the mind's own key in hand (its
    # key channel, which is one of the proxy key sources), but no proxy URL:
    # a login with no endpoint is no login.
    launcher = tmp_path / "dsh-bin.js"
    launcher.write_text("")
    monkeypatch.setattr(dsh_cli, "DSH_BIN", str(launcher))
    dsh_hooks = tmp_path / "dsh-hooks.json"
    dsh_hooks.write_text(json.dumps(hooks))
    monkeypatch.setenv("DSH_HOOKS_CONFIG", str(dsh_hooks))

    resp = TestClient(mind_server.app).get("/harnesses", headers=ADMIN)

    assert resp.status_code == 200
    body = resp.json()
    rows = {row["name"]: row for row in body["harnesses"]}
    assert rows["claude"] == {"name": "claude", "available": True, "reason": ""}
    assert rows["codex"]["available"] is False
    assert "codex CLI not on PATH" in rows["codex"]["reason"]
    assert "auto_remember" in rows["codex"]["reason"]
    assert "rotation_check" in rows["codex"]["reason"]
    assert "login" not in rows["codex"]["reason"]
    assert rows["dsh"]["available"] is False
    assert "proxy URL" in rows["dsh"]["reason"]
    assert body["default"] == "claude"


def test_the_gateway_reaches_the_routes_it_calls_on_a_switch_with_this_minds_own_credential(
    homes, proxy, monkeypatch,
):
    """DECIDED 2026-11-15, Daniel: a mind not owned by him never reaches his
    credentials. So the gateway calls these with this mind's session
    credential, not the hive's admin one, and the mind must answer it; a
    caller holding neither is still refused."""
    proxy({"claude": [{"id": "claude-opus-5"}]})
    monkeypatch.setattr(mind_server.skills_api, "check_all",
                        lambda **kw: {"rendered": 1}, raising=False)
    client = TestClient(mind_server.app)
    stranger = {"Authorization": "Bearer someone-else"}  # secret-guard: allow
    calls = {
        "/models": lambda h: client.get("/models", headers=h),
        "/harnesses": lambda h: client.get("/harnesses", headers=h),
        "/skills/check": lambda h: client.post("/skills/check", headers=h),
        "/handover": lambda h: client.post("/handover", headers=h, json={
            "harness": "claude", "conversation_id": "conv-none", "summary": "s",
            "harness_sid": None, "budget_bytes": 1000}),
    }
    for route, call in calls.items():
        assert call(SESSION).status_code == 200, route
        assert call(stranger).status_code == 401, route


# ---------------------------------------------------------------------------
# 17. One server runs a chat session on whichever adapter the harness names
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("harness", ["claude", "codex", "dsh"])
def test_every_harness_hands_the_turn_the_gateway_session_id(
    equipped, proxy, monkeypatch, harness,
):
    """A mind's `/end-session` deletes the gateway's row for the conversation
    it is in. Until this was set nothing exported an id that could resolve
    one: claude and codex each export their own conversation id, which the
    skill then had to match against the live list, and dsh exports neither —
    so ending a session was impossible on a dsh mind, which is how a chief of
    staff closing a finished task found it."""
    proxy(DSH_WINDOWS)
    spawner = _Spawner(harness)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawner)
    client = TestClient(mind_server.app)

    client.post("/sessions", headers=SESSION, json={
        "session_id": "row-1", "resume_sid": "conv-1", "model": "some-model",
        "harness": harness,
    })
    client.post("/sessions/row-1/message", headers=SESSION, json={"content": "hello"})

    assert spawner.calls[0]["env"]["HIVE_SESSION_ID"] == "row-1"


@pytest.mark.parametrize("harness", ["claude", "codex", "dsh"])
def test_a_chat_session_runs_on_the_adapter_its_harness_names(
    equipped, proxy, monkeypatch, harness,
):
    proxy(DSH_WINDOWS)
    spawner = _Spawner(harness)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawner)
    client = TestClient(mind_server.app)

    created = client.post("/sessions", headers=SESSION, json={
        "session_id": "row-1", "resume_sid": "conv-1", "model": "some-model",
        "harness": harness, "system_prompt_blocks": "SOUL",
        "opening_turn": "HANDOVER",
    })
    assert created.status_code == 200, created.text
    reply = client.post("/sessions/row-1/message", headers=SESSION,
                        json={"content": "hello"})

    assert reply.status_code == 200
    assert '"is_error": false' in reply.text or '"result"' in reply.text
    expected_cli = {"claude": "claude", "codex": "codex", "dsh": dsh_cli.DSH_BIN}[harness]
    assert spawner.calls[0]["argv"][0] == expected_cli
    # The handover is the front of the first user turn, on every harness.
    assert _delivered(harness, spawner.calls[-1]).endswith("HANDOVER\n\n---\n\nhello")
    # The other adapters were never asked to hold it.
    others = [a for n, a in mind_server.ADAPTERS.items() if n != harness]
    assert all("row-1" not in adapter.SESSIONS for adapter in others)


@pytest.mark.parametrize("harness", ["claude", "codex", "dsh"])
@pytest.mark.parametrize("named,surface,expected", [
    ("telegram", "api:11111111", "telegram"),
    (None, "discord:22222222", "discord"),
    ("terminal", "terminal:33333333", "console"),
    (None, "web", "console"),
    (None, "", None),
])
def test_a_chat_process_is_told_which_surface_it_serves(
    equipped, proxy, monkeypatch, harness, named, surface, expected,
):
    """Its hooks read HIVE_SURFACE: the gateway learns a harness's overhead
    only from a report naming the surface the conversation was opened in, and
    the per-turn hooks tell the model where a message arrived. The gateway's
    label wins; the raw surface address's prefix stands in for a gateway
    sending none.
    A chat process is never told it is a pane, and never keeps a value the
    container's own environment happened to carry."""
    monkeypatch.setenv("HIVE_SURFACE", "stale-inherited")
    proxy(DSH_WINDOWS)
    spawner = _Spawner(harness)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawner)
    client = TestClient(mind_server.app)
    body = {"session_id": "row-9", "resume_sid": "conv-9", "model": "some-model",
            "harness": harness, "client_ref": "123", "surface": surface,
            "surface_id": "123"}
    if named:
        body["surface_label"] = named

    assert client.post("/sessions", headers=SESSION, json=body).status_code == 200
    client.post("/sessions/row-9/message", headers=SESSION, json={"content": "hello"})

    assert spawner.calls[-1]["env"].get("HIVE_SURFACE") == expected


def test_the_handover_is_delivered_once_not_on_every_turn(equipped, proxy, monkeypatch):
    proxy({})
    spawner = _Spawner("codex")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawner)
    client = TestClient(mind_server.app)
    client.post("/sessions", headers=SESSION, json={
        "session_id": "row-2", "resume_sid": "conv-2", "model": "gpt-5",
        "harness": "codex", "opening_turn": "HANDOVER",
    })

    client.post("/sessions/row-2/message", headers=SESSION, json={"content": "one"})
    client.post("/sessions/row-2/message", headers=SESSION, json={"content": "two"})

    assert _delivered("codex", spawner.calls[1]) == "two"


def test_a_session_with_no_harness_runs_on_the_minds_default(homes, proxy, monkeypatch):
    proxy({})
    spawner = _Spawner("claude")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawner)

    TestClient(mind_server.app).post("/sessions", headers=SESSION, json={
        "session_id": "row-3", "resume_sid": "conv-3", "model": "claude-opus-5",
    })

    assert spawner.calls[0]["argv"][0] == "claude"
    assert "row-3" in claude_cli.SESSIONS


# ---------------------------------------------------------------------------
# 18. A terminal attach opens the harness's CLI, with the stored handover
# ---------------------------------------------------------------------------

def _echo_client(**kwargs):
    """A pty running `cat`, standing in for a tmux client."""
    master_fd, slave_fd = pty.openpty()
    fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
    proc = subprocess.Popen(["cat"], stdin=slave_fd, stdout=slave_fd, stderr=slave_fd)
    os.close(slave_fd)
    return proc, master_fd


@pytest.fixture
def panes(monkeypatch, homes, proxy):
    """Every adapter's tmux server, recording what its panes run."""
    proxy(DSH_WINDOWS)
    seen: dict[str, dict] = {}
    # One tmux server: every adapter's panes live on the mind's one socket,
    # so a pane any adapter started is alive to all of them.
    live: set[str] = set()
    for name, adapter in mind_server.ADAPTERS.items():
        record = seen.setdefault(name, {"start": [], "respawn": [], "killed": []})

        def start(sid, argv, *, env_overrides, cols, rows, _r=record):
            _r["start"].append({"argv": argv, "env": env_overrides})
            live.add(sid)

        def respawn(sid, argv, *, env_overrides, _r=record):
            _r["respawn"].append({"argv": argv, "env": env_overrides})

        def kill(sid, _r=record):
            _r["killed"].append(sid)
            live.discard(sid)
            return True

        monkeypatch.setattr(adapter.TERMINALS, "start", start)
        monkeypatch.setattr(adapter.TERMINALS, "respawn", respawn)
        monkeypatch.setattr(adapter.TERMINALS, "kill", kill)
        monkeypatch.setattr(adapter.TERMINALS, "alive", lambda sid: sid in live)
        monkeypatch.setattr(adapter.TERMINALS, "attach",
                            lambda sid, **kw: _echo_client(**kw))
    monkeypatch.setattr(codex_cli, "_watch_for_new_thread_in_background",
                        lambda *a, **k: None)
    return seen


def _attach(client, sid, harness, model, carried, monkeypatch):
    async def fetch(session_id, conversation_id):
        return carried

    monkeypatch.setattr(pty_attach, "fetch_carry_forward", fetch)
    with client.websocket_connect(
        f"/sessions/{sid}/attach-pty?harness={harness}&model={model}&resume_sid=conv-{sid}",
        headers=SESSION,
    ) as ws:
        ws.send_bytes(b"x\n")
        ws.receive_bytes()


def _seed_in(argv: list[str]) -> Path:
    """The seed file a seeded pane's shell reads, from its command."""
    script = argv[2]
    return Path(script.split("seed=$(cat ", 1)[1].split(" ", 1)[0].strip("'"))


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_an_attach_opens_the_named_harness_with_the_handover_as_its_first_turn(
    panes, monkeypatch, harness,
):
    client = TestClient(mind_server.app)

    _attach(client, "p1", harness, "m1", "HANDOVER TEXT", monkeypatch)

    started = panes[harness]["start"][0]["argv"]
    assert started[:2] == ["/bin/sh", "-c"]
    assert f"exec {harness} " in started[2]
    # A user turn, not standing context: a system prompt reaches no
    # transcript, and the next switch would find the handover gone.
    assert "--append-system-prompt" not in started[2]
    assert _seed_in(started).read_text() == "HANDOVER TEXT"
    assert all(not panes[n]["start"] for n in panes if n != harness)


def test_a_dsh_attach_answers_the_handover_as_its_first_turn(panes, monkeypatch):
    client = TestClient(mind_server.app)

    _attach(client, "p2", "dsh", "qwen35-131k", "HANDOVER TEXT", monkeypatch)

    argv = panes["dsh"]["start"][0]["argv"]
    assert argv[0] == dsh_cli.DSH_BIN
    assert "--context-as-turn" in argv
    assert Path(argv[argv.index("--context-file") + 1]).read_text() == "HANDOVER TEXT"


def test_a_switched_conversations_next_attach_opens_the_new_harness(panes, monkeypatch):
    client = TestClient(mind_server.app)
    _attach(client, "p3", "claude", "claude-opus-5", "", monkeypatch)

    _attach(client, "p3", "codex", "gpt-5", "HANDOVER TEXT", monkeypatch)

    assert panes["claude"]["killed"] == ["p3"]
    assert "exec codex " in panes["codex"]["start"][0]["argv"][2]
    assert pty_attach.PTYS["p3"].harness == "codex"


# ---------------------------------------------------------------------------
# 19. A codex pane runs the model it is handed, not a cached one
# ---------------------------------------------------------------------------

def test_a_codex_pane_runs_the_model_it_is_handed_not_a_cached_one(panes, monkeypatch):
    client = TestClient(mind_server.app)
    _attach(client, "p4", "codex", "gpt-old", "", monkeypatch)
    # The conversation's model changed; the tile reattaches naming the new one.
    _attach(client, "p4", "codex", "gpt-new", "", monkeypatch)

    unnamed = client.post("/sessions/p4/rotate-pty", headers=SESSION, json={
        "new_conversation_id": "conv-r1", "harness": "codex",
    })
    named = client.post("/sessions/p4/rotate-pty", headers=SESSION, json={
        "new_conversation_id": "conv-r2", "harness": "codex", "model": "gpt-named",
        "effort": "high",
    })

    assert unnamed.json()["rotated"] is True
    assert named.json()["rotated"] is True
    first, second = (" ".join(r["argv"]) for r in panes["codex"]["respawn"])
    assert "--model gpt-new" in first and "gpt-old" not in first
    assert "--model gpt-named" in second
    assert 'model_reasoning_effort="high"' in second


def test_a_rotation_addressed_to_another_harness_leaves_the_pane_alone(panes, monkeypatch):
    client = TestClient(mind_server.app)
    _attach(client, "p5", "claude", "claude-opus-5", "", monkeypatch)

    resp = client.post("/sessions/p5/rotate-pty", headers=SESSION, json={
        "new_conversation_id": "conv-r3", "harness": "codex", "model": "gpt-5",
    })

    assert resp.status_code == 409
    assert resp.json()["rotated"] is False
    assert panes["claude"]["respawn"] == [] and panes["codex"]["respawn"] == []


@pytest.mark.parametrize("old,new,model", [
    ("claude", "codex", "gpt-5"),
    ("codex", "dsh", "qwen35-131k"),
    ("dsh", "claude", "claude-opus-5"),
])
def test_a_switch_respawns_the_pane_in_place_onto_the_new_harness(
    panes, monkeypatch, old, new, model,
):
    client = TestClient(mind_server.app)
    first = {"claude": "claude-opus-5", "codex": "gpt-5", "dsh": "qwen35-131k"}[old]
    _attach(client, "p6", old, first, "", monkeypatch)

    resp = client.post("/sessions/p6/rotate-pty", headers=SESSION, json={
        "new_conversation_id": "conv-s1", "harness": new, "model": model,
        "user_prompt": "HANDOVER TEXT", "switch": True,
    })

    assert resp.status_code == 200, resp.text
    assert resp.json()["rotated"] is True
    # Respawned in place by the new harness; the pane is never ended, so the
    # tmux client and the tile above it carry on.
    assert panes[old]["respawn"] == [] and panes[old]["killed"] == []
    argv = panes[new]["respawn"][0]["argv"]
    if new == "dsh":
        assert argv[0] == dsh_cli.DSH_BIN
        assert Path(argv[argv.index("--context-file") + 1]).read_text() == "HANDOVER TEXT"
    else:
        assert f"exec {new} " in argv[2]
        assert _seed_in(argv).read_text() == "HANDOVER TEXT"
    handle = pty_attach.PTYS["p6"]
    assert (handle.harness, handle.conversation_id, handle.model) == (new, "conv-s1", model)


# ---------------------------------------------------------------------------
# 20. The default harness is written with a model it offers, or not at all
# ---------------------------------------------------------------------------

def _runtime_app(tmp_path: Path) -> tuple[TestClient, Path]:
    path = tmp_path / "runtime.yaml"
    path.write_text(
        "# A mind.\nname: m\nmind_id: m-1\ngateway_url: http://m:8420\n"
        "harness: claude_cli\nprovider: anthropic\n"
        "# The model every new conversation starts on.\ndefault_model: claude-opus-5\n"
    )
    app = FastAPI()
    runtime_api.install_runtime_routes(app, path=path, mind_id="m-1",
                                       log=mind_server.log)
    return TestClient(app), path


def test_setting_the_default_harness_with_a_model_it_offers_writes_both(
    tmp_path, proxy, monkeypatch,
):
    monkeypatch.setenv("MIND_KEY", ADMIN_TOKEN)
    proxy({"codex": [{"id": "gpt-5.6-terra", "context_window": 400_000}]})
    client, path = _runtime_app(tmp_path)

    resp = client.patch("/runtime", headers=ADMIN,
                        json={"harness": "codex", "default_model": "gpt-5.6-terra"})

    assert resp.status_code == 200, resp.text
    written = yaml.safe_load(path.read_text())
    assert (written["harness"], written["default_model"]) == ("codex", "gpt-5.6-terra")
    assert written["model_context_window"] == 400_000
    assert "# The model every new conversation starts on." in path.read_text()


@pytest.mark.parametrize("body", [
    {"harness": "codex", "default_model": "claude-opus-5"},
    {"harness": "codex"},
    {"harness": "hermes", "default_model": "gpt-5.6-terra"},
])
def test_a_default_harness_without_a_model_it_offers_is_refused_and_nothing_written(
    tmp_path, proxy, monkeypatch, body,
):
    monkeypatch.setenv("MIND_KEY", ADMIN_TOKEN)
    proxy({"codex": [{"id": "gpt-5.6-terra"}], "claude": [{"id": "claude-opus-5"}]})
    client, path = _runtime_app(tmp_path)
    before = path.read_bytes()

    resp = client.patch("/runtime", headers=ADMIN, json=body)

    assert resp.status_code in (400, 409)
    assert path.read_bytes() == before


# ---------------------------------------------------------------------------
# 21. The rotation threshold a conversation runs under is its model's own
# ---------------------------------------------------------------------------

def test_a_conversations_rotation_threshold_is_its_own_models_share_of_its_window(
    homes, proxy, monkeypatch, tmp_path,
):
    """Capacity follows the measured model while the saved percentage is mind-local."""
    runtime = tmp_path / "runtime.yaml"
    runtime.write_text(
        "name: example\nmind_id: example\nharness: claude_cli\n"
        "default_model: claude-sonnet-5\nmodel_context_window: 200000\n"
        "rotation_threshold_percent: 40\n"
    )
    monkeypatch.setattr(mind_server, "RUNTIME_PATH", runtime)
    proxy({"claude": [{"id": "claude-sonnet-5", "context_window": 200_000,
                       "rotation_threshold_percent": 60},
                      {"id": "claude-opus-5", "context_window": 1_000_000,
                       "rotation_threshold_percent": 15}],
           "dsh": [{"id": "qwen35-131k", "context_window": 131_072}]})
    spawner = _Spawner("claude")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawner)
    client = TestClient(mind_server.app)

    client.post("/sessions", headers=SESSION, json={
        "session_id": "t1", "resume_sid": "conv-t1", "model": "claude-opus-5",
        "harness": "claude",
    })

    env = spawner.calls[0]["env"]
    assert env["HIVE_MODEL_CONTEXT_WINDOW"] == str(1_000_000)
    assert env["HIVE_ROTATION_THRESHOLD_TOKENS"] == str(1_000_000 * 40 // 100)
    assert env["HIVE_MODEL"] == "claude-opus-5"
    assert env["HIVE_HARNESS"] == "claude"
    assert env["HIVE_RUNTIME_PATH"] == str(runtime.resolve())


async def test_a_saved_percentage_change_bypasses_the_capacity_cache(
    proxy, tmp_path, monkeypatch,
):
    runtime = tmp_path / "runtime.yaml"
    runtime.write_text(
        "name: example\nmind_id: example\nharness: dsh_cli\n"
        "default_model: qwen\nrotation_threshold_percent: 75\n"
    )
    monkeypatch.setattr(mind_server, "RUNTIME_PATH", runtime)
    fake = proxy({"dsh": [{"id": "qwen", "context_window": 131_072,
                            "rotation_threshold_percent": 20}]})

    first = await mind_server.conversation_env("dsh", "qwen")
    runtime_api.update_settings(runtime, {"rotation_threshold_percent": 40})
    second = await mind_server.conversation_env("dsh", "qwen")

    assert first["HIVE_ROTATION_THRESHOLD_TOKENS"] == str(131_072 * 75 // 100)
    assert second["HIVE_ROTATION_THRESHOLD_TOKENS"] == str(131_072 * 40 // 100)
    assert len(fake.seen) == 1


def test_a_dsh_pane_is_sized_by_its_models_own_window(
    panes, monkeypatch, proxy,
):
    """A dsh pane runs at its model's own window, as the proxy declares it —
    not at a serving ceiling the mind's own file still names."""
    proxy({"dsh": [{"id": "qwen35-131k", "context_window": 131_072}]})
    monkeypatch.setitem(dsh_cli.RUNTIME, "context_window", 1_000_000)

    _attach(TestClient(mind_server.app), "p6", "dsh", "qwen35-131k", "", monkeypatch)

    assert panes["dsh"]["start"][0]["env"]["DSH_MODEL_CONTEXT_WINDOW"] == "131072"


# ---------------------------------------------------------------------------
# The handover route and the switch's kill
# ---------------------------------------------------------------------------

def _handover(client, **body):
    return client.post("/handover", headers=ADMIN, json={
        "summary": "", "harness_sid": None, "budget_bytes": 120_000, **body,
    })


def test_a_handover_reads_the_old_harnesss_own_transcript(homes):
    target = pty_attach.claude_transcript_path("conv-h1", claude_cli.PROJECT_DIR,
                                               homes["claude"])
    target.parent.mkdir(parents=True)
    shutil.copy(FIXTURES / "claude.jsonl", target)

    resp = _handover(TestClient(mind_server.app), harness="claude", conversation_id="conv-h1",
                     summary="We were removing a duplicate discord.", budget_bytes=40_000)

    assert resp.status_code == 200
    text = resp.json()["text"]
    assert text.startswith("Summary of the conversation so far:\n"
                           "We were removing a duplicate discord.")
    assert "User: hey, i have two versions of discord installed" in text
    assert len(text.encode()) <= 40_000


def test_a_codex_handover_is_found_by_the_thread_the_gateway_holds(homes):
    rollouts = homes["codex"] / "sessions" / "2026" / "06" / "01"
    rollouts.mkdir(parents=True)
    shutil.copy(FIXTURES / CODEX_ROLLOUT, rollouts / CODEX_ROLLOUT)

    resp = _handover(TestClient(mind_server.app), harness="codex", conversation_id="conv-h2",
                     harness_sid=CODEX_THREAD)

    assert "Tool call (exec_command)" in resp.json()["text"]


def test_an_unreadable_transcript_with_no_summary_refuses_the_handover(homes):
    log_dir = (homes["dsh"] / "sessions" / dsh_cli._project_key(dsh_cli._spawn_cwd())
               / dsh_cli._encode_segment("conv-h3"))
    log_dir.mkdir(parents=True)
    (log_dir / "session.jsonl.zstd").write_bytes(b"not a zstd frame at all")
    client = TestClient(mind_server.app)

    refused = _handover(client, harness="dsh", conversation_id="conv-h3")
    summarised = _handover(client, harness="dsh", conversation_id="conv-h3", summary="the gist")

    assert (refused.status_code, refused.json()) == (422, {"detail": "unreadable"})
    assert summarised.json() == {"text": "Summary of the conversation so far:\nthe gist"}


def test_a_conversation_that_never_had_a_turn_hands_over_nothing(homes):
    """No transcript on disk is an empty conversation, not an unreadable one:
    a conversation must be switchable before its first turn."""
    resp = _handover(TestClient(mind_server.app), harness="claude", conversation_id="conv-new")

    assert (resp.status_code, resp.json()) == (200, {"text": ""})


def test_a_switch_kill_forgets_the_codex_thread_and_a_plain_kill_keeps_it(homes):
    client = TestClient(mind_server.app)
    codex_cli.THREADS["k1"] = "thread-k1"

    client.delete("/sessions/k1", headers=SESSION)
    kept = dict(codex_cli.THREADS)
    client.delete("/sessions/k1?forget_thread=1", headers=SESSION)

    assert kept == {"k1": "thread-k1"}
    assert "k1" not in codex_cli.THREADS



# ---------------------------------------------------------------------------
# Grill round 1
# ---------------------------------------------------------------------------

FAILED_CODEX_TURN = [_line({"type": "thread.started", "thread_id": "thread-f"}),
                     _line({"type": "turn.failed", "error": {"message": "boom"}})]


def test_the_handover_is_held_until_a_turn_completes_without_error(equipped, proxy, monkeypatch):
    """A failed first turn must not spend the handover: codex starts a fresh
    thread after a failure, and that thread would open on nothing."""
    proxy({})
    spawner = _Spawner("codex", outputs=[FAILED_CODEX_TURN])
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawner)
    client = TestClient(mind_server.app)
    client.post("/sessions", headers=SESSION, json={
        "session_id": "g1", "resume_sid": "conv-g1", "model": "gpt-5",
        "harness": "codex", "system_prompt_blocks": "SOUL", "opening_turn": "HANDOVER",
    })

    for content in ("one", "two", "three"):
        client.post("/sessions/g1/message", headers=SESSION, json={"content": content})

    # A failed turn also runs the mind's rotation check; only codex is a turn.
    turns = [call for call in spawner.calls if call["argv"][0] == "codex"]
    delivered = [_delivered("codex", call) for call in turns]
    assert delivered[0].endswith("HANDOVER\n\n---\n\none")
    assert delivered[1].endswith("HANDOVER\n\n---\n\ntwo")
    assert delivered[2] == "three"


def test_a_resumed_codex_thread_also_gets_the_held_opening_turn(equipped, proxy, monkeypatch):
    proxy({})
    spawner = _Spawner("codex")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawner)
    codex_cli.THREADS["g2"] = "thread-existing"
    client = TestClient(mind_server.app)
    client.post("/sessions", headers=SESSION, json={
        "session_id": "g2", "resume_sid": "conv-g2", "model": "gpt-5",
        "harness": "codex", "opening_turn": "HANDOVER",
    })

    client.post("/sessions/g2/message", headers=SESSION, json={"content": "hello"})

    assert spawner.calls[0]["argv"][-3:] == ["resume", "thread-existing", "-"]
    assert _delivered("codex", spawner.calls[0]) == "HANDOVER\n\n---\n\nhello"


def test_a_missing_transcript_after_turns_with_no_summary_is_unreadable(homes):
    resp = _handover(TestClient(mind_server.app), harness="claude", conversation_id="conv-gone",
                     had_turns=True)

    assert (resp.status_code, resp.json()) == (422, {"detail": "unreadable"})


def test_a_codex_handover_without_a_thread_id_uses_the_minds_own_thread(homes):
    rollouts = homes["codex"] / "sessions" / "2026" / "06" / "01"
    rollouts.mkdir(parents=True)
    shutil.copy(FIXTURES / CODEX_ROLLOUT, rollouts / CODEX_ROLLOUT)
    codex_cli.THREADS["g3"] = CODEX_THREAD

    resp = _handover(TestClient(mind_server.app), harness="codex", conversation_id="conv-g3",
                     session_id="g3", had_turns=True)

    assert "Tool call (exec_command)" in resp.json()["text"]


def test_a_handover_honours_the_budget_it_is_given(homes):
    log_dir = (homes["dsh"] / "sessions" / dsh_cli._project_key(dsh_cli._spawn_cwd())
               / dsh_cli._encode_segment("conv-g4"))
    log_dir.mkdir(parents=True)
    shutil.copy(FIXTURES / "dsh" / "session.jsonl.zstd", log_dir / "session.jsonl.zstd")

    text = _handover(TestClient(mind_server.app), harness="dsh", conversation_id="conv-g4",
                     budget_bytes=1_500).json()["text"]

    assert 0 < len(text.encode("utf-8")) <= 1_500


def test_an_attach_tears_down_an_idle_chat_process_first(panes, monkeypatch):
    spawner = _Spawner("claude")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawner)
    client = TestClient(mind_server.app)
    client.post("/sessions", headers=SESSION, json={
        "session_id": "g5", "resume_sid": "conv-g5", "model": "claude-opus-5",
        "harness": "claude",
    })
    assert "g5" in claude_cli.SESSIONS

    _attach(client, "g5", "claude", "claude-opus-5", "", monkeypatch)

    assert "g5" not in claude_cli.SESSIONS
    assert panes["claude"]["start"]


def test_a_later_rotation_without_a_model_keeps_the_last_named_model_and_effort(
    panes, monkeypatch,
):
    client = TestClient(mind_server.app)
    _attach(client, "g6", "codex", "gpt-a", "", monkeypatch)
    client.post("/sessions/g6/rotate-pty", headers=SESSION, json={
        "new_conversation_id": "r1", "harness": "codex", "model": "gpt-b", "effort": "high"})

    client.post("/sessions/g6/rotate-pty", headers=SESSION, json={
        "new_conversation_id": "r2", "harness": "codex"})

    last = " ".join(panes["codex"]["respawn"][-1]["argv"])
    assert "--model gpt-b" in last
    assert 'model_reasoning_effort="high"' in last


def test_the_next_attach_on_another_harness_is_cold_on_one_shared_tmux_session(
    homes, proxy, monkeypatch,
):
    """Production runs every harness's panes on one tmux socket under one
    session name, so the old pane answers `alive` for the new harness too."""
    proxy({})
    live: set[str] = set()
    started: dict[str, list] = {"claude": [], "codex": []}
    fetched: list[str] = []
    for name in ("claude", "codex", "dsh"):
        terminals = mind_server.ADAPTERS[name].TERMINALS
        monkeypatch.setattr(terminals, "start",
                            lambda sid, argv, _n=name, **kw: (started.setdefault(_n, []).append(argv),
                                                              live.add(sid)))
        monkeypatch.setattr(terminals, "kill", lambda sid: (live.discard(sid), True)[1])
        monkeypatch.setattr(terminals, "alive", lambda sid: sid in live)
        monkeypatch.setattr(terminals, "attach", lambda sid, **kw: _echo_client(**kw))
    monkeypatch.setattr(codex_cli, "_watch_for_new_thread_in_background", lambda *a, **k: None)
    client = TestClient(mind_server.app)

    async def fetch(session_id, conversation_id):
        fetched.append(conversation_id)
        return "HANDOVER TEXT"

    for harness in ("claude", "codex"):
        monkeypatch.setattr(pty_attach, "fetch_carry_forward", fetch)
        with client.websocket_connect(
            f"/sessions/g7/attach-pty?harness={harness}&model=m&resume_sid=conv-{harness}",
            headers=SESSION,
        ) as ws:
            ws.send_bytes(b"x\n")
            ws.receive_bytes()

    assert fetched == ["conv-claude", "conv-codex"]
    assert _seed_in(started["codex"][0]).read_text() == "HANDOVER TEXT"


def _all_hooks() -> dict:
    return {"hooks": {
        "Stop": [{"hooks": [{"type": "command", "command": "auto_remember.sh"},
                            {"type": "command", "command": "rotation_check.sh"}]}],
        "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "surface_inject.sh"}]}],
    }}


@pytest.fixture
def equipped(homes, monkeypatch, tmp_path):
    """Every harness with its CLI, hooks and login present."""
    for var in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
                "OPENAI_API_KEY", "DSH_API_KEY", "OLLAMA_BASE_URL", "OPENAI_BASE_URL",
                "ANTHROPIC_BASE_URL", "DSH_PROXY_BASE_URL", "DSH_HOOKS_CONFIG"):
        monkeypatch.delenv(var, raising=False)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for cli in ("claude", "codex"):
        _executable(bin_dir / cli)
    monkeypatch.setenv("PATH", str(bin_dir))
    launcher = tmp_path / "dsh-bin.js"
    launcher.write_text("")
    monkeypatch.setattr(dsh_cli, "DSH_BIN", str(launcher))
    (homes["claude"] / "settings.json").write_text(json.dumps(_all_hooks()))
    (homes["claude"] / ".credentials.json").write_text("{}")
    (homes["codex"] / "config.toml").write_text(
        '[[hooks.Stop]]\n[[hooks.Stop.hooks]]\ntype = "command"\ncommand = "auto_remember.sh"\n'
        '[[hooks.UserPromptSubmit]]\n[[hooks.UserPromptSubmit.hooks]]\n'
        'type = "command"\ncommand = "surface_inject.sh"\n')
    runtime_path = homes["codex"] / "runtime.yaml"
    runtime_path.write_text(
        "name: example\nmind_id: example\nharness: codex\n"
        "default_model: gpt-5\nrotation_threshold_percent: 75\n"
    )
    rotation_hooks.write_harness_hooks(
        "codex", homes["codex"], runtime_path=runtime_path,
        python=sys.executable, app_root=Path(__file__).resolve().parents[2],
    )
    (homes["codex"] / "auth.json").write_text("{}")
    # dsh's hooks resolve under DSH_HOME, the way its adapter resolves it.
    (homes["dsh"] / "hooks.json").write_text(json.dumps(_all_hooks()))
    monkeypatch.setenv("DSH_API_KEY", "hmp-dsh")
    monkeypatch.setenv("DSH_PROXY_BASE_URL", "http://proxy.test")
    return homes


def _report() -> dict[str, dict]:
    body = TestClient(mind_server.app).get("/harnesses", headers=ADMIN).json()
    return {row["name"]: row for row in body["harnesses"]}


def test_every_harness_is_offered_when_fully_equipped(equipped):
    assert all(row["available"] for row in _report().values()), _report()


@pytest.mark.parametrize("harness,remove", [
    ("claude", lambda h: (h["claude"] / ".credentials.json").unlink()),
    ("codex", lambda h: (h["codex"] / "auth.json").unlink()),
    ("dsh", lambda h: os.environ.pop("DSH_PROXY_BASE_URL")),
])
def test_a_harness_without_its_login_is_not_offered(equipped, harness, remove):
    remove(equipped)

    row = _report()[harness]

    assert row["available"] is False
    assert "login" in row["reason"] or "proxy" in row["reason"]


def test_dsh_without_a_proxy_key_names_the_missing_half(equipped, monkeypatch):
    """dsh logs in with both halves — an endpoint and a key — and the mind's
    own key is one of the key sources, so a mind holding no key at all names
    the key half. The route cannot show this state: a mind with no key
    answers every caller 503, so the check is driven directly, every key
    source absent and the endpoint present."""
    for name in dsh_cli._PROXY_KEY_SOURCES:
        monkeypatch.delenv(name, raising=False)

    reason = mind_server._login_check("dsh")

    assert reason is not None
    assert "proxy key" in reason


def test_a_harness_without_a_user_prompt_hook_is_not_offered(equipped):
    hooks = _all_hooks()
    del hooks["hooks"]["UserPromptSubmit"]
    (equipped["claude"] / "settings.json").write_text(json.dumps(hooks))

    row = _report()["claude"]

    assert row["available"] is False and "UserPromptSubmit" in row["reason"]


def test_a_harness_whose_adapter_failed_to_load_is_not_offered(equipped, monkeypatch):
    loaded, failed = mind_server.load_adapters(
        {"claude": "minds.harness.claude_cli", "dsh": "minds.harness.no_such_adapter"})
    monkeypatch.setattr(mind_server, "ADAPTERS", loaded)
    monkeypatch.setattr(mind_server, "LOAD_FAILURES", failed)

    rows = _report()

    assert rows["claude"]["available"] is True
    assert rows["dsh"]["available"] is False
    assert "failed to load" in rows["dsh"]["reason"]


def test_a_dsh_launch_carries_the_agents_patch_only_when_it_exists(equipped, proxy, monkeypatch):
    proxy(DSH_WINDOWS)
    spawner = _Spawner("dsh")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawner)
    client = TestClient(mind_server.app)
    client.post("/sessions", headers=SESSION, json={
        "session_id": "g8", "resume_sid": "conv-g8", "model": "qwen", "harness": "dsh"})

    client.post("/sessions/g8/message", headers=SESSION, json={"content": "one"})
    patch = equipped["dsh"] / "agents.patch.yml"
    patch.write_text("agents: []\n")
    client.post("/sessions/g8/message", headers=SESSION, json={"content": "two"})

    assert "--patch" not in spawner.calls[0]["argv"]
    argv = spawner.calls[1]["argv"]
    assert argv[argv.index("--patch") + 1] == str(patch)


def test_the_skills_check_runs_the_render_pass(homes, monkeypatch):
    ran: list[bool] = []
    monkeypatch.setattr(mind_server.skills_api, "check_all",
                        lambda **kw: ran.append(True) or {"rendered": 3}, raising=False)

    resp = TestClient(mind_server.app).post("/skills/check", headers=ADMIN)

    assert (resp.status_code, resp.json(), ran) == (200, {"rendered": 3}, [True])


def test_the_skills_check_is_refused_rather_than_faked_without_the_render_pass(
    homes, monkeypatch,
):
    monkeypatch.delattr(mind_server.skills_api, "check_all", raising=False)

    resp = TestClient(mind_server.app).post("/skills/check", headers=ADMIN)

    assert resp.status_code == 501


def test_the_skills_page_answers_for_the_harness_it_names(homes, monkeypatch):
    seen: list[str] = []
    monkeypatch.setattr(mind_server.skills_api, "list_skills",
                        lambda harness: seen.append(harness) or [])

    client = TestClient(mind_server.app)
    client.get("/skills?harness=codex", headers=ADMIN)
    client.get("/skills", headers=ADMIN)

    assert [name.removesuffix("_cli") for name in seen] == ["codex", "claude"]


# ---------------------------------------------------------------------------
# Grill round 2
# ---------------------------------------------------------------------------

def test_a_codex_spawn_resumes_the_thread_the_gateway_names(equipped, proxy, monkeypatch):
    """The restore path after a failed switch hands back the old thread."""
    proxy({"codex": [{"id": "gpt-5"}]})
    spawner = _Spawner("codex")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawner)
    codex_cli.THREADS["h1"] = "thread-stale"
    client = TestClient(mind_server.app)
    client.post("/sessions", headers=SESSION, json={
        "session_id": "h1", "resume_sid": "conv-h1", "model": "gpt-5",
        "harness": "codex", "harness_sid": "thread-gateway"})

    client.post("/sessions/h1/message", headers=SESSION, json={"content": "hi"})

    assert spawner.calls[0]["argv"][-3:] == ["resume", "thread-gateway", "-"]


@pytest.mark.parametrize("harness,model,breakage", [
    ("codex", "gpt-5", "cli"),
    ("codex", "gpt-5", "login"),
    ("codex", "not-offered", None),
    ("dsh", "qwen", "login"),
    ("dsh", "not-offered", None),
])
def test_a_codex_or_dsh_start_that_cannot_run_is_refused_not_held(
    equipped, proxy, monkeypatch, harness, model, breakage,
):
    proxy({"codex": [{"id": "gpt-5"}], "dsh": [{"id": "qwen"}]})
    if breakage == "cli":
        monkeypatch.setenv("PATH", "/nonexistent")
    elif breakage == "login" and harness == "codex":
        (equipped["codex"] / "auth.json").unlink()
    elif breakage == "login":
        # dsh's reachable missing login half: the endpoint. The key half is
        # the mind's own key (its key channel), which a spawn always holds.
        monkeypatch.delenv("DSH_PROXY_BASE_URL")

    resp = TestClient(mind_server.app).post("/sessions", headers=SESSION, json={
        "session_id": "h2", "resume_sid": "conv-h2", "model": model, "harness": harness})

    assert resp.status_code >= 400
    assert "h2" not in mind_server.ADAPTERS[harness].SESSIONS


@pytest.mark.parametrize("harness,model", [("codex", "gpt-5"), ("dsh", "qwen")])
def test_a_codex_or_dsh_start_that_can_run_is_held(equipped, proxy, harness, model):
    proxy({"codex": [{"id": "gpt-5"}], "dsh": [{"id": "qwen"}]})

    resp = TestClient(mind_server.app).post("/sessions", headers=SESSION, json={
        "session_id": "h3", "resume_sid": "conv-h3", "model": model, "harness": harness})

    assert resp.status_code == 200, resp.text
    assert "h3" in mind_server.ADAPTERS[harness].SESSIONS


@pytest.mark.parametrize("harness,attr", [("codex", "CODEX_HOME"), ("dsh", "DSH_HOME")])
def test_an_undeclared_home_makes_a_harness_unavailable_and_unspawnable(
    equipped, proxy, monkeypatch, tmp_path, harness, attr,
):
    proxy({"codex": [{"id": "gpt-5"}], "dsh": [{"id": "qwen"}]})
    monkeypatch.setattr(mind_server.ADAPTERS[harness], attr, tmp_path / "never-made")

    row = _report()[harness]
    resp = TestClient(mind_server.app).post("/sessions", headers=SESSION, json={
        "session_id": "h4", "resume_sid": "conv-h4",
        "model": "gpt-5" if harness == "codex" else "qwen", "harness": harness})

    assert row["available"] is False
    assert f"no {harness} home declared for this mind" in row["reason"]
    assert resp.status_code >= 400


def test_startup_runs_the_skills_start_check_and_survives_its_failure(homes, monkeypatch):
    ran: list[str] = []

    def check_all():
        ran.append("ran")
        raise RuntimeError("render pass fell over")

    async def no_secrets():
        return None

    monkeypatch.setattr(mind_server.skills_api, "check_all", check_all)
    for adapter in mind_server.ADAPTERS.values():
        monkeypatch.setattr(adapter, "_fetch_secrets_on_startup", no_secrets)
    monkeypatch.delenv("COMMS_URL", raising=False)

    with TestClient(mind_server.app) as client:
        assert client.get("/health").status_code == 200

    assert ran == ["ran"]


def test_startup_refreshes_managed_rotation_hooks_in_provisioned_homes(homes):
    claude = homes["claude"]
    codex = homes["codex"]
    dsh = homes["dsh"]
    (claude / "settings.json").write_text(json.dumps({"operator": "preserved"}))
    (codex / "config.toml").write_text('model_provider = "local"\n')
    # A provisioned dsh hook file carries the per-message memory entry like
    # every managed one does — the refresh sets its timeout and will not
    # write over a file whose timeout it could not set.
    (dsh / "hooks.json").write_text(json.dumps({
        "custom": "preserved", "hooks": {
            "Stop": [{"hooks": [
                {"type": "command", "command": "operator-stop"},
            ]}],
            "UserPromptSubmit": [{"hooks": [
                {"type": "command",
                 "command": "python3 hooks/contextual_retrieval.py"},
            ]}],
        },
    }))

    mind_server._install_rotation_hooks()

    claude_hooks = json.loads((claude / "settings.json").read_text())["hooks"]
    claude_stop = " ".join(mind_server._hook_commands({"hooks": claude_hooks})["Stop"])
    codex_config = tomllib.loads((codex / "config.toml").read_text())
    codex_stop = " ".join(mind_server._hook_commands(codex_config)["Stop"])
    dsh_config = json.loads((dsh / "hooks.json").read_text())
    dsh_stop = " ".join(mind_server._hook_commands(dsh_config)["Stop"])

    assert "operator" in json.loads((claude / "settings.json").read_text())
    assert "rotation_hooks.py check" in claude_stop
    assert tomllib.loads((codex / "config.toml").read_text())["model_provider"] == "local"
    assert "rotation_hooks.py check" in codex_stop
    assert dsh_config["custom"] == "preserved"
    assert "operator-stop" in dsh_stop and "rotation_check.py" in dsh_stop


def test_startup_leaves_a_home_that_runs_its_own_rotation_check_untouched(homes):
    """A mind installed before the generated hooks keeps the check it has:
    no second check beside it, and none of its copied scripts replaced."""
    claude, codex, dsh = homes["claude"], homes["codex"], homes["dsh"]
    (claude / "settings.json").write_text(json.dumps({"hooks": {"Stop": [{"hooks": [
        {"type": "command",
         "command": f"python3 {claude}/hooks/rotation_check.py"},
    ]}]}}))
    (codex / "config.toml").write_text(
        "[[hooks.Stop]]\n[[hooks.Stop.hooks]]\n"
        'type = "command"\n'
        f'command = "python3 {codex}/hooks/rotation_check.py"\n'
    )
    (dsh / "hooks").mkdir(exist_ok=True)
    (dsh / "hooks" / "rotation_check.py").write_text("# this mind's own copy\n")
    (dsh / "hooks.json").write_text(json.dumps({"hooks": {"Stop": [{"hooks": [
        {"type": "command", "command": f"bash {dsh}/hooks/rotation_check.sh"},
    ]}]}}))
    before = {path: path.read_bytes() for path in (
        claude / "settings.json", codex / "config.toml", dsh / "hooks.json",
        dsh / "hooks" / "rotation_check.py",
    )}

    mind_server._install_rotation_hooks()

    assert {path: path.read_bytes() for path in before} == before
    assert sorted(item.name for item in (dsh / "hooks").iterdir()) == ["rotation_check.py"]


def test_startup_writes_nothing_into_a_dsh_home_whose_hook_file_is_elsewhere(
    homes, monkeypatch, tmp_path,
):
    """dsh reads the file the environment names; a second hook file and a
    folder of scripts written into its home would be run by nothing."""
    dsh = homes["dsh"]
    elsewhere = tmp_path / "mind hooks" / "hooks.json"
    elsewhere.parent.mkdir()
    elsewhere.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [
        {"type": "command", "command": f"bash {elsewhere.parent}/rotation_check.sh"},
    ]}]}}))
    monkeypatch.setenv("DSH_HOOKS_CONFIG", str(elsewhere))
    listing = sorted(item.name for item in dsh.iterdir())
    named = elsewhere.read_bytes()

    mind_server._install_rotation_hooks()

    assert sorted(item.name for item in dsh.iterdir()) == listing
    assert elsewhere.read_bytes() == named


def test_startup_does_not_create_missing_codex_or_dsh_homes(homes, monkeypatch):
    codex_home = homes["codex"].parent / "codex-not-provisioned"
    dsh_home = homes["dsh"].parent / "dsh-not-provisioned"
    monkeypatch.setattr(codex_cli, "CODEX_HOME", codex_home)
    monkeypatch.setattr(dsh_cli, "DSH_HOME", dsh_home)

    mind_server._install_rotation_hooks()

    assert not codex_home.exists()
    assert not dsh_home.exists()


def test_an_unmeasured_models_window_is_omitted_not_zero(homes, proxy, monkeypatch):
    proxy({"claude": [{"id": "claude-opus-5"}]})
    spawner = _Spawner("claude")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawner)

    TestClient(mind_server.app).post("/sessions", headers=SESSION, json={
        "session_id": "h5", "resume_sid": "conv-h5", "model": "claude-opus-5",
        "harness": "claude"})

    assert "HIVE_MODEL_CONTEXT_WINDOW" not in spawner.calls[0]["env"]
    assert "HIVE_ROTATION_THRESHOLD_TOKENS" not in spawner.calls[0]["env"]


def test_a_dsh_turn_points_the_hook_bridge_at_the_minds_hooks(homes, proxy, monkeypatch):
    proxy(DSH_WINDOWS)
    monkeypatch.delenv("DSH_HOOKS_CONFIG", raising=False)
    spawner = _Spawner("dsh")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawner)
    monkeypatch.setattr(mind_server, "preflight", lambda harness, model: _none(), raising=False)
    client = TestClient(mind_server.app)
    client.post("/sessions", headers=SESSION, json={
        "session_id": "h6", "resume_sid": "conv-h6", "model": "qwen", "harness": "dsh"})

    client.post("/sessions/h6/message", headers=SESSION, json={"content": "one"})
    (homes["dsh"] / "hooks.json").write_text(json.dumps(_all_hooks()))
    client.post("/sessions/h6/message", headers=SESSION, json={"content": "two"})

    effective = homes["dsh"] / "hooks.effective.json"
    assert spawner.calls[0]["env"]["DSH_HOOKS_CONFIG"] == str(effective)
    assert spawner.calls[1]["env"]["DSH_HOOKS_CONFIG"] == str(effective)
    written = json.dumps(json.loads(effective.read_text()))
    for event in _all_hooks()["hooks"]:
        assert event in json.loads(written)["hooks"]


async def _none():
    return None


def test_claude_spends_the_handover_once_it_is_written_into_the_live_process(
    homes, proxy, monkeypatch,
):
    """The live process holds it in its transcript now; an errored result does
    not mean the handover was lost, and repeating it would duplicate it."""
    proxy({})
    spawner = _Spawner("claude", outputs=[[
        _line({"type": "result", "session_id": "conv-h7", "is_error": True}),
        _line({"type": "result", "session_id": "conv-h7", "is_error": False}),
    ]])
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawner)
    client = TestClient(mind_server.app)
    client.post("/sessions", headers=SESSION, json={
        "session_id": "h7", "resume_sid": "conv-h7", "model": "claude-opus-5",
        "harness": "claude", "opening_turn": "HANDOVER"})

    client.post("/sessions/h7/message", headers=SESSION, json={"content": "one"})
    client.post("/sessions/h7/message", headers=SESSION, json={"content": "two"})

    sent = [json.loads(line)["message"]["content"][0]["text"]
            for line in spawner.calls[0]["proc"].stdin_bytes.decode().splitlines()]
    assert sent == ["HANDOVER\n\n---\n\none", "two"]


def test_a_prior_handover_with_no_transcript_yet_is_handed_over_not_refused(homes):
    resp = _handover(TestClient(mind_server.app), harness="claude", conversation_id="conv-h8",
                     had_turns=False, prior_handover="PRIOR HANDOVER TEXT",
                     budget_bytes=8_000)

    assert resp.status_code == 200
    assert "PRIOR HANDOVER TEXT" in resp.json()["text"]


def test_a_prior_handover_rides_ahead_of_whatever_transcript_exists(homes):
    target = pty_attach.claude_transcript_path("conv-h9", claude_cli.PROJECT_DIR,
                                               homes["claude"])
    target.parent.mkdir(parents=True)
    shutil.copy(FIXTURES / "claude.jsonl", target)

    text = _handover(TestClient(mind_server.app), harness="claude", conversation_id="conv-h9",
                     prior_handover="PRIOR HANDOVER TEXT").json()["text"]

    assert text.index("PRIOR HANDOVER TEXT") < text.index("User: hey, i have two versions")


# ---------------------------------------------------------------------------
# Grill round 3
# ---------------------------------------------------------------------------

def test_claude_holds_the_handover_again_when_its_process_dies_before_answering(
    equipped, proxy, monkeypatch,
):
    proxy({})
    spawner = _Spawner("claude", outputs=[[]])  # EOF: the process died
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawner)
    client = TestClient(mind_server.app)
    client.post("/sessions", headers=SESSION, json={
        "session_id": "q1", "resume_sid": "conv-q1", "model": "claude-opus-5",
        "harness": "claude", "opening_turn": "HANDOVER"})
    proc = spawner.calls[0]["proc"]
    original_write = proc.stdin.write

    def write_then_die(data):
        original_write(data)
        proc.returncode = 1

    proc.stdin.write = write_then_die
    client.post("/sessions/q1/message", headers=SESSION, json={"content": "one"})

    assert claude_cli.SESSIONS["q1"]["opening_turn"] == "HANDOVER"


def test_dsh_holds_the_handover_through_a_turn_that_did_not_complete(
    equipped, proxy, monkeypatch,
):
    proxy(DSH_WINDOWS)
    errored = [_line({"sessionId": "conv-q2", "outcome": "error", "text": "",
                      "traffic": {}})]
    spawner = _Spawner("dsh", outputs=[errored])
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawner)
    client = TestClient(mind_server.app)
    client.post("/sessions", headers=SESSION, json={
        "session_id": "q2", "resume_sid": "conv-q2", "model": "qwen",
        "harness": "dsh", "opening_turn": "HANDOVER"})

    client.post("/sessions/q2/message", headers=SESSION, json={"content": "one"})
    client.post("/sessions/q2/message", headers=SESSION, json={"content": "two"})
    client.post("/sessions/q2/message", headers=SESSION, json={"content": "three"})

    delivered = [_delivered("dsh", call) for call in spawner.calls]
    assert delivered[1].endswith("HANDOVER\n\n---\n\ntwo")
    assert delivered[2].endswith("three") and "HANDOVER" not in delivered[2]


def test_a_resumed_codex_thread_holds_the_handover_until_a_turn_succeeds(
    equipped, proxy, monkeypatch,
):
    proxy({})
    spawner = _Spawner("codex", outputs=[FAILED_CODEX_TURN])
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawner)
    codex_cli.THREADS["q3"] = "thread-resumed"
    client = TestClient(mind_server.app)
    client.post("/sessions", headers=SESSION, json={
        "session_id": "q3", "resume_sid": "conv-q3", "model": "gpt-5",
        "harness": "codex", "opening_turn": "HANDOVER"})

    for content in ("one", "two", "three"):
        client.post("/sessions/q3/message", headers=SESSION, json={"content": content})

    # A failed turn also runs the mind's rotation check; only codex is a turn.
    turns = [call for call in spawner.calls if call["argv"][0] == "codex"]
    delivered = [_delivered("codex", call) for call in turns]
    assert "resume" in turns[0]["argv"]
    assert delivered[0] == "HANDOVER\n\n---\n\none"
    assert delivered[1].endswith("HANDOVER\n\n---\n\ntwo")
    assert delivered[2].endswith("three") and "HANDOVER" not in delivered[2]


def test_an_attach_while_a_chat_turn_is_running_is_refused_and_the_turn_kept(
    panes, monkeypatch,
):
    from starlette.testclient import WebSocketDenialResponse

    spawner = _Spawner("claude")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawner)
    client = TestClient(mind_server.app)
    client.post("/sessions", headers=SESSION, json={
        "session_id": "q4", "resume_sid": "conv-q4", "model": "claude-opus-5",
        "harness": "claude"})
    claude_cli.SESSIONS["q4"]["in_flight"] = True

    with pytest.raises(WebSocketDenialResponse) as refused:
        _attach(client, "q4", "claude", "claude-opus-5", "", monkeypatch)

    assert refused.value.status_code == 409
    assert "q4" in claude_cli.SESSIONS
    assert panes["claude"]["start"] == []


# ---------------------------------------------------------------------------
# A failed codex turn is still measured
# ---------------------------------------------------------------------------

def _codex_turns_and_checks(spawner: _Spawner) -> tuple[list[dict], list[dict]]:
    """The codex turns a spawner saw, and the rotation checks run after them."""
    turns = [c for c in spawner.calls if c["argv"][0] == "codex"]
    checks = [c for c in spawner.calls if c["argv"][0] != "codex"]
    return turns, checks


@pytest.mark.parametrize("output", [
    FAILED_CODEX_TURN,
    # The stream ends with neither turn.completed nor turn.failed.
    [_line({"type": "thread.started", "thread_id": "thread-f"})],
], ids=["turn-failed", "stream-ended"])
def test_a_failed_codex_turn_runs_the_minds_rotation_check(
    equipped, proxy, monkeypatch, output,
):
    """Codex fires no Stop for a turn that failed, so a conversation that kept
    failing would never be measured and never rotate. The adapter runs the
    check the mind registered for Stop, handing it the turn as a Stop would."""
    proxy({})
    spawner = _Spawner("codex", outputs=[output])
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawner)
    client = TestClient(mind_server.app)
    client.post("/sessions", headers=SESSION, json={
        "session_id": "f1", "resume_sid": "conv-f1", "model": "gpt-5", "harness": "codex"})

    client.post("/sessions/f1/message", headers=SESSION, json={"content": "one"})

    _, checks = _codex_turns_and_checks(spawner)
    assert [c["argv"] for c in checks] == [[
        sys.executable, str(Path(__file__).resolve().parents[2] / "minds/harness/rotation_hooks.py"),
        "check", "--harness", "codex", "--runtime",
        str(equipped["codex"] / "runtime.yaml"), "--app-root",
        str(Path(__file__).resolve().parents[2]),
    ]]
    payload = json.loads(checks[0]["proc"].stdin_bytes)
    assert (payload["hook_event_name"], payload["session_id"], payload["stop_reason"]) == (
        "Stop", "thread-f", "error")


def test_a_codex_turn_refused_for_size_is_reported_as_an_overflow(
    equipped, proxy, monkeypatch,
):
    """Every harness reports an overflow under one code, so the gateway has one
    thing to recognise; codex says it in prose."""
    proxy({})
    overflow = [_line({"type": "thread.started", "thread_id": "thread-o"}),
                _line({"type": "turn.failed", "error": {"message": (
                    "Codex ran out of room in the model's context window. Start a new"
                    " thread or clear earlier history before retrying.")}})]
    spawner = _Spawner("codex", outputs=[overflow])
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawner)
    client = TestClient(mind_server.app)
    client.post("/sessions", headers=SESSION, json={
        "session_id": "f2", "resume_sid": "conv-f2", "model": "gpt-5", "harness": "codex"})

    reply = client.post("/sessions/f2/message", headers=SESSION, json={"content": "one"})

    results = [json.loads(line[len("data: "):]) for line in reply.text.splitlines()
               if line.startswith("data: ") and '"type": "result"' in line]
    assert results[-1]["error_code"] == "CONTEXT_WINDOW_EXCEEDED"
    _, checks = _codex_turns_and_checks(spawner)
    assert json.loads(checks[0]["proc"].stdin_bytes)["error_code"] == "CONTEXT_WINDOW_EXCEEDED"


# ---------------------------------------------------------------------------
# A window the proxy could not give is asked for again
# ---------------------------------------------------------------------------

async def test_a_window_lookup_that_found_nothing_is_asked_again(proxy, tmp_path, monkeypatch):
    """A miss remembered for the whole TTL is every conversation on that model
    sized by nothing — through a proxy blip, or a window filled in a minute
    after the first spawn asked."""
    runtime = tmp_path / "runtime.yaml"
    runtime.write_text("name: example\nmind_id: example\nharness: dsh_cli\n"
                       "default_model: qwen\n")
    monkeypatch.setattr(mind_server, "RUNTIME_PATH", runtime)
    fake = proxy({"dsh": [{"id": "qwen"}]})

    first = await mind_server.conversation_env("dsh", "qwen")
    fake.listings["dsh"] = [{"id": "qwen", "context_window": 131_072}]
    second = await mind_server.conversation_env("dsh", "qwen")

    assert "HIVE_MODEL_CONTEXT_WINDOW" not in first
    assert second["HIVE_MODEL_CONTEXT_WINDOW"] == "131072"


# ---------------------------------------------------------------------------
# A codex failure reported before the turn ended
# ---------------------------------------------------------------------------

OVERFLOW_SENTENCE = ("Codex ran out of room in the model's context window. Start a new"
                     " thread or clear earlier history before retrying.")


@pytest.mark.parametrize("ending", [
    [_line({"type": "turn.failed", "error": {}})],
    [],
], ids=["turn-failed-without-a-message", "stream-ended"])
def test_a_codex_overflow_said_in_an_error_event_is_coded_on_either_ending(
    equipped, proxy, monkeypatch, ending,
):
    """Codex says what went wrong in an `error` event, and the event that ends
    the turn need not repeat it — so the code comes from whichever said it."""
    proxy({})
    output = [_line({"type": "thread.started", "thread_id": "thread-e"}),
              _line({"type": "error", "message": OVERFLOW_SENTENCE}), *ending]
    spawner = _Spawner("codex", outputs=[output])
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawner)
    client = TestClient(mind_server.app)
    client.post("/sessions", headers=SESSION, json={
        "session_id": "e1", "resume_sid": "conv-e1", "model": "gpt-5", "harness": "codex"})

    reply = client.post("/sessions/e1/message", headers=SESSION, json={"content": "one"})

    results = [json.loads(line[len("data: "):]) for line in reply.text.splitlines()
               if line.startswith("data: ") and '"type": "result"' in line]
    assert results[-1]["error_code"] == "CONTEXT_WINDOW_EXCEEDED"
    _, checks = _codex_turns_and_checks(spawner)
    assert json.loads(checks[0]["proc"].stdin_bytes)["error_code"] == "CONTEXT_WINDOW_EXCEEDED"


# ---------------------------------------------------------------------------
# A claude turn refused for size
# ---------------------------------------------------------------------------

def test_a_claude_turn_refused_for_size_is_reported_as_an_overflow(
    equipped, proxy, monkeypatch,
):
    """The CLI reports it as a failed result saying the prompt is too long; the
    gateway rotates on one code for every harness and never reads the text."""
    proxy({})
    spawner = _Spawner("claude", outputs=[[
        _line({"type": "result", "subtype": "success", "is_error": True,
               "result": "Prompt is too long", "session_id": "conv-c1"}),
    ]])
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawner)
    client = TestClient(mind_server.app)
    client.post("/sessions", headers=SESSION, json={
        "session_id": "c1", "resume_sid": "conv-c1", "model": "claude-opus-5",
        "harness": "claude"})

    reply = client.post("/sessions/c1/message", headers=SESSION, json={"content": "one"})

    results = [json.loads(line[len("data: "):]) for line in reply.text.splitlines()
               if line.startswith("data: ") and '"type": "result"' in line]
    assert results[-1]["error_code"] == "CONTEXT_WINDOW_EXCEEDED"


# ---------------------------------------------------------------------------
# A replaced conversation's rotation marker
# ---------------------------------------------------------------------------

def _markers(root: Path, sid: str) -> list[Path]:
    return [root / f"rotation-staged-{sid}.json", root / f"bgtasks-{sid}.json",
            root / f"rotation-{sid}.lock"]


def test_the_gateway_drops_a_replaced_conversations_rotation_marker(
    tmp_path, monkeypatch,
):
    """After a handover the old conversation's marker would otherwise outlive
    it on the mind's disk, where only the mind can reach it. Only that
    conversation's files go; absent ones are already gone."""
    monkeypatch.setenv("AUTO_REMEMBER_LOG_DIR", str(tmp_path))
    monkeypatch.setenv("MIND_KEY", ADMIN_TOKEN)
    for path in _markers(tmp_path, "old-conv") + _markers(tmp_path, "live-conv"):
        path.write_text("{}")
    client = TestClient(mind_server.app)

    gone = client.delete("/sessions/row-1/rotation-marker?conversation_id=old-conv",
                         headers=SESSION)
    again = client.delete("/sessions/row-1/rotation-marker?conversation_id=old-conv",
                          headers=SESSION)
    refused = client.delete("/sessions/row-1/rotation-marker?conversation_id=old-conv")

    assert (gone.status_code, again.status_code, refused.status_code) == (204, 204, 401)
    assert not any(p.exists() for p in _markers(tmp_path, "old-conv"))
    assert all(p.exists() for p in _markers(tmp_path, "live-conv"))
