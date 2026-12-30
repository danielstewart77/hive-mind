"""Codex CLI harness adapter for one mind.

``minds.mind_server`` imports this module beside the other harnesses' adapters
and calls its session functions for every conversation that runs on it. The
mind is selected by the ``MIND_NAME`` env var; everything mind-specific comes
from ``minds/<MIND_NAME>/runtime.yaml``.

The Codex CLI runs one subprocess per turn. The session table holds
metadata only (system prompt + last thread_id). On the first turn the
system prompt is folded into stdin; subsequent turns use
``codex exec resume <thread_id>``. An Ollama-backed mind sets
``provider: ollama`` in ``runtime.yaml`` (base URL from its ``env`` block).

The system prompt is composed by hive-comms and shipped as
``system_prompt_blocks`` in the spawn payload — this module composes
nothing locally.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import threading
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from uuid import uuid4

import aiohttp
import yaml
from fastapi.responses import JSONResponse, StreamingResponse

from core import mind_key
from minds.harness.empty_turn_diagnostic import compose_empty_turn_diagnostic
from minds.pty_attach import (
    PtyUnavailable,
    TmuxTerminals,
    mirror_turn,
    seeded_pane_command,
)
from minds.pty_attach import teardown as teardown_pty
from minds.harness import chat_surface, role_files, role_guard
from minds import (
    context_overflow,
    failed_turn,
    runtime_api,
    transcript,
)
from core.hive_logging import configure_logging, log_event

MIND_NAME = os.environ.get("MIND_NAME", "example")
MINDS_ROOT = Path(__file__).resolve().parent.parent
MIND_DIR = MINDS_ROOT / MIND_NAME
PROJECT_DIR = Path("/usr/src/app")

log = configure_logging(f"hive-mind.minds.{MIND_NAME}")

RUNTIME_PATH = MIND_DIR / "runtime.yaml"
RUNTIME = yaml.safe_load(RUNTIME_PATH.read_text())
NAME: str = RUNTIME["name"]
MIND_ID: str = RUNTIME["mind_id"]
PROVIDER: str = RUNTIME["provider"]
RUNTIME_ENV: dict[str, Any] = mind_key.runtime_env(RUNTIME.get("env", {}) or {})

NS_URL = os.environ.get("HIVE_MIND_SERVER_URL", "http://server:8420")

#: How long codex waits on a silent stream from a local model, in ms.
LOCAL_STREAM_IDLE_TIMEOUT_MS = 30 * 60 * 1000

# CODEX_HOME is codex's canonical knob and the container already exports it;
# runtime.yaml is the fallback for a bare invocation. Only a codex mind's
# `runtime_config_dir` is codex's: one mind server runs every harness, and on
# a claude mind that key names the claude config directory, which codex must
# never be pointed at.
_DECLARED_CODEX_HOME = os.environ.get("CODEX_HOME") or (
    RUNTIME.get("runtime_config_dir")
    if runtime_api.harness_name(RUNTIME.get("harness")) == "codex" else None
)
#: The mind's own codex home. Never ``~/.codex``: a home that is not this
#: mind's is another mind's login and threads. Where nothing declares one, the
#: per-mind directory counts only if somebody made it — see `home_declared`.
CODEX_HOME = Path(_DECLARED_CODEX_HOME or str(MIND_DIR / ".codex"))


def home_declared() -> bool:
    """Whether this mind has a codex home of its own to run codex in."""
    return CODEX_HOME.is_dir()


# session_id -> {"system_prompt": str, "thread_id": str | None, "model": str}
SESSIONS: dict[str, dict] = {}

# session_id -> codex thread id, surviving the session dict itself.
#
# Codex is the one harness that will not take a conversation id it was
# handed: `codex exec` mints its own thread and reports it on the first
# event, and there is no flag to declare one up front. The gateway's
# conversation id is therefore the *session's* identity, not the thread's,
# and the mapping between them can only live here. Keeping it outside
# SESSIONS means a respawn of the same session (idle eviction, a gateway
# restart) rejoins its thread instead of silently starting a second one.
THREADS: dict[str, str] = {}


def _setup_codex_home() -> None:
    # Only a declared home is created. The per-mind default is a directory
    # somebody provisions — with its login and hooks — and making it empty
    # here would report codex as installed on a mind that never had it.
    if not _DECLARED_CODEX_HOME:
        return
    try:
        CODEX_HOME.mkdir(parents=True, exist_ok=True)
    except OSError:
        # Off-container (test collection on the host) the container-absolute
        # path has no parent to create. Codex would fail loudly on spawn; a
        # missing directory at import time is not itself the failure.
        log.warning("Could not create CODEX_HOME at %s", CODEX_HOME)
    os.environ["CODEX_HOME"] = str(CODEX_HOME)


_setup_codex_home()


async def _fetch_secrets_on_startup() -> None:
    _ENV_MAP = {"gh_oauth_token": "GH_TOKEN", "mcp_auth_token": "MCP_AUTH_TOKEN"}
    try:
        async with aiohttp.ClientSession() as http:
            async with http.get(
                f"{NS_URL}/secrets/scopes/{NAME}",
                timeout=aiohttp.ClientTimeout(total=5),
            ) as resp:
                if resp.status != 200:
                    return
                scopes = await resp.json()
                secret_keys = scopes.get("secret_keys", []) or []
            for key in secret_keys:
                try:
                    async with http.get(
                        f"{NS_URL}/secrets/{key}",
                        timeout=aiohttp.ClientTimeout(total=5),
                    ) as resp:
                        if resp.status == 200:
                            data = await resp.json()
                            value = data.get("value")
                            if value:
                                env_name = _ENV_MAP.get(key, key.upper())
                                os.environ[env_name] = value
                                log.info("Secret %s loaded into %s", key, env_name)
                except Exception:
                    log.debug("Could not fetch secret %s", key)
    except Exception:
        log.debug("Could not connect to NS for secrets")


def _provider_args() -> list[str]:
    if PROVIDER != "ollama":
        return []

    base_url = str(
        RUNTIME_ENV.get("OLLAMA_BASE_URL")
        or RUNTIME_ENV.get("OPENAI_BASE_URL")
        or ""
    ).rstrip("/")
    if not base_url:
        # No built-in address: the one that used to stand here was a model
        # server's own port, which let a mind with a missing setting go round
        # the inference proxy without anyone being told.
        raise RuntimeError(
            f"{NAME} is set to a local model but its runtime.yaml names no "
            "inference proxy address (OLLAMA_BASE_URL or OPENAI_BASE_URL under "
            "env), so there is nowhere to send the turn")

    provider_key = f"{NAME}_ollama"
    # Ollama is reached through the inference proxy, never as a bare daemon —
    # the proxy owns the provider table and meters per mind, and it answers
    # 401 without a bearer key. So the token is always declared. This used to
    # be conditional on a key being visible in the runtime env or the ambient
    # environment, which made the emitted config depend on which machine
    # composed it: the same mind produced different auth on a host that
    # happened to export OPENAI_API_KEY for something else.
    return [
        "-c",
        f'model_provider="{provider_key}"',
        "-c",
        f'model_providers.{provider_key}.name="{NAME.capitalize()} Ollama"',
        "-c",
        f'model_providers.{provider_key}.base_url="{base_url}"',
        "-c",
        f'model_providers.{provider_key}.env_key="OPENAI_API_KEY"',
        # The local model server is one card shared by every mind. A turn can
        # wait behind the longest running request, or be paused and resumed by
        # the server, with nothing on the stream; codex's five-minute default
        # would end that turn for a wait that is not a failure (feature 1119).
        "-c",
        f"model_providers.{provider_key}.stream_idle_timeout_ms={LOCAL_STREAM_IDLE_TIMEOUT_MS}",
    ]


async def _reap_proc(proc: asyncio.subprocess.Process | None) -> None:
    """Kill the codex subprocess group and wait for it to exit.

    codex is a node wrapper that spawns a rust binary as its child. Killing
    only the node parent would orphan the rust child to PID 1 (us). Spawning
    with start_new_session=True puts both in their own process group; killpg
    on SIGKILL takes them both down. Safe to call when proc is None or already
    exited.
    """
    if proc is None or proc.returncode is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=5.0)
    except asyncio.TimeoutError:
        log.warning("codex pid %s did not exit within 5s of SIGKILL", proc.pid)


async def _await_stderr_drain(drain: asyncio.Task, name: str,
                              sid: str) -> None:
    """Let the stderr drain finish before an ending reads off it.

    The reap leaves the stderr pipe at EOF and the drain holds what it read.
    The wait is bounded: a child outliving codex on the inherited descriptor
    would hold the pipe open past the reap, and the ending must not wait on
    it forever — the tail read so far is the tail (PR 501 Nit 2).
    """
    try:
        await asyncio.wait_for(
            asyncio.gather(drain, return_exceptions=True), timeout=5.0)
    except asyncio.TimeoutError:
        log.warning("%s session %s: the stderr drain outlived the reaped "
                    "process", name, sid)


async def start_session(body: dict) -> Any:
    """Record this session from a gateway spawn payload; turns spawn later.

    ``opening_turn`` is a switch's handover, put in front of the first user
    message; ``conversation_env`` is what the mind server composed for this
    conversation and rides into every turn's environment.
    """
    sid = body.get("session_id") or str(uuid4())
    # No default. A spawn that arrives without a model has already lost the
    # one the gateway resolved from this mind's broker row, and quietly
    # substituting a house favourite is how that goes unnoticed for weeks.
    model = str(body.get("model") or "").strip()
    if not model:
        return JSONResponse(
            {"error": "model required — the gateway resolves it per session"},
            status_code=400,
        )
    if not home_declared():
        return JSONResponse(
            {"error": "no codex home declared for this mind"}, status_code=503,
        )
    # The thread the gateway holds for this session wins over this process's
    # map: it is the durable copy, and a switch that failed and is being
    # undone hands back the thread the conversation was on.
    if body.get("harness_sid"):
        THREADS[sid] = str(body["harness_sid"])
    # The gateway's conversation id. Codex cannot adopt it — see THREADS —
    # so it is never passed to the CLI; this session's thread is whatever
    # codex minted for it, if it has spoken at all.
    resume_sid = body.get("resume_sid")
    system_prompt_blocks = body.get("system_prompt_blocks") or ""
    surface_prompt = body.get("surface_prompt")
    # Spawn-env metadata for the rotation hook. The hook reads these from
    # the codex subprocess env to attribute the rotation summary to the
    # right (mind_id, client_ref) row in NS's session_memory table.
    client_ref = body.get("client_ref") or ""
    surface = body.get("surface") or ""
    surface_id = body.get("surface_id") or ""
    try:
        if system_prompt_blocks and surface_prompt:
            full_prompt = f"{system_prompt_blocks}\n\n{surface_prompt}"
        elif surface_prompt:
            full_prompt = surface_prompt
        else:
            full_prompt = system_prompt_blocks
        SESSIONS[sid] = {
            "system_prompt": full_prompt,
            "thread_id": THREADS.get(sid),
            "model": model,
            "effort": body.get("effort") or None,
            "client_ref": client_ref,
            "surface": surface,
            "surface_id": surface_id,
            "surface_label": chat_surface(body),
            "opening_turn": body.get("opening_turn") or "",
            "conversation_env": dict(body.get("conversation_env") or {}),
        }
        log.info("%s session %s initialised (model=%s conversation=%s thread=%s)",
                 NAME, sid, model, resume_sid or "none", THREADS.get(sid) or "new")
        log_event(log, "session.created", mind_id=MIND_ID, mind_name=NAME,
                  session_id=sid, model=model, conversation_id=resume_sid or None,
                  harness_thread_id=THREADS.get(sid))
        return {"session_id": sid, "mind_id": MIND_ID, "name": NAME, "status": "running", "model": model}
    except Exception as exc:
        log.exception("Failed to create session for %s", NAME)
        return JSONResponse({"error": str(exc)}, status_code=500)


_ROLLOUT_UUID_RE = re.compile(
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$",
    re.IGNORECASE,
)


def _existing_rollout_paths() -> set[Path]:
    sessions_dir = CODEX_HOME / "sessions"
    if not sessions_dir.exists():
        return set()
    return set(sessions_dir.rglob("*.jsonl"))


def _rollout_exists(thread_id: str) -> bool:
    """A thread id is only resumable if its rollout is on *this* CODEX_HOME.

    A thread can outlive the container that minted it — a redeploy onto a
    fresh volume, a migration to a new host — while THREADS still points at
    it. `codex resume` on a missing rollout dies within a second of the pty
    starting it, which reads identically to a hung terminal.
    """
    for path in _existing_rollout_paths():
        match = _ROLLOUT_UUID_RE.search(path.name)
        if match and match.group(1).lower() == thread_id.lower():
            return True
    return False


TERMINALS = TmuxTerminals(NAME, PROJECT_DIR)


def _report_thread(session_id: str, thread_id: str | None,
                   dropped: str | None = None) -> None:
    """Tell hive-comms which provider-native thread belongs to this session.

    The gateway is the durable home for the mapping: THREADS lives in this
    process and dies with the container, while a browser tile reattaching
    after a redeploy is handed ``harness_sid`` from the session row.

    An empty ``thread_id`` clears the gateway's copy, which a turn that did
    not finish has to report: the thread is dropped here, and the row has to
    drop it too, or a respawn — an idle eviction, a gateway restart — is
    handed the dropped thread and resumes it with the unfinished turn still
    sitting in it. Then the next message is not answered as itself: proved
    against codex 0.163.0 through the proxy, a thread stopped early has an
    empty rollout and ``codex exec resume`` dies before saying anything,
    which reads as a fault on a message that can only have been answered
    (story 1072). A clear names the thread it drops (``dropped``): the
    gateway's clear lands only while the row still holds that one, so a drop
    reported late — the abandoned-stream cleanup racing a retry that has
    already minted a newer thread — cannot wipe the newer one.
    """
    # The gateway, not NS_URL: that names the retired monolith server, which
    # no container resolves, so every report failed and a codex conversation
    # a terminal started never reached the session row.
    base_url = (os.environ.get("COMMS_URL") or os.environ.get("HIVEMIND_BROKER_URL")
                or "").rstrip("/")
    if not base_url:
        log.warning("Cannot report codex thread %s for session %s: COMMS_URL unset",
                    thread_id or "(cleared)", session_id)
        return
    token = mind_key.resolve(os.environ, "COMMS_BEARER_TOKEN")
    body = {"harness_sid": thread_id or ""}
    if not thread_id:
        body["expected_thread"] = dropped or ""
    request = urllib.request.Request(
        f"{base_url}/sessions/{session_id}/harness-state",
        data=json.dumps(body).encode(),
        headers={
            "Content-Type": "application/json",
            **({"Authorization": f"Bearer {token}"} if token else {}),
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            if response.status != 200:
                raise RuntimeError(f"gateway returned HTTP {response.status}")
    except (OSError, urllib.error.URLError, RuntimeError) as exc:
        log.warning("Failed to report codex thread %s for session %s: %s",
                    thread_id or "(cleared)", session_id, exc)


def _watch_for_new_thread_in_background(session_id: str, before: set[Path]) -> None:
    """Report the thread id codex mints for a bare (thread-less) terminal.

    A fresh terminal launches without `resume` — there is no thread yet, so
    there is nothing to pass, and `app-server`'s `thread/start` mints an id
    without ever writing the rollout `codex resume` needs. codex writes that
    file under CODEX_HOME/sessions on the user's first real turn; this polls
    for it (there is no JSON event stream on an interactive TUI, unlike
    `_run_codex_turn`'s `thread.started`) and, once it appears, extracts the
    thread id from its name, stores it in THREADS and reports it to the
    gateway so a later reattach resumes the real conversation instead of
    starting a second one. Gives up once the tmux session ends with nothing
    ever typed.
    """
    def _watch() -> None:
        while TERMINALS.alive(session_id):
            for path in _existing_rollout_paths() - before:
                match = _ROLLOUT_UUID_RE.search(path.name)
                if match:
                    thread_id = match.group(1)
                    THREADS[session_id] = thread_id
                    log.info(
                        "%s session %s: discovered thread %s from new rollout %s",
                        NAME, session_id, thread_id, path,
                    )
                    _report_thread(session_id, thread_id)
                    return
            time.sleep(1.0)

    threading.Thread(
        target=_watch, daemon=True, name=f"codex-thread-watch-{session_id}"
    ).start()


def _effort_args(effort: str | None) -> list[str]:
    """Codex's reasoning-effort override when the conversation names one.

    Nothing otherwise, leaving the profile's own level in force.
    """
    return ["-c", f'model_reasoning_effort="{effort}"'] if effort else []


#: Every codex this mind starts runs unattended: nobody is there to approve a
#: command, and nobody is there to trust a hook. Codex runs a configured hook
#: only once its definition has been trusted interactively and recorded in
#: `config.toml`; without the second flag a hook written into a mind's config
#: is skipped without a word, and the memory, rotation and per-turn context
#: hooks never run. They are the mind's own hooks, which is the case the flag
#: exists for.
_UNATTENDED_FLAGS = (
    "--dangerously-bypass-approvals-and-sandbox",
    "--dangerously-bypass-hook-trust",
)


def _exec_argv(model: str, thread_id: str | None, effort: str | None = None) -> list[str]:
    """One chat turn's `codex exec`, resuming the thread when there is one.

    The turn itself arrives on stdin (the trailing ``-``), never as an argument.
    """
    cmd = [
        "codex",
        "exec",
        "--json",
        *_UNATTENDED_FLAGS,
        "--model",
        model,
        *_effort_args(effort),
        *_provider_args(),
    ]
    if thread_id:
        cmd += ["resume", thread_id]
    return cmd + ["-"]


def _terminal_argv(model: str, thread_id: str | None, effort: str | None = None) -> list[str]:
    """The interactive `codex` that runs inside the tmux pane.

    Resumes a known thread (`codex resume <id>`) when one exists and has a
    rollout on disk; a fresh terminal launches bare `codex` instead (see
    `_watch_for_new_thread_in_background`). A rotation's carry-forward rides
    in as codex's positional opening turn — this harness has no
    ``--append-system-prompt`` — but not from here; see
    ``seeded_pane_command``.
    """
    cmd = [
        "codex",
        *_UNATTENDED_FLAGS,
        "--model", model,
        *_effort_args(effort),
        *_provider_args(),
    ]
    if thread_id:
        cmd += ["resume", thread_id]
    return cmd


def _role_guard(env: dict[str, str], timeout: float = 10.0) -> tuple[list[str], dict[str, str]]:
    """The config overrides and environment that put the role guard on a
    codex process (feature 10.18, story 10.18.6).

    Written for every spawn, managed or not. Raised when the gateway cannot
    say what the mind may use: a mind that cannot be held to its roles is
    not run.
    """
    return role_guard.prepare_codex(
        CODEX_HOME, env.get("MIND_ID") or MIND_ID,
        env.get("COMMS_URL", ""), mind_key.resolve(env, "COMMS_BEARER_TOKEN"), timeout=timeout,
        # Story 10.18.15: the hooks and skills its roles name arrive here,
        # before config.toml is read for the hooks carried into the spawn.
        on_grants=lambda grants: role_files.provision("codex", CODEX_HOME, grants, log=log,
            deadline=min(role_files.DEADLINE, timeout / 3)))


def _pane_role_guard() -> tuple[list[str], dict[str, str]]:
    # Short: a pane opens inside the attach handler, on the event loop.
    return _role_guard({**os.environ, **{k: str(v) for k, v in RUNTIME_ENV.items()}},
                       timeout=3.0)


def _with_role_args(argv: list[str], role_args: list[str]) -> list[str]:
    """`codex` with the guard's overrides ahead of any subcommand."""
    return argv[:1] + role_args + argv[1:]


def _pane_env(
    client_ref: str | None, surface: str | None, surface_id: str | None,
    session_id: str = "",
) -> dict[str, str]:
    """Environment the pane needs that the tmux server can't have inherited.

    The tmux server was started before this conversation existed, so the
    per-session values ride on `-e` per pane. Without CLIENT_REF the Stop
    hook's rotation check bails on every fire and a terminal conversation
    never rotates at all — it just grows until the harness's own compaction
    is the only thing left.
    """
    env = {k: str(v) for k, v in RUNTIME_ENV.items()}
    env["CODEX_HOME"] = str(CODEX_HOME)
    if session_id:
        env["HIVE_SESSION_ID"] = session_id
    # A pty spawn is the web terminal by definition — no gateway derivation
    # needed. Per-turn hooks read this to tell the model which surface a turn
    # arrived on.
    env["HIVE_SURFACE"] = "terminal"
    if client_ref:
        env["CLIENT_REF"] = client_ref
    if surface:
        env["SURFACE"] = surface
    if surface_id:
        env["SURFACE_ID"] = surface_id
    return env


def _resumable_thread(session_id: str, harness_sid: str | None) -> str | None:
    """This session's codex thread, if one exists and is resumable here.

    ``harness_sid`` is the gateway's copy and wins over the in-process map,
    which a container restart empties. Either can outlive its rollout — a
    redeploy onto a fresh volume, a migration to a new host — and `codex
    resume` on a missing rollout dies within a second of tmux starting it,
    which reads identically to a hung terminal. So check the disk before
    trusting either source.
    """
    if harness_sid:
        THREADS[session_id] = harness_sid
    thread_id = THREADS.get(session_id)
    if thread_id and not _rollout_exists(thread_id):
        log.warning(
            "Discarding stale thread %s for session %s — no matching rollout "
            "under %s", thread_id, session_id, CODEX_HOME,
        )
        THREADS.pop(session_id, None)
        return None
    return thread_id


def _spawn_pty(
    *, session_id: str, model: str, conversation_id: str, cols: int, rows: int,
    harness_sid: str | None = None, client_ref: str | None = None,
    surface: str | None = None, surface_id: str | None = None,
    system_prompt: str = "", effort: str | None = None,
    extra_env: dict[str, str] | None = None,
) -> tuple[Any, int]:
    """Attach a pty to this session's interactive `codex`, starting it if needed.

    The TUI lives in a tmux session named for the hive session and outlives
    every viewer; what this returns is a tmux *client* running in a pty of
    the caller's geometry. Calling it again for a session that already has a
    terminal attaches a second client to the same `codex` rather than
    starting a rival one.

    ``conversation_id`` is the gateway's and means nothing to codex, which
    mints its own ids — the thread comes from ``harness_sid`` or THREADS.
    """
    del conversation_id  # codex mints its own ids; see THREADS
    if not home_declared():
        raise PtyUnavailable("no codex home declared for this mind")
    thread_id = _resumable_thread(session_id, harness_sid)
    pane_env = {**_pane_env(client_ref, surface, surface_id, session_id), **(extra_env or {})}

    # A live pane already runs under the guard; only a pane being started
    # asks the gateway, so a reattach never waits on it.
    role_args: list[str] = []
    if not TERMINALS.alive(session_id):
        role_args, role_env = _pane_role_guard()
        pane_env.update(role_env)

    fresh = not TERMINALS.alive(session_id) and not thread_id
    before = _existing_rollout_paths() if fresh else set()
    # ``system_prompt`` is a carry-forward comms is still holding — a switch's
    # handover or a rotation's seed — with no turn landed on it yet. It rides
    # in as the opening user turn, the same channel a rotation uses (codex has
    # no system-prompt flag anyway). ``start`` no-ops on a live terminal, so a
    # reattach never re-seeds.
    TERMINALS.start(
        session_id,
        seeded_pane_command(
            _with_role_args(_terminal_argv(model, thread_id, effort), role_args),
            system_prompt,
            # Keyed by the conversation, not the session: a rotation and a
            # fresh attach on one session would otherwise write and delete a
            # single path, and whichever lost opens unseeded or on the other's
            # context. `thread_id` is empty for a bare terminal, which is its
            # own distinct key.
            CODEX_HOME / "rotation-seeds" / f"{session_id}-{thread_id or 'fresh'}.txt",
        ),
        env_overrides=pane_env, cols=cols, rows=rows,
    )
    if fresh:
        _watch_for_new_thread_in_background(session_id, before)

    proc, master_fd = TERMINALS.attach(
        session_id, env_overrides=pane_env, cols=cols, rows=rows,
    )
    log.info("Attached %s terminal session=%s pid=%d model=%s thread=%s",
             NAME, session_id, proc.pid, model, thread_id or "new")
    log_event(log, "session.pty.spawned", mind_id=MIND_ID, mind_name=NAME,
              session_id=session_id, process_id=proc.pid, model=model,
              harness_thread_id=thread_id or None)
    return proc, master_fd


def _rotate_pty(
    *, session_id: str, new_conversation_id: str, model: str = "", system_prompt: str = "",
    user_prompt: str = "", client_ref: str | None = None,
    surface: str | None = None, surface_id: str | None = None,
    effort: str | None = None,
) -> bool:
    """Start a fresh codex thread in a live terminal, in place.

    A rotation replaces the *conversation*, not the session and not the
    terminal: the hive session id is permanent, so nothing is renamed and the
    attached client — and therefore the pty, the websocket and the browser
    tile above it — is never disturbed.

    Codex cannot be handed a thread id, so the new thread starts bare and the
    same watcher a fresh terminal uses reports the id codex writes on the
    first turn. The carry-forward rides in as codex's opening prompt, which
    is the only channel this harness has for it.
    """
    # Codex mints its own thread id, so the gateway's successor id does not
    # name this conversation — it is used here only as a per-rotation key for
    # the seed file, which a fresh attach on the same session must not share.
    if not TERMINALS.alive(session_id):
        log.info("No live terminal for session %s — nothing to rotate in place",
                 session_id)
        return False

    # The old thread id must go: it belongs to the conversation being
    # replaced, and a later reattach that resumed it would undo the rotation.
    if not model:
        log.warning("Refusing to rotate session %s: no model to carry over",
                    session_id)
        return False

    try:
        role_args, role_env = _pane_role_guard()
    except RuntimeError as exc:
        log.warning("Not rotating terminal %s: %s", session_id, exc)
        return False

    THREADS.pop(session_id, None)
    before = _existing_rollout_paths()

    # Codex has no system-prompt flag, so its seed is positional either way;
    # the distinction is kept explicit so the staged path does not depend on
    # that happening to coincide.
    seed = user_prompt or system_prompt
    argv = seeded_pane_command(
        _with_role_args(_terminal_argv(model, None, effort), role_args),
        seed,
        CODEX_HOME / "rotation-seeds" / f"{session_id}-{new_conversation_id}.txt",
        as_user_turn=bool(user_prompt),
    )
    TERMINALS.respawn(
        session_id, argv,
        env_overrides={**_pane_env(client_ref, surface, surface_id, session_id), **role_env},
    )
    _watch_for_new_thread_in_background(session_id, before)
    log.info("Rotated the conversation in terminal %s (seed=%d chars)",
             TERMINALS.session_name(session_id), len(seed))
    log_event(log, "session.pty.rotated", mind_id=MIND_ID, mind_name=NAME,
              session_id=session_id)
    return True


def transcript_path(
    conversation_id: str, harness_sid: str | None = None, session_id: str = "",
) -> Path | None:
    """Where this conversation's rollout is, for a handover to read.

    Codex names its rollout by the thread it minted, so the gateway's id is no
    help: the thread is ``harness_sid``, the gateway's durable copy of it, or
    this process's own map for the session when the gateway has not heard of
    it yet. No thread, or none on this volume, is no transcript here — the
    same verdict ``_rollout_exists`` gives a terminal.
    """
    del conversation_id
    thread_id = harness_sid or THREADS.get(session_id or "")
    if not thread_id:
        return None
    for path in _existing_rollout_paths():
        match = _ROLLOUT_UUID_RE.search(path.name)
        if match and match.group(1).lower() == thread_id.lower():
            return path
    return None


CONTEXT_WINDOW_EXCEEDED = context_overflow.CONTEXT_WINDOW_EXCEEDED


def _error_code(message: str) -> str:
    """The code a failed turn is reported under: codex words an overflow as
    prose, and the gateway recognises one code for every harness."""
    return CONTEXT_WINDOW_EXCEEDED if context_overflow.is_overflow(message) else "TURN_FAILED"


def _rotation_check_command() -> list[str] | None:
    """The mind's own rotation check, as its codex config registers it for Stop."""
    try:
        config = tomllib.loads((CODEX_HOME / "config.toml").read_text())
    except (OSError, tomllib.TOMLDecodeError):
        return None
    native_script = Path(__file__).resolve().with_name("rotation_hooks.py")
    legacy_scripts = [CODEX_HOME / "hooks" / "rotation_check.py"]
    canonical = MIND_DIR / ".codex" / "hooks" / "rotation_check.py"
    if canonical != legacy_scripts[0]:
        legacy_scripts.append(canonical)
    return failed_turn.rotation_check_command(
        (config.get("hooks") or {}).get("Stop"), native_script=native_script,
        copied_scripts=legacy_scripts,
    )


async def _run_rotation_check(
    state: dict, sid: str, thread_id: str | None, env: dict[str, str], error_code: str,
) -> None:
    """Codex fires no Stop for a failed turn, so the adapter runs the check."""
    await failed_turn.run(
        _rotation_check_command(), session_id=thread_id or "",
        transcript=transcript_path("", harness_sid=thread_id, session_id=sid) if thread_id else None,
        cwd=PROJECT_DIR, model=state.get("model") or "", error_code=error_code,
        env=env, log=log,
    )


async def _run_codex_turn(sid: str, content: str, images: list[dict] | None) -> Any:
    state = SESSIONS.get(sid)
    if state is None:
        yield {"type": "result", "is_error": True}
        return

    state.pop("killed", None)
    # The outcome this turn ends on, so the streaming cleanup knows whether
    # the thread may still be dropped (story 1072): set when the turn
    # completes, false for every other ending.
    state["turn_completed"] = False
    thread_id = state.get("thread_id")
    try:
        cmd = _exec_argv(state["model"], thread_id, state.get("effort"))
    except RuntimeError as exc:
        log.warning("%s session %s: turn not started: %s", NAME, sid, exc)
        yield {"type": "result", "is_error": True, "errors": [str(exc)]}
        return
    if thread_id:
        stdin_content = transcript.with_opening_turn(state, content)
    else:
        stdin_content = (
            f"{state['system_prompt']}\n\n---\n\n"
            f"{transcript.with_opening_turn(state, content)}"
        )

    if images:
        log.warning("%s session %s: image input not supported, ignoring", NAME, sid)

    log.info("%s session %s: spawning codex turn (thread=%s)", NAME, sid, thread_id or "new")

    mind_key.refresh()
    env = mind_key.snapshot()
    env.update({k: str(v) for k, v in RUNTIME_ENV.items()})
    env["CODEX_HOME"] = str(CODEX_HOME)
    # The gateway's own row id for this conversation. A mind's `/end-session`
    # skill deletes that row, and until this was set no harness exported
    # anything it could resolve: claude and codex each export their own
    # conversation id and the skill matched it against the live list, and dsh
    # exports neither, so ending a session was simply impossible on a dsh
    # mind. The id is handed to this mind on every spawn — there is nothing to
    # look up and nothing to guess.
    env["HIVE_SESSION_ID"] = sid
    # Per-spawn metadata for the rotation_check Stop hook. The hook reads
    # these to attribute the rotation summary to the right (mind_id,
    # client_ref) row in NS's session_memory table. Empty values stay
    # unset so the hook can detect the no-op case ("missing mind_id/
    # client_ref in env") instead of writing under a fake key.
    if state.get("client_ref"):
        env["CLIENT_REF"] = state["client_ref"]
    if state.get("surface"):
        env["SURFACE"] = state["surface"]
    if state.get("surface_id"):
        env["SURFACE_ID"] = state["surface_id"]
    # Set, or cleared: never one inherited from the container's own env.
    env.pop("HIVE_SURFACE", None)
    if state.get("surface_label"):
        env["HIVE_SURFACE"] = state["surface_label"]
    env.update(state.get("conversation_env") or {})
    # Feature 10.18: the role guard on every tool call. Each turn is a codex
    # process of its own, so each turn is started on what the roles say now.
    try:
        role_args, role_env = await asyncio.to_thread(_role_guard, env)
    except RuntimeError as exc:
        log.warning("%s session %s: turn not started: %s", NAME, sid, exc)
        yield {"type": "result", "is_error": True, "errors": [str(exc)]}
        return
    # Ahead of the trailing `resume <thread> -`, where codex's other
    # overrides sit.
    at = len(cmd) - (3 if thread_id else 1)
    cmd[at:at] = role_args
    env.update(role_env)

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        limit=10 * 1024 * 1024,
        env=env,
        cwd=str(PROJECT_DIR),
        start_new_session=True,
    )
    state["proc"] = proc
    proc.stdin.write(stdin_content.encode())
    await proc.stdin.drain()
    proc.stdin.close()

    # codex's stderr is a pipe nobody read: a chatty tool could fill it and
    # block the turn on a full buffer. It is drained here so the death reason
    # can carry what it said, keeping only the tail — the reason is a
    # sentence, not a log.
    stderr_tail = bytearray()

    async def _drain_stderr() -> None:
        try:
            while True:
                chunk = await proc.stderr.read(4096)
                if not chunk:
                    break
                stderr_tail.extend(chunk)
                # The tail is a sentence's worth, not a log's: the reason
                # carries the last of what stderr said — enough to tell a
                # SIGKILL from a crash — and a chatty tool can neither fill
                # the pipe nor hand the chat eight kilobytes (PR 501 Nit 1).
                if len(stderr_tail) > 512:
                    del stderr_tail[:-128]
        except (OSError, ValueError):
            # The pipe closed under us; the tail we hold is the tail.
            pass

    stderr_drain = asyncio.create_task(_drain_stderr())

    current_thread_id = thread_id

    # Track whether the model produced any assistant text this turn, plus the
    # most recent reasoning text and the most recent non-agent_message item
    # type. If the turn closes without an agent_message, the relay synthesises
    # a diagnostic assistant frame from these so the operator sees what the
    # model actually emitted instead of dead air.
    saw_agent_message = False
    last_reasoning_text = ""
    last_other_item_type = ""
    # Codex reports a failure as an `error` event before the turn ends, and
    # the turn's own failure event does not always repeat it.
    last_error = ""

    def _empty_turn_frame() -> dict:
        return {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "text",
                        "text": compose_empty_turn_diagnostic(
                            last_reasoning_text, last_other_item_type
                        ),
                    }
                ],
            },
        }

    async for raw_line in proc.stdout:
        line = raw_line.decode().strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue

        etype = event.get("type", "")
        if etype == "turn.completed":
            # Set before the observer wrapper is yielded: a stream cancelled
            # at that yield has not run the completed branch yet, and the
            # turn has answered all the same — its thread may not be dropped
            # (story 1072).
            state["turn_completed"] = True
        yield {
            "type": "codex_event",
            "session_id": sid,
            "event": event,
            "_observer_only": True,
        }

        if etype == "error":
            last_error = str(event.get("message") or last_error)
        elif etype == "thread.started":
            current_thread_id = event.get("thread_id")
            state["thread_id"] = current_thread_id
            if current_thread_id:
                THREADS[sid] = current_thread_id
        elif etype == "item.completed":
            item = event.get("item", {})
            item_type = item.get("type", "")
            if item_type == "agent_message":
                text = item.get("text", "")
                if text:
                    saw_agent_message = True
                    # A tile open on this session showed none of this — its
                    # own codex process wasn't involved in the turn at all.
                    mirror_turn(sid, mind_name=NAME, assistant_texts=[text],
                                user_text=content, surface="chat")
                    yield {
                        "type": "assistant",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": text}],
                        },
                    }
            elif item_type in ("agent_reasoning", "reasoning"):
                text = item.get("text", "") or item.get("content", "")
                if text:
                    last_reasoning_text = text
                    # Codex sends its reasoning as readable text, so it reaches
                    # the surfaces under the same rule every harness answers to:
                    # thinking that can be read is shown. Relayed as the
                    # Anthropic-shaped partial the surfaces already speak, which
                    # is also what decides to drop a payload carrying no text.
                    yield {"type": "stream_event", "event": {
                        "type": "content_block_delta", "index": 0,
                        "delta": {"type": "thinking_delta", "thinking": text}}}
            elif item_type:
                last_other_item_type = item_type
        elif etype == "turn.completed":
            transcript.settle_opening_turn(state, ok=True)
            if not saw_agent_message:
                yield _empty_turn_frame()
            await _reap_proc(proc)
            state["proc"] = None
            # The ending is read off the stderr tail: let the drain finish
            # at the pipe's end of file, bounded (PR 501 Nit 2).
            await _await_stderr_drain(stderr_drain, NAME, sid)
            yield {
                "type": "result",
                "session_id": current_thread_id,
                "stop_reason": "end_turn",
                "is_error": False,
            }
            return
        elif etype == "turn.failed":
            error_msg = (event.get("error") or {}).get("message") or last_error or "Unknown error"
            log.error("%s session %s: turn failed: %s", NAME, sid, error_msg)
            code = _error_code(error_msg)
            # Clear the cached thread_id so the next turn starts fresh
            # rather than resuming a thread Codex still has an unanswered
            # turn sitting in (otherwise the next message gets the failed
            # turn's response — the user ends up one turn behind).
            state["thread_id"] = None
            THREADS.pop(sid, None)
            # The gateway holds the durable copy of the mapping; a respawn
            # is handed whatever the row says, so the drop is reported
            # there too or the respawn resumes the thread dropped here
            # (story 1072).
            await asyncio.to_thread(_report_thread, sid, None,
                                    current_thread_id)
            if not saw_agent_message:
                yield _empty_turn_frame()
            await _reap_proc(proc)
            state["proc"] = None
            # As for the completed ending: the drain finishes at the pipe's
            # end of file, bounded (PR 501 Nit 2).
            await _await_stderr_drain(stderr_drain, NAME, sid)
            await _run_rotation_check(state, sid, current_thread_id, env, code)
            yield {"type": "result", "stop_reason": "error", "is_error": True,
                   "error_code": code, "error": error_msg}
            return

    if state.pop("killed", False):
        # `interrupt_session` reaped this turn on purpose. Say so in the
        # result, in the word dsh already uses, so the gateway and the
        # surfaces show a stop somebody asked for rather than a finished
        # answer. The thread is dropped as for any turn that did not finish.
        state["thread_id"] = None
        THREADS.pop(sid, None)
        state["proc"] = None
        # The drop reaches the gateway's durable copy too: a respawn on the
        # thread the row still held would resume the unfinished turn, and
        # the message after the stop would not be answered as itself
        # (story 1072).
        await asyncio.to_thread(_report_thread, sid, None, current_thread_id)
        # Codex fires no Stop for a turn nobody let finish, so measure it here.
        await _run_rotation_check(state, sid, current_thread_id, env, "TURN_KILLED")
        # The interrupt reaped the process, so the stderr pipe is at its end
        # of file: let the drain finish, bounded (PR 501 Nit 2).
        await _await_stderr_drain(stderr_drain, NAME, sid)
        yield {"type": "result", "session_id": current_thread_id,
               "stop_reason": "stopped", "is_error": False}
        return

    # Stream ended without turn.completed or turn.failed — treat as
    # incomplete. Same reasoning as turn.failed: don't leave thread_id
    # dirty or the next turn will resume into a broken thread.
    state["thread_id"] = None
    THREADS.pop(sid, None)
    # As for every other drop: the gateway's durable copy goes with it, or
    # a respawn resumes the thread dropped here (story 1072).
    await asyncio.to_thread(_report_thread, sid, None, current_thread_id)
    if not saw_agent_message:
        yield _empty_turn_frame()
    await _reap_proc(proc)
    state["proc"] = None
    # No Stop fired for this turn either, and what it read before it stopped
    # is in the conversation all the same.
    await _run_rotation_check(state, sid, current_thread_id, env,
                              _error_code(last_error) if last_error else "TURN_INCOMPLETE")
    # The process ended before the turn completed or failed: it died on its
    # own mid-turn, or the stream was cut without codex saying why. That is a
    # fault, not a finished answer. Say so with the reason, so the chat shows
    # a fault and never presents the half answer as whole (story 1071). The
    # thread is dropped above, so the next message starts fresh.
    #
    # The reason carries the exit status and what stderr said: the exit
    # status is known now the process is reaped, and a SIGKILL from the
    # out-of-memory killer reads nothing alike from exit 7 — someone reading
    # the fault has to be able to tell them apart (PR 501 Minor 4). The
    # reap leaves the stderr pipe at EOF; the drain holds what it read, and
    # the wait for it is bounded (PR 501 Nit 2).
    await _await_stderr_drain(stderr_drain, NAME, sid)
    status = proc.returncode
    said = bytes(stderr_tail).decode("utf-8", "replace").strip()
    detail = f"exit status {status}"
    if said:
        detail += f"; stderr: {said}"
    base = (last_error
            or "The Codex process ended before the turn finished.")
    error_msg = f"{base} ({detail})"
    # The code is classified on what codex said, not on the display message:
    # a stderr tail merely containing an overflow phrase would otherwise
    # rotate and re-send a message that only died (PR 501 edges).
    result: dict[str, Any] = {
        "type": "result", "session_id": current_thread_id,
        "stop_reason": "error", "is_error": True,
        "error_code": _error_code(base),
        "error": error_msg,
    }
    yield result


async def send(sid: str, body: dict) -> Any:
    """Run one codex turn for this session and stream it back."""
    content = body.get("content", "")
    images = body.get("images")
    if sid not in SESSIONS:
        return JSONResponse({"error": f"Session {sid} not found"}, status_code=404)

    # Turn-bleed guard. Codex CLI spawns a fresh subprocess per turn, but two
    # concurrent calls would race against the same state["thread_id"] — both
    # trying to resume the same Codex thread. Refuse to start a second turn
    # while one is in flight; caller retries.
    sess = SESSIONS[sid]
    if sess.get("in_flight"):
        return JSONResponse(
            {"error": "Turn in progress, retry shortly"},
            status_code=409,
        )
    sess["in_flight"] = True

    async def stream() -> Any:
        try:
            async for event in _run_codex_turn(sid, content, images):
                yield f"data: {json.dumps(event)}\n\n"
        finally:
            # Clear in_flight on every exit path: normal completion, generator
            # cancellation (client disconnect), or exception. Without this, an
            # abandoned stream would lock the session out of all future turns.
            sess["in_flight"] = False
            # Reap the codex subprocess on cancellation. Without this, an SSE
            # client disconnect (broker timeout, etc.) leaves the codex node +
            # rust child running until they crash on their own, leaking file
            # descriptors. The _run_codex_turn exit paths clear state["proc"]
            # on normal completion, so this only fires when the generator was
            # cancelled mid-stream.
            leftover = sess.get("proc")
            completed = bool(sess.get("turn_completed"))
            if leftover is not None and not completed:
                # A stream abandoned mid-turn leaves the turn unfinished in
                # the thread exactly as a stop does, so the thread is dropped
                # and the gateway's durable copy cleared with it — a respawn
                # would otherwise be handed the dropped thread, resume the
                # unfinished turn, and the next message would not be answered
                # as itself (story 1072). A turn that completed keeps its
                # thread: cancellation landing while its result still travels
                # must not drop the thread the next message answers on. The
                # drop and the report come before the reap's await: in_flight
                # has already cleared, so a retry may start at any await here,
                # and a turn starting now must read no thread rather than the
                # abandoned one's. No identity guard is made here: nothing
                # between the read above and this point can suspend, so
                # sess["proc"] is still the leftover — the guard after the
                # reap's await is the one that can see a retry's new process
                # (PR 501 Nit 1 of the re-review: the guard that was here was
                # dead code that read as a protection).
                dropped = sess.get("thread_id") or THREADS.get(sid)
                sess["thread_id"] = None
                THREADS.pop(sid, None)
                await asyncio.to_thread(_report_thread, sid, None, dropped)
            if leftover is not None:
                await _reap_proc(leftover)
                # Only this turn's process is cleared: a retry that has
                # already spawned owns sess["proc"] now, and its thread and
                # the gateway's row are its own.
                if sess.get("proc") is leftover:
                    sess["proc"] = None

    return StreamingResponse(stream(), media_type="text/event-stream")


async def interrupt_session(sid: str) -> Any:
    if sid not in SESSIONS:
        return JSONResponse({"error": f"Session {sid} not found"}, status_code=404)
    sess = SESSIONS[sid]
    proc = sess.get("proc")
    if proc is None or proc.returncode is not None:
        return {"ok": True, "session_id": sid, "message": "nothing_running"}
    # A turn is its own process, so stopping the turn is reaping it. Marked
    # first: the turn's stream ends the moment the process dies, and reads the
    # mark to say it was stopped on purpose.
    sess["killed"] = True
    await _reap_proc(proc)
    return {"ok": True, "session_id": sid, "message": "interrupted"}


async def release_session(sid: str, surface: str) -> Any:
    """Stop one live surface while retaining Codex's resumable thread id."""
    if surface == "terminal":
        released = teardown_pty(sid)
    elif surface == "stream":
        sess = SESSIONS.pop(sid, None)
        released = sess is not None
        if sess is not None:
            await _reap_proc(sess.get("proc"))
    else:
        return JSONResponse({"error": "surface must be terminal or stream"}, status_code=400)
    return {"session_id": sid, "surface": surface, "released": released}


async def kill_session(sid: str, forget_thread: bool = False) -> dict:
    """End this session's processes; with ``forget_thread``, its thread too.

    The thread map outlives a kill on purpose: a respawn of the same session
    rejoins its thread rather than starting a second one. A harness switch is
    the one kill that must not — the conversation is leaving codex, and a
    switch back later is a fresh thread opened on a handover, never a resume
    of the one left behind.
    """
    sess = SESSIONS.pop(sid, None)
    # The terminal is a separate process from the per-turn subprocess, so a
    # kill has to reach both or the TUI outlives its own conversation.
    teardown_pty(sid)
    if forget_thread:
        THREADS.pop(sid, None)
    if sess is not None:
        await _reap_proc(sess.get("proc"))
    log.info("Killed %s session %s", NAME, sid)
    log_event(log, "session.closed", mind_id=MIND_ID, mind_name=NAME, session_id=sid)
    return {"session_id": sid, "status": "closed"}
